"""Present recorded game facts without exposing debugger identifiers in the UI."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, ROUND_HALF_UP
import html
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import threading
import time

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_CATEGORIES = {"player": "队伍状态", "character": "人物状态", "inventory": "物品与背包", "queries": "综合记录"}
_CONNECTIONS = {
    "connected": ("游戏已连接", "新的读取结果会自动出现。"),
    "offline": ("游戏未连接", "可以查看之前保存的游戏记录。"),
    "historical": ("正在查看历史记录", "显示保存时刻的游戏状态。"),
    "timeout": ("暂未收到游戏回应", "稍后有新的读取结果时会自动更新。"),
    "error": ("暂时无法取得游戏信息", "可以选择另一份已保存的记录。"),
}
_ATTRIBUTES = {"strength": "力量", "finesse": "敏捷", "intelligence": "智力", "constitution": "体质", "memory": "记忆", "wits": "才智"}
_ABILITIES = {
    "airspecialist": "气系魔法", "earthspecialist": "土系魔法", "firespecialist": "火系魔法", "waterspecialist": "水系魔法",
    "warriorlore": "战场技艺", "rangerlore": "猎人技能", "roguelore": "刺杀技能", "necromancy": "死灵魔法",
    "summoning": "召唤", "polymorph": "变形", "singlehanded": "单手武器", "twohanded": "双手武器",
    "dualwielding": "双持", "ranged": "远程武器", "leadership": "领导力", "perseverance": "坚毅",
    "barter": "交易", "loremaster": "鉴定", "luck": "幸运", "sneaking": "潜行", "thievery": "盗窃", "telekinesis": "念力",
}
_SCALARS = {
    "CharacterGetLevel": "等级", "CharacterGetSourcePoints": "秘源点", "CharacterGetMaxSourcePoints": "秘源点上限",
    "CharacterGetAttributePoints": "未分配属性点", "CharacterGetAbilityPoints": "未分配战斗能力点",
    "CharacterGetCivilAbilityPoints": "未分配民事能力点", "CharacterGetTalentPoints": "未分配天赋点",
}
_PERCENT_POOLS = {
    "CharacterGetHitpointsPercentage": "vitality",
    "CharacterGetArmorPercentage": "physical_armor",
    "CharacterGetMagicArmorPercentage": "magic_armor",
}
# What a row is called when the localisation module has nothing to say.  The page
# paints these grey: a placeholder is never dressed up as a real name.
_PENDING_MARKERS = ("名称尚未读取", "名称待补")
# A piece the catalogue only knows by category gets the category's Chinese name
# rather than a "name pending" sentence; these are the same labels the nearby
# panel uses for an unidentified-but-typed object.
_GEAR_TYPE_LABELS = {"Armor": "护甲", "Weapon": "武器", "Shield": "盾牌"}
_STATUS_TURN_ROWS = ("GetStatusTurns", "StatusGetTurns", "CharacterGetStatusTurns")
_SKILL_COOLDOWN_ROWS = ("GetSkillCooldown", "SkillGetCooldown", "CharacterGetSkillCooldown",
                        "GetSkillCooldownTurns")


ADVICE_TITLE = "建议"
ADVICE_MIN_INTERVAL_S = 60.0      # the same rule as the design: at most one call a minute
ADVICE_HOURLY_LIMIT = 12
ADVICE_RETRY_DELAY_S = 2.0
ADVICE_TIMEOUT_S = 20.0
ADVICE_PAGE_GAP_S = 30.0          # a request this late after the last one counts as a fresh page
ADVICE_CACHE_LIMIT = 8            # how many fingerprints keep their answer
ADVICE_MODEL_LABELS = {
    "disabled": "模型还没有接上，以下是规则判断",
    "unavailable": "模型暂时不可用，以下为规则判断",
    "invalid": "模型这次没有给出可用的建议，以下是规则判断",
}


# game_text.py is written by the localisation branch of this round.  It may be
# missing, half-finished or broken; every caller falls back to game-names.json and
# then to a placeholder, so the page never fails because of it.
_GAME_TEXT_CACHE = {"key": None, "module": None}
_GAME_TEXT_FUNCS = {"statuses": "status_name", "talents": "talent_name",
                    "characters": "character_name"}


def _game_text(root=None):
    """The optional localisation module, reloaded when its file changes."""
    directory = Path(root) if root is not None else Path(__file__).parent
    path = directory if directory.suffix == ".py" else directory / "game_text.py"
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        return None
    key = (str(path), stamp)
    if _GAME_TEXT_CACHE["key"] == key:
        return _GAME_TEXT_CACHE["module"]
    module = None
    try:
        spec = importlib.util.spec_from_file_location("dos2_game_text", path)
        if spec is not None and spec.loader is not None:
            candidate = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(candidate)
            module = candidate
    except Exception:  # a broken module must not take the page down
        module = None
    _GAME_TEXT_CACHE["key"] = key
    _GAME_TEXT_CACHE["module"] = module
    return module


def _localised_name(category, identifier, root=None):
    """The localisation module's answer for a status, talent or character id."""
    function = _GAME_TEXT_FUNCS.get(category)
    module = _game_text(root) if function else None
    resolver = getattr(module, function, None) if module is not None else None
    if not callable(resolver):
        return ""
    try:
        value = resolver(identifier if isinstance(identifier, str) else _guid(identifier))
    except Exception:
        return ""
    return value.strip() if isinstance(value, str) else ""


def _is_pending(name):
    return isinstance(name, str) and any(marker in name for marker in _PENDING_MARKERS)


def _display_name(value):
    """A name the reader really has, or "" when the text is only an identifier.

    The frame offers the engine's stat name for characters it cannot localise;
    "RC_Humans_Commoner" is an identifier, not something to put on a card, so it
    becomes the grey placeholder like any other missing name.
    """
    text = _text(value)
    return "" if "_" in text else text


def _object(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return value if isinstance(value, list) else []


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _guid(value):
    text = str(value or "")
    match = _UUID.search(text)
    return match.group(0).lower() if match else text


def _text(value):
    if not isinstance(value, str):
        return ""
    text = html.unescape(re.sub(r"<[^>]*>", "", value))
    return " ".join(_UUID.sub("", text).split())


def _date_label(value):
    if isinstance(value, str):
        try:
            stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
            return stamp.strftime("%m月%d日 %H:%M")
        except ValueError:
            pass
    return "时间未记录"


def _rounded(value, places):
    """Round half up without binary-float ties (34.55 -> 34.6, 674.5 -> 675)."""
    return Decimal(str(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _pool(current=None, maximum=None, percent=None):
    current, maximum, percent = _number(current), _number(maximum), _number(percent)
    if percent is None and current is not None and maximum is not None and maximum > 0:
        percent = current / maximum * 100
    if percent is not None:
        percent = float(_rounded(percent, 1))
    if current is not None:
        current = int(_rounded(current, 0))
    if maximum is not None:
        maximum = int(_rounded(maximum, 0))
    return {"current": current, "max": maximum, "percent": percent}


def _recipe_products(lines):
    """The things a recipe line produces: the text after the arrow, in order."""
    products = []
    for line in _rows(lines):
        if not isinstance(line, str):
            continue
        tail = line.split("→")[-1].strip() if "→" in line else ""
        if tail and tail not in products:
            products.append(tail)
    return products


def _advice_item(value):
    """One advice row, or None when it cannot be shown honestly."""
    value = _object(value)
    level = str(value.get("level") or "")
    title = _text(value.get("title"))
    text = _text(value.get("text"))
    if level not in ("warn", "info") or not title or not text:
        return None
    basis = [_text(line) for line in _rows(value.get("basis")) if _text(line)]
    source = str(value.get("source") or "rules")
    return {"level": level, "title": title, "text": text, "basis": basis,
            "source": source if source in ("rules", "model") else "rules"}


def _merge_advice(rules, model, limit=3):
    """Rules first, then model rows that add something; at most `limit`, warns on top."""
    rows, seen = [], set()
    for item in list(rules or []) + list(model or []):
        normalized = _advice_item(item)
        if normalized is None:
            continue
        key = (normalized["level"], normalized["title"])
        if key in seen:
            continue
        seen.add(key)
        rows.append(normalized)
    rows.sort(key=lambda row: 0 if row["level"] == "warn" else 1)
    return rows[:limit]


class AdviceEngine:
    """Builds the advice section off the request thread and caches by state fingerprint.

    The page asks for a section on every poll; this class answers from the last
    finished result and only starts work when the trigger changed -- a new save,
    a changed party status set, a fight starting or ending, or a page opening
    after a quiet spell. Building the summary decodes the save once per save
    identity, and the model is only asked for a fingerprint it has not seen
    before, at most once a minute and twelve times an hour.
    """

    def __init__(self, project, *, builder=None, model=None, clock=None,
                 retry_delay=ADVICE_RETRY_DELAY_S):
        self.project = Path(project)
        self._builder = builder
        self._model_factory = model
        self._clock = clock or time.monotonic
        self._retry_delay = retry_delay
        self._lock = threading.RLock()
        self._cache = {}
        self._answers = {}
        self._calls = []
        self._last_call_at = None
        self._trigger = None
        self._pending = None
        self._thread = None
        self._deferred_inputs = None
        self._answer = {"status": "loading", "title": ADVICE_TITLE, "items": [],
                        "model": {"state": "disabled", "label": ""},
                        "message": "", "note": "", "generated_at": None,
                        "age_label": "", "at": None, "fingerprint": ""}

    # -- public -------------------------------------------------------------

    def deployed(self) -> bool:
        """Whether this project has a reading layer to summarise.

        Without the name map every character would read as "角色名称尚未读取", so
        a project that has never read the game gets a quiet column instead of a
        decode of whatever save happens to be on the machine.
        """
        return (self.project / "live" / "game-names.json").is_file()

    def section(self, trigger=None, inputs=None):
        """The current section; starts a rebuild when the trigger moved on."""
        if not self.deployed():
            return self._present({"status": "unavailable", "title": ADVICE_TITLE, "items": [],
                                  "model": {"state": "disabled", "label": ""},
                                  "message": "还没有可用的读取结果，建议暂时没有依据。",
                                  "note": "", "generated_at": None, "at": None, "fingerprint": ""})
        start = False
        with self._lock:
            if trigger is not None and trigger != self._trigger:
                self._trigger = trigger
                self._pending = inputs or {}
                start = True
            elif self._answer.get("deferred") and self._can_call():
                # The last build was held back by the rate limit; try again now.
                self._pending = inputs or self._deferred_inputs
                start = True
            if start and (self._thread is None or not self._thread.is_alive()):
                self._thread = threading.Thread(target=self._loop, name="advice", daemon=True)
                self._thread.start()
            answer = dict(self._answer)
        return self._present(answer)

    def compute(self, inputs=None):
        """Same work synchronously; used by tests and by a manual run."""
        answer = self._compute(inputs or {})
        with self._lock:
            self._answer = answer
        return self._present(answer)

    def wait(self, timeout=30.0):
        """Test helper: wait for a running rebuild to finish."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return self.section()

    def _present(self, answer):
        answer = dict(answer)
        answer.pop("deferred", None)
        at = answer.pop("at", None)
        answer["age_label"] = _advice_age_label(at)
        return answer

    # -- worker -------------------------------------------------------------

    def _loop(self):
        while True:
            with self._lock:
                inputs, self._pending = self._pending, None
                if inputs is None:
                    if self._thread is threading.current_thread():
                        self._thread = None
                    return
            try:
                answer = self._compute(inputs)
            except Exception as error:  # a broken summary must not take the page down
                answer = self._placeholder("unavailable", f"建议暂时算不出来：{error}")
            with self._lock:
                self._answer = answer
                self._deferred_inputs = inputs if answer.get("deferred") else None

    def _placeholder(self, status, message="", note="", model_state="disabled"):
        return {"status": status, "title": ADVICE_TITLE, "items": [],
                "model": {"state": model_state, "label": ADVICE_MODEL_LABELS.get(model_state, "")},
                "message": message, "note": note,
                "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "at": self._clock(), "fingerprint": ""}

    def _compute(self, inputs):
        import advice_rules
        import advice_state

        builder = self._builder or advice_state.build
        sources = dict(inputs.get("sources") or {})
        radius = inputs.get("radius")
        summary = builder(self.project, cache=self._cache,
                          live_statuses=inputs.get("live_statuses") or None,
                          sources=sources, **({"radius": radius} if radius else {}))
        if summary.get("error") and not summary.get("party"):
            return self._placeholder("unavailable", "读不到存档，建议这一轮没有依据。"
                                     if summary.get("save", {}).get("file") is None else
                                     "没有可解码的存档，建议这一轮没有依据。")

        tables = advice_rules.load_tables(self.project, self._cache)
        dead = inputs.get("dead_guids") or []
        summary["knowledge"] = advice_rules.knowledge(summary, tables, dead_guids=dead)
        summary["compact"] = advice_state.render_compact(summary)
        rules = advice_rules.advice(summary, tables, dead_guids=dead)

        fingerprint = str(summary.get("fingerprint") or "")
        model_rows, model_state, cached, usage = self._ask(summary, fingerprint)
        items = _merge_advice(rules, model_rows)
        deferred = model_state == "deferred"
        if deferred:
            model_state = "unavailable"
        note = advice_rules.tables_note(tables)
        if deferred:
            note += " 模型这一分钟已经叫过一次，等到下一次状态变化或一分钟后再说。"
        if cached:
            note += " 这份状态上次已经分析过，没有重新问模型。"
        if not items:
            return {"status": "empty", "title": ADVICE_TITLE, "items": [],
                    "model": {"state": model_state,
                              "label": "" if model_state == "ok" else ADVICE_MODEL_LABELS.get(model_state, "")},
                    "message": "暂无值得提醒的事", "note": note,
                    "generated_at": summary.get("generated_at"), "at": self._clock(),
                    "fingerprint": fingerprint[:12], "usage": usage, "deferred": deferred}
        return {"status": "ok", "title": ADVICE_TITLE, "items": items,
                "model": {"state": model_state,
                          "label": "" if model_state == "ok" else ADVICE_MODEL_LABELS.get(model_state, "")},
                "message": "", "note": note,
                "generated_at": summary.get("generated_at"), "at": self._clock(),
                "fingerprint": fingerprint[:12], "usage": usage, "deferred": deferred}

    # -- model --------------------------------------------------------------

    def _adapter(self):
        if self._model_factory is not None:
            try:
                return self._model_factory()
            except Exception:
                return None
        if os.environ.get("DOS2_ADVICE_MODEL", "").strip().lower() in ("off", "0", "disabled"):
            return None
        _ensure_advisor_binary()
        try:
            import advice_model  # written by the model-adapter branch of this work item
        except Exception:
            return None
        return advice_model

    def _ask(self, summary, fingerprint):
        """(model rows, state, cached, usage).  Never raises."""
        adapter = self._adapter()
        if adapter is None:
            return [], "disabled", False, None
        try:
            if adapter.available() is not True:
                return [], "unavailable", False, None
        except Exception:
            return [], "unavailable", False, None
        with self._lock:
            held = self._answers.get(fingerprint)
        if held is not None:
            return held["advice"], held["state"], True, held.get("usage")
        if not self._gate():
            return [], "deferred", False, None
        result = None
        for attempt in (1, 2):
            try:
                result = adapter.ask(summary, timeout=ADVICE_TIMEOUT_S)
            except TypeError:
                result = adapter.ask(summary)
            except Exception as error:
                result = {"status": "unavailable", "advice": [], "error": str(error)}
            with self._lock:
                self._calls.append(self._clock())
                self._last_call_at = self._clock()
            if isinstance(result, dict) and result.get("status") == "ok":
                break
            if attempt == 1 and self._retry_delay:
                time.sleep(self._retry_delay)
        if not isinstance(result, dict) or result.get("status") != "ok":
            state = "invalid" if isinstance(result, dict) and result.get("status") == "invalid" else "unavailable"
            return [], state, False, None
        rows = [row for row in (_advice_item(dict(row, source="model"))
                                for row in _rows(result.get("advice"))) if row is not None][:3]
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else None
        if not rows and result.get("status") == "ok":
            # An empty list is a valid answer: nothing worth saying.
            rows = []
        with self._lock:
            self._answers[fingerprint] = {"advice": rows, "state": "ok", "usage": usage,
                                          "at": self._clock()}
            while len(self._answers) > ADVICE_CACHE_LIMIT:
                oldest = min(self._answers, key=lambda key: self._answers[key]["at"])
                self._answers.pop(oldest, None)
        return rows, "ok", False, usage

    def _gate(self):
        """Rate limit shared by every fingerprint: one a minute, twelve an hour."""
        with self._lock:
            return self._can_call()

    def _can_call(self):
        """Whether a model call would be allowed now; does not count as a call."""
        now = self._clock()
        with self._lock:
            if self._last_call_at is not None and now - self._last_call_at < ADVICE_MIN_INTERVAL_S:
                return False
            hour_ago = now - 3600.0
            self._calls = [stamp for stamp in self._calls if stamp >= hour_ago]
            return len(self._calls) < ADVICE_HOURLY_LIMIT


def _ensure_advisor_binary():
    """Make the advice adapter's `pi` callable from the viewer's process.

    The viewer runs as a launchd job, whose PATH is ``/usr/bin:/bin:/usr/sbin:/sbin``.
    Two things the model call needs are missing from it:

      * ``pi`` itself, which lives in ``~/.local/bin`` and is only on the PATH of a
        login shell.  The adapter takes an explicit path through
        ``DOS2_ADVISOR_PI`` and otherwise falls back to ``which``.
      * ``node``, which the ``pi`` launcher's shebang needs and which comes from
        Homebrew or from pi's own managed install.

    Without both, ``advice_model.ask`` answers "unavailable" on every page load and
    the column only ever shows the rules.  Nothing is written to the environment
    when the caller has set ``DOS2_ADVISOR_PI`` or when ``node`` is already
    reachable, so a launchd job that carries a proper PATH keeps its own answer.
    """
    if not os.environ.get("DOS2_ADVISOR_PI"):
        candidate = Path.home() / ".local" / "bin" / "pi"
        if candidate.exists():
            os.environ["DOS2_ADVISOR_PI"] = str(candidate)
    if shutil.which("node"):
        return
    for directory in (Path.home() / ".local/share/pi-node/current/bin",
                      Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if (directory / "node").exists():
            os.environ["PATH"] = f"{directory}:{os.environ.get('PATH', '')}"
            return


def _advice_age_label(at):
    if not isinstance(at, (int, float)):
        return ""
    seconds = max(0.0, time.monotonic() - at)
    if seconds < 90:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    return f"{int(seconds // 3600)} 小时前"


class PlayerPresenter:
    def __init__(self, project: Path, advice_engine=None):
        self.project = Path(project)
        self._lock = threading.RLock()
        self._signatures = {}
        self._names = {}
        self._quests = {}
        self._updates = {}
        self._facts_cache = None
        self._gear_cache = None
        self._gear = {}
        self._missing = 0
        self._nearby_cache = None
        self._advice = advice_engine if advice_engine is not None else AdviceEngine(self.project)
        self._advice_clock = getattr(self._advice, "_clock", time.monotonic)
        self._advice_requested_at = None

    def _load(self, filename):
        path = self.project / "live" / filename
        try:
            info = path.stat()
            signature = (info.st_mtime_ns, info.st_size)
            if self._signatures.get(filename) == signature:
                return None
            if info.st_size > 16 * 1024 * 1024:
                raise ValueError("mapping too large")
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("mapping must be an object")
            self._signatures[filename] = signature
            return data
        except (OSError, ValueError):
            self._signatures.pop(filename, None)
            return {}

    def _reload_names(self):
        names = self._load("game-names.json")
        if names is not None:
            self._names = names
        journal = self._load("journal_catalog.json")
        if journal is not None:
            self._quests = {}
            self._updates = {}
            for row in _rows(journal.get("quest_update_index")):
                row = _object(row)
                quest, update = row.get("quest_id"), row.get("update_id")
                if not isinstance(quest, str) or not isinstance(update, str):
                    continue
                titles = _rows(row.get("quest_titles"))
                title = next((_text(_object(title).get("display_text")) for title in titles if _text(_object(title).get("display_text"))), "")
                if title:
                    self._quests[quest] = title
                text = _text(_object(row.get("state_description")).get("display_text"))
                if text:
                    self._updates[(quest, update)] = text

    # ------------------------------------------------------------------ #
    # Nearby items
    #
    # The publisher writes one file; the page only formats it. This panel stays
    # separate from `nearby` (characters): an item has a distance and a value,
    # not a health bar, and the two lists come from different readers.
    # ------------------------------------------------------------------ #

    def _nearby_items_path(self) -> Path:
        """Where the item publisher writes, with an override for tests and screenshots."""
        override = os.environ.get("DOS2_NEARBY_ITEMS_PATH")
        if override:
            path = Path(override).expanduser()
            return path if path.is_absolute() else self.project / path
        return self.project / "state" / "nearby-items.json"

    def _load_nearby_items(self) -> dict:
        path = self._nearby_items_path()
        try:
            info = path.stat()
            if info.st_size > 16 * 1024 * 1024:
                raise ValueError("record too large")
            signature = (str(path), info.st_mtime_ns, info.st_size)
            cached = self._nearby_cache
            if cached is not None and cached[0] == signature:
                return cached[1]
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("record must be an object")
        except (OSError, ValueError):
            self._nearby_cache = None
            return {}
        self._nearby_cache = (signature, data)
        return data

    @staticmethod
    def _age_label(published_at, now=None):
        """How old the item snapshot is, in words, so it is never read as live."""
        if not isinstance(published_at, str):
            return "", None
        try:
            stamp = dt.datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        except ValueError:
            return "", None
        if stamp.tzinfo is None:
            stamp = stamp.astimezone()
        now = now or dt.datetime.now().astimezone()
        seconds = int((now - stamp).total_seconds())
        if seconds < 0:
            seconds = 0
        if seconds < 90:
            label = "刚刚"
        elif seconds < 3600:
            label = f"{seconds // 60} 分钟前"
        elif seconds < 86400:
            label = f"{seconds // 3600} 小时前"
        else:
            label = f"{seconds // 86400} 天前"
        return label, seconds

    @staticmethod
    def _date_of(value):
        if not isinstance(value, str):
            return ""
        try:
            stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
        except ValueError:
            return ""
        return stamp.strftime("%m月%d日 %H:%M")

    def _nearby_item_row(self, row):
        row = _object(row)
        distance = _number(row.get("distance"))
        name = _text(row.get("name")) or "未识别的物品"
        name_kind = str(row.get("name_kind") or "")
        name_note = {"type": "类型名称", "unknown": "未识别"}.get(name_kind, "")
        label = _text(row.get("tier_label"))
        container = row.get("container") is True
        origin = str(row.get("origin") or "")
        gatherable = row.get("gatherable") is True
        gather_kind = str(row.get("gather_kind") or "")
        gather_label = _text(row.get("gather_label")) if gatherable else ""
        # Where the item is: the publisher already phrases "在箱子里" / "尸体上",
        # including the unit's own item count when it had to hide some.
        location = _text(row.get("location"))
        parts = []
        if label:
            parts.append(label)
        if container:
            parts.append("容器")
        if location:
            parts.append(location)
        if distance is not None:
            parts.append(f"{_rounded(distance, 1)} 米")
        amount = _number(row.get("amount"))
        recipes = _object(row.get("recipes"))
        crafted = {}
        for direction in ("as_material", "as_result"):
            lines = [line for line in (recipes.get(direction) or []) if isinstance(line, str) and line]
            if lines:
                crafted[direction] = lines
        for key in ("material_total", "result_total"):
            value = _number(recipes.get(key))
            if value is not None:
                crafted[key] = int(value)
        # The tile says what an item can become -- "桶 · 可合成油桶" -- so the
        # product names are read here, where the recipe text already is, instead
        # of splitting Chinese sentences in the page.
        products = _recipe_products(crafted.get("as_result")) + _recipe_products(crafted.get("as_material"))
        unique = []
        for product in products:
            if product and product not in unique:
                unique.append(product)
        return {
            "key": _guid(row.get("guid")),
            "craftable": row.get("craftable") is True and bool(crafted),
            "recipes": crafted,
            "craft_product": unique[0] if unique else "",
            "craft_products": unique,
            "name": name,
            "name_note": name_note,
            "distance": float(_rounded(distance, 1)) if distance is not None else None,
            "distance_source": str(row.get("distance_source") or ""),
            "tier": "high" if row.get("high_value") is True else "normal",
            "tier_label": label,
            "value": _number(row.get("value")),
            "amount": int(amount) if amount is not None else None,
            "container": container,
            "origin": origin if origin in ("ground", "container", "corpse") else "ground",
            "location": location,
            "gatherable": gatherable,
            "gather_kind": gather_kind if gather_kind in ("herb", "mushroom", "fish") else None,
            "gather_label": gather_label,
            "within_radius": row.get("within_radius") is True,
            # The nearby-items branch ranks the list and marks what can be picked
            # up; the page paints the rows in the order it receives, so the two
            # fields travel through here instead of being dropped by this
            # whitelist.  `rank` is None for a payload published before that
            # branch landed, and the order then falls back to distance below.
            "rank": _number(row.get("rank")),
            "rank_reason": _text(row.get("rank_reason")),
            "pickable": row.get("pickable") if isinstance(row.get("pickable"), bool) else None,
            "meta": " · ".join(parts),
        }

    def _nearby_items(self):
        """The nearby-items section, including why it is empty when it is."""
        section = {"status": "unavailable", "title": "附近可拾取物品",
                   "radius": 30.0, "published_at": None, "age_label": "",
                   "age_seconds": None, "save_modified_at": None,
                   "distance_source": None, "from_game": 0,
                   "message": "", "hint": "",
                   "counts": {"within": 0, "high_value": 0, "gatherable": 0,
                              "containers": 0, "corpses": 0,
                              "on_level": 0},
                   "items": [], "all_items": [], "note": ""}
        record = self._load_nearby_items()
        if not record or record.get("status") != "ok":
            section["message"] = ("还没读到：附近的物品清单尚未发布。"
                                  "游戏连接后后台读取会写入最新存档的物品清单。")
            return section
        radius = _number(record.get("radius_m"))
        section["radius"] = float(radius) if radius is not None else 30.0
        section["published_at"] = record.get("published_at")
        section["save_modified_at"] = record.get("save_modified_at")
        section["age_label"], section["age_seconds"] = self._age_label(record.get("published_at"))
        counts = _object(record.get("counts"))
        section["from_game"] = int(_number(counts.get("distances_from_game")) or 0)
        section["distance_source"] = "osiris" if section["from_game"] else "save"
        rows = [self._nearby_item_row(row) for row in _rows(record.get("items"))]
        within = [row for row in rows if row["within_radius"]]
        # Everything the payload knows, in the order it was published: the
        # nearby-items branch already ranked it, and sorting it again here would
        # undo that rank.  Only a payload from before the ranking (no `rank` on
        # any row) falls back to nearest first.  This costs no query either way:
        # the distances were measured for the ranked units already.
        ranked = all(row["rank"] is not None for row in rows)
        section["all_items"] = [row for row in rows if row["distance"] is not None] if ranked else \
            sorted((row for row in rows if row["distance"] is not None),
                   key=lambda row: row["distance"])
        section["counts"] = {
            "within": len(within),
            "high_value": sum(1 for row in within if row["tier"] == "high"),
            "gatherable": sum(1 for row in within if row["gatherable"]),
            "containers": sum(1 for row in within if row["container"]),
            "corpse_items": sum(1 for row in within if row["origin"] == "corpse"),
            "corpses": int(_number(counts.get("corpses")) or 0),
            "on_level": int(_number(counts.get("items_on_level")) or 0),
        }
        saved_at = self._date_of(record.get("save_modified_at"))
        section["note"] = ("清单来自 " + (f"存档 {saved_at}" if saved_at else "最近一次存档")
                           + "，最多滞后一个保存间隔；游戏里刚丢下或刚捡走的物品要等下一次保存才同步。")
        # One sentence for the whole "why is my town empty" question, used by the
        # panel and quoted in the report so the two cannot drift apart again.
        level = _object(record.get("level_items"))
        level_objects = int(_number(level.get("objects")) or 0)
        level_pickable = int(_number(level.get("pickable")) or 0)
        level_candidates = int(_number(level.get("candidates")) or 0)
        level_listed = int(_number(level.get("listed")) or 0)
        level_missing = int(_number(level.get("missing")) or 0)
        level_radius = _number(level.get("coarse_radius"))
        if level_objects:
            section["note"] += (" 存档只写被搬动、打开或拿走的物件；原地不动的箱子、盘子只存在于关卡数据里，"
                                "所以由关卡文件加游戏距离补上。")
        corpse_note = _text(record.get("corpse_note"))
        if corpse_note:
            section["note"] += " " + corpse_note
        # Where the nearest body is, so an empty corpse list on the panel says why
        # instead of leaving the reader to guess whether corpses are read at all.
        # Bodies the save never held: the component pool is the only place they
        # exist, so the note says where those rows came from.
        pool_bodies = int(_number(counts.get("corpses_from_pool")) or 0)
        if pool_bodies:
            section["note"] += (f" 其中 {pool_bodies} 具只存在于游戏内存里（存档没有这具身体），"
                                "由组件池枚举补上。")
        nearest_corpse = _object(record.get("nearest_corpse"))
        corpse_distance = _number(nearest_corpse.get("distance"))
        dead_corpses = int(_number(counts.get("corpses_dead")) or 0)
        if dead_corpses and corpse_distance is not None \
                and not any(row["origin"] == "corpse" for row in within):
            section["note"] += (f" 这次确认了 {dead_corpses} 具尸体，最近的一具在 "
                                f"{_rounded(corpse_distance, 1)} 米外。")
        if not rows:
            section["status"] = "empty"
            section["message"] = "这一层没有可列出的物品：存档里的世界物品都在其他楼层，或都不是可拾取的物件。"
            return section
        if not within:
            section["status"] = "empty"
            section["message"] = f"附近 {section['radius']:g} 米内没有可拾取物品。"
            if level_objects:
                scope = (f"{_rounded(level_radius, 0):g} 米内 {level_candidates} 件候选"
                         if level_candidates else "范围内没有候选")
                detail = (f"这一层关卡里静态摆放了 {level_objects} 件物件，其中能捡的 "
                          f"{level_pickable} 件；{scope}，认出 {level_listed} 件在附近"
                          + (f"，{level_missing} 件已经不在原地" if level_missing else "") + "。")
                section["hint"] = detail
            nearest = section["all_items"][:3]
            if nearest:
                tail = "存档里最近的几件：" + "、".join(
                    f"{row['name']} {row['distance']:g} 米" for row in nearest) + "。"
                section["hint"] = (section["hint"] + " " + tail).strip() if section["hint"] else tail
            return section
        section["status"] = "ok"
        section["items"] = within
        return section

    def _resolved_name(self, category, identifier):
        """A real name from the localisation table or the saved name map, or ""."""
        localised = _localised_name(category, identifier, self.project / "live")
        if localised:
            return localised
        mapping = _object(self._names.get(category))
        key = _guid(identifier) if category in ("items", "characters") else str(identifier or "")
        name = _text(mapping.get(key))
        if name and name != str(identifier or ""):
            return name
        return ""

    def _name(self, category, identifier):
        name = self._resolved_name(category, identifier)
        if name:
            return name
        self._missing += 1
        # A status or talent id is the original text the game printed.  The page
        # shows it with a quiet "?" rather than a placeholder sentence: the
        # identifier is still a fact, and inventing a name would not be.
        if category in ("statuses", "talents"):
            raw = _text(identifier)
            if raw:
                return raw
        if category == "characters":
            raw = _text(identifier)
            if raw and not _UUID.search(raw):
                return raw
            return ""
        nouns = {"items": "物品", "skills": "技能"}
        return f"{nouns[category]}名称尚未读取"

    def _named(self, category, identifier):
        """A name and whether it is only the untouched game text."""
        name = self._resolved_name(category, identifier)
        if name:
            return name, False
        self._missing += 1
        raw = _text(identifier)
        if category in ("statuses", "talents"):
            return raw, bool(raw)
        if category == "characters":
            # character_name() answers for template GUIDs; a saved GUID that it
            # does not know is not a name, but the caller may still hold the
            # game's own string for this character.
            return (raw, True) if raw and not _UUID.search(raw) else ("", True)
        name = self._name(category, identifier)
        return name, _is_pending(name)

    @staticmethod
    def _view(kind, title, mode, recorded_at):
        return {"kind": kind, "title": title,
                "provenance": {"mode": mode, "label": "实时读取" if mode == "live" else "保存的记录", "recorded_at": recorded_at},
                "notice": "自动接收新的读取结果。" if mode == "live" else "显示保存时刻的游戏状态。",
                # Whether a fight is running decides the page theme and whether the
                # neutral bystanders are folded away.  It stays "unknown" unless the
                # frame itself showed a COMBAT status: no reader publishes a fight
                # flag yet, and a guess would repaint the page on the wrong second.
                "combat": {"known": False, "in_combat": None, "evidence": ""},
                "characters": [], "nearby": [], "nearby_note": "", "combat_note": "",
                "items": [], "quests": [], "summary": [],
                "nearby_items": None, "advice": None, "empty_message": ""}

    def _keeper_facts(self):
        """How many characters the live candidate pool measured, and how many were near.

        The keeper ranks every saved non-party character against the host each
        minute; its state file is the only place that says "the save knows 191
        characters and one of them is within 30 m", which is what makes an empty
        enemy list explainable.
        """
        path = self.project / "state" / "nearby-keeper.json"
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(document, dict):
            return {}
        pool = _object(document.get("character_pool"))
        return {"measured": _number(document.get("measured")),
                "within_30": _number(document.get("within_30")),
                "applied_at": _text(document.get("applied_at")),
                "characters_source": _text(document.get("characters_source")),
                "pool_status": _text(pool.get("status")),
                "pool_guids": _number(pool.get("guid_count")),
                "pool_error": _text(pool.get("error"))}

    def _nearby_note(self, view, roster):
        """One honest sentence about why an enemy may be missing from 附近."""
        nearby = _rows(view.get("nearby"))
        if any(_text(_object(entry).get("faction")) == "enemy" for entry in nearby):
            return ""
        facts = self._keeper_facts()
        measured = facts.get("measured")
        within = facts.get("within_30")
        if facts.get("characters_source") == "pool":
            # The watch list is the engine's own character list, so an empty
            # 附近 is a real "nobody is here", not a blind spot.
            text = "附近名单取游戏内存里的角色组件池"
            if measured is not None and within is not None:
                text += f"（这次量了 {int(measured)} 个非队伍角色，30 米内 {int(within)} 个）"
            return text + "；池里没有的角色不存在于这个世界，不必再从存档补。"
        text = "附近只列得出存档与脚本里有的角色"
        if measured is not None and within is not None:
            text += f"（这次量了 {int(measured)} 个非队伍角色，30 米内 {int(within)} 个）"
        status = facts.get("pool_status")
        if status:
            text += f"；组件池这次没读成（{status}），退回存档加脚本，战斗中临时出现的敌人可能因此看不到。"
        else:
            text += "；战斗中临时出现的敌人不在存档里，运行时也没给出它们的 GUID，所以看不到。"
        return text

    def _live_roster(self, view, player, roster):
        """Split one live frame into party members and nearby characters."""
        host = _guid(player.get("guid"))
        fighting = []
        for entry in roster:
            entry = _object(entry)
            guid = _guid(entry.get("guid"))
            if not guid:
                continue
            party = entry.get("party") is True or entry.get("player") is True
            name, name_pending = self._named("characters", guid)
            if name_pending:
                # character_name() answers first; then the game's own string for
                # this character; then the identifier itself.  A card never
                # falls back to a "name pending" sentence.
                readable = _text(entry.get("stat_name")) or _text(entry.get("name"))
                if readable:
                    name = readable
                elif not name:
                    name = guid[:8]
            distance = _number(entry.get("distance"))
            statuses = []
            statuses_known = False
            if not party and entry.get("statuses_read") is True:
                statuses_known = True
                seen = set()
                for identifier in _rows(entry.get("statuses")):
                    identifier = _text(identifier)
                    if not identifier or identifier in seen:
                        continue
                    seen.add(identifier)
                    status_name, status_pending = self._named("statuses", identifier)
                    status = {"name": status_name}
                    if status_pending:
                        status["name_pending"] = True
                    statuses.append(status)
                    # The engine puts a COMBAT status on everyone taking part in a
                    # fight, and the frame reads those status lists for nearby
                    # non-party characters.  That is the one live answer about a
                    # fight the reader actually has.
                    if str(identifier).strip().upper() == "COMBAT":
                        fighting.append(status_name)
            character = {"key": guid, "name": name,
                         "vitality": _pool(entry.get("vitality_current"),
                                           entry.get("vitality_max"),
                                           entry.get("vitality_pct")),
                         "physical_armor": _pool(entry.get("physical_armor_current"),
                                                 entry.get("physical_armor_max"),
                                                 entry.get("armor_pct")),
                         "magic_armor": _pool(entry.get("magic_armor_current"),
                                              entry.get("magic_armor_max"),
                                              entry.get("magic_armor_pct")),
                         "faction": "enemy" if entry.get("enemy") is True else "party" if party else "neutral",
                         # The page folds fallen characters by default; give it the
                         # flag itself rather than making it read the meta suffix.
                         "dead": entry.get("dead") is True,
                         "distance": float(_rounded(distance, 1)) if distance is not None else None,
                         "skills_known": party,
                         "statuses_known": statuses_known,
                         "attributes": [], "talents": [], "skills": [], "statuses": statuses}
            if name_pending:
                character["name_pending"] = True
            # A merchant or an enemy could be wearing the very piece worth
            # stealing, so the same "worst gear" rule is offered for them.  The
            # live frame carries no equipment, so the save-derived index is the
            # source; when it has nothing for this GUID the page says so.
            gear = self._gear_rows(entry.get("equipped")) or self._gear_for(guid)
            self._attach_gear(character, gear)
            label = "敌人" if entry.get("enemy") is True else "队友" if party else "中立"
            if party and guid == host:
                label = "你"
            if distance is not None and not (party and guid == host):
                label += f" · {_rounded(distance, 1)} 米"
            if entry.get("dead") is True:
                label += " · 已倒下"
            character["meta"] = label
            (view["characters"] if party else view["nearby"]).append(character)
        if fighting:
            view["combat"] = {"known": True, "in_combat": True,
                              "evidence": f"附近 {len(fighting)} 个角色身上有 COMBAT 状态"}
        else:
            # Nobody near, or nobody near fighting: the frame cannot say the party
            # is out of combat, so the page keeps its calm colours and shows the
            # bystanders instead of hiding them on a guess.
            view["combat"] = {"known": False, "in_combat": None,
                              "evidence": "这一帧里附近角色身上没有 COMBAT 状态，看不出是否在战斗中"}
        view["kind"] = "character"
        view["title"] = "队伍与附近"

    def _character(self, guid, data):
        data = _object(data)
        name, pending = self._named("characters", guid)
        if pending:
            readable = _text(data.get("stat_name")) or _text(data.get("name"))
            if readable:
                name = readable
            elif not name:
                name = _guid(guid)[:8]
        character = {"key": _guid(guid), "name": name,
                     "vitality": _pool(data.get("vitality_current"), data.get("vitality_max"), data.get("vitality_pct")),
                     "physical_armor": _pool(data.get("physical_armor_current"), data.get("physical_armor_max"), data.get("armor_pct")),
                     "magic_armor": _pool(data.get("magic_armor_current"), data.get("magic_armor_max"), data.get("magic_armor_pct")),
                     "skills_known": "skills" in data, "statuses_known": "statuses" in data,
                     "attributes": [], "talents": [], "skills": [], "statuses": []}
        if pending:
            character["name_pending"] = True
        gear = self._gear_rows(data.get("equipped") if data.get("equipped") is not None else data.get("items"))
        if not gear:
            gear = self._gear_for(guid)
        self._attach_gear(character, gear)
        for row in _rows(data.get("skills")):
            row = _object(row)
            if not row.get("id"):
                continue
            name, pending = self._named("skills", row["id"])
            cooldown = _number(row.get("active_cooldown"))
            turns = int(cooldown) if cooldown is not None and cooldown > 0 else None
            if turns is not None:
                state = "冷却中"
            else:
                state = {0: "未启用", 1: "已启用"}.get(row.get("activation_state"), "状态尚未读取")
            skill = {"name": name, "state": state}
            if pending:
                skill["name_pending"] = True
            if turns is not None:
                # Remaining turns, so the page can say 还剩 N 回合 instead of only
                # "cooling down".  The engine keeps the counter as a float.
                skill["cooldown"] = turns
            character["skills"].append(skill)
        for row in _rows(data.get("statuses")):
            identifier = row.get("id") if isinstance(row, dict) else row
            if identifier:
                name, pending = self._named("statuses", identifier)
                status = {"name": name}
                if pending:
                    status["name_pending"] = True
                turns = _number(_object(row).get("turns"))
                if turns is not None:
                    status["turns"] = int(turns)
                character["statuses"].append(status)
        return character

    def _inventory(self, view, payload):
        data = _object(payload.get("data"))
        owner = _guid(payload.get("guid"))
        for index, item in enumerate(_rows(data.get("items"))):
            item = _object(item)
            quantity = _number(item.get("amount"))
            if not item.get("guid") or quantity is None:
                continue
            parent = _guid(item.get("container_guid"))
            container = "随身携带" if not parent or parent == owner else self._name("items", parent)
            view["items"].append({"key": str(index), "name": self._name("items", item["guid"]),
                                  "name_note": "类型名称" if _object(self._names.get("item_name_kinds")).get(_guid(item["guid"])) == "type" else "",
                                  "quantity": quantity, "container": container})
        view["kind"] = "inventory"
        owner_name, _pending = self._named("characters", owner) if owner else ("", False)
        view["title"] = f"{owner_name}的物品" if owner_name else "物品与背包"
        view["summary"] = [{"label": "物品堆叠", "value": len(view["items"])}]

    def _gear_rows(self, rows):
        """Equipped items, worst first, as far as the payload describes them.

        A row counts when it says it is worn and identifies a slot; the slot name
        comes from the reader (it owns the game's slot order), so this never
        invents a body part for a number.  A level is used when the row carries
        one, but it is not required: the save does not record an item's level and
        no allowlisted read query returns it (round 14 finding), so the page must
        be able to show the slot and the base armour without it.  Rows with a
        level sort first, lowest level, then lower armour, then lower value; a
        row with no level is marked `level_missing` and never claimed as "worst".
        """
        gear = []
        for row in _rows(rows):
            row = _object(row)
            placement = str(row.get("slot_placement") or "").lower()
            if placement != "equipment":
                continue
            slot_label = _text(row.get("slot_label")) or _text(row.get("slot_name"))
            slot = _number(row.get("slot"))
            level_value = _number(row.get("level"))
            if not slot_label and slot is None and level_value is None:
                continue
            guid = _guid(row.get("guid"))
            # The value catalogue's name is the item's own (a stats-row display
            # name); the saved name map can hold a description for the same GUID,
            # so it is only a fallback here.
            name = _text(row.get("name"))
            pending = False
            if not name:
                name, pending = self._named("items", guid) if guid else ("", False)
            if not name or _is_pending(name):
                name, pending = _text(_GEAR_TYPE_LABELS.get(_text(row.get("type")), "")), False
            if not name:
                name, pending = "未识别的装备", False
            entry = {"name": name or "未识别的装备"}
            if pending:
                entry["name_pending"] = True
            if slot_label:
                entry["slot_label"] = slot_label
            if slot is not None:
                entry["slot"] = int(slot)
            level = _number(row.get("level"))
            if level is None:
                entry["level_missing"] = True
            else:
                entry["level"] = int(level)
            for field in ("armor", "magic_armor", "value"):
                number = _number(row.get(field))
                if number is not None:
                    entry[field] = int(number)
            # The armour is the stats row's base value, not the per-instance one
            # the engine computes; the page says 「基础」 when this flag is set.
            if str(row.get("armor_basis") or "") == "base":
                entry["armor_basis"] = "base"
            if _text(row.get("rarity")) and _text(row.get("rarity")) != "None":
                entry["rarity"] = _text(row.get("rarity"))
            gear.append(entry)
        gear.sort(key=lambda entry: (0 if "level" in entry else 1,
                                     entry.get("level", 0),
                                     entry.get("armor", math.inf),
                                     entry.get("value", math.inf),
                                     entry["name"]))
        return gear

    def _attach_gear(self, character, gear):
        """Put equipped rows on a character, and a worst piece only when rankable.

        "Worst" means the lowest-level piece, so it is only named when at least
        one row carries a level.  With no levels at all the page gets a note
        instead: the slots and base armour are real, a "most worth replacing"
        pick would not be.
        """
        character["gear_known"] = bool(gear)
        if not gear:
            return
        character["equipped"] = gear
        ranked = [entry for entry in gear if "level" in entry]
        if ranked:
            character["worst_gear"] = ranked[0]
        else:
            character["gear_note"] = (
                f"装备等级不在存档里、也没有可用的读取查询，{len(gear)} 件的槽位与基础护甲如下。")

    def _equipped_index(self, record):
        """Per-GUID equipped rows published with the newest party record."""
        payload = _object(_object(record).get("payload"))
        source = _object(_object(record).get("source"))
        key = (source.get("id"), source.get("modified_at") or source.get("recorded_at"),
               source.get("size"))
        cached = self._gear_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        index = {}
        for guid, rows in _object(payload.get("equipped")).items():
            key_guid = _guid(guid)
            if key_guid:
                index[key_guid] = _rows(rows)
        self._gear_cache = (key, index)
        return index

    def _gear_for(self, guid):
        rows = (self._gear or {}).get(_guid(guid))
        return self._gear_rows(rows) if rows else []

    def _facts(self, rows):
        """Group character rows from one record by GUID, keeping first-seen order."""
        known = _object(self._names.get("characters"))
        facts = {}
        for row in _rows(rows):
            row = _object(row)
            if row.get("valid") is not True:
                continue
            name, inputs, value = row.get("name"), _rows(row.get("inputs")), row.get("value")
            if not inputs:
                continue
            guid = _guid(inputs[0])
            if guid not in known:
                continue
            number = _number(value)
            fact = facts.get(guid)
            if fact is None:
                fact = facts[guid] = {"attributes": {}, "skills": {}, "talents": set(),
                                      "statuses": set(), "status_turns": {}, "pools": {}, "dead": False}
            if name in _SCALARS and number is not None:
                fact["attributes"][_SCALARS[name]] = (2, number)
            elif name in ("CharacterGetAttribute", "CharacterGetBaseAttribute", "CharacterGetAbility", "CharacterGetBaseAbility") and len(inputs) >= 2 and number is not None:
                key = str(inputs[1]).lower()
                labels = _ATTRIBUTES if "Attribute" in name else _ABILITIES
                if key in labels:
                    priority = 1 if "Base" in name else 2
                    old = fact["attributes"].get(labels[key])
                    if old is None or priority >= old[0]:
                        fact["attributes"][labels[key]] = (priority, number)
            elif name in _PERCENT_POOLS:
                fact["pools"][_PERCENT_POOLS[name]] = _pool(percent=number)
            elif name == "CharacterIsDead" and value == 1:
                fact["dead"] = True
            elif name == "CharacterHasTalent" and len(inputs) >= 2 and value == 1:
                fact["talents"].add(str(inputs[1]))
            elif name in ("CharacterHasSkill", "HasSkill", "IsSkillActive", "IsActivated") and len(inputs) >= 2:
                state = fact["skills"].setdefault(str(inputs[1]), {})
                state["owned" if name in ("CharacterHasSkill", "HasSkill") else "active"] = value == 1
            elif name == "HasActiveStatus" and len(inputs) >= 2 and value == 1:
                fact["statuses"].add(str(inputs[1]))
            elif name in _STATUS_TURN_ROWS and len(inputs) >= 2 and number is not None:
                # -1 means the status has no end; a positive number is what is left.
                fact["status_turns"][str(inputs[1])] = int(number)
            elif name in _SKILL_COOLDOWN_ROWS and len(inputs) >= 2 and number is not None and number > 0:
                fact["skills"].setdefault(str(inputs[1]), {})["cooldown"] = int(number)
        return facts

    def _attach_facts(self, character, fact, *, pools=True):
        character["skills_known"] = True
        character["statuses_known"] = True
        character["attributes"] = [{"label": label, "value": result[1]} for label, result in fact["attributes"].items()]
        talents = []
        for key in sorted(fact["talents"]):
            name, pending = self._named("talents", key)
            talent = {"name": name}
            if pending:
                talent["name_pending"] = True
            talents.append(talent)
        character["talents"] = talents
        for identifier, flags in fact["skills"].items():
            if flags.get("owned") is False or not (flags.get("owned") or flags.get("active")):
                continue
            name, pending = self._named("skills", identifier)
            skill = {"name": name,
                     "state": "冷却中" if flags.get("cooldown") else "已启用" if flags.get("active") else "已获得"}
            if pending:
                skill["name_pending"] = True
            if flags.get("cooldown"):
                skill["cooldown"] = int(flags["cooldown"])
            character["skills"].append(skill)
        turns = fact.get("status_turns") or {}
        for key in sorted(fact["statuses"]):
            name, pending = self._named("statuses", key)
            status = {"name": name}
            if pending:
                status["name_pending"] = True
            # The game prints -1 for a status that has no end; the page shows
            # 回合数 only when there is a number of turns left.
            if turns.get(key) is not None and turns[key] > 0:
                status["turns"] = int(turns[key])
            character["statuses"].append(status)
        if fact["dead"]:
            character["statuses"].append({"name": "已死亡"})
        if pools:
            for pool, value in fact["pools"].items():
                character[pool] = value

    def _party_facts(self, record):
        """Per-GUID live facts from the newest party record, cached by record identity."""
        payload = _object(_object(record).get("payload"))
        source = _object(_object(record).get("source"))
        rows = _rows(payload.get("results"))
        if not rows or payload.get("available") is False or payload.get("complete") is False:
            return {}
        key = (source.get("id"), source.get("modified_at") or source.get("recorded_at"), source.get("size"))
        cached = self._facts_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        facts = self._facts(rows)
        self._facts_cache = (key, facts)
        return facts

    def _apply_record_facts(self, view, record):
        """Fill live party cards from the newest party record; return (count, label)."""
        payload = _object(_object(record).get("payload"))
        source = _object(_object(record).get("source"))
        facts = self._party_facts(record)
        applied = 0
        for character in view["characters"]:
            fact = facts.get(character.get("key"))
            if fact is not None:
                self._attach_facts(character, fact, pools=False)
                applied += 1
            if not character.get("equipped"):
                gear = self._gear_for(character.get("key"))
                if gear:
                    self._attach_gear(character, gear)
        return applied, _date_label(source.get("recorded_at"))

    def _query_view(self, view, payload):
        rows = _rows(payload.get("results"))
        facts = self._facts(rows)
        items, quests = {}, {}
        failed = 0
        for row in rows:
            row = _object(row)
            if row.get("valid") is not True:
                failed += 1
                continue
            name, inputs, value = row.get("name"), _rows(row.get("inputs")), row.get("value")
            number = _number(value)
            if name in ("QuestHasUpdate", "QuestIsClosed", "QuestAccepted", "QuestIsAccepted") and len(inputs) >= 2:
                quest_id = str(inputs[1])
                if name == "QuestHasUpdate" and len(inputs) >= 3 and value == 1:
                    quest = quests.setdefault(quest_id, {"closed": None, "accepted": None, "updates": []})
                    text = self._updates.get((quest_id, str(inputs[2])))
                    if text and text not in quest["updates"]:
                        quest["updates"].append(text)
                elif name != "QuestHasUpdate":
                    quest = quests.setdefault(quest_id, {"closed": None, "accepted": None, "updates": []})
                    quest["closed" if name == "QuestIsClosed" else "accepted"] = value == 1
                continue
            if name == "ItemGetAmount" and inputs and number is not None:
                items[_guid(inputs[0])] = number
        for guid, fact in facts.items():
            character = self._character(guid, {})
            self._attach_facts(character, fact)
            view["characters"].append(character)
        for guid, quantity in items.items():
            view["items"].append({"key": guid, "name": self._name("items", guid),
                                  "name_note": "类型名称" if _object(self._names.get("item_name_kinds")).get(guid) == "type" else "",
                                  "quantity": quantity, "container": "队伍物品记录"})
        for key, quest in quests.items():
            if not quest["updates"] and not quest["accepted"] and not quest["closed"]:
                continue
            view["quests"].append({"key": key, "title": self._quests.get(key, "任务名称尚未读取"),
                                   "state": "已完成" if quest["closed"] else "进行中" if quest["accepted"] else "进展已记录",
                                   "updates": quest["updates"]})
        view["kind"] = "quests" if view["quests"] and not view["characters"] and not view["items"] else "summary"
        view["title"] = "任务进展" if view["kind"] == "quests" else "队伍信息"
        view["summary"] = [{"label": "已读取的信息", "value": len(_rows(payload.get("results"))) - failed},
                           {"label": "暂未读取的信息", "value": failed}]

    def _advice_inputs(self, state):
        """Everything the advice engine needs, all of it cheap to collect."""
        record = self._load_nearby_items()
        facts = self._party_facts(_object(_object(state).get("party_record")))
        live_statuses = {guid: sorted(fact.get("statuses") or ())
                         for guid, fact in facts.items() if fact.get("statuses")}
        live_dead = sorted(guid for guid, fact in facts.items() if fact.get("dead"))
        radius = None
        try:
            radius = float(os.environ.get("DOS2_ADVICE_RADIUS") or "")
        except ValueError:
            radius = None
        return {"live_statuses": live_statuses, "dead_guids": live_dead,
                "radius": radius, "record": record,
                "sources": {"nearby_record": record, "names": self._names,
                            "quest_titles": dict(self._quests),
                            "quest_updates": dict(self._updates)}}

    def _advice_section(self, state, is_record):
        """The advice column: rules always, the model when it is worth asking.

        The trigger is the save identity from the item publish, the live status
        set and death answers from the newest party record, and a page opening
        after a quiet spell.  No timer here: the section is only rebuilt when
        one of those moved.
        """
        if is_record:
            return {"status": "unavailable", "title": ADVICE_TITLE, "items": [],
                    "model": {"state": "disabled", "label": ""},
                    "message": "正在查看历史记录；建议只在实时状态下生成。",
                    "note": "", "generated_at": None, "age_label": "", "fingerprint": ""}
        inputs = self._advice_inputs(state)
        record = inputs["record"]
        save_mark = (record.get("save"), record.get("save_modified_at"), record.get("published_at"))
        now = self._advice_clock()
        page_open = (self._advice_requested_at is None
                     or now - self._advice_requested_at > ADVICE_PAGE_GAP_S)
        self._advice_requested_at = now
        trigger = (save_mark,
                   tuple(sorted((guid, tuple(identifiers))
                                for guid, identifiers in inputs["live_statuses"].items())),
                   tuple(inputs["dead_guids"]),
                   bool(page_open))
        return self._advice.section(trigger, inputs)

    def update(self, sessions, state, snapshot, selection, nonce):
        with self._lock:
            self._reload_names()
            self._missing = 0
            # What the newest party record says each character is wearing; the
            # live frame does not carry equipment and the save does.
            self._gear = self._equipped_index(_object(state.get("party_record")))
            sessions, state, selection = _object(sessions), _object(state), _object(selection)
            source = _object(_object(snapshot).get("source"))
            is_record = selection.get("source") is not None
            payload = _object(_object(snapshot).get("payload")) if is_record else _object(state.get("live"))
            recorded = source.get("recorded_at") if is_record else None
            if not is_record and payload:
                checked = _object(state.get("connection")).get("checked_at")
                age = _number(_object(payload.get("player_snapshot")).get("age_ms"))
                try:
                    recorded = (dt.datetime.fromisoformat(checked.replace("Z", "+00:00")) - dt.timedelta(milliseconds=age)).isoformat() if checked and age is not None else checked
                except (ValueError, TypeError, OverflowError):
                    recorded = None
            view = self._view("empty", "游戏状态", "record" if is_record else "live", recorded)
            connection = _object(state.get("connection"))
            connection_state = connection.get("state", "offline")
            label, message = _CONNECTIONS.get(connection_state, _CONNECTIONS["error"])
            if not is_record:
                player = _object(payload.get("player_snapshot"))
                if connection_state == "connected" and player.get("available") is True:
                    roster = _rows(payload.get("characters"))
                    frame_epoch = payload.get("characters_epoch")
                    frame_live = bool(roster) and isinstance(frame_epoch, str) and frame_epoch == payload.get("epoch")
                    if frame_live:
                        self._live_roster(view, player, roster)
                        view["nearby_note"] = self._nearby_note(view, roster)
                        # Round 10 found no callable combat query: the engine keeps
                        # the turn order in memory the reader cannot reach.  Say so
                        # above the roster instead of leaving the panel silently
                        # blank on "who acts next".
                        view["combat_note"] = ("战斗回合与出手顺序现在读不到：游戏没有可调用的查询，"
                                               "要改原生观察器、下次启动游戏后才可能拿到。")
                        applied, recorded = self._apply_record_facts(view, _object(state.get("party_record")))
                        source = _text(self._keeper_facts().get("characters_source"))
                        if source == "pool":
                            view["notice"] += ("实时帧按秒刷新；附近名单来自组件池，"
                                               "游戏内存里有的角色都会列出来。")
                        else:
                            view["notice"] += ("实时帧按秒刷新；附近角色只有存档里记着的角色能被列出"
                                               "（战斗中临时出现的敌人不在存档里，也拿不到它们的 GUID）。")
                        if applied:
                            view["notice"] += f" 队伍成员的技能、状态、天赋与属性来自 {recorded} 的队伍记录；生命与护甲为实时数值。"
                    else:
                        view["kind"] = "character"
                        view["title"] = "当前角色"
                        view["characters"] = [self._character(player.get("guid"), player)]
                        has_party_records = any(
                            _object(entry).get("kind") in ("queries", "inventory", "character")
                            for entry in _rows(state.get("sources")))
                        view["notice"] += (
                            "实时采样只覆盖当前主控角色；队伍其他成员与物品在左侧的已保存记录中。"
                            if has_party_records
                            else "实时采样只覆盖当前主控角色；队伍其他成员与物品需要一份新的队伍记录。")
                    if player.get("fresh") is False and not frame_live:
                        view["notice"] = "游戏已连接，最近一次角色数据尚未更新。"
                else:
                    view["empty_message"] = "尚无角色读取结果。" if connection_state == "connected" else message
                # The item panel is part of the live view only: browsing a saved
                # record shows that record, not whatever the item keeper last wrote.
                view["nearby_items"] = self._nearby_items()
            elif source.get("status") != "available" or payload.get("available") is False or payload.get("complete") is False or payload.get("ok") is False:
                view["empty_message"] = "这份记录没有完整的可用数据。可以等待新记录，或选择另一份已保存的记录。"
            elif source.get("kind") == "character":
                view["kind"] = "character"
                character = self._character(payload.get("guid"), payload.get("data"))
                view["characters"] = [character]
                view["title"] = f"{character['name']}的状态"
            elif source.get("kind") == "player":
                player = _object(payload.get("player_snapshot"))
                if player.get("available") is True and payload.get("observer_available") is not False:
                    view["kind"] = "character"
                    view["title"] = "角色状态"
                    view["characters"] = [self._character(player.get("guid"), player)]
                else:
                    view["empty_message"] = "这份记录没有可用的角色数据。"
            elif source.get("kind") == "inventory":
                self._inventory(view, payload)
            elif source.get("kind") == "queries":
                self._query_view(view, payload)
            else:
                view["empty_message"] = "尚无可展示的游戏信息。"
            if any(character["skills"] for character in view["characters"]):
                view["notice"] += " 具体施放还受状态、目标与行动点影响。"
            if any(item.get("name_note") for item in view["items"]):
                view["notice"] += " 带‘类型名称’标记的物品按类型展示，专名尚未读取。"
            if self._missing:
                view["notice"] += " 部分名称尚未从游戏语言文件中读取。"
            view["advice"] = self._advice_section(state, is_record)
            result = {"type": "update", "nonce": nonce,
                      "selection": {"session": selection.get("session"), "source": selection.get("source")},
                      "sessions": [], "sources": [],
                      "connection": {"state": connection_state, "label": label, "message": message}, "view": view}
            for session in _rows(sessions.get("sessions")):
                session = _object(session)
                result["sessions"].append({"id": session.get("id"), "current": bool(session.get("current")),
                                            "label": ("最近的游戏记录" if session.get("current") else "游戏记录") + " · " + _date_label(session.get("started_at"))})
            for entry in _rows(state.get("sources")):
                entry = _object(entry)
                category = _CATEGORIES.get(entry.get("kind"), "游戏记录")
                suffix = "" if entry.get("status") == "available" else " · 未完整读取"
                result["sources"].append({"id": entry.get("id"), "label": category + " · " + _date_label(entry.get("recorded_at")) + suffix,
                                          "category": category, "recorded_at": entry.get("recorded_at"), "available": entry.get("status") == "available"})
            return result
