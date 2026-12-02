#!/usr/bin/env python3
"""Build an offline "high-value item" catalog for Divinity: Original Sin 2 (DE).

Reads only installed game resources (pak archives) and the research parsers that
already live in ~/Documents/DOS2-Research.  Nothing is written outside the
directory given by --out (defaults to this file's directory).

Run:

    python3 build_value_catalog.py                  # writes item-values.json here
    python3 build_value_catalog.py --out /tmp/x.json

Environment:
    python3 >= 3.9, no third-party packages.  The LSPK/LSF/LSB readers come from
    ~/Documents/DOS2-Research/native-bridge-research (pak_resources.py) and
    ~/Documents/DOS2-Research/state-capture (codec.py).  Override the research
    root with DOS2_RESEARCH=/path/to/DOS2-Research.

What it reads:
    1. Data/*.pak  -> Public/Shared/Stats/Generated/**.txt   (stats: Value, Weight, ...)
    2. Data/Shared.pak -> Public/Shared/Localization/Stats.lsb (stat id -> display-string handle)
    3. Data/Localization/Chinese/Chinese.pak -> chinese.xml   (handle -> Chinese text)
    4. Data/*/RootTemplates/_merged.lsf                       (Stats -> template MapKey/Icon/Type)
    5. Public/Shared/Stats/Generated/ItemTypes.txt            (rarity tiers the game can roll)
    6. this directory's quest-items.json                      (quest items by quest context)

quest-items.json is the context-narrowed quest-item table from the Osiris goal
scripts and the journal; it is data, not a second parser.  When it is missing
(an older checkout) the build still runs and marks quest items by the naming
fallback alone.

Output is deterministic: sources are sorted, no timestamps, so two runs on the
same install produce byte-identical JSON.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterable

RESEARCH_ROOT = Path(
    os.environ.get("DOS2_RESEARCH", str(Path.home() / "Documents/DOS2-Research"))
)
for _p in (
    RESEARCH_ROOT / "native-bridge-research",
    RESEARCH_ROOT / "native-bridge-research/live",
    RESEARCH_ROOT / "state-capture",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import game_names  # noqa: E402  (research helper: stats parser + stat inheritance)
import pak_resources  # noqa: E402

codec = pak_resources._codec

DEFAULT_DATA_DIR = (
    Path.home()
    / "Library/Application Support/Steam/steamapps/common/Divinity Original Sin 2"
    / "Divinity - Original Sin 2.app/Contents/Data"
)

ITEM_TYPES = ("Object", "Armor", "Weapon", "Shield", "Potion")
PACKAGES_WITH_STATS = ("Shared.pak", "Origins.pak")
ROOT_TEMPLATE_MEMBERS = (
    ("Shared.pak", "Public/Shared/RootTemplates/_merged.lsf"),
    (
        "Origins.pak",
        "Public/DivinityOrigins_1301db3d-1f54-4e98-9be5-5094030916e4/RootTemplates/_merged.lsf",
    ),
)
STATS_LSB_MEMBER = "Public/Shared/Localization/Stats.lsb"
PROGRESSION_LSB_MEMBER = "Localization/ItemProgression.lsb"
ORIGINS_MOD_PREFIX = "Public/DivinityOrigins_1301db3d-1f54-4e98-9be5-5094030916e4"
CHINESE_XML = ("Localization/Chinese/Chinese.pak", "Localization/Chinese/chinese.xml")

PIPE_WRAP_RE = re.compile(r"^\|(.*)\|$")

# Rarity tiers declared in ItemTypes.txt (the game rolls these at spawn time).
RARITY_ORDER = ("Common", "Uncommon", "Rare", "Epic", "Legendary", "Divine", "Unique")

# --------------------------------------------------------------------------- #
# Defense-facing stats
#
# Every item row the catalog keeps is a Stats entry.  The defensive numbers an item
# carries live there as plain fields: ``Armor Defense Value`` and ``Magic Armor
# Value`` on armour, ``Blocking`` on shields, the damage block on weapons, and seven
# resistance percentages (``Fire``/``Air``/``Water``/``Earth``/``Poison``/
# ``Physical``/``Piercing``) that can appear on any equipable row.  All of them are
# the row's own numbers.  The game multiplies them by an item-level curve when it
# generates a concrete item, and that curve is not in the shipped text resources;
# see ``defense_summary`` for what the catalog can and cannot promise.
# --------------------------------------------------------------------------- #
DEFENSE_BASE_FIELDS = (
    ("armor", "Armor Defense Value"),
    ("magic_armor", "Magic Armor Value"),
    # Potion and Object rows grant armour instead of carrying it: they spell the
    # same number ``Armor``/``MagicArmor``.  Equipment rows never use these names,
    # so both families can share one key.
    ("armor", "Armor"),
    ("magic_armor", "MagicArmor"),
    ("blocking", "Blocking"),
    ("damage", "Damage"),
    ("damage_range", "Damage Range"),
    ("damage_from_base", "DamageFromBase"),
    ("armor_boost", "ArmorBoost"),
    ("magic_armor_boost", "MagicArmorBoost"),
    ("dodge", "DodgeBoost"),
)
DEFENSE_TEXT_FIELDS = (("damage_type", "Damage Type"),)
REFLECTION_FIELD = "Reflection"
# Equipment rows spell the resistance fields bare (``Fire``); consumables and food
# spell them ``FireResistance`` and grant them when used.  Both are the same kind
# of number, so they land in one ``resistances`` map; the item type says which.
RESISTANCE_FIELDS = (
    ("fire", "Fire"),
    ("air", "Air"),
    ("water", "Water"),
    ("earth", "Earth"),
    ("poison", "Poison"),
    ("physical", "Physical"),
    ("piercing", "Piercing"),
    ("fire", "FireResistance"),
    ("air", "AirResistance"),
    ("water", "WaterResistance"),
    ("earth", "EarthResistance"),
    ("poison", "PoisonResistance"),
    ("physical", "PhysicalResistance"),
    ("piercing", "PiercingResistance"),
)
DEFENSE_SEMANTICS = {
    "armor": {
        "field": "Armor Defense Value",
        "label": "物理护甲",
        "unit": "点",
        "note": "Armor 行上的基础物理护甲；武器行没有这个字段。",
    },
    "magic_armor": {
        "field": "Magic Armor Value",
        "label": "魔法护甲",
        "unit": "点",
        "note": "Armor 行的基础魔法护甲；布甲为 0，盾牌另有 60 左右。",
    },
    "blocking": {
        "field": "Blocking",
        "label": "格挡",
        "unit": "%",
        "note": "只有 Shield 行带；格挡伤害的百分比。",
    },
    "damage": {
        "field": "Damage",
        "label": "伤害（固定部分）",
        "unit": "点",
        "note": (
            "武器行的固定伤害，多数武器为 0，真正数值来自 damage_from_base 的百分比；"
            "投掷物（炸弹、投掷药剂）行上的 Damage 是投出时的伤害。"
        ),
    },
    "damage_range": {
        "field": "Damage Range",
        "label": "伤害浮动",
        "unit": "%",
        "note": "武器伤害的上下浮动百分比。",
    },
    "damage_from_base": {
        "field": "DamageFromBase",
        "label": "伤害系数",
        "unit": "1/100",
        "note": "相对等级基础伤害的百分比，例如 67 表示基础伤害的 67%。",
    },
    "damage_type": {
        "field": "Damage Type",
        "label": "伤害类型",
        "unit": "枚举",
        "note": "Physical/Piercing/Fire/Air/Water/Earth/Poison 等。",
    },
    "armor_boost": {
        "field": "ArmorBoost",
        "label": "护甲加成",
        "unit": "点",
        "note": "装备自带的额外物理护甲（不是等级生成值）；药剂上的 Armor 是使用后获得的护甲。",
    },
    "magic_armor_boost": {
        "field": "MagicArmorBoost",
        "label": "魔甲加成",
        "unit": "点",
        "note": "装备自带的额外魔法护甲；药剂上的 MagicArmor 是使用后获得的魔甲。",
    },
    "dodge": {
        "field": "DodgeBoost",
        "label": "闪避加成",
        "unit": "%",
        "note": "装备或药剂提供的闪避率加成。",
    },
    "reflection": {
        "field": "Reflection",
        "label": "反伤",
        "unit": "%",
        "note": "格式是 百分比::伤害类型:来源，例如 10::Air:melee。",
    },
    "resistances": {
        "field": "Fire/Air/Water/Earth/Poison/Physical/Piercing（及 *Resistance 变体）",
        "label": "抗性",
        "unit": "%",
        "note": (
            "只保留非零项；字段缺省即 0%。装备行上的 Fire 是装备自带抗性，"
            "药剂/食物行上的 FireResistance 是使用后获得的抗性。"
        ),
    },
}


# --------------------------------------------------------------------------- #
# Gatherables: herbs, mushrooms and fish
#
# The inventory tab is not the signal.  `InventoryTab=Ingredient` is the game's
# crafting-material tab: 211 rows, and among them empty flasks, skill books,
# logs, nails and arrow heads.  `ObjectCategory=Ingredient*` is the level band a
# crafting material is sold in, not a plant marker -- it holds bonemeal, dye and
# arrow heads next to the herbs.  The Stats id families are precise: the game
# names every herb `CON_Herb_*`, every mushroom `CON_Herb_Mushroom_*` or
# `CON_Nature_Mushroom_*`, and the fish are the `FOOD_FishA..F` rows (five carry
# `ObjectCategory=Fish`, F carries none) plus the two `HAR_Fish_*` finds.
#
# Deliberately not gatherables: cooked or brewed herb products, the crops the
# kitchen tab holds (carrot, potato, tomato, grapes), and internal aliases with
# no template.  Each is listed under `gatherable.excluded` / `uncovered` in the
# output so the choice is visible rather than silent.
# --------------------------------------------------------------------------- #
GATHER_KINDS = (("mushroom", "蘑菇"), ("herb", "药材"), ("fish", "鱼"))
GATHER_MUSHROOM_PREFIXES = ("CON_Herb_Mushroom_", "CON_Nature_Mushroom_")
GATHER_HERB_PREFIXES = ("CON_Herb_",)
GATHER_FISH_PREFIXES = ("HAR_Fish_",)
GATHER_FISH_IDS = frozenset({
    "FOOD_FishA", "FOOD_FishB", "FOOD_FishC",
    "FOOD_FishD", "FOOD_FishE", "FOOD_FishF",
})
# Brewed tea is a herb-family id that is already a drink, not a plant.
GATHER_EXCLUDED_IDS = frozenset({"CON_Herb_Tea_A"})


def gather_kind(item: dict[str, Any]) -> str | None:
    """The gatherable family this item belongs to, or None.

    Mushrooms are checked before herbs because every mushroom id also starts
    with `CON_Herb_`.
    """
    stats_id = item["stats_id"]
    if stats_id in GATHER_EXCLUDED_IDS:
        return None
    if stats_id.startswith(GATHER_MUSHROOM_PREFIXES):
        return "mushroom"
    if stats_id.startswith(GATHER_HERB_PREFIXES):
        return "herb"
    if stats_id.startswith(GATHER_FISH_PREFIXES) or stats_id in GATHER_FISH_IDS:
        return "fish"
    if item.get("object_category") == "Fish":
        return "fish"
    return None


# --------------------------------------------------------------------------- #
# archive helpers
# --------------------------------------------------------------------------- #
def string_tokens(raw: bytes) -> list[str]:
    """Split an LSB string bank into its length-prefixed UTF-8 strings.

    Every string is ``<u32 length including NUL><utf-8 bytes>\0``; numeric fields can
    look similar, so a candidate only counts when the byte after the declared length
    is a NUL and the body decodes as printable UTF-8.
    """
    tokens: list[str] = []
    position = 0
    size = len(raw)
    while position < size:
        if position + 4 <= size:
            length, = struct.unpack_from("<I", raw, position)
            end = position + 4 + length
            if 1 <= length <= 600 and end <= size and raw[end - 1] == 0:
                try:
                    text = raw[position + 4:end - 1].decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text and all(ord(ch) >= 32 for ch in text):
                    tokens.append(text)
                    position = end
                    continue
        position += 1
    return tokens


HANDLE_TOKEN_RE = re.compile(
    r"^h[0-9a-f]{6,12}g[0-9a-f]{1,6}g[0-9a-f]{1,6}g[0-9a-f]{1,6}g[0-9a-f]{1,14}$"
)
STAT_ID_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,}$")


def string_bank_triples(raw: bytes) -> list[tuple[str, str, str]]:
    """(display text, content uid, stats id) triples from an LSB string bank.

    Records repeat in the banks (Stats.lsb repeats one name for several stats ids;
    ItemProgression.lsb repeats a description next to the name), so callers pick the
    entry they want per stats id.
    """
    tokens = string_tokens(raw)
    result: list[tuple[str, str, str]] = []
    for index in range(len(tokens) - 2):
        if (
            HANDLE_TOKEN_RE.match(tokens[index + 1])
            and STAT_ID_TOKEN_RE.match(tokens[index + 2])
        ):
            result.append((tokens[index], tokens[index + 1], tokens[index + 2]))
    return result


def first_names(triples: Iterable[tuple[str, str, str]]) -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    for text, handle, stat_id in triples:
        result.setdefault(stat_id, (text, handle))
    return result


def shortest_names(triples: Iterable[tuple[str, str, str]]) -> dict[str, tuple[str, str]]:
    """ItemProgression.lsb stores name and description side by side; the name is shorter."""
    result: dict[str, tuple[str, str]] = {}
    for text, handle, stat_id in triples:
        candidate = (len(text.rstrip(".")), text, handle)
        current = result.get(stat_id)
        if current is None or candidate < (len(current[0].rstrip(".")), current[0], current[1]):
            result[stat_id] = (text, handle)
    return result


def handle_of_display_attribute(attribute: Any) -> str | None:
    """Translated-string LSF attribute -> content uid (same layout as the string bank)."""
    if attribute is None or attribute.type != 28:
        return None
    raw = attribute.raw
    if len(raw) < 8:
        return None
    value_length, = struct.unpack_from("<I", raw, 0)
    offset = 4 + value_length
    if offset + 4 > len(raw):
        return None
    handle_length, = struct.unpack_from("<I", raw, offset)
    start = offset + 4
    return raw[start:start + handle_length].split(b"\0", 1)[0].decode("utf-8", "replace")


def read_templates(
    archive: pak_resources.PakResources, member: str
) -> dict[str, dict[str, Any]]:
    """Map template MapKey -> {stats, name, type, icon, display_handle}."""
    document = codec.LsfDocument(archive.read(member))
    result: dict[str, dict[str, Any]] = {}
    for node in document.nodes:
        attrs = node.attrs
        map_key = attrs.get("MapKey")
        stats = attrs.get("Stats")
        if map_key is None or stats is None or not isinstance(stats.value, str):
            continue
        name = attrs.get("Name")
        kind = attrs.get("Type")
        icon = attrs.get("Icon")
        result[str(map_key.value)] = {
            "stats": stats.value,
            "name": str(name.value) if name is not None else None,
            "type": str(kind.value) if kind is not None else None,
            "icon": str(icon.value) if icon is not None else None,
            "display_handle": handle_of_display_attribute(attrs.get("DisplayName")),
        }
    return result


# --------------------------------------------------------------------------- #
# data collection
# --------------------------------------------------------------------------- #
def collect(data_dir: Path) -> dict[str, Any]:
    provenance: list[dict[str, Any]] = []

    # 1. Chinese text table
    chinese_package = data_dir / CHINESE_XML[0]
    with pak_resources.PakResources(chinese_package) as archive:
        chinese_raw = archive.read(CHINESE_XML[1])
    translations: dict[str, str] = {}
    for entry in ET.fromstring(chinese_raw).iter("content"):
        uid = entry.get("contentuid")
        text = "".join(entry.itertext()).strip()
        if uid and text:
            translations[uid] = text
    provenance.append(
        {"source": f"{CHINESE_XML[0]}:{CHINESE_XML[1]}", "unit": "translated strings",
         "count": len(translations)}
    )

    # 2. Stats definitions
    definitions: dict[str, list[dict[str, Any]]] = {}
    stats_files = 0
    for package_name in PACKAGES_WITH_STATS:
        package_path = data_dir / package_name
        if not package_path.is_file():
            continue
        with pak_resources.PakResources(package_path) as archive:
            for member in sorted(archive.entries):
                lower = member.casefold()
                if "/stats/generated/" in lower and lower.endswith(".txt"):
                    stats_files += 1
                    text = archive.read(member).decode("utf-8-sig")
                    for record in game_names._parse_stats(text, f"{package_name}:{member}"):
                        definitions.setdefault(record["id"], []).append(record)
    provenance.append({"source": "Stats/Generated/*.txt", "unit": "stats files",
                       "count": stats_files, "stat_ids": len(definitions)})

    resolved: dict[str, tuple[dict[str, str], str | None]] = {}

    def fields_for(stat_id: str) -> tuple[dict[str, str], str | None]:
        if stat_id not in resolved:
            resolved[stat_id] = game_names._resolve_stat(stat_id, definitions)
        return resolved[stat_id]

    # 3. Localized names: item stat bank plus unique-item progression bank
    bank: dict[str, tuple[str, str]] = {}
    progression: dict[str, tuple[str, str]] = {}
    progression_members: list[str] = []
    with pak_resources.PakResources(data_dir / "Shared.pak") as archive:
        bank = first_names(string_bank_triples(archive.read(STATS_LSB_MEMBER)))
        if PROGRESSION_LSB_MEMBER in archive.entries:
            progression_members.append(f"Shared.pak:{PROGRESSION_LSB_MEMBER}")
            for stat_id, row in shortest_names(
                string_bank_triples(archive.read(PROGRESSION_LSB_MEMBER))
            ).items():
                progression.setdefault(stat_id, row)
    origins_path = data_dir / "Origins.pak"
    if origins_path.is_file():
        with pak_resources.PakResources(origins_path) as archive:
            member = f"{ORIGINS_MOD_PREFIX}/{PROGRESSION_LSB_MEMBER}"
            if member in archive.entries:
                progression_members.append(f"Origins.pak:{member}")
                for stat_id, row in shortest_names(
                    string_bank_triples(archive.read(member))
                ).items():
                    progression.setdefault(stat_id, row)
    provenance.append({"source": f"Shared.pak:{STATS_LSB_MEMBER}",
                       "unit": "named stats rows", "count": len(bank)})
    provenance.append({"source": "Localization/ItemProgression.lsb",
                       "unit": "unique item name rows", "count": len(progression),
                       "members": progression_members})

    # 4. Templates (MapKey -> stats/name/icon), plus Stats -> template fallback names
    templates: dict[str, dict[str, Any]] = {}
    for package_name, member in ROOT_TEMPLATE_MEMBERS:
        package_path = data_dir / package_name
        if not package_path.is_file():
            continue
        with pak_resources.PakResources(package_path) as archive:
            templates.update(read_templates(archive, member))
    provenance.append({"source": "RootTemplates/_merged.lsf", "unit": "item templates",
                       "count": len(templates)})

    # 4b. Item instances placed in maps (Levels/*/Items/_merged.lsf).  Most placed
    # objects only carry a template GUID; the few that carry an inline Stats value and
    # a DisplayName give the in-game proper name of unique items.
    level_names: dict[str, str] = {}
    level_placements: dict[str, int] = {}
    level_members = 0
    for package_name in PACKAGES_WITH_STATS:
        package_path = data_dir / package_name
        if not package_path.is_file():
            continue
        with pak_resources.PakResources(package_path) as archive:
            members = [
                member for member in sorted(archive.entries)
                if "/levels/" in member.casefold()
                and member.casefold().endswith("/items/_merged.lsf")
            ]
            level_members += len(members)
            for member in members:
                document = codec.LsfDocument(archive.read(member))
                for node in document.nodes:
                    stats = node.attrs.get("Stats")
                    if stats is None or not isinstance(stats.value, str) or not stats.value:
                        continue
                    level_placements[stats.value] = level_placements.get(stats.value, 0) + 1
                    handle = handle_of_display_attribute(node.attrs.get("DisplayName"))
                    if handle and handle in translations:
                        level_names.setdefault(stats.value, translations[handle])
    provenance.append({"source": "Levels/*/Items/_merged.lsf", "unit": "placed item members",
                       "count": level_members, "distinct_placed_stats": len(level_placements),
                       "with_display_name": len(level_names)})

    display_by_stats: dict[str, str] = {}
    display_by_template_name: dict[str, str] = {}
    for template in templates.values():
        if template["display_handle"]:
            display_by_stats.setdefault(template["stats"], template["display_handle"])
            if template["name"]:
                display_by_template_name.setdefault(
                    template["name"], template["display_handle"]
                )

    # 5. Rarity tiers (generation-side; not a per-item field)
    rarity_table: dict[str, dict[str, str]] = {}
    with pak_resources.PakResources(data_dir / "Shared.pak") as archive:
        item_types_text = archive.read(
            "Public/Shared/Stats/Generated/ItemTypes.txt"
        ).decode("utf-8-sig")
    for match in re.finditer(
        r'new itemtype "([^"]+)","([^"]*)","([^"]*)","([^"]*)",([^,\r\n]*),([^,\r\n]*),(\d+)',
        item_types_text,
    ):
        rarity_table[match.group(1)] = {
            "color": match.group(2),
            "icon": match.group(3),
            "value_multiplier": match.group(4),
            "min_tier": match.group(5),
            "max_tier": match.group(6),
            "boost_count": match.group(7),
        }

    return {
        "translations": translations,
        "definitions": definitions,
        "fields_for": fields_for,
        "bank": bank,
        "progression": progression,
        "level_names": level_names,
        "level_placements": level_placements,
        "templates": templates,
        "display_by_stats": display_by_stats,
        "display_by_template_name": display_by_template_name,
        "rarity": rarity_table,
        "provenance": provenance,
    }


# --------------------------------------------------------------------------- #
# item model
# --------------------------------------------------------------------------- #
def clean_name(text: str | None) -> str | None:
    if not text:
        return None
    value = text.strip()
    if not value:
        return None
    match = PIPE_WRAP_RE.match(value)
    if match:
        value = match.group(1).strip()
    return value or None


def reflection_of(raw: str | None) -> dict[str, Any] | None:
    """Parse the ``Reflection`` field, which is ``10::Air:melee`` rather than a number.

    The empty second segment is how the game writes it; the parts that matter are
    the percentage, the damage type that gets reflected and the trigger.
    """
    if not raw:
        return None
    parts = [part.strip() for part in raw.split(":")]
    numbers = [part for part in parts if part.isdigit()]
    words = [part for part in parts if part and not part.isdigit()]
    detail: dict[str, Any] = {}
    if numbers:
        detail["percent"] = int(numbers[0])
    if words:
        detail["damage_type"] = words[0]
    if len(words) > 1:
        detail["source"] = words[1]
    return detail or None


def defense_of(fields: dict[str, str]) -> dict[str, Any]:
    """The defensive numbers a stats row carries, as the catalog reports them.

    These are the row's own base values, before the game applies its item-level
    curve.  A missing key means the row has no such field.  Zero armour is kept
    when the field exists -- a robe really does carry ``Armor Defense Value 0``,
    which reads differently from a potion that has no armour field at all -- and
    resistances are kept only when non-zero, because an absent one means 0%.
    """
    block: dict[str, Any] = {}
    for key, field in DEFENSE_BASE_FIELDS:
        raw = fields.get(field)
        if raw is None:
            continue
        try:
            block.setdefault(key, int(raw))
        except ValueError:
            continue
    for key, field in DEFENSE_TEXT_FIELDS:
        raw = fields.get(field)
        if raw:
            block[key] = raw
    reflection = reflection_of(fields.get(REFLECTION_FIELD))
    if reflection is not None:
        block["reflection"] = reflection
    resistances: dict[str, int] = {}
    for key, field in RESISTANCE_FIELDS:
        raw = fields.get(field)
        if raw is None:
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if value:
            resistances.setdefault(key, value)
    if resistances:
        block["resistances"] = resistances
    return block


# Item values the current allowlist cannot reach, and the save-side attribute that
# looks like it should work but does not.  Kept next to the data so the claim is
# easy to re-check against the files named in `defense_summary`.
ITEM_QUERY_ALLOWLIST = (
    "ItemGetAmount",
    "ItemIsInCharacterInventory",
    "ItemIsInInventory",
    "ItemIsContainer",
    "ItemHasOnUse",
    "ItemGetDurability",
    "ItemGetHealthPoints",
    "ItemGetEquipmentSlot",
    "ItemGetUseRemotely",
    "ItemIsEquipable",
)
ITEM_QUERIES_DECLARED_NOT_ALLOWED = ("ItemGetLevel", "ItemHasDeltaModifier")


def build_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    translations = data["translations"]
    fields_for = data["fields_for"]
    bank = data["bank"]
    progression = data["progression"]
    templates = data["templates"]
    display_by_stats = data["display_by_stats"]
    display_by_template_name = data["display_by_template_name"]
    level_names = data["level_names"]
    level_placements = data["level_placements"]

    items: list[dict[str, Any]] = []
    for stat_id in sorted(data["definitions"]):
        fields, stat_type = fields_for(stat_id)
        if stat_type not in ITEM_TYPES:
            continue

        english, handle = bank.get(stat_id, ("", None))
        name_zh = clean_name(translations.get(handle)) if handle else None
        name_kind = "localized-stats-bank" if name_zh else None
        if not name_zh:
            english, handle = progression.get(stat_id, (english, handle))
            name_zh = clean_name(translations.get(handle)) if handle else None
            name_kind = "localized-progression" if name_zh else None
        if not name_zh:
            # Fallback: the RootTemplate's DisplayName points at the same string table.
            handle = display_by_stats.get(stat_id)
            if handle:
                name_zh = clean_name(translations.get(handle))
                name_kind = "localized-template" if name_zh else None
        if not name_zh:
            handle = display_by_template_name.get(stat_id)
            if handle:
                name_zh = clean_name(translations.get(handle))
                name_kind = "localized-template" if name_zh else None
        if not name_zh:
            name_zh = clean_name(level_names.get(stat_id))
            name_kind = "localized-level-instance" if name_zh else None
        if not name_zh:
            name_kind = "type"  # only the Stats family / category tells us what it is

        root_template = fields.get("RootTemplate")
        template = templates.get(root_template) if root_template else None
        entries: list[str] = []
        for key in ("ObjectCategory", "ComboCategory", "ItemGroup", "InventoryTab"):
            if fields.get(key):
                entries.append(f"{key}={fields[key]}")

        def number(key: str) -> int | None:
            value = fields.get(key)
            try:
                return int(value) if value is not None else None
            except ValueError:
                return None

        row: dict[str, Any] = {
            "stats_id": stat_id,
            "name_zh": name_zh,
            "name_en": clean_name(english) or None,
            "name_kind": name_kind,
            "type": stat_type,
            "icon": template["icon"] if template else None,
            "value": number("Value"),
            "weight": number("Weight"),
            "act": number("Act"),
            "act_part": number("Act part"),
            "min_level": number("MinLevel"),
            "max_level": number("MaxLevel"),
            "inventory_tab": fields.get("InventoryTab"),
            "object_category": fields.get("ObjectCategory"),
            "combo_category": fields.get("ComboCategory"),
            "item_group": fields.get("ItemGroup"),
            "modifier_type": fields.get("ModifierType"),
            "unique": fields.get("Unique") == "1",
            "flags": [token for token in (fields.get("Flags") or "").split(";") if token],
            "root_template": root_template,
            "template_name": template["name"] if template else None,
            "template_type": template["type"] if template else None,
            "template_icon": template["icon"] if template else None,
            "has_template": template is not None,
            "placed_in_levels": level_placements.get(stat_id, 0),
            "categories": entries,
            "defense": defense_of(fields),
        }
        if row["defense"]:
            # The level-scaled value the game would show; the curve is not in the
            # shipped resources, so it stays null and the reason lives once in
            # document["defense"]["level_scaling"].
            row["defense_scaled"] = None
        kind = gather_kind(row)
        row["gatherable"] = kind is not None
        row["gather_kind"] = kind
        items.append(row)
    return items


# --------------------------------------------------------------------------- #
# story-script references (quest evidence)
# --------------------------------------------------------------------------- #
SCRIPT_CALL_RE = re.compile(
    r"(ItemTemplateAddTo|TemplateAddTo|ItemToInventory|ItemIsInInventory|"
    r"ItemRemoveFromInventory|ItemGetStat|TemplateRemoveFrom)"
)
QUOTED_TEMPLATE_RE = re.compile(
    r'"([A-Za-z0-9_]{3,64}?)_'
    r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"'
)


def collect_script_references(
    data_dir: Path, items: list[dict[str, Any]]
) -> dict[str, list[str]]:
    """Item stat ids that Osiris goal scripts hand out or inspect, with file names.

    Origins.pak ships the main-campaign goal scripts as plain text.  Anything the
    scripts create with ItemTemplateAddTo("<stat id>_<guid>", ...) is evidence that
    the item matters to a quest or scripted event.
    """
    by_id = {item["stats_id"] for item in items}
    by_template = {
        item["template_name"]: item["stats_id"]
        for item in items
        if item["template_name"]
    }
    references: dict[str, set[str]] = {}
    package_path = data_dir / "Origins.pak"
    if not package_path.is_file():
        return {}
    with pak_resources.PakResources(package_path) as archive:
        members = [
            member for member in sorted(archive.entries)
            if "/story/rawfiles/" in member.casefold() and member.casefold().endswith(".txt")
        ]
        for member in members:
            text = archive.read(member).decode("utf-8-sig", errors="replace")
            filename = member.rsplit("/", 1)[-1]
            for line in text.splitlines():
                if not SCRIPT_CALL_RE.search(line):
                    continue
                for match in QUOTED_TEMPLATE_RE.finditer(line):
                    name = match.group(1)
                    if name in by_id:
                        references.setdefault(name, set()).add(filename)
                    elif name in by_template:
                        references.setdefault(by_template[name], set()).add(filename)
    return {stat_id: sorted(files) for stat_id, files in references.items()}


# --------------------------------------------------------------------------- #
# tiers
# --------------------------------------------------------------------------- #
QUEST_PREFIXES = ("QUEST_", "Quest_", "PUZ_")
QUEST_SHORTLIST_FILE = Path(__file__).resolve().parent / "quest-items.json"


def load_quest_shortlist(path: Path | None = None) -> dict[str, Any]:
    """The quest-item shortlist shipped next to this script, keyed by Stats id.

    The file records, per item, which Osiris goal script or journal text put it in
    play, and one verdict per item.  The verdicts listed in
    `counts.quest_set_verdicts` are the quest items; the rest (a scripted gift, a
    journal mention of scenery) deliberately stay out of the set.  An empty or
    missing file is not an error: the naming fallback in `tier_rules` still marks
    QUEST_/PUZ_ ids and the Keys tab.
    """
    source = Path(path) if path is not None else QUEST_SHORTLIST_FILE
    shortlist: dict[str, Any] = {
        "path": str(source),
        "available": False,
        "ids": set(),
        "verdicts": {},
        "reasons": {},
        "source_counts": {},
    }
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return shortlist
    if not isinstance(document, dict):
        return shortlist
    counts = document.get("counts") if isinstance(document.get("counts"), dict) else {}
    wanted = set(counts.get("quest_set_verdicts") or [])
    for row in document.get("items") or []:
        if not isinstance(row, dict):
            continue
        stats_id = row.get("stats_id")
        verdict = row.get("verdict")
        if not isinstance(stats_id, str) or not stats_id:
            continue
        if wanted and verdict not in wanted:
            continue
        shortlist["ids"].add(stats_id)
        if isinstance(verdict, str):
            shortlist["verdicts"][stats_id] = verdict
        if isinstance(row.get("reason"), str):
            shortlist["reasons"][stats_id] = row["reason"]
    shortlist["available"] = True
    shortlist["source_counts"] = {
        "records": counts.get("records"),
        "old_weak_signal_union": counts.get("old_weak_signal_union"),
        "recommended_quest_set": counts.get("recommended_quest_set"),
        "dropped_from_old_set": counts.get("dropped_from_old_set"),
        "added_to_old_set": counts.get("added_to_old_set"),
    }
    return shortlist


def tier_rules(
    script_refs: dict[str, list[str]],
    quest_shortlist: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    def named_prefix(item: dict[str, Any]) -> bool:
        return item["stats_id"].startswith(QUEST_PREFIXES) or (
            item["template_name"] or ""
        ).startswith(QUEST_PREFIXES)

    quest_ids = set((quest_shortlist or {}).get("ids") or ())

    def listed(item: dict[str, Any]) -> bool:
        return item["stats_id"] in quest_ids

    def naming_fallback(item: dict[str, Any]) -> bool:
        return named_prefix(item) or item["inventory_tab"] == "Keys"

    return [
        {
            "id": "S1-named-collectibles",
            "label": "用户点名类别：元素本源与羽毛",
            "rule": "Stats id 前缀 LOOT_Essence_ 或 LOOT_Feather_",
            "fields": "Stats id -> name; Value; InventoryTab; ObjectCategory; MinLevel",
            "test": lambda item: item["stats_id"].startswith(
                ("LOOT_Essence_", "LOOT_Feather_")
            ),
        },
        {
            "id": "S2-quest-and-puzzle",
            "label": "关键道具：任务上下文表与命名兜底",
            "rule": (
                "quest-items.json 名单内的 Stats id；名单外仍按 Stats id 或模板名前缀 "
                "QUEST_/PUZ_ 或 InventoryTab=Keys 兜底"
            ),
            "fields": "quest-items.json -> Stats id; template Name; InventoryTab",
            "test": lambda item: listed(item) or naming_fallback(item),
        },
        {
            "id": "S3-script-granted",
            "label": "剧情脚本直接发放或检查的道具（含普通消耗品，需人工确认）",
            "rule": "Osiris goal 脚本 ItemTemplateAddTo/ItemToInventory 等调用中出现该 Stats id",
            "fields": "Origins.pak Story/RawFiles/Goals/*.txt",
            "test": lambda item: item["stats_id"] in script_refs,
        },
        {
            "id": "S4-unique-gear",
            "label": "唯一装备",
            "rule": "Stats 字段 Unique=1",
            "fields": "Unique; Value; MinLevel; ItemGroup",
            "test": lambda item: item["unique"],
        },
        {
            "id": "S5-precious",
            "label": "贵重器皿与宝石",
            "rule": "ObjectCategory=Precious",
            "fields": "ObjectCategory; Value",
            "test": lambda item: item["object_category"] == "Precious",
        },
        {
            "id": "S6-value-1000",
            "label": "售价 >= 1000 金",
            "rule": "Value >= 1000",
            "fields": "Value",
            "test": lambda item: (item["value"] or 0) >= 1000,
        },
        {
            "id": "S7-value-500",
            "label": "售价 500-999 金",
            "rule": "500 <= Value < 1000",
            "fields": "Value",
            "test": lambda item: 500 <= (item["value"] or 0) < 1000,
        },
        {
            "id": "S8-value-300",
            "label": "售价 300-499 金",
            "rule": "300 <= Value < 500",
            "fields": "Value",
            "test": lambda item: 300 <= (item["value"] or 0) < 500,
        },
        {
            "id": "S9-value-100",
            "label": "售价 100-299 金",
            "rule": "100 <= Value < 300",
            "fields": "Value",
            "test": lambda item: 100 <= (item["value"] or 0) < 300,
        },
        {
            "id": "S10-ingredient",
            "label": "合成材料（低单价但需收集）",
            "rule": "InventoryTab=Ingredient",
            "fields": "InventoryTab; ObjectCategory; ComboCategory; Value",
            "test": lambda item: item["inventory_tab"] == "Ingredient",
        },
    ]


def mark_tiers(
    items: Iterable[dict[str, Any]], rules: list[dict[str, Any]]
) -> None:
    """Append each matching rule id to the item's `tiers`, once per rule.

    Two rules can mark the same item (the value tiers overlap on purpose), but no
    rule can mark it twice: an item that is both on the quest shortlist and named
    QUEST_... is still one S2 entry.
    """
    for rule in rules:
        for item in items:
            if rule["test"](item):
                item.setdefault("tiers", []).append(rule["id"])


def gatherable_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """What the gatherable rule covers, and how it compares with the ingredient tab."""
    kinds = []
    for kind, label in GATHER_KINDS:
        rows = [item for item in items if item["gather_kind"] == kind]
        kinds.append({
            "kind": kind,
            "label": label,
            "count": len(rows),
            "named": sum(1 for item in rows if item["name_kind"] != "type"),
            "with_template": sum(1 for item in rows if item["has_template"]),
            "placed_in_levels": sum(item["placed_in_levels"] for item in rows),
        })
    ingredient_tab = [item for item in items if item["inventory_tab"] == "Ingredient"]
    gatherable = [item for item in items if item["gatherable"]]
    return {
        "rule": (
            "Stats id 家族：CON_Herb_Mushroom_ / CON_Nature_Mushroom_ = 蘑菇，"
            "其余 CON_Herb_ = 药材，HAR_Fish_ 与 FOOD_FishA..F（或 ObjectCategory=Fish）= 鱼"
        ),
        "kinds": kinds,
        "total": len(gatherable),
        "inventory_tab_ingredient": len(ingredient_tab),
        "inventory_tab_ingredient_gatherable": sum(
            1 for item in ingredient_tab if item["gatherable"]
        ),
        "inventory_tab_ingredient_other": sum(
            1 for item in ingredient_tab if not item["gatherable"]
        ),
        "gatherable_outside_ingredient_tab": sorted(
            item["stats_id"] for item in gatherable if item["inventory_tab"] != "Ingredient"
        ),
        "excluded": sorted(GATHER_EXCLUDED_IDS),
        "note": (
            "InventoryTab=Ingredient 是合成材料栏（211 条：空瓶、技能书、木头、钉子、箭头都在里面），"
            "不能当药材判据；ObjectCategory=IngredientEarly/Mid/Late/Swamps/End 是材料按关卡分的档，"
            "同样混着骨粉、染料、箭头。药材/蘑菇/鱼按 Stats id 家族判定。"
            "蔬菜水果（CON_Food_Carrot 之类）算食材，不收；煮过的星尘、草本茶这类加工品也不收。"
            "药材在 Levels/*/Items 里的静态摆放为 0：它们由游戏运行时按区域生成或脚本放置。"
        ),
    }


def defense_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """What the catalog can say about defense, and what it deliberately does not.

    Two different questions hide behind "can you read an item's armor":

    1. does the Stats row carry a defensive number?  Yes, and the per-item
       ``defense`` block is exactly that number;
    2. can we tell the number the game will show for this pickup?  No.  The
       generated value is the row's base value times an item-level curve that the
       shipped text resources do not contain, and neither the save nor the
       read-only query allowlist exposes it.  The fields below record the evidence
       so a later round can pick the work up without re-deriving it.
    """
    coverage: dict[str, dict[str, int]] = {}
    with_defense = 0
    for item in items:
        block = item["defense"]
        if block:
            with_defense += 1
        bucket = coverage.setdefault(item["type"], {})
        for key in block:
            bucket[key] = bucket.get(key, 0) + 1
    armor_values = sorted(
        {
            item["defense"]["armor"]
            for item in items
            if item["type"] in ("Armor", "Shield") and "armor" in item["defense"]
        }
    )
    granted_armor_values = sorted(
        {
            item["defense"]["armor"]
            for item in items
            if item["type"] in ("Potion", "Object") and "armor" in item["defense"]
        }
    )
    magic_values = sorted(
        {
            item["defense"]["magic_armor"]
            for item in items
            if item["type"] in ("Armor", "Shield") and "magic_armor" in item["defense"]
        }
    )
    return {
        "rule": (
            "每条物品的 defense 直接取 Stats 行上的字段：Armor Defense Value、"
            "Magic Armor Value、Blocking、Damage、Damage Range、DamageFromBase、"
            "ArmorBoost、MagicArmorBoost、DodgeBoost、Reflection，以及非零的抗性 "
            "Fire/Air/Water/Earth/Poison/Physical/Piercing（药剂等用 *Resistance 拼法）。"
            "字段缺省即该行没有这一项；抗性缺省即 0%。"
            "带防御字段的物品另有一个 defense_scaled 键，本轮恒为 null，原因见 level_scaling。"
        ),
        "semantics": DEFENSE_SEMANTICS,
        "coverage": {
            stat_type: dict(sorted(fields.items()))
            for stat_type, fields in sorted(coverage.items())
        },
        "items_with_defense": with_defense,
        "base_value_shape": {
            "distinct_armor_values": armor_values,
            "distinct_magic_armor_values": magic_values,
            "granted_armor_values": granted_armor_values,
            "note": (
                "装备行（Armor/Shield）的 Armor Defense Value 全表只有这些取值（0–100），"
                "Magic Armor Value 同理；ItemProgressionVisuals.txt 把 1–3、4–7、8–12、"
                "13–15、16–17、18+ 六个等级段都指向同一个 Stats id（例如 "
                "ARM_Heavy_UpperBody = 90/15），所以等级修正不在 Stats 文本里。"
                "granted_armor_values 是药剂/卷轴使用后获得的护甲，不参与上面的判断。"
            ),
        },
        "level_scaling": {
            "computable": False,
            "reason": (
                "物品实例的实际护甲/魔甲/伤害 = 该行基础值 × 等级曲线 × 品质修正，"
                "但等级曲线不在安装资源的文本里：Data.txt 只有角色属性与价格的分级增长键"
                "（AttributeLevelGrowth、VitalityExponentialGrowth 1.25 + 四个 leap、"
                "PriceGrowth 1.12），没有物品护甲的逐级表；DeltaModifier.txt 的 boost "
                "是固定加值（7/12/20 等），ItemTypes.txt 的 value_multiplier 只改售价。"
                "此外物品实例的等级本身也拿不到（见 runtime），所以即使有一张曲线表也锚不住。"
            ),
            "evidence": [
                "Public/Shared/Stats/Generated/Data/Armor.txt: _Heavy* 行 Armor Defense Value 90",
                "Public/Shared/Stats/Generated/Data/ItemProgressionVisuals.txt: levelgroup 1,3 至 18,0 共用 ARM_Heavy_UpperBody",
                "Public/Shared/Stats/Generated/Data/Data.txt: ArmorUpperBodyPercentage 0.3 / PriceGrowth 1.12 / VitalityExponentialGrowth 1.25，无物品护甲曲线",
                "Public/Shared/Stats/Generated/DeltaModifier.txt: boost 是固定加值",
            ],
            "what_would_answer_it": (
                "三种办法：(A) 真机读一次工具提示，拟合曲线（多件不同等级同型号装备，工作量在采集）；"
                "(B) 新原生查询读物品的 stats entry 计算值（要反推 item → stats entry 的结构，重编 dylib，下次开局生效）；"
                "(C) 等游戏内 UI 自己给值，面板只显示基础值与档位，不承诺实际数值。"
            ),
        },
        "runtime": {
            "save_item_attribute": (
                "存档物品记录里有个 Armor 字段，但它是物品自带的护甲加成（药剂/卷轴用），"
                "不是防御值：实测 QuickSave 快照里两件 ARM_Heavy_UpperBody（Rare）的 Armor 都是 0，"
                "而 CON_Potion_PhysicalArmor_Boost_Medium_A 的 Armor 是 92。"
            ),
            "save_item_level": (
                "存档物品记录没有物品等级：Level 字段是关卡名（或世界摆放时为空），"
                "所以哪怕有曲线表也无法从存档锚定等级。"
            ),
            "allowed_item_queries": list(ITEM_QUERY_ALLOWLIST),
            "allowed_queries_returning_defense": [],
            "declared_queries_not_allowed": list(ITEM_QUERIES_DECLARED_NOT_ALLOWED),
            "missing_query": (
                "story_header.div 的全部 query 里没有任何一条返回物品的护甲/魔甲/伤害/抗性数值；"
                "只有 ItemGetLevel 与 ItemHasDeltaModifier 接近，且都不在 kReadQueries 允许列表里。"
            ),
            "cost_to_add": (
                "把 ItemGetLevel 加进允许列表：改 query_probe.cpp 的 kReadQueries + 重编 observer 的 dylib，"
                "下次开局生效，拿到的是等级而不是防御值；"
                "拿防御值本身要新增一条原生读取（item → stats entry 的指针与字段偏移都要反推），"
                "重编与重启之外还要一段逆向工作，且无法预先保证字段稳定。"
            ),
        },
        "display": {
            "tile": (
                "格子上只放一两个数字：护甲/魔甲（盾牌再加格挡%），武器放伤害与伤害类型；"
                "这些是基础值，建议加“基础”字样或只在详情里给具体数字。"
            ),
            "details": (
                "详情里列抗性（Fire/Air/Water/Earth/Poison/Physical/Piercing）、"
                "伤害浮动与 damage_from_base、ArmorBoost/MagicArmorBoost；"
                "抗性列表动辄五项，放格子会挤掉名字。"
            ),
            "caveat": (
                "同一 Stats id 的实例在不同等级下数值不同；面板只查到 Stats id 时，"
                "可以按 Stats id 显示的只能是基础值，不能当实际防护值用。"
            ),
        },
    }


def sample_rows(items: Iterable[dict[str, Any]], limit: int = 20) -> list[dict[str, Any]]:
    rows = sorted(
        items,
        key=lambda item: (-(item["value"] or 0), item["stats_id"]),
    )
    return [
        {
            "stats_id": item["stats_id"],
            "name_zh": item["name_zh"],
            "name_en": item["name_en"],
            "type": item["type"],
            "value": item["value"],
            "inventory_tab": item["inventory_tab"],
            "has_template": item["has_template"],
        }
        for item in rows[:limit]
    ]


def game_version(data_dir: Path) -> str | None:
    """Bundle version of the installed app, when Info.plist sits next to the Data folder."""
    plist = data_dir.parent / "Info.plist"
    if not plist.is_file():
        return None
    try:
        with plist.open("rb") as stream:
            document = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException):
        return None
    value = document.get("CFBundleShortVersionString")
    return str(value) if value else None


def field_inventory(data: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Per item type: how many resolved stats carry each field (field provenance)."""
    inventory: dict[str, dict[str, int]] = {}
    for stat_id in data["definitions"]:
        fields, stat_type = data["fields_for"](stat_id)
        if stat_type not in ITEM_TYPES:
            continue
        bucket = inventory.setdefault(stat_type, {})
        for name in fields:
            bucket[name] = bucket.get(name, 0) + 1
    for bucket in inventory.values():
        for name in list(bucket):
            if bucket[name] < 5:
                del bucket[name]
    return {stat_type: dict(sorted(fields.items())) for stat_type, fields in sorted(inventory.items())}


def print_report(
    items: list[dict[str, Any]],
    tiers: list[dict[str, Any]],
    data: dict[str, Any],
    script_refs: dict[str, list[str]],
    quest_shortlist: dict[str, Any] | None = None,
) -> None:
    print(f"item stats parsed: {len(items)}")
    print("name sources:")
    for kind in (
        "localized-stats-bank",
        "localized-progression",
        "localized-template",
        "localized-level-instance",
        "type",
    ):
        print(f"  {kind:26s} {sum(1 for item in items if item['name_kind'] == kind):5d}")
    print(f"  {'total named':26s} {sum(1 for item in items if item['name_kind'] != 'type'):5d}")

    type_only = [item for item in items if item["name_kind"] == "type"]
    equipment_families = (
        "WPN_", "ARM_", "SHIELD_", "POTION_", "SCROLL_", "SKILLBOOK_", "UNI_",
    )
    print("type-only breakdown:")
    print(f"  internal base (id starts with _)   {sum(1 for i in type_only if i['stats_id'].startswith('_')):5d}")
    print(f"  equipment/skill family            {sum(1 for i in type_only if i['stats_id'].startswith(equipment_families) and not i['stats_id'].startswith('_')):5d}")
    print(f"  other                             {sum(1 for i in type_only if not i['stats_id'].startswith('_') and not i['stats_id'].startswith(equipment_families)):5d}")

    print("gatherables:")
    for kind, label in GATHER_KINDS:
        rows = [item for item in items if item["gather_kind"] == kind]
        print(f"  {kind:9s} {label:4s} {len(rows):5d}  named "
              f"{sum(1 for item in rows if item['name_kind'] != 'type'):5d}  "
              f"template {sum(1 for item in rows if item['has_template']):5d}  "
              f"placed {sum(item['placed_in_levels'] for item in rows):5d}")
    ingredient_tab = [item for item in items if item["inventory_tab"] == "Ingredient"]
    print(f"  {'total':9s} {'':4s} {sum(1 for item in items if item['gatherable']):5d}")
    print(f"  InventoryTab=Ingredient          {len(ingredient_tab):5d}"
          f"  of which gatherable "
          f"{sum(1 for item in ingredient_tab if item['gatherable']):5d}")

    print("tiers:")
    for tier in tiers:
        print(
            f"  {tier['id']:24s} {tier['count']:5d}  named {tier['named']:5d}"
            f"  type-only {tier['type_only']:5d}  template {tier['with_template']:5d}"
        )

    print("inventory tabs:")
    tabs: dict[str, int] = {}
    for item in items:
        tab = item["inventory_tab"] or "(none)"
        tabs[tab] = tabs.get(tab, 0) + 1
    for tab, count in sorted(tabs.items(), key=lambda pair: -pair[1]):
        print(f"  {tab:14s} {count:5d}")

    print("key-field coverage (resolved item stats carrying the field):")
    fields = field_inventory(data)
    for stat_type, bucket in fields.items():
        wanted = [
            name for name in ("Value", "Unique", "InventoryTab", "ObjectCategory",
                              "ComboCategory", "ItemGroup", "MinLevel", "RootTemplate",
                              "Flags", "Act")
            if name in bucket
        ]
        print(f"  {stat_type:8s} " + ", ".join(f"{name}={bucket[name]}" for name in wanted))

    print("defense base values (rows carrying each field, by item type):")
    defense = defense_summary(items)
    for stat_type, fields in defense["coverage"].items():
        wanted = [
            name for name in ("armor", "magic_armor", "blocking", "damage",
                              "damage_range", "damage_from_base", "damage_type",
                              "armor_boost", "magic_armor_boost", "dodge",
                              "reflection", "resistances")
            if name in fields
        ]
        print(f"  {stat_type:8s} " + ", ".join(f"{name}={fields[name]}" for name in wanted))
    print(f"  {'total':8s} items with defense {defense['items_with_defense']}, "
          f"distinct armor values {len(defense['base_value_shape']['distinct_armor_values'])}")
    print(f"  level-scaled value computable from shipped data: {defense['level_scaling']['computable']}")

    print("named collectibles (S1):")
    for item in items:
        if item["stats_id"].startswith(("LOOT_Essence_", "LOOT_Feather_")):
            print(
                f"  {item['stats_id']:34s} {str(item['name_zh']):14s} "
                f"en={str(item['name_en']):26s} value={item['value']} "
                f"minlevel={item['min_level']} cat={item['object_category']}"
            )

    quest_prefix = [
        item for item in items
        if item["stats_id"].startswith(QUEST_PREFIXES)
        or (item["template_name"] or "").startswith(QUEST_PREFIXES)
    ]
    keys_tab = [item for item in items if item["inventory_tab"] == "Keys"]
    print("quest signals:")
    print(f"  stat/template prefix QUEST_/PUZ_   {len(quest_prefix):5d}")
    print(f"  InventoryTab=Keys                 {len(keys_tab):5d}")
    print(f"  Osiris goal script references     {len(script_refs):5d}")
    print(f"  union                             {sum(1 for i in items if i['tiers'] and any(t.startswith(('S2','S3')) for t in i['tiers'])):5d}")

    shortlist = quest_shortlist or {}
    quest_ids = set(shortlist.get("ids") or ())
    counted = shortlist.get("source_counts") or {}
    print("quest shortlist (live/quest-items.json):")
    print(f"  file                              {shortlist.get('path')}")
    print(f"  available                         {bool(shortlist.get('available'))}")
    print(f"  verdicts chosen                   {len(shortlist.get('verdicts') or {}):5d}")
    print(f"  shortlist rows                    {len(quest_ids):5d}")
    print(f"  matched in item catalog           {sum(1 for i in items if i['stats_id'] in quest_ids):5d}")
    print(f"  marked by naming fallback only     {sum(1 for i in items if i.get('quest_item_source') == 'prefix-fallback'):5d}")
    print(f"  old set -> new set                {counted.get('old_weak_signal_union')} -> {counted.get('recommended_quest_set')}"
          f"  (dropped {counted.get('dropped_from_old_set')}, added {counted.get('added_to_old_set')})")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent / "item-values.json"))
    args = parser.parse_args()
    data_dir = Path(args.data_dir)

    data = collect(data_dir)
    items = build_items(data)
    script_refs = collect_script_references(data_dir, items)
    quest_shortlist = load_quest_shortlist()
    quest_ids = set(quest_shortlist["ids"])
    rules = tier_rules(script_refs, quest_shortlist)

    mark_tiers(items, rules)
    tiers = []
    for rule in rules:
        rows = [item for item in items if rule["id"] in (item.get("tiers") or [])]
        tiers.append({
            "id": rule["id"],
            "label": rule["label"],
            "rule": rule["rule"],
            "fields": rule["fields"],
            "count": len(rows),
            "named": sum(1 for item in rows if item["name_kind"] != "type"),
            "type_only": sum(1 for item in rows if item["name_kind"] == "type"),
            "with_template": sum(1 for item in rows if item["has_template"]),
            "with_value": sum(1 for item in rows if item["value"] is not None),
            "samples": sample_rows(rows),
        })

    for item in items:
        item.setdefault("tiers", [])
        if item["stats_id"] in quest_ids:
            item["quest_item"] = True
            item["quest_item_source"] = "shortlist"
            item["quest_item_verdict"] = quest_shortlist["verdicts"].get(item["stats_id"])
        elif "S2-quest-and-puzzle" in item["tiers"]:
            # No quest context on record, but the name or the tab still says so.
            item["quest_item"] = True
            item["quest_item_source"] = "prefix-fallback"
            item["quest_item_verdict"] = None
        else:
            item["quest_item"] = False
            item["quest_item_source"] = None
            item["quest_item_verdict"] = None
        if item["stats_id"] in script_refs:
            item["script_files"] = script_refs[item["stats_id"]]

    template_index = {
        map_key: template["stats"]
        for map_key, template in data["templates"].items()
    }
    values = sorted(item["value"] for item in items if item["value"] is not None)
    document = {
        "catalog": "Divinity: Original Sin 2 (Definitive Edition) installed resources",
        "game_version": game_version(data_dir),
        "data_dir": str(data_dir),
        "sources": data["provenance"],
        "naming": {
            "chinese_strings": len(data["translations"]),
            "stats_bank_rows": len(data["bank"]),
            "by_kind": {
                kind: sum(1 for item in items if item["name_kind"] == kind)
                for kind in (
                    "localized-stats-bank",
                    "localized-progression",
                    "localized-template",
                    "localized-level-instance",
                    "type",
                )
            },
            "note": (
                "Stats.lsb pairs a display-string handle with a stats id; the handle resolves "
                "in chinese.xml. Items with neither a bank row nor a template DisplayName keep "
                "only their Stats family, because generated equipment names come from "
                "ItemProgressionNames.txt at spawn time."
            ),
        },
        "rarity_tiers": data["rarity"],        "rarity_note": (
            "ItemTypes.txt declares Common/Uncommon/Rare/Epic/Legendary/Divine/Unique with a "
            "value multiplier; the tier is rolled when an item spawns, so it is not a per-stat field."
        ),
        "value_distribution": {
            "count": len(values),
            "min": values[0],
            "median": values[len(values) // 2],
            "p90": values[int(len(values) * 0.9)],
            "max": values[-1],
        },
        "tiers": tiers,
        "quest_items": {
            "source": quest_shortlist["path"],
            "available": quest_shortlist["available"],
            "method": (
                "quest-items.json 由 Osiris goal 脚本与日志文本定出；verdict 属于 "
                "counts.quest_set_verdicts 的条目算任务物品，与 S2 档同名，界面标签不变。"
            ),
            "shortlist_rows": len(quest_ids),
            "matched_in_catalog": sum(1 for item in items if item["stats_id"] in quest_ids),
            "prefix_fallback_only": sum(
                1 for item in items if item.get("quest_item_source") == "prefix-fallback"
            ),
            "source_counts": quest_shortlist["source_counts"],
        },
        "gatherable": gatherable_summary(items),
        "defense": defense_summary(items),
        "field_inventory": field_inventory(data),
        "items": items,
        "template_index": template_index,
    }
    Path(args.out).write_text(
        json.dumps(document, ensure_ascii=False, indent=1, sort_keys=False) + "\n",
        encoding="utf-8",
    )

    print_report(items, tiers, data, script_refs, quest_shortlist)
    print("wrote", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
