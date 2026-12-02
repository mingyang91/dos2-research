"""The compact state summary the advice panel is built on.

Everything here is read from things the game already wrote:

  * the newest save, decoded once per save identity with the research decoder
    (party vitals, armour, action points, statuses and the quest journal);
  * `controller.party_catalog`, only for what the decoder does not keep:
    the saved level/position of each party member and the non-party characters
    standing on the same level;
  * the published nearby-items record under `state/`, which already carries the
    ranked units, distances and item values;
  * `item-values.json`, re-indexed by Stats id, for the `quest_item` mark when
    the published record predates that field;
  * `game-names.json` for Chinese character and status names.

The result is one dict, plus a short Chinese rendering (`render_compact`) of
roughly 500 tokens, which is what a model is handed.  A sha256 over the
semantic parts (`fingerprint`) lets the caller reuse an answer for a state it
has already asked about.  Nothing here calls a model, writes a file or
touches the game.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "dos2-advice-state/1"
LIVE_DIR = Path(__file__).resolve().parent
PROJECT = LIVE_DIR.parent
STATE_DIR = PROJECT / "state"
CAPTURE_DIR = PROJECT.parent / "state-capture"

NEARBY_RECORD = "nearby-items.json"
NEARBY_NPC_RADIUS_M = 35.0
LOW_VITALITY = 0.35

# Level -> act name in Chinese.  The level name is act-level: RC_Main covers
# Driftwood, Stonegarden, Cloisterwood and the tombs alike, so the summary
# never claims a sub-region.  The seven region handles the installed resources
# do carry are listed in the advisor design, section 1.5.
LEVEL_ZH = {
    "FJ_FortJoy_Main": "欢乐堡（第一幕）",
    "RC_Main": "死神海岸（第二幕）",
    "LV_HoE_Main": "复仇女神号／回音之厅",
    "ARX_Main": "阿克斯城（第四幕）",
    "CoS_Main": "无名岛（前缀推断）",
}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def load_json(path):
    try:
        with Path(path).open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def estimate_tokens(text: str) -> int:
    """Rough token count: one per CJK character, four ASCII characters per token."""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + math.ceil(other / 4)


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _rounded(value, places=1):
    number = _number(value)
    return round(float(number), places) if number is not None else None


def _distance(first, second):
    if not first or not second or len(first) < 3 or len(second) < 3:
        return None
    try:
        return round(math.dist([float(first[0]), float(first[1]), float(first[2])],
                               [float(second[0]), float(second[1]), float(second[2])]), 1)
    except (TypeError, ValueError):
        return None


def _save_identity(save: Path) -> dict:
    try:
        info = save.stat()
        return {"name": save.parent.name, "file": save.name,
                "modified_at": datetime.fromtimestamp(info.st_mtime).astimezone().isoformat(timespec="seconds"),
                "size": info.st_size}
    except OSError:
        return {"name": save.parent.name, "file": save.name, "modified_at": None, "size": None}


def _save_cache_key(save: Path):
    """Identity of a save for the decode cache; mtime+size, not content."""
    try:
        info = save.stat()
        return (str(save), info.st_mtime_ns, info.st_size)
    except OSError:
        return (str(save), None, None)


def decode_save(save: Path, cache: dict | None = None) -> dict:
    """Decode one save, keeping the result for the life of the cache."""
    cache = cache if cache is not None else {}
    key = _save_cache_key(save)
    held = cache.get("decoded")
    if held is not None and held[0] == key:
        return held[1]
    capture = str(CAPTURE_DIR)
    if capture not in sys.path:
        sys.path.insert(0, capture)
    import decoder  # type: ignore[import-not-found]

    document = decoder.decode_capture(save)
    cache["decoded"] = (key, document)
    return document


def save_catalog(save: Path, cache: dict | None = None) -> dict:
    """Party positions and non-party characters, decoded once per save identity."""
    cache = cache if cache is not None else {}
    key = _save_cache_key(save)
    held = cache.get("catalog")
    if held is not None and held[0] == key:
        return held[1]
    if str(LIVE_DIR) not in sys.path:
        sys.path.insert(0, str(LIVE_DIR))
    import controller  # type: ignore[import-not-found]

    catalog = controller.party_catalog(save, cache)
    cache["catalog"] = (key, catalog)
    return catalog


def newest_save(project: Path | None = None, record: dict | None = None) -> Path | None:
    """The save to summarise: an explicit override, the published one, the newest.

    Order: `DOS2_ADVICE_SAVE`, then the save the item publisher last read (so the
    summary and the item panel describe the same moment), then the newest save
    the game wrote.
    """
    import os

    override = os.environ.get("DOS2_ADVICE_SAVE")
    if override:
        path = Path(override).expanduser()
        return path if path.is_file() else None
    project = Path(project) if project is not None else PROJECT
    if str(LIVE_DIR) not in sys.path:
        sys.path.insert(0, str(LIVE_DIR))
    import controller  # type: ignore[import-not-found]

    name = (record or {}).get("save") if isinstance(record, dict) else None
    if isinstance(name, str) and name:
        saves = Path(controller.capture.DEFAULT_ROOT) / "PlayerProfiles"
        found = sorted(saves.glob(f"**/Savegames/**/{name}"), key=lambda path: path.stat().st_mtime)
        if found:
            return found[-1]
    try:
        return controller._newest_save()
    except RuntimeError:
        return None


def value_index(project: Path | None = None, cache: dict | None = None) -> dict:
    """`item-values.json` indexed by Stats id; ~50 ms and ~30 MB, so held once."""
    cache = cache if cache is not None else {}
    project = Path(project) if project is not None else PROJECT
    path = project / "live" / "item-values.json"
    try:
        info = path.stat()
        key = (info.st_mtime_ns, info.st_size)
    except OSError:
        return {"items": {}, "template_index": {}}
    held = cache.get("value_index")
    if held is not None and held[0] == key:
        return held[1]
    if str(LIVE_DIR) not in sys.path:
        sys.path.insert(0, str(LIVE_DIR))
    import nearby_items  # type: ignore[import-not-found]

    index = nearby_items.load_value_catalog(path)
    cache["value_index"] = (key, index)
    return index


# --------------------------------------------------------------------------- #
# Summary sections
# --------------------------------------------------------------------------- #

def _status_entry(status: dict, status_names: dict) -> dict:
    attrs = (status or {}).get("attributes") or {}
    identifier = attrs.get("ID") or ((status or {}).get("metadata") or {}).get("ID") or "?"
    entry = {"id": identifier, "name": status_names.get(identifier) or identifier}
    lifetime = _number(attrs.get("LifeTime"))
    current = _number(attrs.get("CurrentLifeTime"))
    if lifetime and lifetime > 0:
        entry["seconds_left"] = _rounded(current if current else lifetime, 1)
    return entry


def _party_section(decoded: dict, catalog: dict, names: dict, live_statuses: dict | None) -> list[dict]:
    character_names = (names or {}).get("characters") or {}
    status_names = (names or {}).get("statuses") or {}
    saved = (((catalog or {}).get("candidates") or {}).get("party_characters") or [])
    by_guid = {row.get("guid"): row for row in saved if isinstance(row, dict)}
    by_handle = {str(row.get("handle")): row for row in saved if isinstance(row, dict)}

    party = []
    for char in (decoded or {}).get("characters") or []:
        if not isinstance(char, dict) or not (char.get("stats_flags") or {}).get("InParty"):
            continue
        identity = char.get("identity") or {}
        guid = identity.get("uuid")
        row = by_guid.get(guid) or by_handle.get(str(char.get("handle"))) or {}
        attrs = char.get("attributes") or {}
        vitality = _number(attrs.get("Vitality"))
        maximum = _number(attrs.get("MaxVitalityPatchCheck")) or vitality
        if isinstance(live_statuses, dict) and guid in live_statuses:
            statuses = [{"id": sid, "name": status_names.get(sid) or sid}
                        for sid in live_statuses.get(guid) or [] if isinstance(sid, str)]
            statuses_source = "live"
        else:
            statuses = [_status_entry(status, status_names) for status in char.get("statuses") or []]
            statuses_source = "save"
        percent = round(vitality / maximum * 100, 1) if vitality is not None and maximum else None
        party.append({
            "guid": guid,
            "name": character_names.get(guid) or identity.get("display_name") or (guid or "?")[:8],
            "level": row.get("saved_level"),
            "vitality": int(vitality) if vitality is not None else None,
            "max_vitality": int(maximum) if maximum is not None else None,
            "vitality_percent": percent,
            "armor": int(_number(attrs.get("Armor"))) if _number(attrs.get("Armor")) is not None else None,
            "magic_armor": (int(attrs["MagicArmor"])
                            if _number(attrs.get("MagicArmor")) is not None else None),
            "action_points": (_number(attrs.get("ActionPoints"))
                              if _number(attrs.get("ActionPoints")) is not None else None),
            "statuses": statuses,
            "statuses_source": statuses_source,
            "position": row.get("saved_translate"),
        })
    return party


def _update_text(updates: dict, quest_id, update_id):
    """Update text, from either index shape: a plain string or {"text": ...}."""
    entry = updates.get((quest_id, update_id))
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return entry.get("text")
    return None


def _journal_rows(decoded: dict, titles: dict, updates: dict, limit: int) -> dict:
    """Active quests, most recently advanced first, one row per quest."""
    now = ((decoded or {}).get("game_time") or {}).get("CurrentGameTime")
    merged: dict[str, dict] = {}
    for scope in ((decoded or {}).get("journal") or {}).get("Quests") or []:
        if not isinstance(scope, dict):
            continue
        for container in ("AcceptedQuest", "ClosedQuest"):
            for entry in scope.get(container) or []:
                for value in (entry or {}).get("MapValue") or []:
                    for quest in (value or {}).get("Quest") or []:
                        states = [state for state in (quest or {}).get("ActivatedState") or []
                                  if isinstance(state, dict)]
                        last = max((_number(state.get("TimeStamp")) or 0) for state in states) if states else 0
                        latest = max(states, key=lambda state: _number(state.get("TimeStamp")) or 0) if states else {}
                        quest_id = (entry or {}).get("MapKey")
                        if not isinstance(quest_id, str):
                            continue
                        held = merged.get(quest_id)
                        if held is not None and (held.get("last_timestamp") or 0) >= last:
                            # The journal repeats a shared quest once per character scope;
                            # the newest scope states the state, the others only add members.
                            held["members_seen"] = held.get("members_seen", 0) + 1
                            continue
                        merged[quest_id] = {
                            "quest_id": quest_id,
                            "closed": bool((quest or {}).get("QuestClosed")),
                            "last_timestamp": last,
                            "latest_update_id": latest.get("Status"),
                            "members_seen": (held.get("members_seen", 0) if held else 0) + 1,
                            "title_zh": titles.get(quest_id),
                            "latest_update_zh": _update_text(updates, quest_id, latest.get("Status")),
                            "game_minutes_ago": (round((_number(now) - last) / 60, 1)
                                                 if _number(now) is not None and last else None),
                        }
    rows = list(merged.values())
    active = [row for row in rows if not row["closed"]]
    active.sort(key=lambda row: row.get("last_timestamp") or 0, reverse=True)
    return {"active_total": len(active),
            "without_chinese_title": sum(1 for row in rows if not row.get("title_zh")),
            "recently_advanced": active[:limit]}


def _nearby_items(record: dict, index: dict, radius: float, limit: int) -> list[dict]:
    rows = []
    items = index.get("items") or {}
    template_index = index.get("template_index") or {}
    for row in (record or {}).get("items") or []:
        if not isinstance(row, dict):
            continue
        distance = _number(row.get("distance"))
        if distance is None or distance > radius:
            continue
        quest_item = row.get("quest_item") is True
        if not quest_item and index:
            stats_id = row.get("stats_id")
            entry = items.get(stats_id) if isinstance(stats_id, str) else None
            if entry is None and isinstance(row.get("template_id"), str):
                mapped = template_index.get(row["template_id"].lower())
                entry = items.get(mapped) if isinstance(mapped, str) else None
            quest_item = bool(entry and entry.get("quest_item") is True)
        rows.append({
            "name": row.get("name") or "未识别的物品",
            "distance_m": round(float(distance), 1),
            "high_value": row.get("high_value") is True,
            "quest_item": quest_item,
            "origin": row.get("origin") if row.get("origin") in ("ground", "container", "corpse") else "ground",
        })
    rows.sort(key=lambda row: (not row["quest_item"], not row["high_value"], row["distance_m"]))
    return rows[:limit]


def _nearby_characters(catalog: dict, host_level: str | None, host_position, names: dict,
                       radius: float, limit: int) -> list[dict]:
    character_names = (names or {}).get("characters") or {}
    rows = []
    for row in (((catalog or {}).get("candidates") or {})
                .get("non_party_character_candidates_for_death_queries") or []):
        if not isinstance(row, dict) or row.get("level") != host_level:
            continue
        distance = _distance(host_position, row.get("translate"))
        if distance is None or distance > radius:
            continue
        rows.append({
            "guid": row.get("guid"),
            "template_id": row.get("template_id"),
            "name": character_names.get(row.get("guid")),
            "distance_m": distance,
        })
    rows.sort(key=lambda row: row["distance_m"])
    return rows[:limit]


def _host(catalog: dict, party: list[dict]) -> tuple[str | None, list | None]:
    saved = (((catalog or {}).get("candidates") or {}).get("party_characters") or [])
    row = next((row for row in saved if row.get("saved_level")), None)
    if row is None:
        return None, None
    position = next((member["position"] for member in party
                     if member.get("guid") == row.get("guid") and member.get("position")), None)
    return row.get("saved_level"), position or row.get("saved_translate")


# --------------------------------------------------------------------------- #
# Build
# --------------------------------------------------------------------------- #

def build(project: Path | None = None,
          *,
          save: Path | None = None,
          cache: dict | None = None,
          radius: float = NEARBY_NPC_RADIUS_M,
          quest_limit: int = 8,
          item_limit: int = 6,
          character_limit: int = 6,
          live_statuses: dict | None = None,
          sources: dict | None = None) -> dict:
    """The summary.  `sources` lets a caller (or a test) hand over already-loaded data."""
    cache = cache if cache is not None else {}
    sources = dict(sources or {})
    project = Path(project) if project is not None else PROJECT

    record = sources.get("nearby_record")
    if record is None and "nearby_record" not in sources:
        loaded = load_json(project / "state" / NEARBY_RECORD)
        record = loaded if isinstance(loaded, dict) else {}
    record = record if isinstance(record, dict) else {}

    if "save" in sources:
        # A test or caller can say "there is no save" with an explicit None and
        # keep this function away from the home directory.
        save_path = sources.get("save")
    elif save is not None:
        save_path = save
    else:
        save_path = newest_save(project, record)
    decoded = sources.get("decoded")
    catalog = sources.get("catalog")
    if save_path is not None and (decoded is None or catalog is None):
        try:
            decoded = decoded if decoded is not None else decode_save(save_path, cache)
            catalog = catalog if catalog is not None else save_catalog(save_path, cache)
        except Exception as error:  # a broken save must not take the panel down
            return _empty(project, record, save_path, error)
    if decoded is None:
        return _empty(project, record, save_path, None)

    names = sources.get("names")
    if names is None:
        names = load_json(project / "live" / "game-names.json") or {}
    titles = sources.get("quest_titles")
    updates = sources.get("quest_updates")
    if titles is None or updates is None:
        titles, updates = _quest_index(project, cache)

    party = _party_section(decoded, catalog or {}, names, live_statuses)
    host_level, host_position = _host(catalog or {}, party)
    index = sources.get("value_index")
    if index is None:
        index = value_index(project, cache)

    in_combat = any(status.get("id") == "COMBAT"
                    for member in party for status in member.get("statuses") or [])
    state = {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "save": _save_identity(save_path) if save_path is not None else {"name": None, "file": None},
        "game_time_s": _number(((decoded or {}).get("game_time") or {}).get("CurrentGameTime")),
        "location": {
            "level": host_level,
            "level_zh": LEVEL_ZH.get(host_level or ""),
            "granularity": "act: sub-regions such as Driftwood and Stonegarden share one level name",
            "position": [round(float(value), 1) for value in host_position] if host_position else None,
        },
        "combat": {
            "in_combat": in_combat,
            "evidence": ("队伍成员身上有 COMBAT 状态" if in_combat
                         else "存档的 COMBAT 状态不在队伍成员上"),
            "turn": None,
            "note": "存档快照：回合数与出手顺序不在存档里",
        },
        "party": party,
        "quests": _journal_rows(decoded, titles, updates, quest_limit),
        "nearby": {
            "items": _nearby_items(record, index, radius, item_limit),
            "characters": _nearby_characters(catalog or {}, host_level, host_position, names,
                                            radius, character_limit),
            "radius_m": radius,
            "published_at": record.get("published_at"),
            "save_modified_at": record.get("save_modified_at"),
        },
        "knowledge": [],
    }
    state["compact"] = render_compact(state)
    state["fingerprint"] = fingerprint(state)
    return state


def _empty(project: Path, record: dict, save_path, error) -> dict:
    state = {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "save": _save_identity(save_path) if save_path is not None else {"name": None, "file": None},
        "location": {"level": None, "level_zh": None, "position": None},
        "combat": {"in_combat": False, "evidence": "没有可解码的存档", "turn": None},
        "party": [], "quests": {"active_total": 0, "recently_advanced": []},
        "nearby": {"items": [], "characters": [], "radius_m": NEARBY_NPC_RADIUS_M},
        "knowledge": [],
        "error": str(error) if error is not None else "没有找到可解码的存档",
    }
    state["compact"] = ""
    state["fingerprint"] = fingerprint(state)
    return state


def _quest_index(project: Path, cache: dict):
    """Chinese quest titles and update texts, re-indexed once per file change."""
    path = project / "live" / "journal_catalog.json"
    try:
        info = path.stat()
        key = (info.st_mtime_ns, info.st_size)
    except OSError:
        return {}, {}
    held = cache.get("quest_index")
    if held is not None and held[0] == key:
        return held[1], held[2]
    document = load_json(path) or {}
    titles: dict[str, str] = {}
    updates: dict[tuple[str, str], dict] = {}
    for quest in document.get("quests") or []:
        if not isinstance(quest, dict):
            continue
        quest_id = quest.get("quest_id")
        for title in quest.get("titles") or []:
            text = (title or {}).get("zh_cn")
            if isinstance(text, str) and text and quest_id:
                titles[quest_id] = text
                break
        for update in quest.get("updates") or []:
            if not isinstance(update, dict):
                continue
            desc = update.get("state_description") or {}
            text = desc.get("zh_cn") or desc.get("display_text")
            updates[(quest_id, update.get("update_id"))] = {"text": text}
    cache["quest_index"] = (key, titles, updates)
    return titles, updates


# --------------------------------------------------------------------------- #
# Compact rendering: what a model actually reads
# --------------------------------------------------------------------------- #

def render_compact(state: dict) -> str:
    lines = []
    location = state.get("location") or {}
    if location.get("level"):
        lines.append(f"位置：{location['level']} = {location.get('level_zh') or '中文名待定'}"
                     "（关卡名只到幕，子区域不可知）")
    combat = state.get("combat") or {}
    lines.append("战斗：" + ("进行中" if combat.get("in_combat") else "不在战斗中") + "（回合数不在存档里）")
    party = state.get("party") or []
    if party:
        lines.append("队伍：")
        for member in party:
            statuses = "、".join(status.get("name") or status.get("id") for status in member.get("statuses") or [])
            lines.append(
                f"- {member.get('name')}：生命 {member.get('vitality')}/{member.get('max_vitality')}"
                f"，护甲 {member.get('armor')}，魔甲 {member.get('magic_armor')}"
                f"，行动点 {member.get('action_points')}；状态：{statuses or '无'}")
    quests = state.get("quests") or {}
    recent = quests.get("recently_advanced") or []
    if quests.get("active_total"):
        lines.append(f"任务：进行中 {quests['active_total']}；最近推进：")
        for quest in recent:
            ago = quest.get("game_minutes_ago")
            line = f"- 「{quest.get('title_zh') or quest.get('quest_id')}」"
            if ago is not None:
                line += f"（{ago:g} 游戏分钟前）"
            if quest.get("latest_update_zh"):
                line += f"：{quest['latest_update_zh']}"
            lines.append(line)
    nearby = state.get("nearby") or {}
    items = nearby.get("items") or []
    if items:
        lines.append(f"附近 {nearby.get('radius_m', 30):g} 米内物品（任务物品优先）：")
        for item in items:
            marks = []
            if item.get("quest_item"):
                marks.append("任务物品")
            if item.get("high_value"):
                marks.append("高价值")
            lines.append(f"- {item.get('name')} {item.get('distance_m'):g} 米"
                         + (f"（{'、'.join(marks)}）" if marks else ""))
    characters = nearby.get("characters") or []
    if characters:
        lines.append("附近角色：")
        for character in characters:
            lines.append(f"- {character.get('name') or '未命名角色'} {character.get('distance_m'):g} 米")
    knowledge = state.get("knowledge") or []
    if knowledge:
        lines.append("已知事实：")
        lines.extend(f"- {fact}" for fact in knowledge)
    return "\n".join(lines)


def fingerprint(state: dict) -> str:
    """sha256 over the semantic parts only: not the timestamps or the rendering."""
    location = state.get("location") or {}
    semantic = {
        "level": location.get("level"),
        "position": location.get("position"),
        "combat": bool((state.get("combat") or {}).get("in_combat")),
        "party": [
            {"guid": member.get("guid"),
             "vitality": member.get("vitality"),
             "max_vitality": member.get("max_vitality"),
             "armor": member.get("armor"),
             "magic_armor": member.get("magic_armor"),
             "action_points": member.get("action_points"),
             "statuses": sorted(status.get("id") for status in member.get("statuses") or [])}
            for member in state.get("party") or []
        ],
        "quests": [
            [quest.get("quest_id"), quest.get("latest_update_id")]
            for quest in (state.get("quests") or {}).get("recently_advanced") or []
        ],
        "items": [[item.get("name"), item.get("distance_m"), item.get("quest_item")]
                  for item in (state.get("nearby") or {}).get("items") or []],
        "characters": [[character.get("guid"), character.get("distance_m")]
                       for character in (state.get("nearby") or {}).get("characters") or []],
    }
    return hashlib.sha256(json.dumps(semantic, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Print the advice state summary for the newest save.")
    parser.add_argument("--save", type=Path, help="path to a .lsv save (default: newest)")
    parser.add_argument("--radius", type=float, default=NEARBY_NPC_RADIUS_M)
    parser.add_argument("--out", type=Path, help="also write the JSON here")
    args = parser.parse_args(argv)

    state = build(save=args.save, radius=args.radius)
    text = json.dumps(state, ensure_ascii=False, indent=1)
    print(text)
    compact = state.get("compact") or ""
    print("\n--- compact (what a model reads) ---")
    print(compact)
    print(f"\n--- json {len(text.encode('utf-8'))} bytes, ~{estimate_tokens(text)} tokens; "
          f"compact {len(compact.encode('utf-8'))} bytes, ~{estimate_tokens(compact)} tokens; "
          f"fingerprint {state['fingerprint'][:12]} ---")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
        args.out.with_name(args.out.stem + "-compact.txt").write_text(compact + "\n", encoding="utf-8")
        print(f"written: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
