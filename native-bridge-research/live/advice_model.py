"""Ask a cheap gateway model for tactical advice that cites the state summary.

The rules layer answers the questions a table can answer. What is left for a
model is the combination judgement -- "this character is on a quest, the party
has a decaying status, the healer is out of action points" -- and that judgement
does not need an expensive model. This module is the only place that talks to a
model; it takes the summary the page already builds, returns at most three
suggestions, and never raises into the caller.

Three things are deliberate:

  * the model is chosen from `~/.pi/agent/models.json` by price, not by name.
    The cost of one call is estimated with the token budget from the design
    (963 in / 250 out), so the ranking is "cheapest per suggestion", which is
    what a column that refreshes a dozen times an hour actually pays.
  * every suggestion has to quote a fact that is in the summary. A suggestion
    is kept only when every number and latin identifier in its `basis` strings
    appears in the summary, and at least one of those strings carries a fact that
    cannot be a coincidence: a decimal, three digits or more, an identifier such
    as a status id, or a name taken from the summary. The residual gap: prose in
    a `basis` string is not checked, so a fabricated name can ride along with a
    verified number in the same string. Numbers and ids are the part that can be
    checked mechanically, and they are the part the model invents most often.
  * failure is quiet. Timeout, non-zero exit, unparseable output, an unknown
    model: all of them come back as `status: "unavailable"` with one line of
    reason, so the page can fall back to the rules layer and say so.

The summary leaves the machine. It contains save content -- character names,
quest text, the level name -- and nothing personal; still, the caller should
only call this when the user has allowed the outbound request. Setting
`DOS2_ADVISOR_DISABLE=1` turns the adapter off entirely (`available()` returns
False and `ask()` answers "unavailable" without starting a process).

Environment:

  DOS2_ADVISOR_DISABLE=1      turn the adapter off (DOS2_ADVICE_MODEL=off does the same,
                              because that is the switch the panel already reads)
  DOS2_ADVISOR_MODEL=a/b      use this provider/model instead of the cheapest
  DOS2_ADVISOR_PI=/path/pi    use another pi binary
  DOS2_ADVISOR_MODELS=/path   read another models.json
  DOS2_ADVISOR_AGENT_DIR=/path  another pi config root (default ~/.pi/agent)
  DOS2_ADVISOR_THINKING=off   thinking level passed to pi (default off: latency)

One trap this module had to handle: a process started inside another pi session
inherits PI_CODING_AGENT_DIR, PI_MODEL and PI_SESSION_FILE, so a plain child `pi`
reads that session's config instead of the user's, and answers `Unknown provider`
for a provider that obviously exists in ~/.pi/agent/models.json. The child is
therefore given the user's config root explicitly and the session variables are
removed from its environment.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import unicodedata
from typing import Any

ADVICE_LIMIT = 3
DEFAULT_TIMEOUT = 20.0

# One call's worth of tokens, from the design's cost table: prompt 453 + the
# compact state block 510, answer 150-300. Used only to rank models by price.
_INPUT_TOKENS = 963
_OUTPUT_TOKENS = 250

SYSTEM_PROMPT = """你是一位熟悉《神界：原罪 2》的战术顾问。下面这条消息是从最新存档和已发布状态里整理出的局面摘要，全部是客观事实，没有猜测。

你的任务：只根据摘要里写的事实，给出至多 3 条对玩家当下有用的建议。忽略与摘要无关的常识闲聊。

硬性要求：
1. 每条建议必须引用摘要里的具体事实（角色名、状态 id、任务名、距离、关卡名），不能编造摘要里没有的敌人、物品、数值或任务。
2. 摘要里没有战斗回合数、敌人信息、地板效果时，不要装作知道；可以建议玩家自己确认。
3. 涉及「这个角色与任务有关」时，只认摘要里列出的人物与任务关联，其余不要推测。
4. 涉及状态解除时，只用摘要里给出的可解手段，不额外补充游戏常识。
5. 摘要里没有值得提醒的事，就返回空列表并在 reason 里说明，这比硬凑一条更好。
6. 输出严格 JSON，不要 Markdown 代码块，不要解释文字：

{
  "suggestions": [
    {
      "severity": "info"|"warn",
      "title": "不超过 16 字",
      "advice": "一到两句话，指出该做什么或该避免什么",
      "basis": ["摘要里支持这条的事实，逐条短语"]
    }
  ],
  "reason": "一句话，说明为什么给这几条，或为什么保持安静"
}

语言：简体中文。风格：像坐在旁边的老玩家，直接说重点，不铺垫。"""

# Flags that keep one advice call from doing anything but the completion. The
# 2026-10-30 probe of print mode still connected a configured MCP server and got
# a 401 with only --no-tools/--no-extensions set, hence the explicit --no-mcp.
_ISOLATION_FLAGS = (
    "-p",
    "--mode", "json",
    "--no-session",
    "--no-tools",
    "--no-extensions",
    "--no-mcp",
    "--no-skills",
    "--no-prompt-templates",
    "--no-context-files",
)

_SECRET = re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9._\-]{8,}|[A-Za-z0-9_\-]{40,})\b")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_LATIN = re.compile(r"[a-z][a-z0-9_./:\-]*")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_CJK_NAME = re.compile(r"^[\u4e00-\u9fff·]{2,12}$")


# --------------------------------------------------------------------------
# model selection


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _disabled() -> bool:
    """Either switch works: this module's own, or the panel's DOS2_ADVICE_MODEL=off."""
    own = _truthy(os.environ.get("DOS2_ADVISOR_DISABLE"))
    panel = (os.environ.get("DOS2_ADVICE_MODEL") or "").strip().lower() in {"off", "0", "disabled"}
    return own or panel


def _pi_path() -> str | None:
    configured = os.environ.get("DOS2_ADVISOR_PI")
    if configured:
        return configured if Path(configured).exists() else None
    return shutil.which("pi")


def _models_path() -> Path:
    configured = os.environ.get("DOS2_ADVISOR_MODELS")
    return Path(configured) if configured else _agent_dir() / "models.json"


def _load_providers(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    providers = data.get("providers")
    return providers if isinstance(providers, dict) else {}


def _cost(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _best_prices(model: dict) -> tuple[float, float] | None:
    prices = model.get("cost")
    if not isinstance(prices, dict):
        return None
    money_in, money_out = _cost(prices.get("input")), _cost(prices.get("output"))
    if money_in is None or money_out is None:
        return None
    return money_in, money_out


def _excluded(model_id: str, prices: tuple[float, float]) -> str | None:
    """Why a model is not offered, or None when it is."""
    lowered = model_id.lower()
    if lowered.endswith(":batch"):
        return "batch 模型是异步队列，不适合页面里的即时建议"
    if lowered.endswith(":free") or lowered.endswith("-free"):
        return "免费档限流且随上游下架，建议栏会悄悄降级"
    if model_id.startswith("group/"):
        return "路由组的 0 价是占位符，真实单价由路由决定"
    if prices == (0.0, 0.0):
        return "标价 0 但不是本机模型，单价不可知"
    return None


def candidates() -> list[dict]:
    """Models from models.json, cheapest per call first. Never raises."""
    try:
        providers = _load_providers(_models_path())
    except (OSError, ValueError):
        return []
    rows = []
    for provider, entry in providers.items():
        if not isinstance(entry, dict):
            continue
        for model in entry.get("models") or []:
            if not isinstance(model, dict):
                continue
            model_id = str(model.get("id") or "").strip()
            prices = _best_prices(model)
            if not model_id or prices is None or _excluded(model_id, prices):
                continue
            per_call = prices[0] * _INPUT_TOKENS / 1e6 + prices[1] * _OUTPUT_TOKENS / 1e6
            rows.append({"provider": provider, "model": model_id,
                         "input_per_million": prices[0], "output_per_million": prices[1],
                         "usd_per_call": round(per_call, 9)})
    rows.sort(key=lambda row: (row["usd_per_call"], row["model"]))
    return rows


def select_model() -> dict | None:
    """The model to use: the environment override, else the cheapest. Never raises."""
    chosen = os.environ.get("DOS2_ADVISOR_MODEL", "").strip()
    if chosen:
        for row in candidates():
            if row["model"] == chosen or f'{row["provider"]}/{row["model"]}' == chosen:
                return {**row, "source": "DOS2_ADVISOR_MODEL"}
        provider, _, model_id = chosen.partition("/")
        return {"provider": provider or "magpie", "model": model_id or chosen,
                "input_per_million": 0.0, "output_per_million": 0.0,
                "usd_per_call": 0.0, "source": "DOS2_ADVISOR_MODEL"}
    rows = candidates()
    if not rows:
        return None
    return {**rows[0], "source": "cheapest per call"}


def available() -> bool:
    """True when a pi binary and a priced model are both configured.

    Static check only: it does not contact the provider, so a model that is
    listed but unreachable still gets True and then a quiet "unavailable" from
    ask(). That keeps the common case off the network.
    """
    try:
        if _disabled() or not _pi_path():
            return False
        return select_model() is not None
    except Exception:
        return False


# --------------------------------------------------------------------------
# prompt


def _render_brief(summary: dict) -> str:
    """The compact block the model reads. Numbers formatted the way the page shows them."""
    lines = []
    location = summary.get("location")
    if isinstance(location, dict):
        where = " = ".join(str(part) for part in (location.get("level"), location.get("level_zh")) if part)
        granularity = location.get("granularity")
        lines.append(f"位置：{where}" + (f"；{granularity}" if granularity else ""))
    combat = summary.get("combat")
    if isinstance(combat, dict):
        state = "进行中" if combat.get("in_combat") else "未在战斗"
        turn = combat.get("turn")
        lines.append(f"战斗：{state}" + (f"；回合 {turn}" if turn is not None else "；回合数未知（存档不含）"))
    party = summary.get("party")
    if isinstance(party, list) and party:
        lines.append("队伍：")
        for member in party:
            if not isinstance(member, dict):
                continue
            statuses = [str(s.get("name") or s.get("id")) for s in member.get("statuses") or [] if isinstance(s, dict)]
            pieces = [f'{member.get("name", "?")}：生命 {member.get("vitality", "?")}/{member.get("max_vitality", "?")}']
            for key, label in (("armor", "护甲"), ("magic_armor", "魔甲"), ("action_points", "行动点")):
                if member.get(key) is not None:
                    pieces.append(f"{label} {member[key]}")
            line = "，".join(pieces)
            if statuses:
                line += "；状态：" + "、".join(statuses)
            lines.append("- " + line)
    quests = summary.get("quests")
    if isinstance(quests, dict):
        lines.append(f'任务：进行中 {quests.get("active_total", "?")}；最近推进：')
        for quest in quests.get("recently_advanced") or []:
            if not isinstance(quest, dict):
                continue
            title = quest.get("title_zh") or quest.get("title") or "?"
            line = f"- 「{title}」"
            minutes = quest.get("game_minutes_ago")
            if isinstance(minutes, (int, float)):
                line += f"（{minutes:.1f} 游戏分钟前）"
            latest = quest.get("latest_update_zh") or quest.get("latest_update")
            if latest:
                line += f"：{latest}"
            lines.append(line)
    nearby = summary.get("nearby")
    if isinstance(nearby, dict):
        radius = nearby.get("radius_m") or (nearby.get("counts") or {}).get("radius_m") or 30
        items = nearby.get("items") if isinstance(nearby.get("items"), list) else nearby.get("high_value")
        if items:
            lines.append(f"附近 {radius} m 内物品（任务物品优先）：")
            for item in items:
                if not isinstance(item, dict):
                    continue
                line = f'- {item.get("name", "?")}'
                distance = item.get("distance_m")
                if isinstance(distance, (int, float)):
                    line += f" {distance:.1f} m"
                marks = [label for flag, label in ((item.get("quest_item"), "任务物品"),
                                                   (item.get("high_value"), "高价值")) if flag]
                if marks:
                    line += "（" + "、".join(marks) + "）"
                lines.append(line)
        characters = nearby.get("characters")
        if isinstance(characters, list) and characters:
            lines.append("附近角色：")
            for character in characters:
                if not isinstance(character, dict):
                    continue
                line = f'- {character.get("name") or "未命名角色"}'
                distance = character.get("distance_m")
                if isinstance(distance, (int, float)):
                    line += f" {distance:.1f} m"
                if character.get("quest_links"):
                    line += "（与任务有关）"
                lines.append(line)
    known = {"schema", "generated_at", "save", "game_time_s", "location", "combat", "party",
             "quests", "nearby", "compact", "fingerprint"}
    for key, value in summary.items():
        if key in known:
            continue
        block = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        lines.append(f"{key}：{block[:600]}")
    return "\n".join(lines) if lines else json.dumps(summary, ensure_ascii=False)


def _prompt(summary: dict) -> str:
    """The state block: the summary's own compact rendering when it has one."""
    compact = summary.get("compact") if isinstance(summary, dict) else None
    if isinstance(compact, str) and compact.strip():
        return "局面摘要：\n" + compact.strip()
    try:
        brief = _render_brief(summary)
    except Exception:
        brief = json.dumps(summary, ensure_ascii=False)
    return "局面摘要：\n" + brief


# --------------------------------------------------------------------------
# grounding


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text)).lower()
    text = text.replace("\u200b", "").replace("\ufeff", "")
    return re.sub(r"\s+", "", text)


def _leaves(value: Any, into: list[str]) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _leaves(item, into)
    elif isinstance(value, list):
        for item in value:
            _leaves(item, into)
    elif isinstance(value, bool) or value is None:
        return
    elif isinstance(value, (int, float)):
        into.append(str(value))
        into.append(f"{value:g}")
        into.append(f"{value:.1f}")
    else:
        into.append(str(value))


def _summary_names(summary: dict) -> set[str]:
    """Name-like strings in the summary: party, statuses, quests, items, level."""
    names: set[str] = set()
    keyed = {"name", "title_zh", "name_zh", "level_zh", "display_name"}

    def walk(value: Any, key: str | None) -> None:
        if isinstance(value, dict):
            for item_key, item in value.items():
                walk(item, item_key)
        elif isinstance(value, list):
            for item in value:
                walk(item, key)
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return
            if key in keyed or (_CJK_NAME.match(text) and _CJK.search(text)):
                names.add(_norm(text))

    walk(summary, None)
    names.discard("")
    return names


def _corpus(summary: dict) -> str:
    """Everything the model could legitimately cite: every leaf value and the block it read."""
    leaves: list[str] = []
    _leaves(summary, leaves)
    try:
        leaves.append(_prompt(summary))
    except Exception:
        pass
    return _norm("\n".join(leaves))


def _number_in(number: str, corpus: str) -> bool:
    """A number counts only when it stands on its own, so `3` does not match `3.3` or `837`."""
    return re.search(r"(?<![\d.])" + re.escape(number) + r"(?![\d.])", corpus) is not None


def _anchors(basis: str, corpus: str, names: set[str]) -> tuple[bool, bool]:
    """(the line survives, the line carries a fact that cannot be coincidence).

    A line survives when every number and every latin identifier it names is in
    the summary; one that is not means the line states something the summary does
    not, and the whole suggestion goes. The second value separates a real fact
    from a lucky hit: one and two digit numbers are easy to land on by accident,
    so a line resting only on them is kept out of the "conclusive" count.
    """
    text = _norm(basis)
    if not text:
        return False, False
    present = strong = False
    for number in _NUMBER.findall(text):
        if not _number_in(number, corpus):
            return False, False
        present = True
        if "." in number or len(number.replace(".", "")) >= 3:
            strong = True
    for token in _LATIN.findall(text):
        if len(token) < 3:
            continue
        if token not in corpus:
            return False, False
        present = strong = True
    for name in names:
        if name and name in text:
            present = strong = True
    return present, strong


def _ground(entries: list[dict], summary: dict) -> tuple[list[dict], list[dict]]:
    """Split entries into kept and dropped-by-grounding.

    Every basis line has to survive the anchor check, and at least one line of the
    entry has to carry a fact that could not be a coincidence.
    """
    corpus = _corpus(summary)
    names = _summary_names(summary)
    kept, dropped = [], []
    for entry in entries:
        basis = entry.get("basis") or []
        checks = [_anchors(line, corpus, names) for line in basis]
        ok = bool(basis) and all(present for present, _ in checks) and any(strong for _, strong in checks)
        if ok:
            kept.append(entry)
        else:
            dropped.append(entry)
    return kept, dropped


# --------------------------------------------------------------------------
# the call


def _agent_dir() -> Path:
    configured = os.environ.get("DOS2_ADVISOR_AGENT_DIR")
    return Path(configured) if configured else Path.home() / ".pi/agent"


def _child_env() -> dict:
    """The user's config root, without the model and session of the parent process."""
    environment = dict(os.environ)
    for name in ("PI_MODEL", "PI_PROVIDER", "PI_SESSION_FILE", "PI_SESSION_ID", "PI_REASONING_LEVEL"):
        environment.pop(name, None)
    environment["PI_CODING_AGENT_DIR"] = str(_agent_dir())
    return environment


def _run(command: list[str], timeout: float) -> tuple[int, str, str]:
    """Run pi and return (returncode, stdout, stderr). Separated so tests can fake it."""
    completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL, env=_child_env())
    return completed.returncode, completed.stdout, completed.stderr


def _redact(text: str) -> str:
    return _SECRET.sub("<redacted>", text or "")


def _parse_events(stdout: str) -> tuple[str, dict]:
    """The last assistant message's text and usage from the JSON event stream."""
    text = ""
    usage: dict = {}
    latest_usage: dict = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if isinstance(event.get("usage"), dict):
            latest_usage = event["usage"]
        message = event.get("message")
        if event.get("type") == "message_end" and isinstance(message, dict) and message.get("role") == "assistant":
            blocks = message.get("content")
            if isinstance(blocks, list):
                text = "".join(str(block.get("text") or "") for block in blocks
                               if isinstance(block, dict) and block.get("type") == "text")
            if isinstance(message.get("usage"), dict):
                usage = message["usage"]
    return text.strip(), (usage or latest_usage)


def _extract_json(text: str) -> dict | None:
    body = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)\s*```", body, re.S)
    if fenced:
        body = fenced.group(1).strip()
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(body[start:end + 1])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _text(entry: dict, *keys: str) -> str:
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _entries(payload: dict) -> list[dict] | None:
    """Normalise both the prompt's schema and the caller's shape; None if unusable."""
    raw = None
    for key in ("suggestions", "advice"):
        value = payload.get(key)
        if isinstance(value, list):
            raw = value
            break
    if raw is None:
        return None
    entries = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = _text(item, "title")
        body = _text(item, "advice", "text")
        level = _text(item, "severity", "level").lower()
        basis = item.get("basis", item.get("依据"))
        if isinstance(basis, str):
            basis = [basis]
        basis = [str(line).strip() for line in basis if str(line).strip()] if isinstance(basis, list) else []
        if not title or not body:
            continue
        entries.append({"level": "warn" if level in {"warn", "warning", "警告"} else "info",
                        "title": title[:40], "text": body, "basis": basis[:6]})
    return entries


def _result(status: str, *, advice: list[dict] | None = None, reason: str = "",
            model: str = "", usage: dict | None = None, dropped: int = 0,
            started: float = 0.0) -> dict:
    usage = usage or {}
    return {
        "status": status,
        "advice": advice or [],
        "usage": {
            "input_tokens": int(usage.get("input") or 0),
            "output_tokens": int(usage.get("output") or 0),
            "model": model,
            "provider": (usage.get("provider") or ""),
            "cost_usd": round(float((usage.get("cost") or {}).get("total") or 0), 8),
        },
        "duration_s": round(time.monotonic() - started, 3) if started else 0.0,
        "dropped": dropped,
        "reason": _redact(reason)[:300],
    }


def ask(summary: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Ask the cheapest model for at most three grounded suggestions.

    Returns {"status": "ok"|"unavailable"|"invalid", "advice": [...], "usage": {...},
    "duration_s": float} and never raises. "unavailable" means the answer could not
    be obtained (disabled, no model, timeout, non-zero exit, unparseable output);
    "invalid" means an answer came back but nothing in it could be tied to the
    summary. The extra keys "dropped" and "reason" are additive: dropped counts
    the suggestions thrown away for lack of a citable fact.
    """
    started = time.monotonic()

    def unavailable(reason: str, model: str = "", usage: dict | None = None, dropped: int = 0) -> dict:
        return _result("unavailable", reason=reason, model=model, usage=usage,
                       dropped=dropped, started=started)

    try:
        if _disabled():
            return unavailable("模型建议已关闭（DOS2_ADVISOR_DISABLE）")
        binary = _pi_path()
        if not binary:
            return unavailable("找不到 pi 命令")
        choice = select_model()
        if not choice:
            return unavailable("models.json 里没有可用价位的模型")
        model = choice["model"]
        command = [binary, *_ISOLATION_FLAGS,
                   "--thinking", os.environ.get("DOS2_ADVISOR_THINKING", "off"),
                   "--provider", choice["provider"], "--model", model,
                   "--system-prompt", SYSTEM_PROMPT, _prompt(summary)]
        try:
            code, stdout, stderr = _run(command, timeout)
        except subprocess.TimeoutExpired:
            return unavailable(f"模型 {model} 超时 {timeout:.0f} 秒", model)
        except OSError as error:
            return unavailable(f"启动 pi 失败：{error}", model)
        if code != 0:
            note = " ".join((stderr or "").strip().splitlines()[-1:])[:160]
            return unavailable(f"pi 退出码 {code}" + (f"：{note}" if note else ""), model)
        text, usage = _parse_events(stdout)
        payload = _extract_json(text)
        if payload is None:
            return unavailable("模型输出不是 JSON", model, usage)
        entries = _entries(payload)
        if entries is None:
            return _result("invalid", model=model, usage=usage, started=started,
                           reason="模型输出里没有建议列表")
        if not entries:
            if payload.get("suggestions") or payload.get("advice"):
                return _result("invalid", model=model, usage=usage, started=started,
                               reason="建议列表里没有一条结构完整")
            return _result("ok", advice=[], model=model, usage=usage, started=started,
                           reason=_text(payload, "reason") or "模型认为没有值得提醒的事")
        kept, dropped = _ground(entries, summary)
        if not kept:
            corpus, names = _corpus(summary), _summary_names(summary)

            def failing(entry: dict) -> str:
                for line in entry["basis"]:
                    if not _anchors(line, corpus, names)[0]:
                        return line
                return entry["basis"][0] if entry["basis"] else entry["title"]

            sample = "；".join(failing(entry) for entry in dropped[:2])[:120]
            return _result("invalid", model=model, usage=usage, dropped=len(dropped), started=started,
                           reason=f'{len(dropped)} 条建议没有一条能对上摘要里的事实：{sample}')
        return _result("ok", advice=kept[:ADVICE_LIMIT], model=model, usage=usage,
                       dropped=len(dropped), started=started,
                       reason=_text(payload, "reason"))
    except Exception as error:  # the caller gets a column, not a traceback
        return unavailable(f"模型建议异常：{type(error).__name__}: {error}")
