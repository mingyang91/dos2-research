"""The rule layer of the advice panel: facts that need no model.

Four rules, all table lookups over what the game and the installed resources
already say:

  1. A party member carries a status whose definition makes healing hurt
     (`StatusType DECAYING_TOUCH`), and the tables know which skills remove it.
  2. A character near the player is in the death-link table, so its death writes
     a known quest update.  When the caller can answer `CharacterIsDead`, the
     rule also says whether the body is already dead.
  3. A party member is nearly out of health while a fight is running.
  4. A quest item is lying within reach.

Every rule returns the same shape a model returns -- `level`, `title`, `text`,
`basis` -- plus `source: "rules"`, so the panel renders both without caring
where a line came from.  Nothing here calls a model, writes a file or changes
the game.

Tables come from `DOS2_ADVISOR_TABLES` when set, then `<project>/live/tables`,
then the advisor research output the rules were designed from.  A missing table
degrades: the rule it feeds falls back to the facts embedded below or stays
silent, and the section's `note` says which tables were read.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

LIVE_DIR = Path(__file__).resolve().parent
PROJECT = LIVE_DIR.parent

STATUS_TABLE = "status_effects.json"
QUEST_TABLE = "quest_npc.json"

# Where the rules were designed from.  The tables are built by the research
# round (0311_work/advisor/tables) and belong next to the code eventually; until
# a generator writes them into `live/tables`, this is the only copy on disk.
RESEARCH_TABLES = Path.home() / ".super-agent/items/0311_work/advisor/tables"

# The one status the installed resources give a healing inversion to, kept here
# as a fallback so rule 1 works without the table.  Evidence:
# Shared.pak:Public/Shared/Stats/Generated/Data/Status_DECAYING_TOUCH.txt -- the
# whole entry is StatusType DECAYING_TOUCH, the description "Healing spells and
# potions will damage you.", and the skills that carry `CleanseStatuses` with
# that token are Target_CleanseWounds and Shout_MassCleanseWounds (their two
# skill books teach them).
DECAY_STATUS_TYPE = "DECAYING_TOUCH"
DECAY_STATUS_IDS = ("PERMANENT_DECAY", DECAY_STATUS_TYPE)
DECAY_FALLBACK = {
    "zh_name": "腐烂",
    "status_type": DECAY_STATUS_TYPE,
    "removes": [
        {"kind": "skill", "id": "Target_CleanseWounds", "zh_name": "清洗伤口"},
        {"kind": "skill", "id": "Shout_MassCleanseWounds", "zh_name": "群体清洗伤口"},
        {"kind": "item", "id": "SKILLBOOK_Water_CleanseWounds", "zh_name": "清洗伤口技能书"},
        {"kind": "item", "id": "SKILLBOOK_Water_MassCleanseWounds", "zh_name": "群体清洗伤口技能书"},
    ],
}

LOW_VITALITY = 0.35
MAX_ITEMS = 3


# --------------------------------------------------------------------------- #
# Tables
# --------------------------------------------------------------------------- #

def table_paths(project: Path | None = None) -> dict:
    """Where each table was looked for, and which copy won."""
    project = Path(project) if project is not None else PROJECT
    candidates = []
    override = os.environ.get("DOS2_ADVISOR_TABLES")
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(project / "live" / "tables")
    candidates.append(RESEARCH_TABLES)
    resolved = {}
    for name in (STATUS_TABLE, QUEST_TABLE):
        for directory in candidates:
            path = directory / name
            if path.is_file():
                resolved[name] = path
                break
        else:
            resolved[name] = None
    resolved["searched"] = [str(directory) for directory in candidates]
    return resolved


def _load(path):
    if path is None:
        return None
    try:
        with Path(path).open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_tables(project: Path | None = None, cache: dict | None = None, paths: dict | None = None) -> dict:
    """The two tables, read once per file change."""
    cache = cache if cache is not None else {}
    paths = paths or table_paths(project)
    tables = {"paths": paths, "status": None, "quest": None, "notes": []}
    for name, key in ((STATUS_TABLE, "status"), (QUEST_TABLE, "quest")):
        path = paths.get(name)
        if path is None:
            tables["notes"].append(f"缺少 {name}")
            continue
        try:
            info = Path(path).stat()
            mark = (str(path), info.st_mtime_ns, info.st_size)
        except OSError:
            tables["notes"].append(f"{name} 读不到")
            continue
        held = cache.get(f"table:{name}")
        if held is not None and held[0] == mark:
            tables[key] = held[1]
            continue
        data = _load(path)
        if data is None:
            tables["notes"].append(f"{name} 无法解析")
            continue
        cache[f"table:{name}"] = (mark, data)
        tables[key] = data
    return tables


# --------------------------------------------------------------------------- #
# Rule 1: healing turns into damage
# --------------------------------------------------------------------------- #

def _healing_entry(status_table: dict | None, status_id: str | None) -> dict | None:
    """The status definition for an id, by entry name or by StatusType."""
    if not isinstance(status_table, dict) or not status_id:
        return None
    entry = status_table.get(status_id)
    if isinstance(entry, dict):
        return entry
    for value in status_table.values():
        if isinstance(value, dict) and value.get("status_type") == status_id:
            return value
    return None


def healing_inverts(entry: dict | None) -> bool:
    if not isinstance(entry, dict):
        return False
    flag = entry.get("healing_becomes_damage")
    if isinstance(flag, dict):
        return bool(flag.get("value"))
    return bool(flag)


def _removers(entry: dict) -> list[dict]:
    rows = []
    for row in entry.get("removes") or []:
        if not isinstance(row, dict):
            continue
        label = row.get("zh_name") or row.get("id")
        if not label:
            continue
        rows.append({"kind": row.get("kind") or "skill", "id": row.get("id"), "label": label})
    return rows


def decay_hits(summary: dict, tables: dict) -> list[dict]:
    """Party members carrying a status that turns healing into damage."""
    status_table = tables.get("status") if isinstance(tables, dict) else None
    hits = []
    for member in summary.get("party") or []:
        for status in member.get("statuses") or []:
            identifier = status.get("id")
            entry = _healing_entry(status_table, identifier)
            if entry is not None and not healing_inverts(entry):
                continue
            if entry is None and identifier not in DECAY_STATUS_IDS:
                continue
            used = entry or DECAY_FALLBACK
            hits.append({"member": member, "status": status, "entry": used,
                         "removers": _removers(used)})
    return hits


# --------------------------------------------------------------------------- #
# Rule 2: characters whose death writes a quest update
# --------------------------------------------------------------------------- #

def _quest_index(quest_table: dict | None) -> dict[str, dict]:
    if not isinstance(quest_table, dict):
        return {}
    by_id = {}
    for key in ("by_character_guid", "by_script_name", "by_level_object_name"):
        for identifier, record in (quest_table.get(key) or {}).items():
            if isinstance(record, dict):
                by_id.setdefault(str(identifier), record)
    for record in quest_table.get("characters") or []:
        if isinstance(record, dict) and isinstance(record.get("guid"), str):
            by_id.setdefault(record["guid"], record)
    return by_id


def _quest_rows(record: dict) -> list[dict]:
    rows = []
    for quest in record.get("quests") or []:
        if not isinstance(quest, dict):
            continue
        rows.append({"title": quest.get("quest_title_zh") or quest.get("quest_id"),
                     "update": (quest.get("update_text_zh") or "").rstrip("。"),
                     "quest_id": quest.get("quest_id"),
                     "update_id": quest.get("update_id")})
    return rows


def quest_characters(summary: dict, tables: dict) -> list[dict]:
    """Nearby characters that the death-link table knows, nearest first."""
    by_id = _quest_index(tables.get("quest") if isinstance(tables, dict) else None)
    if not by_id:
        return []
    hits = []
    for character in (summary.get("nearby") or {}).get("characters") or []:
        record = None
        for identifier in (character.get("guid"), character.get("template_id")):
            if isinstance(identifier, str) and identifier in by_id:
                record = by_id[identifier]
                break
        if record is None:
            continue
        quests = _quest_rows(record)
        if not quests:
            continue
        hits.append({"character": character,
                     "name": record.get("display_zh") or record.get("zh_name")
                     or record.get("level_object_name") or character.get("name"),
                     "quests": quests})
    hits.sort(key=lambda hit: hit["character"].get("distance_m") or 0)
    return hits


# --------------------------------------------------------------------------- #
# Rule 3: nearly dead in a fight
# --------------------------------------------------------------------------- #

def low_vitality(summary: dict, threshold: float = LOW_VITALITY) -> dict | None:
    if not (summary.get("combat") or {}).get("in_combat"):
        return None
    worst = None
    for member in summary.get("party") or []:
        percent = member.get("vitality_percent")
        if not isinstance(percent, (int, float)) or percent > threshold * 100:
            continue
        if worst is None or percent < worst.get("vitality_percent"):
            worst = member
    return worst


# --------------------------------------------------------------------------- #
# Rule 4: quest items within reach
# --------------------------------------------------------------------------- #

def quest_items(summary: dict) -> list[dict]:
    return [item for item in (summary.get("nearby") or {}).get("items") or []
            if item.get("quest_item")]


# --------------------------------------------------------------------------- #
# Advice
# --------------------------------------------------------------------------- #

def _join(labels: list[str]) -> str:
    """「甲」或「乙」或「丙」, without a leftover quote when the list is short."""
    quoted = [f"「{label}」" for label in labels]
    if len(quoted) == 1:
        return quoted[0]
    return "、".join(quoted[:-1]) + "或" + quoted[-1]


def _item(level: str, title: str, text: str, basis: list[str]) -> dict:
    return {"level": level, "title": title, "text": text,
            "basis": [line for line in basis if line], "source": "rules"}


def advice(summary: dict, tables: dict | None = None, *,
           threshold: float = LOW_VITALITY, dead_guids=None,
           limit: int = MAX_ITEMS) -> list[dict]:
    """The rule items, most consequential first, at most `limit`."""
    if not isinstance(summary, dict) or summary.get("error"):
        return []
    tables = tables if isinstance(tables, dict) else load_tables()
    dead = {str(guid).lower() for guid in dead_guids or ()}
    items: list[dict] = []

    for hit in decay_hits(summary, tables):
        member, status = hit["member"], hit["status"]
        removers = hit["removers"]
        skills = [row["label"] for row in removers if row["kind"] == "skill"]
        books = [row["label"] for row in removers if row["kind"] != "skill"]
        text = "治疗法术和药水会转为伤害。"
        if skills:
            text += f"用{_join(skills)}解除；药剂解不了。"
        elif books:
            text += f"数据里只有技能书能解除：{_join(books)}。"
        else:
            text += "数据里没有记录解除手段。"
        basis = [f"状态 {status.get('id')}，类型 {hit['entry'].get('status_type') or DECAY_STATUS_TYPE}",
                 ("解除手段：" + "、".join(f"{row['label']}（{row['id']}）" for row in removers)) if removers else "",
                 "判定依据 Shared.pak/Status_DECAYING_TOUCH.txt 与技能的 CleanseStatuses 字段"]
        items.append(_item("warn", f"{member.get('name')} 带有「{hit['entry'].get('zh_name') or '腐烂'}」",
                           text, basis))

    hits = quest_characters(summary, tables)
    if hits:
        hit = hits[0]
        distance = hit["character"].get("distance_m")
        quests = hit["quests"]
        titles = []
        for quest in quests:
            if quest["title"] and quest["title"] not in titles:
                titles.append(quest["title"])
        is_dead = str(hit["character"].get("guid") or "").lower() in dead
        if is_dead:
            items.append(_item(
                "info", f"{distance:g} 米处的「{hit['name']}」已经死了",
                "它身上的东西现在可以拿；与它相关的任务更新已经写过。",
                [f"CharacterIsDead 回答已死（{hit['character'].get('guid')}）",
                 "任务表 by_character_guid 命中 1 个角色"]))
        else:
            first = quests[0]
            text = (f"它的死亡会写入任务更新「{first['update']}」。" if first["update"]
                    else "它的死亡会推进与它相关的任务。")
            text += "动手前先确认这条任务是否还要用他。"
            basis = [f"任务表 by_character_guid 命中（{len(titles)} 条任务：{'、'.join(titles[:3])}）",
                     (f"死亡写入 {first['quest_id']} / {first['update_id']}" if first.get("update_id") else ""),
                     "存档里没有死亡字段；这次没有读到 CharacterIsDead，死亡状态未知"]
            title = f"{distance:g} 米处的「{hit['name']}」与任务相关"
            if len(hits) > 1:
                title += f"（附近另有 {len(hits) - 1} 个）"
            items.append(_item("warn", title, text, basis))

    worst = low_vitality(summary, threshold)
    if worst is not None:
        percent = round(worst.get("vitality_percent") or 0)
        points = worst.get("action_points")
        text = f"生命 {worst.get('vitality')}/{worst.get('max_vitality')}，只剩 {percent}%。"
        if isinstance(points, (int, float)) and points <= 0:
            text += "行动点是 0，这一轮先让别人出手或给他一个治疗。"
        else:
            text += "先治疗或退后，别让他接下一轮攻击。"
        items.append(_item("warn", f"{worst.get('name')} 在战斗中只剩 {percent}% 生命", text,
                           [f"队伍摘要：{worst.get('name')} vitality {worst.get('vitality')}/{worst.get('max_vitality')}",
                            "COMBAT 状态在队伍成员上"]))

    items_in_reach = quest_items(summary)
    if items_in_reach:
        first = items_in_reach[0]
        names = "」「".join(item.get("name") or "未识别的物品" for item in items_in_reach[:2])
        items.append(_item(
            "info",
            f"{first.get('distance_m'):g} 米处有任务物品「{names}」",
            "任务物品可能还有别的用途，捡走之前先确认任务是否还需要它留在原地。",
            [f"附近物品清单：{first.get('distance_m'):g} 米，{first.get('origin')}",
             "item-values.json：quest_item"]))
    return items[:limit]


def knowledge(summary: dict, tables: dict | None = None, *,
              threshold: float = LOW_VITALITY, dead_guids=None) -> list[str]:
    """Short fact lines for the model's input: the same hits, one line each."""
    if not isinstance(summary, dict) or summary.get("error"):
        return []
    tables = tables if isinstance(tables, dict) else load_tables()
    dead = {str(guid).lower() for guid in dead_guids or ()}
    facts = []
    for hit in decay_hits(summary, tables):
        labels = [row["label"] for row in hit["removers"] if row["kind"] == "skill"]
        facts.append(f"{hit['member'].get('name')} 带 {hit['status'].get('id')}"
                     f"（{hit['entry'].get('status_type') or DECAY_STATUS_TYPE}）：治疗变伤害"
                     + (f"，只有 {'、'.join(labels)} 能解" if labels else ""))
    for hit in quest_characters(summary, tables)[:2]:
        quests = hit["quests"]
        state = "已死" if str(hit["character"].get("guid") or "").lower() in dead else "死亡状态未知"
        facts.append(f"附近 {hit['character'].get('distance_m'):g} 米的 {hit['name']} 在死亡关联表里"
                     f"（{quests[0]['title']}；死亡写入 {quests[0]['update'] or quests[0]['quest_id']}；{state}）")
    worst = low_vitality(summary, threshold)
    if worst is not None:
        facts.append(f"{worst.get('name')} 在战斗中只剩 {round(worst.get('vitality_percent') or 0)}% 生命"
                     f"，行动点 {worst.get('action_points')}")
    for item in quest_items(summary)[:2]:
        facts.append(f"{item.get('distance_m'):g} 米处是任务物品 {item.get('name')}")
    return facts[:5]


def tables_note(tables: dict | None) -> str:
    """One line for the panel: which tables this round actually read."""
    if not isinstance(tables, dict):
        return ""
    read = [name for name, present in ((STATUS_TABLE, tables.get("status")),
                                       (QUEST_TABLE, tables.get("quest"))) if present]
    missing = [name for name, present in ((STATUS_TABLE, tables.get("status")),
                                          (QUEST_TABLE, tables.get("quest"))) if not present]
    if not missing:
        return "规则读到了状态表与任务关联表。"
    if read:
        return f"规则只读到 {'、'.join(read)}；{'、'.join(missing)} 没找到，相关规则这一轮不发言。"
    return "规则表都没找到，这一轮只有队伍状态与附近物品的规则。"


def main(argv=None) -> int:
    import argparse

    import advice_state

    parser = argparse.ArgumentParser(description="Print the rule advice for the newest save.")
    parser.add_argument("--save", type=Path, help="path to a .lsv save (default: newest)")
    parser.add_argument("--radius", type=float, default=advice_state.NEARBY_NPC_RADIUS_M)
    parser.add_argument("--demo-decay", action="store_true",
                        help="pretend the first party member carries the decay status")
    args = parser.parse_args(argv)

    summary = advice_state.build(save=args.save, radius=args.radius)
    if args.demo_decay and summary.get("party"):
        summary["party"][0].setdefault("statuses", []).append({"id": "PERMANENT_DECAY", "name": "腐烂"})
    tables = load_tables()
    print(f"save: {(summary.get('save') or {}).get('file')}")
    print(f"tables: status={'ok' if tables.get('status') else 'missing'} "
          f"quest={'ok' if tables.get('quest') else 'missing'}")
    print(f"fingerprint: {summary.get('fingerprint', '')[:12]}")
    items = advice(summary, tables)
    print(f"knowledge: {knowledge(summary, tables)}")
    for item in items:
        print(f"[{item['level']:4}] ({item['source']}) {item['title']} — {item['text']}")
        for line in item["basis"]:
            print(f"        · {line}")
    print(f"\n{len(items)} advice items, no model called")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
