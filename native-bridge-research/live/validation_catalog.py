#!/usr/bin/env python3
"""Build a read-only candidate query catalog from a saved DOS2 capture."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = LIVE_DIR.parent
DOS2_RESEARCH_DIR = PROJECT_DIR.parent
STATE_CAPTURE_DIR = DOS2_RESEARCH_DIR / "state-capture"

if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
if str(STATE_CAPTURE_DIR) not in sys.path:
    sys.path.insert(0, str(STATE_CAPTURE_DIR))

# Use the sibling state-capture decoder, its existing LsfDocument/record helpers,
# and the installed-resource reader; binary decoding stays in those modules.
import decoder as state_decoder  # type: ignore[import-not-found]
from pak_resources import PakResources  # type: ignore[import-not-found]


READ_QUERY_NAMES = (
    "CharacterGetHostCharacter",
    "CharacterGetLevel",
    "CharacterIsDead",
    "CharacterIsDeadOrFeign",
    "CharacterIsIncapacitated",
    "CharacterCanFight",
    "CharacterGetBaseAttribute",
    "CharacterGetAttribute",
    "CharacterGetBaseAbility",
    "CharacterGetAbility",
    "CharacterHasTalent",
    "CharacterHasSkill",
    "CharacterGetAttributePoints",
    "CharacterGetAbilityPoints",
    "CharacterGetCivilAbilityPoints",
    "CharacterGetTalentPoints",
    "CharacterGetBaseSourcePoints",
    "CharacterGetSourcePoints",
    "CharacterGetMaxSourcePoints",
    "CharacterGetHitpointsPercentage",
    "CharacterGetArmorPercentage",
    "CharacterGetMagicArmorPercentage",
    "HasActiveStatus",
    "HasAppliedStatus",
    "GetStatusType",
    "GetStatusTurns",
    "IsSkillActive",
    "IsSourceSkill",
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
    "GetStatString",
    "ObjectExists",
    "ObjectIsCharacter",
    "ObjectIsItem",
    "GetUUID",
    "QuestAccepted",
    "QuestIsClosed",
    "QuestHasUpdate",
    "QuestUpdateExists",
    "QuestIsShared",
    "CanUserRest",
)

PRIMARY_SYMBOL_DOCUMENTATION = {
    "attributes": {
        "title": "Divinity Engine Wiki: Osiris/API/CharacterGetAttribute",
        "url": "https://docs.larian.game/index.php?title=Osiris/API/CharacterGetAttribute&oldid=5903",
        "section": "Notes",
        "claim": "Valid attribute names are: Strength, Finesse, Constitution, Intelligence, Memory, and Wits.",
        "retrieved_at": "2026-11-01",
    },
    "abilities": {
        "title": "Divinity Engine Wiki: Scripting ability types",
        "url": "https://docs.larian.game/index.php?title=Scripting_ability_types&oldid=5877",
        "section": "Ability types list",
        "claim": "The page lists values that can be used in script as ability types.",
        "retrieved_at": "2026-11-01",
    },
    "talents": {
        "title": "Divinity Engine Wiki: Scripting talent types",
        "url": "https://docs.larian.game/index.php?title=Scripting_talent_types&oldid=5874",
        "section": "Talent types list",
        "claim": "The page lists values that can be used in script as talent types.",
        "retrieved_at": "2026-11-01",
    },

}
DOCUMENTED_ATTRIBUTE_KEYS = ("Strength", "Finesse", "Constitution", "Intelligence", "Memory", "Wits")
DOCUMENTED_ABILITY_KEYS = tuple("""
WarriorLore RangerLore RogueLore SingleHanded TwoHanded Reflection Ranged Shield Reflexes
PhysicalArmorMastery MagicArmorMastery VitalityMastery Sourcery FireSpecialist WaterSpecialist
AirSpecialist EarthSpecialist Necromancy Summoning Polymorph Telekinesis Repair Sneaking
Pickpocket Thievery Loremaster Crafting Barter Charm Intimidate Reason Charisma Leadership
Luck DualWielding Wand Perseverance Runecrafting Brewmaster
""".split())
DOCUMENTED_TALENT_KEYS = tuple("""
ItemMovement ItemCreation Flanking AttackOfOpportunity Backstab Trade Lockpick ChanceToHitRanged
ChanceToHitMelee Damage ActionPoints ActionPoints2 Criticals IncreasedArmor Sight ResistFear
ResistKnockdown ResistStun ResistPoison ResistSilence ResistDead Carry Throwing Repair ExpGain
ExtraStatPoints ExtraSkillPoints Durability Awareness Vitality FireSpells WaterSpells AirSpells
EarthSpells Charm Intimidate Reason Luck Initiative InventoryAccess AvoidDetection AnimalEmpathy
Escapist StandYourGround SurpriseAttack LightStep ResurrectToFullHealth Scientist Raistlin MrKnowItAll
WhatARush FaroutDude Leech ElementalAffinity FiveStarRestaurant Bully ElementalRanger LightningRod
Politician WeatherProof LoneWolf Zombie Demon IceKing Courageous GoldenMage WalkItOff FolkDancer
SpillNoBlood Stench Kickstarter WarriorLoreNaturalArmor WarriorLoreNaturalHealth
WarriorLoreNaturalResistance RangerLoreArrowRecover RangerLoreEvasionBonus RangerLoreRangedAPBonus
RogueLoreDaggerAPBonus RogueLoreDaggerBackStab RogueLoreMovementBonus RogueLoreHoldResistance
NoAttackOfOpportunity WarriorLoreGrenadeRange RogueLoreGrenadePrecision WandCharge DualWieldingDodging
Human_Inventive Human_Civil Elf_Lore Elf_CorpseEating Dwarf_Sturdy Dwarf_Sneaking Lizard_Resistance
Lizard_Persuasion Perfectionist Executioner ViolentMagic QuickStep Quest_SpidersKiss_Str
Quest_SpidersKiss_Int Quest_SpidersKiss_Per Quest_SpidersKiss_Null Memory Quest_TradeSecrets
Quest_GhostTree BeastMaster LivingArmor Torturer Ambidextrous Unstable ResurrectExtraHealth
NaturalConductor Quest_Rooted
""".split())

MAX_PARTY_CHARACTERS = 32
MAX_ITEM_GUIDS = 4096
MAX_WORLD_CHARACTER_GUIDS = 512
MAX_WORLD_ITEM_GUIDS = 4096
MAX_SYMBOL_KEYS = 256
MAX_STATUS_KEYS = 2048
MAX_SKILL_KEYS = 2048
MAX_QUEST_KEYS = 1024
MAX_UPDATE_KEYS = 1024
MAX_QUERY_COUNT = 100_000
READ_MAX_BATCH = 64
MAX_TEXT_BYTES = 255

_HEADER_QUERY = re.compile(r"^\s*query\s+([A-Za-z_][A-Za-z0-9_]*)\((.*?)\)\s+\(([^)]*)\)", re.ASCII)
_PARAM = re.compile(r"\[(in|out)\]\s*\(([A-Za-z_][A-Za-z0-9_]*)\)\s*_([A-Za-z_][A-Za-z0-9_]*)", re.ASCII)
_CALL_NAME = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.ASCII)
_STRING_LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"\Z', re.DOTALL)


class CatalogError(ValueError):
    """The save, installed resources, or query contract cannot be used."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _default_data_dir() -> Path:
    configured = os.environ.get("DOS2_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return (
        Path.home()
        / "Library/Application Support/Steam/steamapps/common/Divinity Original Sin 2"
        / "Divinity - Original Sin 2.app/Contents/Data"
    )


def _resource_sources() -> tuple[dict[str, Any], str, str, str]:
    data_dir = _default_data_dir()
    shared_pak = data_dir / "Shared.pak"
    if not shared_pak.is_file():
        raise CatalogError(
            f"installed Shared.pak not found at {shared_pak}; set DOS2_DATA_DIR to the game's Contents/Data directory"
        )

    header_member = "Mods/Shared/Story/RawFiles/story_header.div"
    story_member = "Mods/Shared/Story/story.div"
    shared_character_stats_member = "Public/Shared/Stats/Generated/Data/Character.txt"
    try:
        with PakResources(shared_pak) as resources:
            header = resources.read(header_member)
            story = resources.read(story_member)
            shared_character_stats = resources.read(shared_character_stats_member)
    except (OSError, KeyError, ValueError) as exc:
        raise CatalogError(f"cannot read installed Shared.pak story/stat resources: {exc}") from exc

    try:
        header_text = header.decode("utf-8-sig")
        story_text = story.decode("utf-8-sig")
        character_stats_text = shared_character_stats.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CatalogError(f"installed Shared.pak story/stat resource is not UTF-8 text: {exc}") from exc

    package_records = []
    shared_stat = shared_pak.stat()
    package_records.append({
        "path": str(shared_pak.resolve()),
        "bytes": shared_stat.st_size,
        "mtime_ns": shared_stat.st_mtime_ns,
        "members": [
            {"name": header_member, "sha256": _sha256_bytes(header), "bytes": len(header)},
            {"name": story_member, "sha256": _sha256_bytes(story), "bytes": len(story)},
            {"name": shared_character_stats_member, "sha256": _sha256_bytes(shared_character_stats), "bytes": len(shared_character_stats)},
        ],
    })

    origins_pak = data_dir / "Origins.pak"
    origins_character_stats_member = "Public/DivinityOrigins_1301db3d-1f54-4e98-9be5-5094030916e4/Stats/Generated/Data/Character.txt"
    if origins_pak.is_file():
        try:
            with PakResources(origins_pak) as resources:
                origins_character_stats = resources.read(origins_character_stats_member)
            origins_stats_text = origins_character_stats.decode("utf-8-sig")
        except (OSError, KeyError, ValueError, UnicodeDecodeError) as exc:
            raise CatalogError(f"cannot read installed Origins.pak character stats: {exc}") from exc
        character_stats_text += "\n" + origins_stats_text
        origins_stat = origins_pak.stat()
        package_records.append({
            "path": str(origins_pak.resolve()),
            "bytes": origins_stat.st_size,
            "mtime_ns": origins_stat.st_mtime_ns,
            "members": [{"name": origins_character_stats_member, "sha256": _sha256_bytes(origins_character_stats), "bytes": len(origins_character_stats)}],
        })

    provenance = {
        "data_directory": str(data_dir),
        "packages": package_records,
        "hash_note": "Member hashes are over decompressed resource bytes. Each package is identified by path, size, and modification time.",
    }
    return provenance, header_text, story_text, character_stats_text


def _installed_character_stat_fields(text: str) -> set[str]:
    return set(re.findall(r'^data\s+"([^"]+)"', text, re.MULTILINE))


def _query_contract(header_text: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for line in header_text.splitlines():
        match = _HEADER_QUERY.match(line)
        if not match:
            continue
        name, raw_params, binding = match.groups()
        if name not in READ_QUERY_NAMES:
            continue
        params = [part.strip() for part in raw_params.split(",") if part.strip()]
        parsed = []
        for param in params:
            parsed_match = _PARAM.fullmatch(param)
            if not parsed_match:
                raise CatalogError(f"cannot parse installed query signature for {name}: {param!r}")
            direction, native_type, param_name = parsed_match.groups()
            parsed.append({"direction": direction, "type": native_type, "name": param_name})
        if name in found:
            raise CatalogError(f"installed story header declares {name} more than once")
        found[name] = {
            "inputs": [param for param in parsed if param["direction"] == "in"],
            "outputs": [param for param in parsed if param["direction"] == "out"],
            "binding": binding.strip(),
        }

    missing = [name for name in READ_QUERY_NAMES if name not in found]
    if missing:
        raise CatalogError("installed story header lacks contracted read queries: " + ", ".join(missing))
    return found


def _strip_comments(source: str) -> str:
    """Remove // and /* */ comments while preserving quoted string literals."""
    result: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(source):
        char = source[index]
        following = source[index + 1] if index + 1 < len(source) else ""
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            result.append(char)
            index += 1
        elif char == "/" and following == "/":
            while index < len(source) and source[index] != "\n":
                index += 1
        elif char == "/" and following == "*":
            index += 2
            while index + 1 < len(source) and source[index:index + 2] != "*/":
                if source[index] == "\n":
                    result.append("\n")
                index += 1
            index = min(index + 2, len(source))
        else:
            result.append(char)
            index += 1
    return "".join(result)


def _split_call_arguments(source: str, open_paren: int) -> tuple[list[str], int] | None:
    args: list[str] = []
    start = open_paren + 1
    depth = 1
    in_string = False
    escaped = False
    index = start
    while index < len(source):
        char = source[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                final = source[start:index].strip()
                if final or args:
                    args.append(final)
                return args, index + 1
        elif char == "," and depth == 1:
            args.append(source[start:index].strip())
            start = index + 1
        index += 1
    return None


def _mask_string_literals(source: str) -> str:
    result = []
    in_string = False
    escaped = False
    for char in source:
        if in_string:
            result.append("\n" if char == "\n" else " ")
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            result.append(" ")
        else:
            result.append(char)
    return "".join(result)


def _literal_call_arguments(source: str, function: str, argument_indexes: tuple[int, ...]) -> list[tuple[int, tuple[str, ...]]]:
    clean = _strip_comments(source)
    newline_offsets = [index for index, char in enumerate(clean) if char == "\n"]
    matches = []
    code = _mask_string_literals(clean)
    for match in _CALL_NAME.finditer(code):
        if match.group(1) != function:
            continue
        parsed = _split_call_arguments(clean, match.end() - 1)
        if parsed is None:
            continue
        args, _end = parsed
        if not args or max(argument_indexes, default=-1) >= len(args):
            continue
        values = []
        for arg_index in argument_indexes:
            candidate = args[arg_index].strip()
            if not _STRING_LITERAL.fullmatch(candidate):
                break
            try:
                value = json.loads(candidate)
            except json.JSONDecodeError:
                break
            if not isinstance(value, str) or not value:
                break
            values.append(value)
        if len(values) == len(argument_indexes):
            line = 1 + _bisect_right(newline_offsets, match.start())
            matches.append((line, tuple(values)))
    return matches


def _bisect_right(values: list[int], needle: int) -> int:
    low, high = 0, len(values)
    while low < high:
        middle = (low + high) // 2
        if needle < values[middle]:
            high = middle
        else:
            low = middle + 1
    return low


def _valid_text(value: Any) -> str | None:
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    try:
        if len(value.encode("utf-8")) > MAX_TEXT_BYTES:
            return None
    except UnicodeEncodeError:
        return None
    return value


def _translate(value: Any) -> list[float] | None:
    """A serialized `Translate` is three reals; anything else is not a position."""
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    parts: list[float] = []
    for part in value:
        if isinstance(part, bool) or not isinstance(part, (int, float)):
            return None
        number = float(part)
        if number != number or number in (float("inf"), float("-inf")):
            return None
        parts.append(number)
    return parts


def _add_candidate(bucket: dict[str, set[str]], value: Any, evidence: str) -> None:
    text = _valid_text(value)
    if text is not None:
        bucket.setdefault(text, set()).add(evidence)


def _limited_keys(bucket: dict[str, set[str]], limit: int) -> tuple[list[dict[str, Any]], int]:
    def priority(value: str) -> tuple[int, str]:
        evidence = bucket[value]
        if any(item.startswith("decoded ") for item in evidence):
            return 0, value
        if any(item.startswith("primary documentation ") for item in evidence):
            return 1, value
        return 2, value

    values = sorted(bucket, key=priority)
    selected = values[:limit]
    return ([{"value": value, "evidence": sorted(bucket[value])} for value in selected], max(0, len(values) - len(selected)))


def _extract_world_records(save_path: Path, decoded: dict[str, Any]) -> dict[str, Any]:
    party_handles = {
        handle for handle in (_valid_text(value) for value in decoded.get("party", {}).get("characters", []))
        if handle is not None
    }
    party_item_handles: set[str] = set()
    party_inventory_items: list[dict[str, Any]] = []
    for character in decoded.get("characters", []):
        inventory = character.get("inventory")
        if isinstance(inventory, dict):
            _items_from_inventory(inventory, party_inventory_items, party_item_handles)

    try:
        global_lsf, _kind = state_decoder._capture_lsf(save_path)
        document = state_decoder.LsfDocument(global_lsf)
        roots, children = state_decoder._root_nodes(document)
        character_pairs = state_decoder._record_pairs(
            document, children, roots["Characters"], "CharacterFactory", "Characters", "Character"
        )
        character_records = state_decoder._records_by_handle(document, character_pairs, "character")
        item_pairs = state_decoder._record_pairs(document, children, roots["Items"], "ItemFactory", "Items", "Item")
        item_records = state_decoder._records_by_handle(document, item_pairs, "item")
    except Exception as exc:
        raise CatalogError(f"cannot extract whole-world candidates through the sibling decoder and codec: {exc}") from exc

    character_guid_by_handle: dict[str, str] = {}
    character_record_by_handle: dict[str, dict[str, Any]] = {}
    non_party_characters = []
    for raw_handle, record in character_records.items():
        handle = _valid_text(state_decoder._id(raw_handle))
        if handle is None:
            continue
        creator = record["creator"]
        node = record["node"]
        guid = _valid_text(state_decoder._id(state_decoder._value(document, creator, "UUID")))
        template_id = _valid_text(state_decoder._id(state_decoder._value(document, creator, "TemplateID")))
        stats_node = state_decoder._single_child(document, children, node, "Stats")
        stats_flags = state_decoder._attributes(document, stats_node, ("IsPlayer", "InParty")) if stats_node is not None else {}
        placement = state_decoder._attributes(document, node, ("Translate", "Level"))
        row = {"guid": guid, "handle": handle, "template_id": template_id,
               "stats_flags": stats_flags,
               "translate": _translate(placement.get("Translate")),
               "level": _valid_text(placement.get("Level"))}
        character_record_by_handle[handle] = row
        if guid is not None:
            character_guid_by_handle[handle] = guid
        if handle in party_handles or stats_flags.get("IsPlayer") is True or stats_flags.get("InParty") is True or guid is None:
            continue
        non_party_characters.append({
            **row,
            "source": "decoded global CharacterFactory record outside the saved party; death-check candidate only",
        })

    item_guid_by_handle: dict[str, str] = {}
    item_record_by_handle: dict[str, dict[str, Any]] = {}
    all_item_candidates = []
    for raw_handle, record in item_records.items():
        handle = _valid_text(state_decoder._id(raw_handle))
        if handle is None:
            continue
        creator = record["creator"]
        node = record["node"]
        guid = _valid_text(state_decoder._id(state_decoder._value(document, creator, "UUID")))
        if guid is None:
            continue
        item_guid_by_handle[handle] = guid
        attributes = state_decoder._attributes(document, node, (
            "CurrentTemplate", "CurrentTemplateType", "Stats", "Parent", "Slot", "Amount",
            "Inventory", "Vitality", "Armor", "LifeTime", "UseRemotely", "owner",
            "OriginalOwnerCharacter", "ItemType", "MaxDurabilityPatchCheck",
            "Translate", "Level",
        ))
        row = {
            "guid": guid,
            "handle": handle,
            "template_id": _valid_text(state_decoder._id(state_decoder._value(document, creator, "TemplateID"))),
            "stats_id": _valid_text(attributes.get("Stats")),
            "party_inventory_candidate": handle in party_item_handles,
            # World placement, kept next to the raw attributes so callers do not
            # have to know that Translate is a three-part value and Level is text.
            "translate": _translate(attributes.get("Translate")),
            "level": _valid_text(attributes.get("Level")),
            "inventory_of_this_item": attributes.get("Inventory"),
            "attributes": attributes,
            "source": "decoded global ItemFactory record; saved candidate only",
        }
        item_record_by_handle[handle] = row
        all_item_candidates.append(row)

    # Inventories link an owner handle (a character or an item) to the item
    # handles it holds. Without this the caller can see that an item has a
    # Parent but not whose bag or chest that Parent is.
    inventory_parent_by_handle: dict[str, str] = {}
    try:
        inventory_pairs = state_decoder._record_pairs(
            document, children, roots["Inventories"], "InventoryFactory", "Inventories", "Inventory"
        )
        inventory_records = state_decoder._records_by_handle(document, inventory_pairs, "inventory")
    except Exception as exc:
        raise CatalogError(f"cannot extract inventory owners through the sibling decoder: {exc}") from exc
    for raw_handle, record in inventory_records.items():
        inventory_handle = _valid_text(state_decoder._id(raw_handle))
        owner_handle = _valid_text(state_decoder._id(state_decoder._value(document, record["node"], "Parent")))
        if inventory_handle is not None and owner_handle is not None:
            inventory_parent_by_handle[inventory_handle] = owner_handle

    non_party_characters.sort(key=lambda item: item["guid"])
    all_item_candidates.sort(key=lambda item: item["guid"])
    world_character_dropped = max(0, len(non_party_characters) - MAX_WORLD_CHARACTER_GUIDS)
    world_item_dropped = max(0, len(all_item_candidates) - MAX_WORLD_ITEM_GUIDS)
    return {
        "character_guid_by_handle": character_guid_by_handle,
        "character_record_by_handle": character_record_by_handle,
        "non_party_characters": non_party_characters[:MAX_WORLD_CHARACTER_GUIDS],
        "item_guid_by_handle": item_guid_by_handle,
        "item_record_by_handle": item_record_by_handle,
        "inventory_parent_by_handle": inventory_parent_by_handle,
        "world_items": all_item_candidates[:MAX_WORLD_ITEM_GUIDS],
        "counts": {"world_characters": len(character_records), "world_items": len(item_records)},
        "limits": {
            "non_party_character_candidates": {"max": MAX_WORLD_CHARACTER_GUIDS, "dropped": world_character_dropped},
            "world_item_candidates": {"max": MAX_WORLD_ITEM_GUIDS, "dropped": world_item_dropped},
            "party_inventory_records_without_guid": sum(1 for handle in party_item_handles if handle not in item_guid_by_handle),
        },
    }


def _items_from_inventory(inventory: dict[str, Any], items: list[dict[str, Any]], seen: set[str]) -> None:
    for item in inventory.get("items", []):
        item_id = _valid_text(item.get("id"))
        if item_id is not None and item_id not in seen:
            seen.add(item_id)
            items.append(item)
        nested = item.get("container_inventory")
        if isinstance(nested, dict):
            _items_from_inventory(nested, items, seen)


def _save_candidates(
    decoded: dict[str, Any],
    story_text: str,
    character_stats_text: str,
    world: dict[str, Any],
) -> dict[str, Any]:
    char_records = decoded.get("characters", [])
    characters: list[dict[str, Any]] = []
    character_seen: set[str] = set()
    missing_party_character_guids = 0
    for record in char_records:
        handle = _valid_text(record.get("handle"))
        identity = record.get("identity") if isinstance(record.get("identity"), dict) else {}
        guid = _valid_text(identity.get("uuid"))
        if guid is None and handle is not None:
            guid = world["character_guid_by_handle"].get(handle)
        if handle is None or guid is None:
            missing_party_character_guids += 1
            continue
        if guid in character_seen:
            continue
        character_seen.add(guid)
        record = world["character_record_by_handle"].get(handle) or {}
        characters.append({
            "guid": guid,
            "handle": handle,
            "template_id": _valid_text(identity.get("template_id")),
            # The saved host position, used to rank world items when the game is
            # not running. It is a snapshot, never a live coordinate.
            "saved_translate": record.get("translate"),
            "saved_level": record.get("level"),
            "saved_stats_flags": record.get("stats_flags") or {},
            "source": "decoded active-party creator UUID; serialized handle retained as metadata",
        })

    party_inventory_items: list[dict[str, Any]] = []
    item_handles: set[str] = set()
    for record in char_records:
        inventory = record.get("inventory")
        if isinstance(inventory, dict):
            _items_from_inventory(inventory, party_inventory_items, item_handles)
    item_limit_dropped = max(0, len(party_inventory_items) - MAX_ITEM_GUIDS)
    item_records = []
    missing_party_item_guids = 0
    for item in party_inventory_items[:MAX_ITEM_GUIDS]:
        handle = _valid_text(item.get("id"))
        metadata = world["item_record_by_handle"].get(handle) if handle is not None else None
        guid = world["item_guid_by_handle"].get(handle) if handle is not None else None
        if guid is None:
            missing_party_item_guids += 1
            continue
        attributes = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        owner_handle = _valid_text(attributes.get("owner"))
        item_records.append({
            "guid": guid,
            "handle": handle,
            "template_id": _valid_text(item.get("template_id")),
            "stats_id": _valid_text(item.get("stats_id")),
            "owner_character_guid": world["character_guid_by_handle"].get(owner_handle),
            "slot_placement": item.get("slot_placement"),
            "world_metadata": metadata["attributes"] if metadata is not None else {},
            "source": "decoded party inventory entry joined to its ItemFactory creator UUID",
        })

    symbol_buckets: dict[str, dict[str, set[str]]] = {
        "attributes": {}, "abilities": {}, "talents": {}, "statuses": {},
        "skills": {}, "item_on_use": {}, "quest_ids": {}, "update_ids": {},
    }
    installed_fields = _installed_character_stat_fields(character_stats_text)
    for key in DOCUMENTED_ATTRIBUTE_KEYS:
        _add_candidate(symbol_buckets["attributes"], key, f"primary documentation {PRIMARY_SYMBOL_DOCUMENTATION['attributes']['url']} Notes")
        if key in installed_fields:
            _add_candidate(symbol_buckets["attributes"], key, "installed Shared or Origins Character.txt data field")
    for key in DOCUMENTED_ABILITY_KEYS:
        _add_candidate(symbol_buckets["abilities"], key, f"primary documentation {PRIMARY_SYMBOL_DOCUMENTATION['abilities']['url']} ability types")
        if key in installed_fields:
            _add_candidate(symbol_buckets["abilities"], key, "installed Shared or Origins Character.txt data field")
    for key in DOCUMENTED_TALENT_KEYS:
        _add_candidate(symbol_buckets["talents"], key, f"primary documentation {PRIMARY_SYMBOL_DOCUMENTATION['talents']['url']} talent types")

    for function, bucket_name, argument_indexes in (
        ("CharacterGetAttribute", "attributes", (1,)),
        ("CharacterGetBaseAttribute", "attributes", (1,)),
        ("CharacterGetAbility", "abilities", (1,)),
        ("CharacterGetBaseAbility", "abilities", (1,)),
        ("CharacterHasTalent", "talents", (1,)),
        ("CharacterHasSkill", "skills", (1,)),
        ("IsSkillActive", "skills", (1,)),
        ("IsSourceSkill", "skills", (0,)),
        ("HasActiveStatus", "statuses", (1,)),
        ("HasAppliedStatus", "statuses", (1,)),
        ("ItemHasOnUse", "item_on_use", (1,)),
    ):
        for line, literals in _literal_call_arguments(story_text, function, argument_indexes):
            _add_candidate(symbol_buckets[bucket_name], literals[0], f"installed Shared story literal {function} at line {line}")

    selected_character_handles = {record["handle"] for record in characters}
    for record in char_records:
        handle = _valid_text(record.get("handle"))
        identity = record.get("identity") if isinstance(record.get("identity"), dict) else {}
        guid = _valid_text(identity.get("uuid"))
        if guid is None and handle is not None:
            guid = world["character_guid_by_handle"].get(handle)
        if handle is None or handle not in selected_character_handles or guid is None:
            continue
        for skill in record.get("skills", []):
            skill_key = _valid_text(skill.get("MapKey")) if isinstance(skill, dict) else None
            if skill_key is not None:
                _add_candidate(symbol_buckets["skills"], skill_key, f"decoded party character {guid} SkillManager MapKey")
        for status in record.get("statuses", []):
            attributes = status.get("attributes") if isinstance(status, dict) else None
            status_key = _valid_text(attributes.get("ID")) if isinstance(attributes, dict) else None
            if status_key is not None:
                _add_candidate(symbol_buckets["statuses"], status_key, f"decoded party character {guid} status ID")

    quest_update_pairs: dict[tuple[str, str], set[str]] = {}
    journal = decoded.get("journal", {})
    for scope in journal.get("Quests", []) if isinstance(journal, dict) else []:
        scope_info = scope.get("scope", {}) if isinstance(scope, dict) else {}
        scope_label = scope_info.get("character_id") or scope_info.get("type") or "unknown-scope"
        for accepted in scope.get("AcceptedQuest", []) if isinstance(scope, dict) else []:
            quest_key = _valid_text(accepted.get("MapKey")) if isinstance(accepted, dict) else None
            if quest_key is not None:
                _add_candidate(symbol_buckets["quest_ids"], quest_key, f"decoded journal scope {scope_label} AcceptedQuest.MapKey")
            for map_value in accepted.get("MapValue", []) if isinstance(accepted, dict) else []:
                for quest_record in map_value.get("Quest", []) if isinstance(map_value, dict) else []:
                    if not isinstance(quest_record, dict):
                        continue
                    for state in quest_record.get("ActivatedState", []):
                        if not isinstance(state, dict):
                            continue
                        state_quest = _valid_text(state.get("QuestID")) or quest_key
                        update_key = _valid_text(state.get("Status"))
                        if state_quest is not None:
                            _add_candidate(symbol_buckets["quest_ids"], state_quest, f"decoded journal scope {scope_label} ActivatedState.QuestID")
                        if update_key is not None:
                            _add_candidate(symbol_buckets["update_ids"], update_key, f"decoded journal scope {scope_label} ActivatedState.Status")
                        if state_quest is not None and update_key is not None:
                            quest_update_pairs.setdefault((state_quest, update_key), set()).add(f"decoded journal scope {scope_label} ActivatedState")

    for function, argument_indexes in (("QuestUpdate", (1, 2)), ("QuestHasUpdate", (1, 2)), ("QuestUpdateExists", (0, 1))):
        for line, literals in _literal_call_arguments(story_text, function, argument_indexes):
            quest_key, update_key = literals
            _add_candidate(symbol_buckets["quest_ids"], quest_key, f"installed Shared story literal {function} at line {line}")
            _add_candidate(symbol_buckets["update_ids"], update_key, f"installed Shared story literal {function} at line {line}")
            quest_update_pairs.setdefault((quest_key, update_key), set()).add(f"installed Shared story literal {function} at line {line}")

    char_limit_dropped = max(0, len(char_records) - MAX_PARTY_CHARACTERS)
    characters = characters[:MAX_PARTY_CHARACTERS]
    limits = {
        "party_characters": {"max": MAX_PARTY_CHARACTERS, "dropped": char_limit_dropped},
        "party_inventory_item_guids": {"max": MAX_ITEM_GUIDS, "dropped": item_limit_dropped},
        "missing_party_character_guids": missing_party_character_guids,
        "missing_party_item_guids": missing_party_item_guids,
        "world": world["limits"],
        "symbol_keys": {},
    }
    category_limits = {
        "attributes": MAX_SYMBOL_KEYS, "abilities": MAX_SYMBOL_KEYS, "talents": MAX_SYMBOL_KEYS,
        "statuses": MAX_STATUS_KEYS, "skills": MAX_SKILL_KEYS, "item_on_use": MAX_SYMBOL_KEYS,
        "quest_ids": MAX_QUEST_KEYS, "update_ids": MAX_UPDATE_KEYS,
    }
    symbols = {}
    selected_symbol_values: dict[str, list[str]] = {}
    for name, bucket in symbol_buckets.items():
        limit = category_limits.get(name, MAX_SYMBOL_KEYS)
        rows, dropped = _limited_keys(bucket, limit)
        symbols[name] = rows
        selected_symbol_values[name] = [row["value"] for row in rows]
        limits["symbol_keys"][name] = {"max": limit, "dropped": dropped}

    pair_values = sorted(quest_update_pairs)
    selected_pairs = pair_values[:MAX_QUEST_KEYS]
    limits["quest_update_pairs"] = {"max": MAX_QUEST_KEYS, "dropped": max(0, len(pair_values) - len(selected_pairs))}
    quest_update_pair_rows = [
        {"quest_id": quest, "update_id": update, "evidence": sorted(quest_update_pairs[(quest, update)])}
        for quest, update in selected_pairs
    ]
    installed_ability_keys = [key for key in DOCUMENTED_ABILITY_KEYS if key in installed_fields]

    return {
        "characters": characters,
        "items": item_records,
        "world_characters": world["non_party_characters"],
        "world_items": world["world_items"],
        "world_counts": world["counts"],
        "installed_ability_keys": installed_ability_keys,
        "documented_ability_keys_not_in_installed_stats": [key for key in DOCUMENTED_ABILITY_KEYS if key not in installed_fields],
        "symbols": symbols,
        "selected_symbol_values": selected_symbol_values,
        "quest_update_pairs": quest_update_pair_rows,
        "limits": limits,
    }


class QueryBuilder:
    def __init__(self, contract: dict[str, dict[str, Any]]) -> None:
        self.contract = contract
        self.queries: list[dict[str, Any]] = []
        self.seen: set[tuple[str, tuple[str, ...]]] = set()
        self.dropped_by_name: dict[str, int] = {}

    def add(self, name: str, inputs: list[str], label: str) -> None:
        if name not in self.contract:
            raise CatalogError(f"refusing to prepare non-allowlisted query {name}")
        spec = self.contract[name]
        if len(inputs) != len(spec["inputs"]):
            raise CatalogError(f"prepared input arity does not match installed signature for {name}")
        for value, param in zip(inputs, spec["inputs"]):
            if param["type"] in ("STRING", "CHARACTERGUID", "ITEMGUID", "GUIDSTRING"):
                if _valid_text(value) is None:
                    raise CatalogError(f"prepared text input is not bounded UTF-8 for {name}")
            elif param["type"] == "INTEGER":
                if not isinstance(value, int) or isinstance(value, bool):
                    raise CatalogError(f"prepared integer input has the wrong type for {name}")
            elif param["type"] == "REAL":
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise CatalogError(f"prepared real input has the wrong type for {name}")
            else:
                raise CatalogError(f"unsupported input type {param['type']} in {name}")

        identity = (name, tuple(json.dumps(item, ensure_ascii=False) for item in inputs))
        if identity in self.seen:
            return
        self.seen.add(identity)
        if len(self.queries) >= MAX_QUERY_COUNT:
            self.dropped_by_name[name] = self.dropped_by_name.get(name, 0) + 1
            return
        self.queries.append({"key": label, "name": name, "inputs": inputs})


def _build_queries(candidates: dict[str, Any], contract: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    builder = QueryBuilder(contract)
    characters = candidates["characters"]
    character_guids = [record["guid"] for record in characters]
    dead_check_candidates = candidates["world_characters"]
    dead_check_guids = [record["guid"] for record in dead_check_candidates]
    items = candidates["items"]
    item_guids = [record["guid"] for record in items]
    world_items = candidates["world_items"]
    world_item_guids = [record["guid"] for record in world_items]
    symbols = candidates["selected_symbol_values"]

    builder.add("CharacterGetHostCharacter", [], "host-character")
    character_scalar_queries = (
        "CharacterGetLevel", "CharacterIsDead", "CharacterIsDeadOrFeign",
        "CharacterIsIncapacitated", "CharacterCanFight", "CharacterGetAttributePoints",
        "CharacterGetAbilityPoints", "CharacterGetCivilAbilityPoints",
        "CharacterGetTalentPoints", "CharacterGetBaseSourcePoints",
        "CharacterGetSourcePoints", "CharacterGetMaxSourcePoints",
        "CharacterGetHitpointsPercentage", "CharacterGetArmorPercentage",
        "CharacterGetMagicArmorPercentage",
    )
    for guid in character_guids:
        for name in character_scalar_queries:
            builder.add(name, [guid], f"party-character:{guid}:{name}")
        for key in symbols["attributes"]:
            builder.add("CharacterGetBaseAttribute", [guid, key], f"party-character:{guid}:base-attribute:{key}")
            builder.add("CharacterGetAttribute", [guid, key], f"party-character:{guid}:attribute:{key}")
        for key in symbols["abilities"]:
            builder.add("CharacterGetBaseAbility", [guid, key], f"party-character:{guid}:base-ability:{key}")
            builder.add("CharacterGetAbility", [guid, key], f"party-character:{guid}:ability:{key}")
        for key in symbols["talents"]:
            builder.add("CharacterHasTalent", [guid, key], f"party-character:{guid}:talent-candidate:{key}")
        for key in symbols["skills"]:
            builder.add("CharacterHasSkill", [guid, key], f"party-character:{guid}:has-skill:{key}")
            builder.add("IsSkillActive", [guid, key], f"party-character:{guid}:skill-active-candidate:{key}")
        for key in symbols["statuses"]:
            builder.add("HasActiveStatus", [guid, key], f"party-character:{guid}:active-status:{key}")
            builder.add("HasAppliedStatus", [guid, key], f"party-character:{guid}:applied-status:{key}")
            builder.add("GetStatusTurns", [guid, key], f"party-character:{guid}:status-turns-candidate:{key}")

    for guid in dead_check_guids:
        builder.add("CharacterIsDead", [guid], f"saved-nonparty-character-death-check:{guid}")
        builder.add("CharacterIsDeadOrFeign", [guid], f"saved-nonparty-character-dead-or-feign-check:{guid}")
    for key in symbols["skills"]:
        builder.add("IsSourceSkill", [key], f"source-skill-candidate:{key}")
    for key in symbols["statuses"]:
        builder.add("GetStatusType", [key], f"status-type-candidate:{key}")

    all_object_guids = character_guids + dead_check_guids + item_guids + world_item_guids
    for guid in all_object_guids:
        for name in ("GetStatString", "ObjectExists", "ObjectIsCharacter", "ObjectIsItem", "GetUUID"):
            builder.add(name, [guid], f"object:{guid}:{name}")

    for item in items:
        guid = item["guid"]
        for name in (
            "ItemGetAmount", "ItemIsInInventory", "ItemIsContainer", "ItemGetDurability",
            "ItemGetHealthPoints", "ItemGetEquipmentSlot", "ItemGetUseRemotely", "ItemIsEquipable",
        ):
            builder.add(name, [guid], f"party-item:{guid}:{name}")
        owner = item.get("owner_character_guid")
        if owner is not None:
            builder.add("ItemIsInCharacterInventory", [guid, owner], f"party-item:{guid}:inventory-owner:{owner}")
        for on_use in symbols["item_on_use"]:
            builder.add("ItemHasOnUse", [guid, on_use], f"party-item:{guid}:on-use-candidate:{on_use}")

    for pair in candidates["quest_update_pairs"]:
        quest, update = pair["quest_id"], pair["update_id"]
        builder.add("QuestUpdateExists", [quest, update], f"quest-update:{quest}:{update}:exists")
        for guid in character_guids:
            builder.add("QuestHasUpdate", [guid, quest, update], f"party-character:{guid}:quest-update:{quest}:{update}")
    for quest in symbols["quest_ids"]:
        for guid in character_guids:
            for name in ("QuestAccepted", "QuestIsClosed", "QuestIsShared"):
                builder.add(name, [guid, quest], f"party-character:{guid}:quest:{quest}:{name}")

    return builder.queries, builder.dropped_by_name


def _build_catalog(save_path: Path) -> dict[str, Any]:
    provenance, header_text, story_text, character_stats_text = _resource_sources()
    contract = _query_contract(header_text)

    source_hash_before = _sha256_file(save_path)
    try:
        decoded = state_decoder.decode_capture(save_path)
        world = _extract_world_records(save_path, decoded)
    except Exception as exc:
        if isinstance(exc, CatalogError):
            raise
        raise CatalogError(f"cannot decode/extract save candidates with the sibling codec: {exc}") from exc
    source_hash_after = _sha256_file(save_path)
    if source_hash_before != source_hash_after:
        raise CatalogError("save changed while the catalog was being built; no output was written")

    candidates = _save_candidates(decoded, story_text, character_stats_text, world)
    queries, dropped_queries = _build_queries(candidates, contract)
    decoder_path = Path(state_decoder.__file__).resolve()
    reader_path = Path(importlib.import_module("pak_resources").__file__).resolve()
    query_signatures = {
        name: {
            "inputs": [{"name": part["name"], "type": part["type"]} for part in contract[name]["inputs"]],
            "outputs": [{"name": part["name"], "type": part["type"]} for part in contract[name]["outputs"]],
        }
        for name in READ_QUERY_NAMES
    }
    can_rest = {
        "name": "CanUserRest",
        "signature": query_signatures["CanUserRest"],
        "omission_reason": "The save and installed source literals do not supply a concrete rest-consumable plus both REAL radius inputs; no values are guessed.",
    }

    return {
        "schema_version": 1,
        "catalog_kind": "saved-state candidate query preparation",
        "evidence_rule": {
            "saved_values_are_current_live_facts": False,
            "source_values_are_candidates_only": True,
            "guid_rule": "CHARACTERGUID/GUIDSTRING/ITEMGUID query inputs use creator UUID strings. Serialized numeric handles remain metadata and are never sent as GUID inputs.",
            "note": "Every GUID and symbol key is a query candidate derived from this decoded save, installed Shared resources, or cited primary documentation. Query results must be obtained from the live read path separately.",
        },
        "source": {
            "path": str(save_path),
            "sha256": source_hash_after,
            "bytes": save_path.stat().st_size,
            "capture_kind": decoded.get("capture", {}).get("kind"),
            "decoded_schema_version": decoded.get("schema_version"),
        },
        "provenance": {
            "decoder_path": str(decoder_path),
            "decoder_sha256": _sha256_file(decoder_path),
            "resource_reader_path": str(reader_path),
            "resource_reader_sha256": _sha256_file(reader_path),
            "resources": provenance,
            "primary_documentation": list(PRIMARY_SYMBOL_DOCUMENTATION.values()),
            "whole_world_extraction": "state-capture._capture_lsf, existing codec LsfDocument, and existing decoder record-pair/value/attribute helpers; no second LSV/LSF parser",
        },
        "candidates": {
            "party_characters": candidates["characters"],
            "party_inventory_items": candidates["items"],
            "non_party_character_candidates_for_death_queries": candidates["world_characters"],
            "world_item_metadata_candidates": candidates["world_items"],
            "inventory_parent_by_handle": world["inventory_parent_by_handle"],
            "symbol_keys": candidates["symbols"],
            "quest_update_pairs": candidates["quest_update_pairs"],
            "installed_ability_keys_confirmed_in_base_character_stats_resources": candidates["installed_ability_keys"],
            "documented_ability_keys_not_found_in_base_character_stats_resources": candidates["documented_ability_keys_not_in_installed_stats"],
            "counts": {
                "decoded_party_character_records": len(decoded.get("characters", [])),
                "whole_world_character_records": candidates["world_counts"]["world_characters"],
                "party_character_guid_candidates": len(candidates["characters"]),
                "party_inventory_item_guid_candidates": len(candidates["items"]),
                "whole_world_item_records": candidates["world_counts"]["world_items"],
                "whole_world_item_guid_candidates": len(candidates["world_items"]),
                "non_party_character_death_check_candidates": len(candidates["world_characters"]),
            },
        },
        "read_query_contract": {
            "source": "installed Shared.pak story_header.div",
            "names": list(READ_QUERY_NAMES),
            "max_batch_size": READ_MAX_BATCH,
            "signatures": query_signatures,
            "contracted_request_shape": {"key": "human correlation label", "name": "installed allowlisted query name", "inputs": "JSON primitives matching the installed input parameter types"},
        },
        "queries": queries,
        "uninstantiated_queries": [can_rest],
        "query_generation": {
            "query_count": len(queries),
            "max_queries": MAX_QUERY_COUNT,
            "dropped_by_query_name": dropped_queries,
            "batching": f"Split the query list into groups of at most {READ_MAX_BATCH} before sending read_batch requests.",
        },
        "coverage": {
            "decoded_scope": "The existing decoder supplies active-party and journal records. The catalog then uses its existing record-pair/value helpers over the same codec's LsfDocument to expose all CharacterFactory and ItemFactory records and selected item metadata.",
            "candidate_limits": candidates["limits"],
            "death_state": "Non-party character UUIDs are candidates for live CharacterIsDead/CharacterIsDeadOrFeign requests. No saved vitality value or other save field is treated as proof of death.",
            "semantic_limits": [
                "CharacterHasSkill is only a skill-membership query; it does not establish current usability.",
                "IsSkillActive has not been established as cooldown-free, memorized, or presently usable by this catalog.",
                "ItemHasOnUse is a candidate predicate and does not establish present usability or inventory access.",
                "GetStatusTurns receives a candidate party CHARACTERGUID UUID as GUIDSTRING; this does not establish that each character is the status source intended by the engine query.",
                "CharacterGetAttribute documentation lists valid names; CharacterGetBaseAttribute bounds and an identical implementation are not inferred here.",
            ],
            "discovery_gaps": [
                "Party skill and status keys recorded by the save rank ahead of installed story literals during bounded selection. Talent names are not decoded from saved PlayerUpgrade.Talents bitsets; talent queries use official documented names and installed story literals, not claims about which talents were learned.",
                "Ability candidates include official scripting enum values; the installed Shared and Origins Character.txt members confirm the listed subset. Other documentation values remain candidates, not claims that this installed game accepts them.",
                "The resource scan covers Shared.pak story header/story and Shared/Origins character stats; mod-specific definitions and Arena/Game Master package data are not scanned.",
                "World item metadata covers decoded ItemFactory records and is bounded at the reported cap. Party inventory requests use creator UUIDs from those records; saved ownership and quantity fields are comparison hints, not live facts.",
                "Non-party character candidates are not classified as dead from saved Vitality or other serialized fields. Their current state requires the prepared live death queries.",
                "The party inventory tree does not prove complete currently usable inventory; inventory iterators and ItemIsInPartyInventory/ItemIsInUserInventory remain excluded, including their MoveAndReport variants.",
                "CanUserRest is declared in the installed header but has no concrete request because the save and installed literal calls do not provide a verified rest consumable and both REAL parameters.",
                "The saved character PlayerUpgrade records contain bitset-shaped Talents fields without decoded per-talent names; no bit-to-talent mapping is applied.",
                "Quest/update candidates reflect serialized accepted journal entries and exact installed story literal pairs; they do not claim that the saved entry is still active in the running game.",
            ],
        },
    }


def _atomic_write(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", required=True, metavar="PATH", help="captured .lsv package or direct globals.lsf path")
    parser.add_argument("--output", required=True, metavar="PATH", help="write candidate catalog JSON here")
    args = parser.parse_args(argv)
    try:
        save_path = Path(args.save).expanduser().resolve(strict=True)
        if not save_path.is_file():
            raise CatalogError(f"save is not a regular file: {save_path}")
        output_path = Path(args.output).expanduser().absolute()
        if save_path == output_path.resolve(strict=False):
            raise CatalogError("--output must not overwrite the source save")
        catalog = _build_catalog(save_path)
        _atomic_write(output_path, catalog)
        print(
            f"Prepared {catalog['query_generation']['query_count']} candidate queries from "
            f"{save_path}; output: {output_path}"
        )
    except (CatalogError, OSError, ValueError, ImportError) as exc:
        parser.exit(2, f"validation catalog error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
