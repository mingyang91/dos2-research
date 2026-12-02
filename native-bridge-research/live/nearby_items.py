#!/usr/bin/env python3
"""Publish the items lying around the host character, nearest first, high value marked.

The observer's nearby mechanism is built for characters: a candidate pool of
GUIDs, `GetDistanceTo` probes, and a frame read out of character fields. Items
need none of that frame machinery -- a distance is the whole fact -- so this
publisher does not touch the native library at all. It reads the newest local
save for the items that sit in the world, ranks them by the distance implied by
their saved coordinates, sends the nearest handful through the already-allowed
`GetDistanceTo` query, and writes one JSON file for the page to read.

What it knows, and where from:

  * which items are in the world -- an item serializes a `Level` name only when
    it sits in a level; a carried item serializes an empty `Level` and can keep a
    stale non-zero `Translate`, so the level name is the mark that is used. Items
    with no `Parent` are loose on the ground; an item whose `Parent` is the
    inventory of one of those loose containers is listed under that container.
  * how valuable an item is -- `item-values.json`, built offline from the
    installed Stats files and from `quest-items.json` (the quest shortlist by
    quest context), keyed by Stats id and (as a fallback) by template GUID.
    The quest mark travels as its own `quest_item` field, so the panel does not
    depend on a name prefix to recognise a quest item.
  * how far away it is -- the game's own `GetDistanceTo(host, item)` when the
    game answers, otherwise the saved coordinates.

The candidate pool comes from a save, so it can lag by up to one save interval:
an item dropped after the last save is not listed, and an item picked up since
the last save stays listed until the next save (the distance query then fails for
it, which is recorded rather than hidden). Nothing here writes the save, the game
files, game memory, or observer memory beyond the existing read RPC.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

BASE = Path.home() / "Documents/DOS2-Research/native-bridge-research"
LIVE = BASE / "live"
sys.path.insert(0, str(LIVE))

import controller  # noqa: E402
import level_items  # noqa: E402
import recipe_index  # noqa: E402
import nearby_keeper  # noqa: E402

STATUS_FILE = BASE / "state/nearby-items.json"
LOG_FILE = BASE / "state/nearby-items.log"
VALUE_CATALOG = LIVE / "item-values.json"
NAME_MAP = LIVE / "game-names.json"
DISTANCE_QUERY = "GetDistanceTo"
READ_GROUP = 32

# The one place the default "worth walking over to pick up" set is defined. It is
# the union the offline catalog recommends: items the user named, quest items from
# the quest shortlist (S2, with the naming rule as fallback), unique gear, and
# precious clutter. Every other tier still travels with the item as `tiers`, so
# the page can widen or narrow this without new plumbing.
HIGH_VALUE_TIERS = (
    "S1-named-collectibles",
    "S2-quest-and-puzzle",
    "S4-unique-gear",
    "S5-precious",
)
TIER_SHORT_LABELS = {
    "S1-named-collectibles": "点名类别",
    "S2-quest-and-puzzle": "关键道具",
    "S3-script-granted": "剧情发放",
    "S4-unique-gear": "唯一装备",
    "S5-precious": "贵重",
    "S6-value-1000": "售价 ≥1000",
    "S7-value-500": "售价 500-999",
    "S8-value-300": "售价 300-499",
    "S9-value-100": "售价 100-299",
    "S10-ingredient": "合成材料",
}
# Gatherables are not a value tier.  A herb is worth a few coins; what makes it
# worth walking over is that it can be picked at all.  So they travel as their
# own field (`gatherable` / `gather_kind`) and get their own display policy
# instead of being folded into the gold-highlighted tiers.
GATHER_LABELS = {"herb": "药材", "mushroom": "蘑菇", "fish": "鱼"}
TYPE_LABELS = {
    "Object": "物品",
    "Armor": "护甲",
    "Weapon": "武器",
    "Shield": "盾牌",
    "Potion": "药剂",
}
RADIUS_METERS = 30.0
# Display caps: a chest of trader wares must not bury the rest of the panel, but
# a valuable item is never the one dropped.
ITEMS_PER_UNIT = 4
ITEMS_TOTAL_LIMIT = 30
# Gatherables get their own room on top of those caps, because they are cheap:
# four empty bottles in a chest would otherwise push a 12-gold herb off the
# list.  Two extra rows per unit, three extra units, and at most ten extra rows
# beyond the total cap keep a swamp full of mushrooms from flooding the page.
GATHERABLE_EXTRA_PER_UNIT = 2
GATHERABLE_EXTRA_UNITS = 3
GATHERABLE_OVERFLOW_LIMIT = 10
# How deep a chest inside a chest is followed.
#
# The corpse pool is no longer limited to characters the save still places on
# this level.  A dead body keeps its `Translate` but loses its `Level`: in the
# 2026-11-28 session 54 of the 58 characters the running game called dead had
# `Level: null`, so a level filter threw away almost every real corpse before it
# was ever asked whether it was dead.
#
# Nor is the pool measured any more.  The live frame already asks
# `GetDistanceTo` and `CharacterIsDead` for every character it holds -- the 16
# slots carry host, party, the scan's nearby finds and characters the event
# stream mentioned -- so a round reads that list and asks about only the few
# saved bodies it did not cover.  Before 2026-11-28 the round measured all ~200
# characters itself, which was most of its five seconds.
CONTAINER_DEPTH_LIMIT = 3
CORPSE_CANDIDATE_LIMIT = 512
# The component pool lists every character the engine holds, which is how bodies
# killed after the last save become visible.  It is only consulted for GUIDs the
# save does not describe and the live frame does not already cover, so the cap
# keeps one bad read from turning into thousands of distance queries.
POOL_CANDIDATE_LIMIT = 512
# Kept for callers that ask about a saved body in bulk; a round uses
# `CORPSE_ASK_LIMIT` and gets distance and death from one batch.
CORPSE_DEATH_LIMIT = 64
# How many saved bodies near the top of the ranking are asked about at all.  One
# question costs two reads (distance and death), so this is one read batch.
CORPSE_ASK_LIMIT = 12
# A fitted live position is trusted while its own RMS residual stays under this.
# Three metres of error would move a row across the radius edge, one will not.
POSITION_TRUST_METERS = 1.0
# Level objects this far beyond the radius are still checked, because the fit has
# a small residual and an object at the edge should not flicker in and out.
LEVEL_VERIFY_MARGIN = 5.0
# How many in-radius level objects one round checks, nearest first.
LEVEL_VERIFY_LIMIT = 40
# How many never-seen level objects one round names -- the only round that has to
# ask what an object is, and only for objects it is about to show.
LEVEL_NEW_PROBE_LIMIT = 12
# How long a level object the game has no answer for stays out of the list.
LEVEL_MISSING_TTL = 120.0
# The status frame already measures the characters next to the host, inside the
# budget the party list pays for.  Its answer is used while it is this fresh.
FRAME_MAX_AGE_MS = 5000
DEATH_QUERY = "CharacterIsDead"
CONTAINER_QUERY = "ItemIsContainer"
STAT_QUERY = "GetStatString"
# The level file lists what was placed, not what survived.  Candidates come from
# the level's own coordinates, which drift from the live ones as the player
# walks, so the coarse radius is generous; a fitted live position then narrows it.
LEVEL_COARSE_MARGIN = 20.0
# How often a round publishes by default.  A round reads only the objects it is
# about to show and the characters the live frame already measured, so the gap is
# a choice about freshness, not about cost.  The floor keeps a mistyped flag from
# turning the loop into a busy spin.
DEFAULT_INTERVAL = 5.0
MIN_INTERVAL = 1.0
# A refused read (another reader holds the observer) is retried sooner than the
# next scheduled round; see `main`.
RETRY_DELAY = 1.0

# Scenery is stored as items too: shrines, doors, stairs, traps and the props a
# level dresses itself with all have an ItemFactory record and a position. None of
# it can be picked up, none of it moves, and in a town it would sit at the top of
# a distance-sorted list. The families are split by why they are not loot, so the
# report can say how many rows each reason removed instead of one opaque number.
#
# A prefix is only listed here when nothing in that family can be taken. Families
# that mix loot and dressing stay out: `Gen_Book` is a readable book on a shelf,
# `Gen_Glass` and `Gen_Metal` are the loose props of a crate, `Gen_Corpse_*` are
# bodies you can open. Those keep their place in the list.
SCENERY_FAMILIES = {
    # Traps and the machinery that fires them. The live panel started with eight
    # "尖刺陷阱" rows at one to fifteen metres, because a sprung trap is written to
    # the save like any other world item.
    "trap": (
        "TRAP_",
        "Gen_Trap",
        "Gen_SpawnHole",
        "Gen_Ballista",
        "Gen_MagicWall",
    ),
    # Doors, stairs, walls and the furniture built out of stone, wood or metal.
    "structure": (
        "Gen_WaypointShrine",
        "Gen_Door",
        "Gen_Wood",
        "Gen_Stairs",
        "Gen_Stone",
        "Gen_MetalGrate",
        "Gen_TombLid",
        "Gen_TombStone",
        "Gen_Weightless",
        "Gen_Crystall",
        "Gen_Container_Indestructible",
    ),
    # Things whose only job is to be looked at: lights, rugs, paintings, farm
    # props, town furniture.
    #
    # `LTS_` is left out although every row in it looks like a lamp: the catalog
    # files `LTS_Campfire_A` under InventoryTab=Ingredient, so a campfire could be
    # something a player carries. A row that turns out to be scenery only ranks
    # last; a pickable item filtered away is a bug, and the two are not equally
    # bad.
    "decoration": (
        "Gen_Fountain",
        "Gen_Painting",
        "Gen_FireOnly",
        "Gen_LightSource",
        "Gen_HeavyMetalLightSource",
        "Gen_Cloth",
        "Gen_Tub",
        "Gen_CharCreationMirror",
        "FARM_",
        "Hum_",
    ),
}
SCENERY_STATS_PREFIXES = tuple(
    prefix for family in SCENERY_FAMILIES.values() for prefix in family)
UNIDENTIFIED_NAME = "未识别的物品"

# Ranking. The user asked for value, rarity and craftability, in that order, with
# quest items first. A single number per row keeps the page from sorting a second
# time: the payload ships the order and the sentence behind it.
#
#   任务道具（S2）                       +1000
#   价值分档 ≥1000 / ≥500 / ≥300 / ≥100 / ≥1   +200 / +160 / +120 / +80 / +40
#   稀有（Unique=1 或 ObjectCategory=Precious）    +25
#   可合成（recipe_index 两个方向任一命中）        +20
#   可采集                                +10
#
# The rare and craftable bonuses are smaller than one value band on purpose: a
# 100-gold unique ring should beat another 100-gold ring, not a 500-gold potion.
# The quality multiplier (Common…Legendary) is rolled at spawn and never written
# to the save as a field; its effect is already inside `Value`, so the price is
# the honest stand-in for it. Distance is the last tiebreak.
RANK_QUEST = 1000
RANK_VALUE_BANDS = ((1000, 200), (500, 160), (300, 120), (100, 80), (1, 40))
RANK_RARE = 25
RANK_CRAFTABLE = 20
RANK_GATHERABLE = 10
RANK_NOTE = ("按价值、稀有程度与可合成属性排序：任务道具最前，其次按基础售价分档，"
             "同档里唯一装备与贵重器皿优先，再次是可合成（配方两方向任一命中）、可采集，"
             "最后按距离。")


def stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def log(message: str) -> None:
    line = f"{stamp()} {message}"
    if sys.stdout.isatty():
        print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def write_status(payload: dict, path: Path | None = None) -> None:
    final = Path(path) if path is not None else STATUS_FILE
    temp = final.with_name(final.name + ".tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, final)
    except OSError as error:  # pragma: no cover - a full disk is not a test
        log(f"status write failed ({error})")


# --------------------------------------------------------------------------- #
# Value and name lookups
# --------------------------------------------------------------------------- #

def load_value_catalog(path: Path | None = None) -> dict:
    """Index the offline value catalog by Stats id, with a template fallback.

    The file is 3.8 MB of per-item detail; only the fields the panel shows are
    kept, so the index stays small enough to hold for the life of the process.
    """
    source = Path(path) if path is not None else VALUE_CATALOG
    document = json.loads(source.read_text(encoding="utf-8"))
    items: dict[str, dict] = {}
    for row in document.get("items") or []:
        if not isinstance(row, dict):
            continue
        stats_id = row.get("stats_id")
        if not isinstance(stats_id, str) or not stats_id:
            continue
        tiers = [tier for tier in row.get("tiers") or [] if isinstance(tier, str)]
        defense = row.get("defense") if isinstance(row.get("defense"), dict) else {}
        items[stats_id] = {
            "stats_id": stats_id,
            "name_zh": row.get("name_zh") if isinstance(row.get("name_zh"), str) else None,
            "name_en": row.get("name_en") if isinstance(row.get("name_en"), str) else None,
            "name_kind": row.get("name_kind") if isinstance(row.get("name_kind"), str) else None,
            "type": row.get("type") if isinstance(row.get("type"), str) else None,
            "value": row.get("value") if isinstance(row.get("value"), (int, float)) else None,
            # The armour a piece is worth before the engine's per-instance level
            # correction.  The catalogue cannot compute that correction (round 14:
            # no level curve in the installed resources, no instance value in the
            # save), so callers must present these numbers as base values.
            "armor": defense.get("armor") if isinstance(defense.get("armor"), (int, float)) else None,
            "magic_armor": defense.get("magic_armor") if isinstance(defense.get("magic_armor"), (int, float)) else None,
            "min_level": row.get("min_level") if isinstance(row.get("min_level"), (int, float)) else None,
            "inventory_tab": row.get("inventory_tab"),
            "object_category": row.get("object_category"),
            "unique": row.get("unique") is True,
            "quest_item": row.get("quest_item") is True,
            "quest_item_source": (
                row.get("quest_item_source")
                if isinstance(row.get("quest_item_source"), str) else None
            ),
            "gatherable": row.get("gatherable") is True,
            "gather_kind": (
                row.get("gather_kind")
                if isinstance(row.get("gather_kind"), str) else None
            ),
            "tiers": tiers,
        }
    template_index = {
        str(key).lower(): value
        for key, value in (document.get("template_index") or {}).items()
        if isinstance(value, str)
    }
    return {"items": items, "template_index": template_index,
            "game_version": document.get("game_version")}


def load_name_map(path: Path | None = None) -> dict:
    """The reader's own name map, used where the value catalog has no name."""
    source = Path(path) if path is not None else NAME_MAP
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"items": {}, "item_stats": {}, "item_templates": {}}
    return {
        "items": document.get("items") or {},
        "item_stats": document.get("item_stats") or {},
        "item_templates": document.get("item_templates") or {},
    }


def value_row(catalog: dict, stats_id: str | None, template_id: str | None) -> dict | None:
    """Stats id first; a template GUID only when it maps back to a known Stats id."""
    items = catalog.get("items") or {}
    if isinstance(stats_id, str) and stats_id in items:
        return items[stats_id]
    if isinstance(template_id, str):
        mapped = (catalog.get("template_index") or {}).get(template_id.lower())
        if isinstance(mapped, str) and mapped in items:
            return items[mapped]
    return None


def item_name(row: dict | None, names: dict, *, stats_id: str | None,
              template_id: str | None, guid: str | None) -> tuple[str, str]:
    """Best available name, and whether it is a real name or only a type label."""
    if row is not None:
        name = row.get("name_zh")
        kind = row.get("name_kind") or ""
        if isinstance(name, str) and name and kind != "type":
            return name, "localized"
    if isinstance(guid, str):
        name = (names.get("items") or {}).get(guid)
        if isinstance(name, str) and name:
            return name, "localized"
    if isinstance(stats_id, str):
        name = (names.get("item_stats") or {}).get(stats_id)
        if isinstance(name, str) and name:
            return name, "localized"
    if isinstance(template_id, str):
        name = (names.get("item_templates") or {}).get(template_id.lower())
        if isinstance(name, str) and name:
            return name, "localized"
    label = TYPE_LABELS.get((row or {}).get("type") or "", "")
    level = (row or {}).get("min_level")
    if label and isinstance(level, (int, float)) and level > 0:
        return f"{label} · {int(level)} 级", "type"
    if label:
        return label, "type"
    return UNIDENTIFIED_NAME, "unknown"


def scenery_family(stats_id: str | None) -> str | None:
    """Why this Stats id is not loot: trap, structure, decoration, or None.

    The first matching family wins, so a prefix that could sit in two lists is
    counted once.
    """
    if not isinstance(stats_id, str) or not stats_id:
        return None
    for family, prefixes in SCENERY_FAMILIES.items():
        if stats_id.startswith(prefixes):
            return family
    return None


def is_scenery(stats_id: str | None) -> bool:
    """Known non-loot families, by Stats id prefix."""
    return scenery_family(stats_id) is not None


def tiers_of(row: dict | None) -> tuple[list[str], list[str]]:
    """All tier ids the item falls in, and the ones that make it worth the walk.

    The quest shortlist writes a `quest_item` field next to the tiers, so a quest
    item is recognised by what the quest context says, not only by its name. A
    catalog built before that field existed still works: its S2 tier is already
    in the list. The tier is never added twice.
    """
    if row is None:
        return [], []
    tiers = list(row.get("tiers") or [])
    if row.get("quest_item") is True and "S2-quest-and-puzzle" not in tiers:
        tiers.append("S2-quest-and-puzzle")
    high = [tier for tier in tiers if tier in HIGH_VALUE_TIERS]
    return tiers, high


def tier_label(high: list[str]) -> str:
    for tier in HIGH_VALUE_TIERS:
        if tier in high:
            return TIER_SHORT_LABELS.get(tier, tier)
    return ""


def gather_of(row: dict | None) -> tuple[bool, str | None, str]:
    """(gatherable, kind, Chinese label) from a catalog row.

    A catalog built before this field existed simply answers False, so an old
    item-values.json keeps working instead of raising.
    """
    if not isinstance(row, dict) or row.get("gatherable") is not True:
        return False, None, ""
    kind = row.get("gather_kind")
    if isinstance(kind, str) and kind in GATHER_LABELS:
        return True, kind, GATHER_LABELS[kind]
    return True, None, "采集物"


# --------------------------------------------------------------------------- #
# Candidate pool from the save
# --------------------------------------------------------------------------- #

def distance_between(first, second) -> float | None:
    if not isinstance(first, (list, tuple)) or not isinstance(second, (list, tuple)):
        return None
    if len(first) != 3 or len(second) != 3:
        return None
    try:
        return math.sqrt(sum((float(a) - float(b)) ** 2 for a, b in zip(first, second)))
    except (TypeError, ValueError):
        return None


def items_by_guid(catalog: dict) -> dict[str, dict]:
    """Every item record the save holds, by lower-case GUID.

    The same list feeds the world-item pool, and it also holds the items inside
    inventories.  A GUID read from the running game can therefore be matched
    back to its saved Stats id, template and attributes without a second pass
    over the save.
    """
    rows = (catalog.get("candidates") or {}).get("world_item_metadata_candidates") or []
    return {str(row.get("guid")).lower(): row for row in rows if row.get("guid")}


def inventory_links(catalog: dict) -> dict:
    """Handle-level links between inventories, their owners and the items they hold.

    The save stores an item's `Parent` as an inventory handle and an inventory's
    own `Parent` as its owner's handle, so a chest's contents and a corpse's
    equipment are both reachable once these two maps exist.
    """
    candidates = catalog.get("candidates") or {}
    rows = candidates.get("world_item_metadata_candidates") or []
    parents = candidates.get("inventory_parent_by_handle") or {}
    items_by_inventory: dict[str, list[dict]] = {}
    for row in rows:
        parent = (row.get("attributes") or {}).get("Parent")
        if parent in (None, 0, ""):
            continue
        items_by_inventory.setdefault(str(parent), []).append(row)
    inventory_by_owner: dict[str, list[str]] = {}
    for inventory, owner in parents.items():
        inventory_by_owner.setdefault(str(owner), []).append(str(inventory))
    return {"items_by_inventory": items_by_inventory, "inventory_by_owner": inventory_by_owner}


def walk_inventory(inventories, links: dict, *, depth_limit: int = CONTAINER_DEPTH_LIMIT):
    """Every item reachable from these inventories, following nested containers.

    A bag inside a chest is itself an item of the chest and owns a further
    inventory; the walk follows it so a backpack's contents are not invisible.
    Returns the items with their nesting depth and how many nested containers
    were left unopened because the depth limit was reached.
    """
    found: list[dict] = []
    seen: set[str] = set()
    queue = [(str(inventory), 0) for inventory in inventories]
    unopened = 0
    while queue:
        inventory, depth = queue.pop(0)
        if inventory in seen:
            continue
        seen.add(inventory)
        for row in links["items_by_inventory"].get(inventory, []):
            found.append({"row": row, "depth": depth})
            inner = row.get("inventory_of_this_item")
            if inner in (None, 0, ""):
                continue
            if depth + 1 < depth_limit:
                queue.append((str(inner), depth + 1))
            else:
                unopened += 1
    return found, unopened


def save_units(catalog: dict, host_level: str | None) -> tuple[list[dict], dict]:
    """What the save says is around, as units that own a position.

    Three kinds: `ground` (a loose item), `container` (a chest, crate or bag
    lying in the level, holding items) and `corpse` (a non-party character with
    items in its inventory). The last is a candidate only: whether it is dead is
    a runtime fact, not a save field.
    """
    candidates = catalog.get("candidates") or {}
    rows = candidates.get("world_item_metadata_candidates") or []
    characters = candidates.get("non_party_character_candidates_for_death_queries") or []
    links = inventory_links(catalog)
    counts = {"items_on_level": 0, "loose": 0, "containers": 0, "container_items": 0,
              "characters_total": 0, "characters_on_level": 0,
              "characters_without_level": 0, "characters_with_items": 0,
              "unopened_containers": 0}
    units: list[dict] = []
    for row in rows:
        attributes = row.get("attributes") or {}
        if attributes.get("Parent") not in (None, 0, ""):
            continue
        if not row.get("level") or row.get("level") != host_level:
            continue
        inventory = row.get("inventory_of_this_item")
        if inventory in (None, 0, ""):
            units.append({"kind": "ground", "row": row, "items": []})
            counts["loose"] += 1
            continue
        items, unopened = walk_inventory([inventory], links)
        units.append({"kind": "container", "row": row, "items": items})
        counts["containers"] += 1
        counts["container_items"] += len(items)
        counts["unopened_containers"] += unopened
    counts["items_on_level"] = counts["loose"] + counts["containers"]
    for character in characters:
        handle = character.get("handle")
        if not handle or not character.get("translate"):
            continue
        counts["characters_total"] += 1
        if character.get("level") == host_level:
            counts["characters_on_level"] += 1
        elif not character.get("level"):
            # A body keeps its position and loses its level, so an empty
            # `Level` is what most corpses look like in the save.  Whether the
            # body is on the host's level is the game's own distance answer, not
            # a save field; it is decided in `apply_once`.
            counts["characters_without_level"] += 1
        items, unopened = walk_inventory(links["inventory_by_owner"].get(str(handle), []), links)
        if items:
            counts["characters_with_items"] += 1
            counts["unopened_containers"] += unopened
        # Every non-party character with a position is a candidate now, empty or
        # not: the save's inventory is only the fallback, the running game's
        # inventory is what gets listed.
        units.append({"kind": "corpse", "row": character, "items": items})
    return units, counts


def prepare_item(entry: dict, catalog: dict, names: dict) -> dict | None:
    """One item inside a container or on a corpse, as the page needs it."""
    row = entry["row"]
    attributes = row.get("attributes") or {}
    value = value_row(catalog, row.get("stats_id"), row.get("template_id"))
    stats_id = row.get("stats_id") or (value or {}).get("stats_id")
    if is_scenery(stats_id):
        return None
    name, name_kind = item_name(value, names, stats_id=stats_id,
                                template_id=row.get("template_id"), guid=row.get("guid"))
    tiers, high = tiers_of(value)
    gatherable, gather_kind, gather_label = gather_of(value)
    return {
        "guid": row.get("guid"),
        "stats_id": stats_id,
        "template_id": row.get("template_id"),
        "name": name,
        "name_kind": name_kind,
        "type": (value or {}).get("type"),
        "value": (value or {}).get("value"),
        "min_level": (value or {}).get("min_level"),
        "tiers": tiers,
        "high_value": bool(high),
        "tier_label": tier_label(high),
        # Rarity is not a per-instance field in the save (the quality multiplier is
        # rolled at spawn), so the two facts that survive are carried here: the
        # `Unique` flag and the item's own category.
        "unique": (value or {}).get("unique") is True,
        "object_category": (value or {}).get("object_category"),
        "gatherable": gatherable,
        "gather_kind": gather_kind,
        "gather_label": gather_label,
        "amount": attributes.get("Amount"),
        "container": attributes.get("Inventory") not in (None, 0, ""),
        "depth": entry["depth"],
    }


def merge_duplicates(items: list[dict]) -> list[dict]:
    """One row per kind of thing, with the count, so a stack does not eat the cap.

    A body carrying three identical eyepatches and a grenade is one useful row
    plus one, not four; unidentified items are keyed by GUID and never merged.
    """
    merged: dict[tuple, dict] = {}
    for item in items:
        key = (item["stats_id"], item["name"]) if item["stats_id"] else ("guid", item["guid"])
        current = merged.get(key)
        if current is None:
            merged[key] = {**item, "instances": 1}
            continue
        current["instances"] += 1
        amounts = [value for value in (current["amount"], item["amount"])
                   if isinstance(value, int) and not isinstance(value, bool)]
        if len(amounts) == 2:
            current["amount"] = amounts[0] + amounts[1]
        else:
            current["amount"] = None
    for item in merged.values():
        if item["amount"] is None and item["instances"] > 1:
            item["amount"] = item["instances"]
    return list(merged.values())


def prepare_unit(unit: dict, catalog: dict, names: dict) -> dict:
    """A unit with its own name/value plus the items it holds, capped for display."""
    row = unit["row"]
    kind = unit["kind"]
    if kind == "corpse":
        own = {"name": "尸体", "name_kind": "type", "stats_id": None, "tiers": [],
               "tier_label": "", "value": None, "min_level": None, "high_value": False,
               "unique": False, "object_category": None,
               "gatherable": False, "gather_kind": None, "gather_label": ""}
    else:
        value = value_row(catalog, row.get("stats_id"), row.get("template_id"))
        stats_id = row.get("stats_id") or (value or {}).get("stats_id")
        name, name_kind = item_name(value, names, stats_id=stats_id,
                                    template_id=row.get("template_id"), guid=row.get("guid"))
        tiers, high = tiers_of(value)
        gatherable, gather_kind, gather_label = gather_of(value)
        own = {"name": name, "name_kind": name_kind, "stats_id": stats_id, "tiers": tiers,
               "tier_label": tier_label(high), "value": (value or {}).get("value"),
               "min_level": (value or {}).get("min_level"), "high_value": bool(high),
               "unique": (value or {}).get("unique") is True,
               "object_category": (value or {}).get("object_category"),
               "gatherable": gatherable, "gather_kind": gather_kind,
               "gather_label": gather_label}
    prepared = prepare_items(unit["items"], catalog, names)
    return {
        "kind": kind,
        "guid": row.get("guid"),
        "handle": row.get("handle"),
        "level": row.get("level"),
        "translate": row.get("translate"),
        "own": own,
        "container": kind == "container",
        "items": prepared,
        "item_total": len(prepared),
        "high_value": own["high_value"] or any(item["high_value"] for item in prepared),
        "gatherable": own["gatherable"] or any(item["gatherable"] for item in prepared),
    }


def prepare_items(entries: list[dict], catalog: dict, names: dict) -> list[dict]:
    """The rows one unit shows, worth-taking first.

    High value first, then gatherables, then the most valuable, then the stack:
    a chest of 137 trader wares should still show what is worth taking, and an
    apple must not outrank the herb next to it.
    """
    prepared: list[dict] = []
    for entry in entries:
        item = prepare_item(entry, catalog, names)
        if item is not None:
            prepared.append(item)
    prepared = merge_duplicates(prepared)
    prepared.sort(key=lambda item: (not item["high_value"], not item["gatherable"],
                                    -(item["value"] or 0), str(item["name"]),
                                    str(item["guid"])))
    return prepared


def empty_skip_counts() -> dict:
    """The skip counters one round starts from, one per reason a row is left out."""
    return {"scenery": 0, **{family: 0 for family in SCENERY_FAMILIES},
            "unidentified": 0, "without_position": 0}


def note_skipped(scenery_counts: dict, stats_id: str | None) -> None:
    """Count one non-loot unit, both in total and under its own reason."""
    family = scenery_family(stats_id)
    if family is None:
        return
    scenery_counts["scenery"] = scenery_counts.get("scenery", 0) + 1
    scenery_counts[family] = scenery_counts.get(family, 0) + 1


def rank_units(units: list[dict], host_position, *, catalog: dict, names: dict) -> tuple[list[dict], dict]:
    """Units ranked by the distance implied by their saved positions."""
    prepared: list[dict] = []
    skipped = empty_skip_counts()
    for unit in units:
        save_distance = distance_between(host_position, unit["row"].get("translate"))
        if save_distance is None:
            skipped["without_position"] += 1
            continue
        entry = prepare_unit(unit, catalog, names)
        if unit["kind"] != "corpse":
            if is_scenery(entry["own"]["stats_id"]):
                note_skipped(skipped, entry["own"]["stats_id"])
                continue
            if entry["own"]["name_kind"] == "unknown" and unit["kind"] != "container":
                # Not a name, not a value, not a container: a level prop we
                # cannot describe. Counting it is more honest than listing
                # "物品" twenty times.
                skipped["unidentified"] += 1
                continue
        entry["save_distance"] = round(save_distance, 3)
        prepared.append(entry)
    prepared.sort(key=lambda entry: entry["save_distance"])
    return prepared, skipped


def select_units(prepared: list[dict], limit: int, extra_high_value: int = 3,
                 extra_gatherable: int = GATHERABLE_EXTRA_UNITS) -> tuple[list[dict], int]:
    """Nearest `limit` units plus the nearest few holding something interesting.

    The union keeps one interesting chest or corpse from being crowded out by
    ordinary clutter, which is the whole point of the feature.  Gatherables get
    the same treatment: a mushroom patch a few metres past the probe limit is
    still worth listing.
    """
    nearest = prepared[:limit]
    chosen = {entry["guid"]: entry for entry in nearest}
    added = 0
    for entry in [item for item in prepared if item["high_value"]][:extra_high_value]:
        if entry["guid"] not in chosen:
            chosen[entry["guid"]] = entry
            added += 1
    for entry in [item for item in prepared[limit:] if item.get("gatherable")][:extra_gatherable]:
        if entry["guid"] not in chosen:
            chosen[entry["guid"]] = entry
            added += 1
    return sorted(chosen.values(), key=lambda entry: entry["save_distance"]), added


def measure(info: dict, host: str, guids: list[str], tid: str, epoch: str) -> dict[str, float]:
    """Ask the game for the distance to each GUID; unusable answers are dropped."""
    distances: dict[str, float] = {}
    for start in range(0, len(guids), READ_GROUP):
        group = guids[start:start + READ_GROUP]
        reply = controller.observer_rpc(
            info, "read_batch", timeout=120,
            expected_tid=tid, expected_epoch=epoch, request_id=uuid.uuid4().hex,
            timeout_ms=60000,
            queries=[{"name": DISTANCE_QUERY, "inputs": [host, guid]} for guid in group])
        if reply.get("ok") is not True:
            raise RuntimeError(f"distance read failed: {reply.get('error') or reply}")
        results = reply.get("results")
        if not isinstance(results, list) or len(results) != len(group):
            raise RuntimeError("distance read returned a mismatched result count")
        for guid, row in zip(group, results):
            if (isinstance(row, dict) and row.get("name") == DISTANCE_QUERY
                    and row.get("valid") is True
                    and isinstance(row.get("value"), (int, float))
                    and not isinstance(row.get("value"), bool)
                    and math.isfinite(float(row["value"])) and float(row["value"]) >= 0):
                distances[guid] = float(row["value"])
    return distances


def host_from_save(party: list[dict]) -> tuple[str | None, str | None, list | None, str]:
    """Saved host GUID, level and position, for ranking while the game is offline."""
    for row in party:
        flags = row.get("saved_stats_flags") or {}
        if flags.get("IsPlayer") is True:
            return (row.get("guid"), row.get("saved_level"), row.get("saved_translate"),
                    "save CharacterFactory IsPlayer flag")
    if party:
        row = party[0]
        return (row.get("guid"), row.get("saved_level"), row.get("saved_translate"),
                "first saved party member (the save has no IsPlayer flag)")
    return None, None, None, "no party character in the save"


def check_dead(info: dict, guids: list[str], tid: str, epoch: str) -> set[str]:
    """Ask the game which candidates are dead; only an explicit 1 counts.

    The save has no death field we could confirm offline: every character record
    carries the same `LifeTime` (-1) and the status list holds no death status,
    while `Flags` is an undecoded bitfield. `CharacterIsDead` is in the read
    allowlist and has answered consistently in earlier sessions, so death is a
    runtime fact here rather than a guess from the save.
    """
    dead: set[str] = set()
    for start in range(0, len(guids), READ_GROUP):
        group = guids[start:start + READ_GROUP]
        reply = controller.observer_rpc(
            info, "read_batch", timeout=120,
            expected_tid=tid, expected_epoch=epoch, request_id=uuid.uuid4().hex,
            timeout_ms=60000,
            queries=[{"name": DEATH_QUERY, "inputs": [guid]} for guid in group])
        if reply.get("ok") is not True:
            raise RuntimeError(f"death read failed: {reply.get('error') or reply}")
        results = reply.get("results")
        if not isinstance(results, list) or len(results) != len(group):
            raise RuntimeError("death read returned a mismatched result count")
        for guid, row in zip(group, results):
            if (isinstance(row, dict) and row.get("name") == DEATH_QUERY
                    and row.get("valid") is True and row.get("value") == 1):
                dead.add(guid)
    return dead


def estimate_position(references: list[tuple[list[float], float]], start,
                      *, iterations: int = 40) -> tuple[list[float] | None, float | None]:
    """Least-squares position from known coordinates and the game's distances.

    The save's player position is where the player stood when the save was
    written; the game's distances are now.  Three or more known objects with a
    measured distance pin the live position down, which is what the level's
    static coordinates need to be compared against.  Returns the position and
    the RMS residual in metres, or (None, None) when there is not enough data.
    """
    usable = [(list(map(float, position)), float(distance)) for position, distance in references
              if position and len(position) == 3 and distance is not None]
    if len(usable) < 3 or not start:
        return None, None
    point = [float(value) for value in start]
    for _ in range(iterations):
        matrix = [[0.0, 0.0, 0.0] for _ in range(3)]
        vector = [0.0, 0.0, 0.0]
        for position, distance in usable:
            delta = [point[axis] - position[axis] for axis in range(3)]
            length = math.sqrt(sum(value * value for value in delta)) or 1e-9
            jacobian = [value / length for value in delta]
            residual = length - distance
            for row in range(3):
                for column in range(3):
                    matrix[row][column] += jacobian[row] * jacobian[column]
                vector[row] -= jacobian[row] * residual
        step = _solve3(matrix, vector)
        if step is None:
            return None, None
        point = [point[axis] + step[axis] for axis in range(3)]
        if max(abs(value) for value in step) < 1e-4:
            break
    total = 0.0
    for position, distance in usable:
        length = math.sqrt(sum((point[axis] - position[axis]) ** 2 for axis in range(3)))
        total += (length - distance) ** 2
    return point, math.sqrt(total / len(usable))


def _solve3(matrix, vector):
    """Solve a 3x3 system; None when it is singular."""
    rows = [list(matrix[row]) + [vector[row]] for row in range(3)]
    for column in range(3):
        pivot = max(range(column, 3), key=lambda row: abs(rows[row][column]))
        if abs(rows[pivot][column]) < 1e-12:
            return None
        rows[column], rows[pivot] = rows[pivot], rows[column]
        divisor = rows[column][column]
        rows[column] = [value / divisor for value in rows[column]]
        for row in range(3):
            if row == column:
                continue
            factor = rows[row][column]
            rows[row] = [rows[row][index] - factor * rows[column][index] for index in range(4)]
    return [rows[0][3], rows[1][3], rows[2][3]]


def level_document(level: str, cache: dict | None = None) -> dict:
    """The level's placements, parsed once per process.

    `level_items.load_level` keeps a disk cache, but it still re-reads and
    re-parses the 7.9 MB JSON on every call -- about 50 ms at 36,000 objects, on
    every publish.  Holding the parsed document here takes that out of every
    round after the first, and the level file cannot change while the game runs.
    """
    if cache is None:
        return level_items.load_level(level)
    held = cache.get("level_documents")
    if not isinstance(held, dict):
        held = {}
        cache["level_documents"] = held
    document = held.get(level)
    if document is None:
        document = level_items.load_level(level)
        held[level] = document
    return document


def level_stats_index(cache: dict | None) -> dict:
    """What the game said each level object is, by GUID.

    A level object's Stats id never changes, so asking once per object for the
    life of the process is enough: from then on a round only has to know whether
    the object still exists, not what it is.  This is what halves the reads the
    level path used to send on every publish.
    """
    if cache is None:
        return {}
    held = cache.get("level_stats")
    if not isinstance(held, dict):
        held = {}
        cache["level_stats"] = held
    return held


def level_missing_index(cache: dict | None) -> dict:
    """When the game last had no answer for a level object (monotonic seconds)."""
    if cache is None:
        return {}
    held = cache.get("level_missing")
    if not isinstance(held, dict):
        held = {}
        cache["level_missing"] = held
    return held


def frame_characters(status: dict) -> tuple[list[dict], int | None]:
    """The characters the live frame has already measured, with its distances.

    The observer's rolling scan walks the candidate pool eight GUIDs a frame and
    keeps whoever is inside 30 m for a minute, and the party frame carries those
    characters with `GetDistanceTo`, `CharacterIsDead` and the Stats name already
    read -- inside the budget the page's party list pays for anyway.  Reading
    that list here is what lets a round skip a distance sweep over every
    character the save or the pool knows about.
    """
    if not isinstance(status, dict):
        return [], None
    age = status.get("characters_age_ms")
    if not isinstance(age, (int, float)) or isinstance(age, bool):
        age = None
    entries: list[dict] = []
    for row in status.get("characters") or []:
        if not isinstance(row, dict):
            continue
        guid = row.get("guid")
        distance = row.get("distance")
        if not isinstance(guid, str) or not guid:
            continue
        if not isinstance(distance, (int, float)) or isinstance(distance, bool):
            continue
        entries.append({"guid": guid, "distance": float(distance),
                        "dead": row.get("dead") is True,
                        "party": row.get("party") is True})
    return entries, (int(age) if age is not None else None)


def frame_is_usable(age: int | None, *, max_age_ms: int = FRAME_MAX_AGE_MS) -> bool:
    """Whether the frame's character list is recent enough to speak for the game."""
    return isinstance(age, int) and 0 <= age <= max_age_ms


def read_level_items(info: dict, host: str, level: str, position, radius: float,
                     known: set[str], tid: str, epoch: str,
                     *, catalog: dict | None = None, cache: dict | None = None) -> tuple[list[dict], dict]:
    """The level's own placements near the player, as units the panel can show.

    Coarse filter on the level's coordinates, then the game answers for the ones
    that matter: an object the game has no distance for is gone (picked up,
    destroyed, never spawned), and `GetStatString` names what is left.  Both are
    cached by GUID -- a level object never changes what it is, and one that has
    vanished stays vanished -- so a steady round only asks about the objects it
    is about to show instead of every candidate inside the coarse window.
    """
    counts = {"objects": 0, "pickable": 0, "candidates": 0, "missing": 0,
              "scenery": 0, "listed": 0, "outside": 0, "no_name": 0,
              "unverified": 0, "queried": 0,
              "coarse_radius": round(radius + LEVEL_COARSE_MARGIN, 1)}
    document = level_document(level, cache)
    objects = document.get("objects") or []
    counts["objects"] = len(objects)
    counts["pickable"] = int((document.get("counts") or {}).get("pickable") or 0)
    if not objects or position is None:
        return [], counts
    coarse = [row for row in level_items.near(objects, position, radius + LEVEL_COARSE_MARGIN)
              if str(row["guid"]).lower() not in known]
    counts["candidates"] = len(coarse)
    if not coarse:
        return [], counts
    stats_index = level_stats_index(cache)
    missing_index = level_missing_index(cache)
    now = time.monotonic()

    def known_stat(row) -> bool:
        return str(row["guid"]).lower() in stats_index

    def gone_for_now(row) -> bool:
        seen = missing_index.get(str(row["guid"]).lower())
        return isinstance(seen, (int, float)) and now - seen < LEVEL_MISSING_TTL

    inside = [row for row in coarse
              if row["coarse_distance"] <= radius + LEVEL_VERIFY_MARGIN and not gone_for_now(row)]
    inside.sort(key=lambda row: row["coarse_distance"])
    unseen = [row for row in coarse if not known_stat(row) and not gone_for_now(row)]
    unseen.sort(key=lambda row: row["coarse_distance"])
    probe = inside[:LEVEL_VERIFY_LIMIT]
    chosen = {str(row["guid"]).lower() for row in probe}
    probe = probe + [row for row in unseen
                     if str(row["guid"]).lower() not in chosen][:LEVEL_NEW_PROBE_LIMIT]
    counts["unverified"] = max(0, len(inside) - min(len(inside), LEVEL_VERIFY_LIMIT))
    counts["naming"] = sum(1 for row in probe if not known_stat(row))
    counts["queried"] = len(probe) + counts["naming"]
    if not probe:
        return [], counts
    guids = [row["guid"] for row in probe]
    distances, answers = probe_level_objects(info, host, guids, tid, epoch,
                                             stats_index=stats_index)
    for guid in guids:
        key = str(guid).lower()
        if guid in distances:
            missing_index.pop(key, None)
        elif key not in missing_index:
            missing_index[key] = now
    alive = [row for row in probe if row["guid"] in distances]
    counts["missing"] = len(probe) - len(alive)
    kept = []
    for row in alive:
        key = str(row["guid"]).lower()
        stats_id = stats_index.get(key) or answers.get(row["guid"])
        if stats_id is not None:
            stats_index[key] = stats_id
        if is_scenery(stats_id) or not stats_id:
            counts["scenery"] += 1
            family = scenery_family(stats_id)
            if family is not None:
                counts[f"scenery_{family}"] = counts.get(f"scenery_{family}", 0) + 1
            continue
        kept.append({**row, "stats_id": stats_id, "distance": distances[row["guid"]]})
    within = [row for row in kept if row["distance"] <= radius]
    counts["outside"] = len(kept) - len(within)
    counts["no_name"] = sum(1 for row in within if catalog is not None
                            and value_row(catalog, row["stats_id"], None) is None)
    containers = read_container_flags(info, [row["guid"] for row in within], tid, epoch) \
        if within else []
    units = []
    for row, is_container in zip(within, containers):
        units.append({"kind": "container" if is_container else "ground",
                      "level_row": row,
                      "row": {"guid": row["guid"], "handle": None,
                              "stats_id": row["stats_id"], "template_id": row.get("template"),
                              "level": level, "translate": row["position"], "attributes": {},
                              "inventory_of_this_item": None},
                      "items": [], "distance": round(row["distance"], 2),
                      "distance_source": "osiris", "save_distance": row["coarse_distance"]})
    counts["listed"] = len(units)
    return units, counts


def probe_level_objects(info: dict, host: str, guids: list[str], tid: str, epoch: str,
                        *, stats_index: dict | None = None) -> tuple[dict[str, float], dict[str, str]]:
    """Distance and Stats id for these level objects, in as few batches as fit.

    `GetStatString` is only sent for objects no earlier round has named, which is
    what keeps a steady publish to one read per object instead of two.
    """
    stats_index = stats_index if stats_index is not None else {}
    distances: dict[str, float] = {}
    stats: dict[str, str] = {}
    for start in range(0, len(guids), READ_GROUP):
        group = guids[start:start + READ_GROUP]
        queries = []
        plan: list[tuple[str, str]] = []
        for guid in group:
            queries.append({"name": DISTANCE_QUERY, "inputs": [host, guid]})
            plan.append((guid, "distance"))
            if str(guid).lower() not in stats_index:
                queries.append({"name": STAT_QUERY, "inputs": [guid]})
                plan.append((guid, "stats"))
        reply = controller.observer_rpc(
            info, "read_batch", timeout=120, expected_tid=tid, expected_epoch=epoch,
            request_id=uuid.uuid4().hex, timeout_ms=60000, queries=queries)
        if reply.get("ok") is not True:
            raise RuntimeError(f"level item read failed: {reply.get('error') or reply}")
        results = reply.get("results") or []
        for offset, (guid, kind) in enumerate(plan):
            row = results[offset] if offset < len(results) else {}
            if not isinstance(row, dict) or row.get("valid") is not True:
                continue
            value = row.get("value")
            if kind == "distance":
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    distances[guid] = float(value)
            elif isinstance(value, str) and value:
                stats[guid] = value
    return distances, stats


def corpse_answers(info: dict, host: str, guids: list[str], tid: str, epoch: str
                   ) -> dict[str, tuple[float | None, bool]]:
    """Distance and death for these saved bodies, two reads each in one batch.

    A body keeps its saved coordinate, so the ranking that chose it is still
    right; what the save cannot say is whether it is dead and how far it is now.
    Asking both in the same batch is the whole cost of the corpse path when the
    live frame has not already answered for the body.
    """
    answers: dict[str, tuple[float | None, bool]] = {}
    for start in range(0, len(guids), READ_GROUP):
        group = guids[start:start + READ_GROUP]
        queries = []
        for guid in group:
            queries.append({"name": DISTANCE_QUERY, "inputs": [host, guid]})
            queries.append({"name": DEATH_QUERY, "inputs": [guid]})
        reply = controller.observer_rpc(
            info, "read_batch", timeout=120, expected_tid=tid, expected_epoch=epoch,
            request_id=uuid.uuid4().hex, timeout_ms=60000, queries=queries)
        if reply.get("ok") is not True:
            raise RuntimeError(f"corpse read failed: {reply.get('error') or reply}")
        results = reply.get("results") or []
        for offset, guid in enumerate(group):
            distance_row = results[offset * 2] if offset * 2 < len(results) else {}
            death_row = results[offset * 2 + 1] if offset * 2 + 1 < len(results) else {}
            distance = None
            if (isinstance(distance_row, dict) and distance_row.get("valid") is True
                    and isinstance(distance_row.get("value"), (int, float))
                    and not isinstance(distance_row.get("value"), bool)):
                distance = float(distance_row["value"])
            dead = (isinstance(death_row, dict) and death_row.get("valid") is True
                    and death_row.get("value") == 1)
            answers[guid] = (distance, dead)
    return answers


def read_container_flags(info: dict, guids: list[str], tid: str, epoch: str) -> list[bool]:
    """Whether each item is itself a container, in one batched read."""
    flags: list[bool] = []
    for start in range(0, len(guids), READ_GROUP):
        group = guids[start:start + READ_GROUP]
        reply = controller.observer_rpc(
            info, "read_batch", timeout=120,
            expected_tid=tid, expected_epoch=epoch, request_id=uuid.uuid4().hex,
            timeout_ms=60000,
            queries=[{"name": CONTAINER_QUERY, "inputs": [guid]} for guid in group])
        if reply.get("ok") is not True:
            raise RuntimeError(f"container read failed: {reply.get('error') or reply}")
        results = reply.get("results")
        if not isinstance(results, list) or len(results) != len(group):
            raise RuntimeError("container read returned a mismatched result count")
        for row in results:
            flags.append(isinstance(row, dict) and row.get("valid") is True
                         and row.get("value") == 1)
    return flags


def runtime_inventory(info: dict, guid: str, tid: str, epoch: str,
                      *, depth_limit: int = CONTAINER_DEPTH_LIMIT):
    """The item ids the running game says are inside this object.

    A corpse's contents are a runtime fact: the save records one moment, and an
    item picked up or dropped since then only exists in the game's own state.
    The walk is the same one `controller.read_inventory` already uses -- the
    native inventory view, then `ItemIsContainer` to decide whether to descend --
    so nothing here depends on the save.  Returns the item entries with their
    nesting depth, and how many nested containers the depth limit left closed.
    """
    found: list[dict] = []
    seen: set[str] = set()
    queue = [(str(guid), 0)]
    unopened = 0
    while queue:
        holder, depth = queue.pop(0)
        if holder in seen:
            continue
        seen.add(holder)
        view = controller.observer_rpc(
            info, "inventory_view", guid=holder, expected_tid=tid, expected_epoch=epoch,
            request_id=uuid.uuid4().hex, timeout_ms=60000)
        data = view.get("data") if isinstance(view.get("data"), dict) else None
        if view.get("available") is not True or data is None:
            raise RuntimeError(
                f"inventory unavailable for {holder}: {view.get('error') or view.get('status')}")
        identifiers = data.get("item_ids")
        if not isinstance(identifiers, list):
            raise RuntimeError(f"inventory snapshot malformed for {holder}")
        identifiers = [value for value in identifiers if isinstance(value, str) and value]
        containers = read_container_flags(info, identifiers, tid, epoch)
        for identifier, is_container in zip(identifiers, containers):
            found.append({"guid": identifier, "depth": depth})
            if not is_container:
                continue
            if depth + 1 < depth_limit:
                queue.append((identifier, depth + 1))
            else:
                unopened += 1
    return found, unopened


def stat_strings(info: dict, guids: list[str], tid: str, epoch: str) -> dict[str, str]:
    """The Stats id the game gives for each object it can answer for."""
    names: dict[str, str] = {}
    for start in range(0, len(guids), READ_GROUP):
        group = guids[start:start + READ_GROUP]
        reply = controller.observer_rpc(
            info, "read_batch", timeout=120,
            expected_tid=tid, expected_epoch=epoch, request_id=uuid.uuid4().hex,
            timeout_ms=60000,
            queries=[{"name": STAT_QUERY, "inputs": [guid]} for guid in group])
        if reply.get("ok") is not True:
            raise RuntimeError(f"stat read failed: {reply.get('error') or reply}")
        results = reply.get("results")
        if not isinstance(results, list) or len(results) != len(group):
            raise RuntimeError("stat read returned a mismatched result count")
        for guid, row in zip(group, results):
            if isinstance(row, dict) and row.get("valid") is True:
                value = row.get("value")
                if isinstance(value, str) and value:
                    names[guid] = value
    return names


def runtime_entries(info: dict, guid: str, tid: str, epoch: str,
                    index: dict[str, dict]) -> tuple[list[dict], int]:
    """A corpse's items from the running game, with saved metadata where there is any.

    A GUID the save also holds keeps its Stats id, template and attributes, so
    the value catalog and the name map keep working.  One the save has never
    seen is named by `GetStatString` when the game answers; when it does not, the
    row is left as an unidentified item rather than dropped.
    """
    held, unopened = runtime_inventory(info, guid, tid, epoch)
    entries: list[dict] = []
    unknown: list[str] = []
    for item in held:
        row = index.get(item["guid"].lower())
        if row is None:
            unknown.append(item["guid"])
            continue
        entries.append({"row": row, "depth": item["depth"]})
    if unknown:
        answers = stat_strings(info, unknown, tid, epoch)
        for identifier in unknown:
            entries.append({"row": {"guid": identifier,
                                     "stats_id": answers.get(identifier) or None,
                                     "template_id": None,
                                     "level": None,
                                     "attributes": {},
                                     "inventory_of_this_item": None},
                            "depth": 0})
    return entries, unopened


def character_pool(info: dict, host: str, tid: str, epoch: str) -> tuple[list[str], dict]:
    """Character GUIDs from the engine's component pool, plus how the read went.

    This is the source that does not depend on the save or on a scripted GUID:
    everything the engine holds in memory comes back, living or dead.  When the
    loaded library predates the command, or the read refuses (stale epoch,
    unreadable world, unstable pool), the list is empty and the report says why;
    the caller then keeps using the save and script pools.
    """
    report: dict = {"status": "unavailable"}
    if not host:
        report["error"] = "no host guid"
        return [], report
    try:
        # The pool read is dispatched like a read batch and the native side asks
        # for a non-empty query list before it looks at `guid`; the list is parsed
        # and then ignored for this command, so one harmless probe fills it.
        reply = controller.observer_rpc(info, "character_pool", timeout=10,
                                        guid=host, expected_tid=str(tid),
                                        expected_epoch=str(epoch),
                                        request_id=uuid.uuid4().hex,
                                        queries=[{"name": "ObjectExists", "inputs": [host]}])
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        report["error"] = f"{type(error).__name__}: {error}"
        return [], report
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        report["error"] = str((reply or {}).get("error") or "rejected")
        return [], report
    data = reply.get("data") or {}
    guids: list[str] = []
    for value in data.get("guids") or []:
        if isinstance(value, str) and value and value not in guids:
            guids.append(value)
    report.update({
        "status": reply.get("status"),
        "available": bool(reply.get("available")),
        "pool_index": data.get("pool_index"),
        "components": data.get("components"),
        "component_capacity": data.get("component_capacity"),
        "stable_passes": data.get("stable_passes"),
        "duration_ms": data.get("duration_ms"),
        "guid_count": len(guids),
    })
    return guids, report


def pool_corpse_entry(guid: str, catalog: dict, names: dict) -> dict:
    """A corpse row for a body that exists only in the pool, not in the save."""
    entry = prepare_unit({"row": {"guid": guid}, "kind": "corpse", "items": []},
                         catalog, names)
    entry["save_distance"] = None
    entry["unit_source"] = "pool"
    return entry


def lootable_corpses(candidates: list[dict], dead: set[str],
                     measured: dict[str, float]) -> list[dict]:
    """A corpse is loot only when the game says it is dead and it can be measured.

    Both halves matter: `CharacterIsDead` also answers 1 for character records
    whose body is not in the game at all, and those have no distance.  It is the
    game's distance, not the save's `Level`, that says whether a body is on the
    host's level -- corpses serialize with an empty `Level`.
    """
    return [entry for entry in candidates
            if entry["guid"] in dead and entry["guid"] in measured]


def read_corpse_items(info: dict, entry: dict, tid: str, epoch: str,
                      catalog: dict, names: dict, index: dict[str, dict]) -> str:
    """Replace a corpse's saved inventory with what the game says it holds now.

    The saved list is the fallback: when the game cannot answer for this body,
    the corpse keeps the items the save recorded and the row says so.  Returns
    the source that was used, so the payload can count both cases.
    """
    try:
        items, unopened = runtime_entries(info, entry["guid"], tid, epoch, index)
    except (OSError, RuntimeError, ValueError) as error:
        log(f"corpse {entry['guid']} inventory read failed ({type(error).__name__}: {error}); "
            "listing the saved inventory")
        entry["items_source"] = "save"
        return "save"
    prepared = prepare_items(items, catalog, names)
    entry["items"] = prepared
    entry["item_total"] = len(prepared)
    entry["high_value"] = any(item["high_value"] for item in prepared)
    entry["gatherable"] = any(item["gatherable"] for item in prepared)
    entry["unopened_containers"] = unopened
    entry["items_source"] = "game"
    return "game"


def apply_distances(entries: list[dict], measured: dict[str, float]) -> tuple[list[dict], int, int]:
    """Put the game's distance on each unit; fall back to the saved coordinate."""
    osiris_used = 0
    disagreeing = 0
    for entry in entries:
        live = measured.get(entry["guid"])
        saved = entry.get("save_distance")
        if live is not None:
            entry["distance"], entry["distance_source"] = round(float(live), 2), "osiris"
            osiris_used += 1
            # A body found only in the component pool has no saved coordinate to
            # disagree with.
            if saved is not None and abs(live - saved) > max(1.0, 0.1 * max(live, saved)):
                disagreeing += 1
        else:
            entry["distance"], entry["distance_source"] = entry["save_distance"], "save"
    entries.sort(key=lambda entry: entry["distance"])
    return entries, osiris_used, disagreeing


_MORE_SUFFIX = re.compile(r" · 共 \d+ 件$")


def label_unit_counts(items: list[dict]) -> None:
    """Say "共 N 件" once per unit, on whichever row ended up first.

    The suffix depends on the final order, which only exists after sorting and
    trimming, so it cannot be attached while the rows are built. Running it twice
    rewrites the same label instead of stacking a second one.
    """
    seen: set = set()
    for item in items:
        base = _MORE_SUFFIX.sub("", item.get("location") or "")
        if not base:
            item["location"] = base
            continue
        unit = item.get("unit_guid")
        if unit in seen or not item.get("unit_hidden"):
            item["location"] = base
            continue
        seen.add(unit)
        item["location"] = f"{base} · 共 {item['unit_item_count']} 件"


def visible_items(entry: dict) -> list[dict]:
    """The rows this unit shows: the cap, plus gatherables the cap would hide.

    Sorting already puts a herb above the bottles in the same chest; this adds
    room when a unit holds more than `ITEMS_PER_UNIT` gatherables of its own.
    """
    items = entry["items"]
    shown = items[:ITEMS_PER_UNIT]
    if len(shown) == len(items):
        return shown
    extra = [item for item in items[ITEMS_PER_UNIT:] if item["gatherable"]]
    return shown + extra[:GATHERABLE_EXTRA_PER_UNIT]


def flatten_items(entries: list[dict], radius: float) -> tuple[list[dict], int]:
    """One flat, distance-ordered list of items for the page, capped per unit."""
    items: list[dict] = []
    seen: set[str] = set()
    hidden = 0
    for entry in entries:
        shown = visible_items(entry)
        hidden += entry["item_total"] - len(shown)
        within = entry["distance"] <= radius
        if entry["kind"] == "container":
            holder = entry["own"]["name"] if entry["own"]["name_kind"] != "unknown" else "容器"
            location = f"在{holder}里"
        elif entry["kind"] == "corpse":
            location = "尸体上"
        else:
            location = ""
        hidden_here = entry["item_total"] - len(shown)
        if entry["kind"] != "corpse":
            own = entry["own"]
            seen.add(str(entry["guid"]).lower())
            items.append({
                "guid": entry["guid"], "stats_id": own["stats_id"], "template_id": None,
                "name": own["name"], "name_kind": own["name_kind"], "type": None,
                "value": own["value"], "min_level": own["min_level"],
                "tiers": own["tiers"], "high_value": own["high_value"],
                "tier_label": own["tier_label"],
                "unique": own.get("unique") is True,
                "object_category": own.get("object_category"),
                "gatherable": own["gatherable"], "gather_kind": own["gather_kind"],
                "gather_label": own["gather_label"], "amount": None,
                "container": entry["container"], "origin": "ground",
                "location": "", "unit_guid": entry["guid"], "unit_name": own["name"],
                "unit_item_count": entry["item_total"], "unit_hidden": 0,
                "distance": entry["distance"], "distance_source": entry["distance_source"],
                "save_distance": entry["save_distance"], "within_radius": within,
                "pickable": True,
            })
        for item in shown:
            key = str(item["guid"]).lower()
            if key in seen:
                # The same object twice: once as a unit the save placed in the
                # level and once as something a corpse holds now.  One row is
                # enough, and the corpse's own row is the more useful one.
                continue
            seen.add(key)
            items.append({
                **item,
                "origin": entry["kind"],
                "location": location,
                "unit_hidden": hidden_here,
                "unit_guid": entry["guid"],
                "unit_name": entry["own"]["name"],
                "unit_item_count": entry["item_total"],
                "distance": entry["distance"],
                "distance_source": entry["distance_source"],
                "save_distance": entry["save_distance"],
                "within_radius": within,
                "pickable": True,
            })
    # The recipe answer is part of the rank, so it must be attached before the
    # order is fixed; the row order then carries the answer to the page.
    attach_recipes(items)
    items = order_items(items)
    label_unit_counts(items)
    return items, hidden


def value_band(value) -> int:
    """The price band a row falls in, as the rank bonus it earns."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return 0
    for floor, bonus in RANK_VALUE_BANDS:
        if value >= floor:
            return bonus
    return 0


def rank_factors(item: dict) -> tuple[int, list[str]]:
    """One row's rank score and the words that explain it.

    Quest first, then the price band, then rarity, then craftability, then
    whether it can simply be picked.  The reasons come back in the same order so
    `rank_reason` reads like the rule that produced it.
    """
    tiers = item.get("tiers") or []
    value = item.get("value")
    score = 0
    reasons: list[str] = []
    if "S2-quest-and-puzzle" in tiers:
        score += RANK_QUEST
        reasons.append("任务道具，最优先")
    bonus = value_band(value)
    if bonus:
        score += bonus
        if bonus >= 200:
            reasons.append(f"售价 {int(value)} 金（≥1000 档）")
        else:
            reasons.append(f"售价 {int(value)} 金")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        reasons.append(f"售价 {int(value)} 金")
    rare = []
    if item.get("unique") is True:
        rare.append("唯一装备")
    if item.get("object_category") == "Precious" or "S5-precious" in tiers:
        rare.append("贵重器皿")
    if rare:
        score += RANK_RARE
        reasons.extend(rare)
    if item.get("craftable") is True:
        score += RANK_CRAFTABLE
        reasons.append("可合成")
    if item.get("gatherable") is True:
        score += RANK_GATHERABLE
        reasons.append("可采集")
    return score, reasons


def rank_reason(item: dict, reasons: list[str], score: int) -> str:
    """One sentence a reader can check against the rule."""
    if score <= 0:
        return "价值不明（或为零），也不参与合成，排在最后"
    return "；".join(reasons)


def order_items(items: list[dict]) -> list[dict]:
    """Sort the published rows and number them, best first.

    Rows inside the radius come before rows outside it, so the default list is
    the first block of the payload and the whole-level view is the same order
    stretched further out.  Inside each block the rank score decides, then the
    raw price, then the distance, then the name -- never the container they came
    from, so a chest's four rows stay next to each other only when they earn it.
    """
    for item in items:
        item["rank_score"], reasons = rank_factors(item)
        item["rank_reason"] = rank_reason(item, reasons, item["rank_score"])
    ordered = sorted(items, key=lambda item: (
        not item.get("within_radius"),
        -item["rank_score"],
        -(item.get("value") or 0),
        item.get("distance") if item.get("distance") is not None else float("inf"),
        str(item.get("name")),
        str(item.get("guid")),
    ))
    for index, item in enumerate(ordered, 1):
        item["rank"] = index
    return ordered


def attach_recipes(items: list[dict], index: dict | None = None) -> int:
    """Give each row its crafting formulas, in both directions.

    Only the rows being published are looked up, so the 735-recipe catalog never
    travels to the page: an item either carries its two-direction answer or no
    `recipes` key at all (the page then shows no recipe block).
    """
    try:
        catalog = index if index is not None else recipe_index.load_cached()
    except (OSError, ValueError):
        return 0
    hits = 0
    for item in items:
        answer = recipe_index.for_item(catalog, item.get("stats_id"))
        if answer is None:
            continue
        item["recipes"] = answer
        item["craftable"] = True
        hits += 1
    return hits


def build_payload(entries: list[dict], *, save_name: str, save_modified: str,
                  host: str, host_source: str, host_level: str | None, radius: float,
                  run_id: str | None, limit: int, counts: dict, corpse_check: str,
                  unit_counts: dict, skipped: dict, measured_units: int,
                  osiris_used: int, disagreeing: int, added_for_high_value: int,
                  nearest_corpse: dict | None = None, corpses_dead: int = 0,
                  empty_corpses: int = 0, corpse_items_from_game: int = 0,
                  corpse_items_from_save: int = 0, corpses_from_pool: int = 0,
                  character_pool: dict | None = None, level_items: dict | None = None,
                  timing: dict | None = None,
                  level_scenery_skipped: int = 0,
                  published_at: str | None = None) -> dict:
    """Combine saved placement with live distances into the published record."""
    items, hidden_by_cap = flatten_items(entries, radius)
    high = [item for item in items if item["high_value"]]
    if len(items) > ITEMS_TOTAL_LIMIT:
        kept = items[:ITEMS_TOTAL_LIMIT]
        dropped = 0
        gatherable_overflow = 0
        # A valuable item is never dropped by the row cap, only pushed back; a
        # gatherable is cheap but this is the one list that shows it, so the same
        # rule applies -- bounded, so a swamp of mushrooms cannot flood the page.
        for item in items[ITEMS_TOTAL_LIMIT:]:
            if item["high_value"]:
                kept.append(item)
            elif item["gatherable"] and gatherable_overflow < GATHERABLE_OVERFLOW_LIMIT:
                kept.append(item)
                gatherable_overflow += 1
            else:
                dropped += 1
        items = order_items(kept)
        hidden_by_cap += dropped
    label_unit_counts(items)
    within = [item for item in items if item["within_radius"]]
    high_within = [item for item in high if item["within_radius"]]
    gatherable_within = [item for item in within if item["gatherable"]]
    # "Nearest" has to be a distance question even though the list is now ordered
    # by rank; the page quotes these two rows as "最近的远处物件" and "最近的高价值物品".
    far = [item for item in items if not item["within_radius"]]
    nearest_outside = min(far, key=lambda item: item["distance"]) if far else None
    nearest_high = min(high, key=lambda item: item["distance"]) if high else None
    corpses = [entry for entry in entries if entry["kind"] == "corpse"]
    containers = [entry for entry in entries if entry["kind"] == "container"]
    offsets = {
        "ground": len([entry for entry in entries if entry["kind"] == "ground"]),
        "containers": len(containers),
        "container_items": sum(entry["item_total"] for entry in containers),
        "corpses": len(corpses),
        "corpse_items": sum(entry["item_total"] for entry in corpses),
        "corpses_dead": corpses_dead,
        "corpses_empty": empty_corpses,
        "corpse_items_from_game": corpse_items_from_game,
        "corpse_items_from_save": corpse_items_from_save,
        "corpses_from_pool": corpses_from_pool,
    }
    return {
        "schema": "dos2-nearby-items/1",
        "published_at": published_at or stamp(),
        "run_id": run_id,
        "save": save_name,
        "save_modified_at": save_modified,
        "host": host,
        "host_source": host_source,
        "host_level": host_level,
        "radius_m": radius,
        "candidate_limit": limit,
        "rank_note": RANK_NOTE,
        "status": "ok",
        "items": items,
        "counts": {
            "units_probed": measured_units,
            "units_listed": len(entries),
            "items_listed": len(items),
            "items_hidden_by_unit_cap": hidden_by_cap,
            "items_per_unit_cap": ITEMS_PER_UNIT,
            "items_total_cap": ITEMS_TOTAL_LIMIT,
            "within_radius": len(within),
            # The whole-level list is the same payload list; these two numbers are
            # what the "显示整层（N）" switch counts, so the page never has to guess.
            "outside_radius": len(items) - len(within),
            "whole_level_items": len(items),
            "quest_items_listed": sum(1 for item in items
                                      if "S2-quest-and-puzzle" in (item.get("tiers") or [])),
            "pickable_items": sum(1 for item in items if item.get("pickable") is True),
            # The level file dropped this many non-loot objects before they became
            # rows; the per-family counters above already include them.
            "skipped_level_scenery": level_scenery_skipped,
            "high_value_within_radius": len(high_within),
            "high_value_listed": len(high),
            "gatherable_within_radius": len(gatherable_within),
            "gatherable_listed": sum(1 for item in items if item["gatherable"]),
            "units_holding_gatherable": sum(1 for entry in entries if entry["gatherable"]),
            "distances_from_game": osiris_used,
            "distances_from_save": len(entries) - osiris_used,
            "distance_disagreements": disagreeing,
            "added_for_high_value": added_for_high_value,
            "craftable_items": sum(1 for item in items if item.get("craftable") is True),
            **offsets,
            **{f"skipped_{key}": value for key, value in skipped.items()},
            **counts,
        },
        "corpse_check": corpse_check,
        "character_pool": character_pool or {},
        "nearest_corpse": nearest_corpse,
        "level_items": level_items or {},
        "timing": timing or {},
        "nearest_outside": ({"name": nearest_outside["name"],
                             "distance": nearest_outside["distance"],
                             "high_value": nearest_outside["high_value"]}
                            if nearest_outside else None),
        "nearest_high_value": ({"name": nearest_high["name"],
                                "distance": nearest_high["distance"],
                                "tier_label": nearest_high["tier_label"],
                                "within_radius": nearest_high["within_radius"]}
                               if nearest_high else None),
        "note": "候选来自最近一次存档；最多滞后一个保存间隔。距离优先取游戏内的 GetDistanceTo，游戏未连接时用存档坐标估算。",
        "corpse_note": ("尸体上的物品要游戏运行才能确认死亡状态；本次没有连接游戏，所以没有列。"
                        if corpse_check != "osiris" else
                        "尸体只列 CharacterIsDead 确认死亡、且游戏能测到距离的角色，物品取自游戏当前状态；"
                        "死掉的角色在存档里不再写所在层，所以候选不再按存档层筛。"),
    }


def apply_once(info: dict | None, cache: dict, *, radius: float, limit: int,
               corpse_limit: int = CORPSE_CANDIDATE_LIMIT,
               catalog_path: Path | None = None, name_path: Path | None = None,
               output: Path | None = None) -> dict:
    started = time.monotonic()
    save = controller._newest_save()
    held = cache.get("value_catalog")
    if held is None:
        held = load_value_catalog(catalog_path)
        cache["value_catalog"] = held
    names = cache.get("names")
    if names is None:
        names = load_name_map(name_path)
        cache["names"] = names
    # A new autosave costs about five seconds to decode, so the decode runs off
    # this thread and the round publishes from the last catalog until it lands.
    loader = controller.catalog_loader(cache)
    stamp_catalog = time.monotonic()
    catalog, catalog_fresh = loader.get(save)
    catalog_ms = round((time.monotonic() - stamp_catalog) * 1000, 1)

    party = (catalog.get("candidates") or {}).get("party_characters") or []
    saved_host, saved_level, saved_position, saved_source = host_from_save(party)
    host, host_source, host_level, host_position = saved_host, saved_source, saved_level, saved_position
    run_id = None
    status: dict = {}
    if info is not None:
        run_id = info.get("run_id")
        status = controller.observer_rpc(info, "status", timeout=5)
        if status.get("ok") is not True or status.get("ready") is not True:
            raise RuntimeError(f"observer not ready: {status.get('error') or status.get('ready')}")
        live_host = (status.get("player_snapshot") or {}).get("guid")
        if isinstance(live_host, str) and live_host:
            host, host_source = live_host, "observer status player_snapshot.guid"
            match = next((row for row in party if row.get("guid") == live_host), None)
            if match is not None:
                host_level = match.get("saved_level")
                host_position = match.get("saved_translate")
            else:
                # The live character is not in this save (the game moved on since
                # the last save); the saved host's position still ranks the pool
                # and the game's own distances correct it.
                host_source = "observer status player_snapshot.guid; ranking uses the saved party position"

    units, unit_counts = save_units(catalog, host_level)
    skipped = empty_skip_counts()
    selected: list[dict] = []
    corpses: list[dict] = []
    empty_corpses = 0
    corpses_dead = 0
    items_from_game = 0
    items_from_save = 0
    nearest_corpse: dict | None = None
    added_for_high_value = 0
    measured_units = 0
    osiris_used = 0
    disagreeing = 0
    corpse_check = "unavailable"
    corpses_from_pool = 0
    corpses_from_frame = 0
    pool_report: dict = {"status": "unavailable"}
    timing = {"save_units": 0.0, "rank": 0.0, "measure": 0.0, "corpses": 0.0,
              "level_items": 0.0, "character_pool": 0.0}
    measured: dict[str, float] = {}
    dead: set[str] = set()
    live_position: list[float] | None = None
    residual: float | None = None
    tid = ""
    epoch = ""
    if info is not None:
        tid = str(status.get("last_event_tid") or "")
        epoch = str(status.get("epoch") or "")
        if not tid.isdecimal() or tid == "0" or not epoch.isdecimal():
            raise RuntimeError("observer has no current event thread or epoch")
    frame_entries, frame_age = frame_characters(status)
    frame_by_guid = {entry["guid"]: entry for entry in frame_entries}
    frame_fresh = frame_is_usable(frame_age)
    if host_position is not None:
        loot = [unit for unit in units if unit["kind"] != "corpse"]
        candidates = [unit for unit in units if unit["kind"] == "corpse"]
        ranked_loot, skipped = rank_units(loot, host_position, catalog=held, names=names)
        selected, added_for_high_value = select_units(ranked_loot, limit)
        # Corpses are ranked by the position the save kept for the body, which is
        # still the body's position even when the save no longer names its level.
        ranked_corpses, _ = rank_units(candidates, host_position, catalog=held, names=names)
        probe = [entry["guid"] for entry in selected]
        if info is not None and probe:
            stamp_measure = time.monotonic()
            measured = measure(info, host, probe, tid, epoch)
            timing["measure"] = round(time.monotonic() - stamp_measure, 2)
            # Where the player is now, fitted from the distances just measured to
            # objects whose saved coordinates are known.  Everything that does
            # not move -- a body, a chest, a crate the level placed -- can then
            # be placed from its own coordinate instead of a query of its own.
            references = [(entry.get("translate"), measured[entry["guid"]])
                          for entry in selected
                          if entry.get("translate") and measured.get(entry["guid"]) is not None]
            live_position, residual = estimate_position(references, host_position)
            if residual is not None and residual > POSITION_TRUST_METERS:
                live_position = None
                residual = None
            corpse_check = "osiris"
        # The bodies the live frame already measured and judged.  This is where
        # the corpse path stops paying for a sweep of every character the save or
        # the pool knows: whoever stands next to the host is in the frame.
        for entry in frame_entries:
            if entry["dead"] and not entry["party"] and entry["guid"] != host:
                dead.add(entry["guid"])
                measured.setdefault(entry["guid"], entry["distance"])
        asked = 0
        if info is not None and (frame_fresh or measured):
            # A saved body the frame did not cover: two reads, distance and death,
            # for the nearest few only.  One batch covers all of them.
            ask_limit = max(0, min(corpse_limit, CORPSE_ASK_LIMIT))
            ask: list[str] = []
            for entry in ranked_corpses:
                if len(ask) >= ask_limit:
                    break
                guid = entry["guid"]
                if guid in frame_by_guid or guid in dead or guid == host:
                    continue
                ask.append(guid)
            if ask:
                answers = corpse_answers(info, host, ask, tid, epoch)
                asked = len(ask)
                for guid, (distance, is_dead) in answers.items():
                    if distance is not None:
                        measured[guid] = distance
                    if is_dead:
                        dead.add(guid)
                corpse_check = "osiris"
        measured_units = len(probe) + asked
        selected, osiris_used, disagreeing = apply_distances(selected, measured)
        # Everything the engine holds, not just what the save recorded: a body
        # killed after the last save exists only here.  The frame's rolling scan
        # finds the ones standing next to the host; what it has not reached yet is
        # asked about once, and a GUID the save already describes costs nothing.
        saved_guids = {str(unit["row"].get("guid")) for unit in candidates}
        pool_body_guids: list[str] = []
        if info is not None:
            stamp_pool = time.monotonic()
            pool_guids, pool_report = character_pool(info, host, tid, epoch)
            unknown = [guid for guid in pool_guids
                       if guid != host and guid not in saved_guids
                       and guid not in frame_by_guid and guid not in dead][:CORPSE_ASK_LIMIT]
            if unknown:
                answers = corpse_answers(info, host, unknown, tid, epoch)
                measured_units += len(unknown)
                for guid, (distance, is_dead) in answers.items():
                    if distance is not None:
                        measured[guid] = distance
                    if is_dead:
                        dead.add(guid)
                        pool_body_guids.append(guid)
            pool_report["measured"] = len(unknown)
            pool_report["dead"] = len(pool_body_guids)
            pool_report["frame"] = len(frame_entries)
            pool_report["frame_age_ms"] = frame_age
            timing["character_pool"] = round(time.monotonic() - stamp_pool, 2)
            corpse_check = "osiris"
        ranked_by_guid = {entry["guid"]: entry for entry in ranked_corpses}
        body_entries: list[dict] = []
        for guid in sorted(dead, key=lambda value: measured.get(value, float("inf"))):
            entry = ranked_by_guid.get(guid)
            if entry is None:
                if guid not in frame_by_guid and guid not in pool_body_guids:
                    # A dead GUID with no saved coordinate and no frame row: the
                    # save knows the character but never placed it on a level, and
                    # nothing measured it this round.
                    continue
                entry = pool_corpse_entry(guid, held, names)
                entry["unit_source"] = "frame" if guid in frame_by_guid else "pool"
                corpses_from_frame += 1 if guid in frame_by_guid else 0
            body_entries.append(entry)
        bodies = lootable_corpses(body_entries, dead, measured)
        bodies, _, _ = apply_distances(bodies, measured)
        bodies.sort(key=lambda entry: entry["distance"])
        corpses_dead = len(bodies)
        if bodies:
            nearest_corpse = {"guid": bodies[0]["guid"],
                              "distance": bodies[0]["distance"],
                              "within_radius": bodies[0]["distance"] <= radius,
                              "save_item_count": bodies[0]["item_total"]}
        corpses = [entry for entry in bodies if entry["distance"] <= radius]
        stamp_corpses = time.monotonic()
        if corpses and info is not None:
            index = cache.get("items_by_guid")
            if index is None or cache.get("items_index_save") != save.name:
                index = items_by_guid(catalog)
                cache["items_by_guid"] = index
                cache["items_index_save"] = save.name
            for entry in corpses:
                source = read_corpse_items(info, entry, tid, epoch, held, names, index)
                if source == "game":
                    items_from_game += 1
                else:
                    items_from_save += 1
        timing["corpses"] = round(time.monotonic() - stamp_corpses, 2)
        empty_corpses = sum(1 for entry in corpses if entry["item_total"] == 0)
        corpses = [entry for entry in corpses if entry["item_total"] > 0]
    corpses_from_pool = corpses_from_frame
    level_report = {"objects": 0, "pickable": 0, "candidates": 0, "missing": 0,
                    "scenery": 0, "listed": 0, "outside": 0, "no_name": 0,
                    "position_estimated": False, "position_residual": None,
                    "position_trusted": False}
    if info is not None and host_position is not None and host_level:
        known = {str(unit["row"].get("guid")).lower() for unit in units}
        known |= {str(entry["guid"]).lower() for entry in selected + corpses}
        stamp_level = time.monotonic()
        try:
            level_units, level_report = read_level_items(
                info, host, host_level, live_position or host_position, radius, known,
                tid, epoch, catalog=held, cache=cache)
        except (OSError, RuntimeError, ValueError) as error:
            # The level file is an addition, not the whole panel: a failed read
            # must not take the save-derived rows down with it.
            log(f"level item read failed ({type(error).__name__}: {error})")
            level_units, level_report = [], {"status": "failed"}
        timing["level_items"] = round(time.monotonic() - stamp_level, 2)
        # The level reader drops non-loot before it hands the rows over, so its
        # own scenery count is the only place those numbers exist; add them to the
        # same family counters the save-side skips use.
        for family in SCENERY_FAMILIES:
            extra = int(level_report.get(f"scenery_{family}") or 0)
            if extra:
                skipped[family] = skipped.get(family, 0) + extra
        level_skipped = int(level_report.get("scenery") or 0)
        level_report["position_estimated"] = live_position is not None
        level_report["position_residual"] = (round(residual, 2) if residual is not None else None)
        level_report["position_trusted"] = live_position is not None
        for unit in level_units:
            if is_scenery(unit["row"].get("stats_id")):
                # The level reader already gates on a pickable name family, but a
                # trap that survives that gate is still not loot; the same rule
                # classifies both sources so the counts add up.
                note_skipped(skipped, unit["row"].get("stats_id"))
                continue
            entry = prepare_unit(unit, held, names)
            if value_row(held, entry["own"]["stats_id"], None) is None:
                entry["own"]["name"] = level_items.fallback_label(unit["level_row"]["name"])
                entry["own"]["name_kind"] = "type"
            entry["distance"] = unit["distance"]
            entry["distance_source"] = "osiris"
            entry["save_distance"] = unit["save_distance"]
            selected.append(entry)
        if level_units:
            selected.sort(key=lambda entry: entry["distance"])
    entries = sorted(selected + corpses, key=lambda entry: entry["distance"])

    payload = build_payload(entries, save_name=save.name,
                            save_modified=datetime.fromtimestamp(save.stat().st_mtime)
                            .astimezone().isoformat(timespec="seconds"),
                            host=host or "", host_source=host_source, host_level=host_level,
                            radius=radius, run_id=run_id, limit=limit, counts=unit_counts,
                            corpse_check=corpse_check if corpses or info is not None else "unavailable",
                            unit_counts=unit_counts, skipped=skipped,
                            measured_units=measured_units, osiris_used=osiris_used,
                            disagreeing=disagreeing, added_for_high_value=added_for_high_value,
                            nearest_corpse=nearest_corpse, corpses_dead=corpses_dead,
                            empty_corpses=empty_corpses,
                            corpses_from_pool=corpses_from_pool,
                            character_pool=pool_report,
                            corpse_items_from_game=items_from_game,
                            corpse_items_from_save=items_from_save,
                            level_items=level_report, timing=timing)
    payload["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    # Whether this round published the newest save or the previous one while the
    # newest decoded.  A page that shows "刚刚" can say which save it describes.
    payload["save_catalog"] = {**loader.state(), "fresh": catalog_fresh,
                               "waited_ms": catalog_ms}
    write_status(payload, output)
    log("publish save={save} catalog_fresh={catalog_fresh} host={host} level={host_level} "
        "units={units_listed} corpses={corpses} corpse_items={corpse_items} "
        "dead_corpses={corpses_dead} items={items_listed} within={within_radius} "
        "high_within={high_value_within_radius} from_game={distances_from_game} "
        "elapsed={elapsed_ms}ms".format(catalog_fresh=catalog_fresh,
                                        **payload["counts"], **payload))
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                        help="seconds between recomputes; a round now reads only what it "
                             "shows, so this is a freshness choice rather than a cost one")
    parser.add_argument("--limit", type=int, default=24,
                        help="how many of the nearest items to probe")
    parser.add_argument("--radius", type=float, default=RADIUS_METERS,
                        help="metres within which an item counts as nearby")
    parser.add_argument("--corpses", type=int, default=CORPSE_CANDIDATE_LIMIT,
                        help="how many characters to ask whether they are dead")
    parser.add_argument("--once", action="store_true", help="publish one round and exit")
    parser.add_argument("--offline", action="store_true",
                        help="skip the game entirely and rank by saved coordinates")
    parser.add_argument("--output", type=Path, default=None,
                        help="write the record here instead of state/nearby-items.json")
    args = parser.parse_args()

    log(f"items start interval={args.interval:g}s limit={args.limit} radius={args.radius:g} "
        f"offline={args.offline} pid={os.getpid()}")
    cache: dict = {}
    last_error: str | None = None
    last_session: str | None = None
    failures = 0
    while True:
        round_started = time.monotonic()
        # The save alone still answers "what is lying around", so a missing game
        # publishes a snapshot instead of leaving the panel blank; only a change
        # of session state is logged, not every round.
        info = None if args.offline else nearby_keeper.resolve_session()
        session = "offline" if args.offline else ("live" if info is not None else "no-session")
        if session != last_session:
            log("no live game session; publishing from the save alone" if session == "no-session"
                else "live session found; distances come from GetDistanceTo" if session == "live"
                else "offline flag set; distances come from the saved coordinates")
            last_session = session
        try:
            apply_once(info, cache, radius=args.radius, limit=args.limit,
                       corpse_limit=args.corpses, output=args.output)
            last_error = None
            failures = 0
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            message = f"{type(error).__name__}: {error}"
            if message != last_error:
                log(f"publish failed ({message})")
            last_error = message
            failures += 1
            if args.once:
                return 1
        if args.once:
            return 0
        # The observer serves one read at a time, so a round can be refused while
        # another reader is in flight.  That is worth a quick retry rather than a
        # whole interval: at a five-second cadence a refusal would otherwise leave
        # the panel five seconds behind for no reason.
        #
        # The pause is measured from the start of the round, so `--interval` is the
        # period the page sees and not the period plus however long this round had
        # to wait for the engine.
        target = RETRY_DELAY if failures else max(MIN_INTERVAL, args.interval)
        time.sleep(max(0.0, target - (time.monotonic() - round_started)))


if __name__ == "__main__":
    sys.exit(main())
