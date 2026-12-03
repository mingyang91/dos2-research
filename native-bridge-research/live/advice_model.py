"""Ask local ChatGPT Codex for a single set of grounded tactical suggestions.

The CLI uses its existing ChatGPT login and default model. Each request sends
the compact game summary to OpenAI. The rules remain available if the CLI or
its answer is unavailable. DOS2_ADVISOR_DISABLE=1 or DOS2_ADVICE_MODEL=off
disables model requests. DOS2_ADVISOR_CODEX can select an installed binary.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from typing import Any

ADVICE_LIMIT = 3
DEFAULT_TIMEOUT = 20.0

SYSTEM_PROMPT = """你是一位熟悉《神界：原罪 2》的战术顾问。下面这条消息是从最新存档和已发布状态里整理出的局面摘要，全部是客观事实，没有猜测。

你的任务：只根据摘要里写的事实，给出至多 3 条对玩家当下有用的建议。忽略与摘要无关的常识闲聊。

硬性要求：
1. basis 数组中的每一项都要引用摘要里的具体事实。尽量照录角色名、状态 id、任务名、带小数的距离或关卡名。像「战斗进行中」这样缺少具体名词或数值的信息，请与对应的具体事实放在同一项中。不能编造摘要里没有的敌人、物品、数值或任务。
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

# Keep the normal Codex auth store while isolating the non-interactive request
# from user and project configuration. These flags target Codex CLI 0.172.
_AUTH_STORE = 'cli_auth_credentials_store="auto"'
_EXEC_FLAGS = (
    "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
    "--sandbox", "read-only", "--skip-git-repo-check",
    "-c", _AUTH_STORE,
    "-c", 'model_provider="openai"',
    "-c", "mcp_servers={}",
    "-c", "project_doc_max_bytes=0",
    "-c", 'web_search="disabled"',
    "-c", "cloud.skills.enabled=false",
    "-c", "suppress_unstable_features_warning=true",
    "--enable", "skip_host_skill_discovery",
    "--disable", "skill_search",
    "--disable", "skill_mcp_dependency_install",
    "--disable", "shell_tool",
    "--disable", "shell_snapshot",
    "--disable", "view_image",
    "--disable", "apps",
    "--disable", "plugins",
    "--disable", "hooks",
    "--disable", "memories",
    "--disable", "multi_agent",
    "--disable", "multi_agent_v2",
    "--disable", "goals",
    "--disable", "sleep_tool",
    "--disable", "tool_suggest",
)

_SECRET = re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9._\-]{8,}|[A-Za-z0-9_\-]{40,})\b")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_LATIN = re.compile(r"[a-z][a-z0-9_./:\-]*")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_CJK_NAME = re.compile(r"^[\u4e00-\u9fff·]{2,12}$")


# --------------------------------------------------------------------------
# availability


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _disabled() -> bool:
    """Either switch works: this module's own, or the panel's DOS2_ADVICE_MODEL=off."""
    own = _truthy(os.environ.get("DOS2_ADVISOR_DISABLE"))
    panel = (os.environ.get("DOS2_ADVICE_MODEL") or "").strip().lower() in {"off", "0", "disabled"}
    return own or panel


def _codex_path() -> str | None:
    configured = os.environ.get("DOS2_ADVISOR_CODEX")
    if configured:
        return shutil.which(str(Path(configured).expanduser().resolve()))
    # launchd's system PATH omits Homebrew.
    return shutil.which("codex", path="/opt/homebrew/bin:/usr/local/bin") or shutil.which("codex")


def available() -> bool:
    """Static check. The child checks for a ChatGPT login before sending data."""
    try:
        return not _disabled() and _codex_path() is not None
    except OSError:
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


def _child_env() -> dict[str, str]:
    # No inherited API keys, endpoint overrides, or parent CLI session settings.
    environment = {name: os.environ[name] for name in ("LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
                   if name in os.environ}
    environment.update(HOME=str(Path.home()), PATH=os.defpath)
    return environment


def _run(command: list[str], prompt: str, timeout: float) -> tuple[int, str] | None:
    """Run Codex in an empty directory. None means there is no ChatGPT login."""
    environment = _child_env()
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="dos2-advisor-") as directory:
        # Checking the mode avoids sending the game summary with a stored API key
        # and avoids using forced_login_method, which can sign that account out.
        status = subprocess.run(
            [command[0], "login", "status", "-c", _AUTH_STORE],
            cwd=directory, env=environment, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", timeout=min(timeout, 5.0),
        )
        if status.returncode or "Logged in using ChatGPT" not in (
            status.stdout + "\n" + status.stderr
        ).splitlines():
            return None

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, timeout)
        completed = subprocess.run(
            command, cwd=directory, env=environment, input=prompt,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", timeout=remaining,
        )
    return completed.returncode, completed.stdout


def _redact(text: str) -> str:
    return _SECRET.sub("<redacted>", text or "")


def _parse_events(stdout: str) -> tuple[str, dict] | None:
    """Return the final assistant text and usage from a completed Codex turn."""
    text = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.failed":
            return None
        if kind == "turn.started":
            text = ""
        if kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text") if isinstance(item.get("text"), str) else ""
        if kind == "turn.completed":
            usage = event.get("usage")
            return text.strip(), usage if isinstance(usage, dict) else {}
    return None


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
            usage: dict | None = None, dropped: int = 0,
            started: float = 0.0) -> dict:
    usage = usage or {}
    return {
        "status": status,
        "advice": advice or [],
        "usage": {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            # exec JSONL reports tokens but does not name the default model.
            "model": "",
            "provider": "openai",
            "cost_usd": None,
        },
        "duration_s": round(time.monotonic() - started, 3) if started else 0.0,
        "dropped": dropped,
        "reason": _redact(reason)[:300],
    }


def ask(summary: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Ask Codex for at most three suggestions and validate their game-state basis."""
    started = time.monotonic()

    def unavailable(reason: str, usage: dict | None = None) -> dict:
        return _result("unavailable", reason=reason, usage=usage, started=started)

    try:
        if _disabled():
            return unavailable("模型建议已关闭")
        binary = _codex_path()
        if not binary:
            return unavailable("找不到 Codex CLI")
        command = [binary, "exec", *_EXEC_FLAGS, "-"]
        prompt = SYSTEM_PROMPT + "\n\n" + _prompt(summary)
        try:
            completed = _run(command, prompt, timeout)
        except subprocess.TimeoutExpired:
            return unavailable(f"Codex 超时 {timeout:.0f} 秒")
        except OSError:
            return unavailable("无法启动 Codex")
        if completed is None:
            return unavailable("Codex 未使用 ChatGPT 登录")
        code, stdout = completed
        if code:
            return unavailable(f"Codex 退出码 {code}")
        turn = _parse_events(stdout)
        if turn is None:
            return unavailable("Codex 未成功结束当前轮次")
        text, usage = turn
        payload = _extract_json(text)
        if payload is None:
            return unavailable("模型输出不是 JSON", usage)
        entries = _entries(payload)
        if entries is None:
            return _result("invalid", usage=usage, started=started,
                           reason="模型输出里没有建议列表")
        if not entries:
            if payload.get("suggestions") or payload.get("advice"):
                return _result("invalid", usage=usage, started=started,
                               reason="建议列表里没有一条结构完整")
            return _result("ok", advice=[], usage=usage, started=started,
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
            return _result("invalid", usage=usage, dropped=len(dropped), started=started,
                           reason=f'{len(dropped)} 条建议没有一条能对上摘要里的事实：{sample}')
        return _result("ok", advice=kept[:ADVICE_LIMIT], usage=usage,
                       dropped=len(dropped), started=started,
                       reason=_text(payload, "reason"))
    except Exception as error:  # the caller gets a column, not a traceback
        return unavailable(f"模型建议异常：{type(error).__name__}")
