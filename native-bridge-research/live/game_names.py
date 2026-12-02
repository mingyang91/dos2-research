#!/usr/bin/env python3
"""Build a Chinese DOS2 name index from installed game resources and snapshots."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = LIVE_DIR.parent
STATE_CAPTURE_DIR = PROJECT_DIR.parent / "state-capture"
for import_path in (PROJECT_DIR, LIVE_DIR, STATE_CAPTURE_DIR):
    if str(import_path) not in sys.path:
        sys.path.insert(0, str(import_path))

import decoder as state_decoder  # type: ignore[import-not-found]
import journal_catalog  # type: ignore[import-not-found]
import pak_resources  # type: ignore[import-not-found]

DEFAULT_DATA_DIR = (
    Path.home()
    / "Library/Application Support/Steam/steamapps/common/Divinity Original Sin 2"
    / "Divinity - Original Sin 2.app/Contents/Data"
)
DEFAULT_CATALOG = PROJECT_DIR / "runs/20261101_145839_50bfbb/query-inputs/quick7-catalog.json"
DEFAULT_PARTY_SNAPSHOTS = PROJECT_DIR / "runs/20261101_145839_50bfbb/party-native-snapshots.json"
DEFAULT_CHARACTER_READ = PROJECT_DIR / "runs/20261101_145839_50bfbb/character-read.json"
DEFAULT_TALENT_EVIDENCE = PROJECT_DIR / "runs/20261101_145839_50bfbb/talent-ui-verification.json"
DEFAULT_INVENTORY = PROJECT_DIR / "runs/20261101_180531_06549b/final-inventory-after-reload.json"
DEFAULT_CHARACTER_SNAPSHOT = PROJECT_DIR / "runs/20261101_180531_06549b/restored-character.json"
DEFAULT_SAVE = PROJECT_DIR / "runs/20261101_180531_06549b/home/Documents/Larian Studios/Divinity Original Sin 2 Definitive Edition/PlayerProfiles/famer/Savegames/Story/QuickSave_7/QuickSave_7.lsv"
DEFAULT_OUTPUT = LIVE_DIR / "game-names.json"

_ENTRY = re.compile(r'^new entry\s+"((?:[^"\\]|\\.)*)"', re.IGNORECASE)
_DIRECTIVE = re.compile(
    r'^(type|using|data)\s+"((?:[^"\\]|\\.)*)"(?:\s+"((?:[^"\\]|\\.)*)")?',
    re.IGNORECASE,
)
_HANDLE = re.compile(r"^h[0-9a-fg]{20,}$", re.IGNORECASE)
_ITEM_STAT_TYPES = {"object", "armor", "weapon", "shield", "potion", "item"}
_ITEM_TYPE_LABELS = {
    "ARM_Amulet": "护符",
    "ARM_Belt": "腰带",
    "ARM_Heavy_Boots": "重型靴子",
    "ARM_Heavy_Gloves": "重型手套",
    "ARM_Heavy_Helmet": "重型头盔",
    "ARM_Heavy_LowerBody": "重型下装",
    "ARM_Heavy_UpperBody": "重型上装",
    "ARM_Light_Boots": "轻型靴子",
    "ARM_Light_Gloves": "轻型手套",
    "ARM_Light_Helmet": "轻型头盔",
    "ARM_Light_LowerBody": "轻型下装",
    "ARM_Light_UpperBody": "轻型上装",
    "ARM_Mage_Boots": "法师靴子",
    "ARM_Mage_Gloves": "法师手套",
    "ARM_Mage_LowerBody": "法师下装",
    "ARM_Ring": "戒指",
    "ARM_UNIQUE_LoneWolfMark": "护符",
    "ARM_UNIQUE_RC_MageUpperBody": "法师上装",
    "Gen_Letter": "信件",
    "QUEST_FaceRipper": "任务物品",
    "QUEST_Godslayer_Shaft": "任务物品",
    "RC_DW_Tavern_Baran_Leveres_Ring": "戒指",
    "WPN_Bow": "弓",
    "WPN_Mace_1H": "单手钉头锤",
    "WPN_Mace_2H": "双手钉头锤",
    "WPN_PrimitiveHarpoon": "鱼叉",
    "WPN_Shield": "盾牌",
    "WPN_Staff_Fire": "法杖",
}

_TALENT_NAMES = {
    "AnimalEmpathy": "动物密友",
    "AttackOfOpportunity": "伺机而动",
    "Elf_CorpseEating": "食尸之人",
    "Elf_Lore": "先祖传承",
    "Human_Civil": "开源节流",
    "Human_Inventive": "心灵手巧",
    "Lizard_Persuasion": "伶牙俐齿",
    "Lizard_Resistance": "久经沙场",
    "Memory": "博闻强记",
    "Quest_SpidersKiss_Null": "蜘蛛之吻",
    "QuickStep": "轻兵锐卒",
    "Raistlin": "玻璃大炮",
    "ResistDead": "命不该绝",
    "Stench": "臭气熏天",
    "Zombie": "亡灵",
}
_TALENT_NAME_SOURCES = (
    {
        "url": "https://gist.github.com/LaughingLeader/3186b12b94e92dd192c970fa44d0f00b",
        "use": "Installed talent identifiers absent from the localized stat banks.",
    },
    {
        "url": "https://wiki.biligame.com/dos2/index.php?title=天赋图鉴&oldid=1435",
        "use": "Chinese display names for talent identifiers absent from the localized stat banks.",
    },
)

class GameNamesError(ValueError):
    """Installed names or captured identifier evidence could not be read."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _source_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(PROJECT_DIR.resolve()))
    except ValueError:
        return str(path.resolve())


def _decode_quoted(value: str) -> str:
    try:
        return json.loads('"' + value + '"')
    except json.JSONDecodeError as exc:
        raise GameNamesError(f"invalid quoted stats value: {value!r}") from exc


def _parse_stats(text: str, source: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    def finish() -> None:
        if current is not None:
            current["source"] = source
            records.append(current)

    for line in text.splitlines():
        entry = _ENTRY.match(line.strip())
        if entry:
            finish()
            current = {"id": _decode_quoted(entry.group(1)), "type": None, "parent": None, "fields": {}}
            continue
        if current is None:
            continue
        directive = _DIRECTIVE.match(line.strip())
        if not directive:
            continue
        kind = directive.group(1).lower()
        first = _decode_quoted(directive.group(2))
        second = _decode_quoted(directive.group(3)) if directive.group(3) is not None else None
        if kind == "type":
            current["type"] = first
        elif kind == "using":
            current["parent"] = first
        else:
            current["fields"][first] = second
    finish()
    return records


def _resolve_stat(
    stat_id: str,
    definitions: dict[str, list[dict[str, Any]]],
    active: frozenset[str] = frozenset(),
) -> tuple[dict[str, str], str | None]:
    records = definitions.get(stat_id)
    if not records or stat_id in active:
        return {}, None

    parent = next((record["parent"] for record in reversed(records) if record.get("parent")), None)
    fields, resolved_type = _resolve_stat(parent, definitions, active | {stat_id}) if parent else ({}, None)
    for record in records:
        if record.get("type"):
            resolved_type = record["type"]
        fields.update(record["fields"])
    return fields, resolved_type


def _extract_lsb_strings(data: bytes, strings_tool: str) -> list[str]:
    try:
        result = subprocess.run(
            [strings_tool, "-a", "-"], input=data, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise GameNamesError(f"cannot read installed localization string bank: {exc}") from exc
    return [line.strip() for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]


def _localized_bank_map(lines: list[str]) -> dict[str, str]:
    # LSB records expose their content UID immediately before the translated-string key.
    result: dict[str, str] = {}
    for index, value in enumerate(lines[:-1]):
        if _HANDLE.fullmatch(value):
            result[lines[index + 1]] = value
    return result


def _clean_label(text: str | None) -> str | None:
    if not text:
        return None
    label = text.strip()
    if len(label) > 1 and label.startswith("|") and label.endswith("|"):
        label = label[1:-1].strip()
    return label or None


def _localized(
    key: str | None,
    identifier: str,
    bank_handles: dict[str, str],
    translations: dict[str, str],
) -> str | None:
    for lookup in (key, identifier):
        if not lookup:
            continue
        handle = lookup if _HANDLE.fullmatch(lookup) else bank_handles.get(lookup)
        translated = _clean_label(translations.get(handle) if handle else None)
        if translated:
            return translated
    return None


def _attribute_values(node: Any) -> dict[str, Any]:
    return {name.casefold(): attribute.value for name, attribute in node.attrs.items()}


def _template_identifier(values: dict[str, Any]) -> str | None:
    for key in ("mapkey", "uuid", "templateid", "template_id", "id"):
        value = values.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _template_name(
    node: Any, bank_handles: dict[str, str], translations: dict[str, str]
) -> str | None:
    attribute = node.attrs.get("DisplayName")
    if attribute is None:
        return None
    if attribute.type == 28:
        raw = attribute.raw
        if len(raw) < 8:
            raise GameNamesError("truncated translated-string template attribute")
        value_length, = struct.unpack_from("<I", raw, 0)
        handle_length_offset = 4 + value_length
        if handle_length_offset + 4 > len(raw):
            raise GameNamesError("translated-string value length exceeds its template attribute")
        handle_length, = struct.unpack_from("<I", raw, handle_length_offset)
        handle_start = handle_length_offset + 4
        handle_end = handle_start + handle_length
        if handle_end > len(raw):
            raise GameNamesError("translated-string handle length exceeds its template attribute")
        handle = raw[handle_start:handle_end].split(b"\0", 1)[0].decode("utf-8")
        return _localized(handle, handle, bank_handles, translations)
    value = attribute.value
    if isinstance(value, str):
        return _localized(value, value, bank_handles, translations)
    return None


def _read_templates(
    package_name: str,
    archive: pak_resources.PakResources,
    member: str,
    bank_handles: dict[str, str],
    translations: dict[str, str],
    member_provenance: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    if member not in archive.entries:
        return {}, {"package": package_name, "status": "missing", "member": member}
    raw = archive.read(member)
    member_provenance.append({"name": member, "bytes": len(raw), "sha256": _sha256(raw)})
    templates: dict[str, dict[str, Any]] = {}
    try:
        document = pak_resources._codec.LsfDocument(raw)
    except (AttributeError, ValueError) as exc:
        return {}, {"package": package_name, "status": "unsupported", "member": member, "reason": str(exc)}

    for node in document.nodes:
        values = _attribute_values(node)
        template_id = _template_identifier(values)
        if not template_id:
            continue
        record = templates.setdefault(template_id, {})
        parent = next((values.get(key) for key in ("parenttemplateid", "parenttemplate_id", "parent") if values.get(key)), None)
        name = _template_name(node, bank_handles, translations)
        stat_id = values.get("stats")
        if isinstance(parent, str):
            record["parent"] = parent
        if isinstance(name, str):
            record["name"] = name
        if isinstance(stat_id, str) and stat_id:
            record["stats_id"] = stat_id
    return templates, {"package": package_name, "status": "read", "member": member, "templates": len(templates)}


def _resolve_template_name(
    template_id: str,
    templates: dict[str, dict[str, Any]],
    active: frozenset[str] = frozenset(),
) -> str | None:
    if template_id in active:
        return None
    record = templates.get(template_id)
    if not record:
        return None
    if record.get("name"):
        return record["name"]
    parent = record.get("parent")
    if isinstance(parent, str):
        return _resolve_template_name(parent, templates, active | {template_id})
    return None


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GameNamesError(f"cannot read input {path}: {exc}") from exc


def _origin_tag_name(origin_name: Any, bank_handles: dict[str, str], translations: dict[str, str]) -> str | None:
    aliases = {
        "Beast": "BEAST",
        "Fane": "FANE",
        "Ifan": "IFAN",
        "Lohse": "LOHSE",
        "RedPrince": "RED PRINCE",
        "Sebille": "SEBILLE",
    }
    if not isinstance(origin_name, str):
        return None
    key = aliases.get(origin_name, origin_name.upper())
    return _localized(key, key, bank_handles, translations)


def _descendants(document: Any, children: list[list[int]], node_index: int):
    pending = list(children[node_index])
    while pending:
        child = pending.pop()
        yield child
        pending.extend(children[child])


def _descendant_named(document: Any, children: list[list[int]], node_index: int, name: str) -> int | None:
    matches = [
        child for child in _descendants(document, children, node_index)
        if document.nodes[child].name == name
    ]
    if len(matches) > 1:
        raise GameNamesError(f"saved record has several {name} child nodes")
    return matches[0] if matches else None


def _read_saved_game_names(
    save_path: Path, bank_handles: dict[str, str], translations: dict[str, str]
) -> tuple[dict[str, str], dict[str, str], dict[str, Any]]:
    try:
        global_lsf, save_kind = state_decoder._capture_lsf(save_path)
        document = state_decoder.LsfDocument(global_lsf)
        roots, children = state_decoder._root_nodes(document)
        character_pairs = state_decoder._record_pairs(
            document, children, roots["Characters"], "CharacterFactory", "Characters", "Character"
        )
        item_pairs = state_decoder._record_pairs(document, children, roots["Items"], "ItemFactory", "Items", "Item")
    except Exception as exc:
        raise GameNamesError(f"cannot read saved CharacterFactory/ItemFactory records: {exc}") from exc

    character_names: dict[str, str] = {}
    for creator, node in character_pairs:
        guid = state_decoder._id(state_decoder._value(document, creator, "UUID"))
        if not guid:
            continue
        custom = _descendant_named(document, children, node, "PlayerCustomData")
        if custom is None:
            continue
        name = state_decoder._value(document, custom, "Name")
        if isinstance(name, str) and name.strip():
            character_names[guid] = name.strip()
            continue
        localized_origin = _origin_tag_name(
            state_decoder._value(document, custom, "OriginName"), bank_handles, translations
        )
        if localized_origin:
            character_names[guid] = localized_origin

    item_names: dict[str, str] = {}
    for _creator, node in item_pairs:
        guid = state_decoder._id(state_decoder._value(document, _creator, "UUID"))
        if not guid:
            continue
        candidates = [node, *_descendants(document, children, node)]
        for candidate_node in candidates:
            label = _template_name(document.nodes[candidate_node], bank_handles, translations)
            if label:
                item_names[guid] = label
                break
    return character_names, item_names, {
        "path": str(save_path.resolve()),
        "kind": save_kind,
        "character_records": len(character_pairs),
        "character_display_names": len(character_names),
        "character_name_field": "CharacterFactory.PlayerCustomData.Name",
        "item_records": len(item_pairs),
        "item_custom_display_names": len(item_names),
    }


def _collect_snapshot_ids(party_path: Path, character_path: Path) -> tuple[set[str], set[str]]:
    skills: set[str] = set()
    statuses: set[str] = set()
    for path in (party_path, character_path):
        document = _load_json(path)
        snapshots = document.values() if path == party_path and isinstance(document, dict) else (document,)
        for snapshot in snapshots:
            data = snapshot.get("data", {}) if isinstance(snapshot, dict) else {}
            if not isinstance(data, dict):
                continue
            for skill in data.get("skills", []):
                if isinstance(skill, dict) and isinstance(skill.get("id"), str):
                    skills.add(skill["id"])
            for status in data.get("statuses", []):
                if isinstance(status, dict) and isinstance(status.get("id"), str):
                    statuses.add(status["id"])
    return skills, statuses


def _read_actual_character_names(
    catalog: dict[str, Any], party_path: Path, character_read_path: Path,
    saved_names: dict[str, str], bank_handles: dict[str, str], translations: dict[str, str],
) -> tuple[dict[str, str], set[str]]:
    character_ids = {
        row["guid"]
        for row in catalog.get("candidates", {}).get("party_characters", [])
        if isinstance(row, dict) and isinstance(row.get("guid"), str)
    }
    snapshots = _load_json(party_path)
    if isinstance(snapshots, dict):
        character_ids.update(key for key in snapshots if isinstance(key, str))
    names = {guid: saved_names[guid] for guid in character_ids if guid in saved_names}
    query_document = _load_json(character_read_path)
    for result in query_document.get("results", []):
        if not isinstance(result, dict) or result.get("name") != "CharacterGetDisplayName":
            continue
        inputs = result.get("inputs", [])
        if not inputs or not isinstance(inputs[0], str) or inputs[0] not in character_ids:
            continue
        value = result.get("value")
        candidate = value if isinstance(value, str) else None
        if isinstance(value, dict):
            candidate = value.get("handle") or value.get("name") or value.get("value")
        label = _localized(candidate, candidate or "", bank_handles, translations)
        if label:
            names.setdefault(inputs[0], label)
    return names, character_ids


def _collect_talents(
    evidence_path: Path, character_read_path: Path
) -> tuple[dict[str, str], set[str], set[str], set[str]]:
    document = _load_json(evidence_path)
    ids = document.get("native_present_ids", [])
    names = document.get("ui_present_names", [])
    if not isinstance(ids, list) or not isinstance(names, list) or len(ids) != len(names):
        raise GameNamesError(f"talent evidence has inconsistent visible counts: {evidence_path}")
    if document.get("present_count_matches") is not True:
        raise GameNamesError(f"talent evidence does not confirm the visible count: {evidence_path}")
    visible_ids = {talent_id for talent_id in ids if isinstance(talent_id, str)}
    visible_names = {label.strip() for label in names if isinstance(label, str) and label.strip()}
    if len(visible_ids) != len(ids) or len(visible_names) != len(names):
        raise GameNamesError(f"talent evidence contains duplicate or empty visible entries: {evidence_path}")
    if { _TALENT_NAMES[talent_id] for talent_id in visible_ids if talent_id in _TALENT_NAMES } != visible_names:
        raise GameNamesError(f"localized talent names do not match the captured talent panel: {evidence_path}")

    character_read = _load_json(character_read_path)
    positive_ids = {
        result["inputs"][1]
        for result in character_read.get("results", [])
        if isinstance(result, dict)
        and result.get("name") == "CharacterHasTalent"
        and result.get("value") in (1, True)
        and isinstance(result.get("inputs"), list)
        and len(result["inputs"]) > 1
        and isinstance(result["inputs"][1], str)
    }
    all_ids = visible_ids | positive_ids
    mappings = {talent_id: _TALENT_NAMES[talent_id] for talent_id in all_ids if talent_id in _TALENT_NAMES}
    return mappings, all_ids, visible_ids, positive_ids


def _catalog_item_index(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    candidates = catalog.get("candidates", {})
    rows = candidates.get("world_item_metadata_candidates", [])
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("guid"), str):
            index[row["guid"]] = row
    for row in candidates.get("party_inventory_items", []):
        if isinstance(row, dict) and isinstance(row.get("guid"), str):
            index[row["guid"]] = row
    return index


def _item_fields(row: dict[str, Any]) -> tuple[str | None, str | None]:
    attributes = row.get("attributes", row.get("world_metadata", {}))
    attributes = attributes if isinstance(attributes, dict) else {}
    stat_id = row.get("stats_id") or attributes.get("Stats")
    template_id = row.get("template_id") or attributes.get("CurrentTemplate")
    return (stat_id if isinstance(stat_id, str) else None,
            template_id if isinstance(template_id, str) else None)


def _build_catalog(
    data_dir: Path,
    catalog_path: Path,
    party_snapshots_path: Path,
    character_read_path: Path,
    talent_evidence_path: Path,
    inventory_path: Path,
    character_snapshot_path: Path,
    save_path: Path,
) -> dict[str, Any]:
    strings_tool = shutil.which("strings")
    if not strings_tool:
        raise GameNamesError("the system 'strings' utility is required to index installed LSB names")

    translations, localization_provenance = journal_catalog._read_chinese(data_dir)
    bank_handles: dict[str, str] = {}
    definitions: dict[str, list[dict[str, Any]]] = {}
    package_provenance: list[dict[str, Any]] = []
    template_records: dict[str, dict[str, Any]] = {}
    template_sources: list[dict[str, Any]] = []
    package_specs = (
        ("Shared.pak", "Public/Shared/RootTemplates/_merged.lsf"),
        ("Origins.pak", "Public/DivinityOrigins_1301db3d-1f54-4e98-9be5-5094030916e4/RootTemplates/_merged.lsf"),
    )

    for package_name, template_member in package_specs:
        package_path = data_dir / package_name
        if not package_path.is_file():
            if package_name == "Shared.pak":
                raise GameNamesError(f"installed base package is missing: {package_path}")
            continue
        member_records: list[dict[str, Any]] = []
        with pak_resources.PakResources(package_path) as archive:
            for member in sorted(archive.entries):
                lower = member.casefold()
                if "/stats/generated/" in lower and lower.endswith(".txt"):
                    raw = archive.read(member)
                    member_records.append({"name": member, "bytes": len(raw), "sha256": _sha256(raw)})
                    source = f"{package_name}:{member}"
                    for record in _parse_stats(raw.decode("utf-8-sig"), source):
                        definitions.setdefault(record["id"], []).append(record)
                elif "/localization/" in lower and lower.endswith(".lsb"):
                    raw = archive.read(member)
                    member_records.append({"name": member, "bytes": len(raw), "sha256": _sha256(raw)})
                    bank_handles.update(_localized_bank_map(_extract_lsb_strings(raw, strings_tool)))
            template_members = [template_member]
            template_members.extend(
                member for member in sorted(archive.entries)
                if member != template_member
                and member.casefold().endswith(".lsf")
                and ("/items/" in member.casefold() or "/characters/" in member.casefold())
            )
            for member in template_members:
                found_templates, template_source = _read_templates(
                    package_name, archive, member, bank_handles, translations, member_records
                )
                for template_id, record in found_templates.items():
                    template_records.setdefault(template_id, {}).update(record)
                template_sources.append(template_source)
        stat = package_path.stat()
        package_provenance.append({
            "name": package_name,
            "path": str(package_path.resolve()),
            "bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "members_used": member_records,
        })

    saved_character_names, saved_item_names, saved_game_provenance = _read_saved_game_names(
        save_path, bank_handles, translations
    )
    resolved_stats: dict[str, tuple[dict[str, str], str | None]] = {}

    def fields_for(stat_id: str) -> tuple[dict[str, str], str | None]:
        if stat_id not in resolved_stats:
            resolved_stats[stat_id] = _resolve_stat(stat_id, definitions)
        return resolved_stats[stat_id]

    skills: dict[str, str] = {}
    statuses: dict[str, str] = {}
    item_stats: dict[str, str] = {}
    for stat_id in sorted(definitions):
        fields, stat_type = fields_for(stat_id)
        name = _localized(fields.get("DisplayName"), stat_id, bank_handles, translations)
        normalized_type = (stat_type or "").casefold()
        if normalized_type == "skilldata" and name:
            skills[stat_id] = name
        elif normalized_type == "statusdata" and name:
            statuses[stat_id] = name
        elif normalized_type in _ITEM_STAT_TYPES and name:
            item_stats[stat_id] = name

    catalog = _load_json(catalog_path)
    party_skill_ids, snapshot_status_ids = _collect_snapshot_ids(party_snapshots_path, character_snapshot_path)
    character_names, character_ids = _read_actual_character_names(
        catalog, party_snapshots_path, character_read_path, saved_character_names, bank_handles, translations
    )
    displayed_talents, actual_talent_ids, visible_talent_ids, positive_talent_ids = _collect_talents(
        talent_evidence_path, character_read_path
    )
    inventory_document = _load_json(inventory_path)
    inventory_rows = inventory_document.get("data", {}).get("items", [])
    if not isinstance(inventory_rows, list):
        raise GameNamesError(f"inventory snapshot has no item array: {inventory_path}")
    actual_item_ids = {
        row["guid"] for row in inventory_rows if isinstance(row, dict) and isinstance(row.get("guid"), str)
    }
    party_inventory_rows = catalog.get("candidates", {}).get("party_inventory_items", [])
    if not isinstance(party_inventory_rows, list):
        raise GameNamesError("saved catalog has no party inventory item list")
    party_inventory_item_ids = {
        row["guid"] for row in party_inventory_rows if isinstance(row, dict) and isinstance(row.get("guid"), str)
    }
    displayed_item_ids = actual_item_ids | party_inventory_item_ids
    item_index = _catalog_item_index(catalog)
    item_names: dict[str, str] = {}
    item_name_kinds: dict[str, str] = {}
    item_templates: dict[str, str] = {}
    item_details: dict[str, dict[str, Any]] = {}
    catalog_matched = 0
    stat_fallback_ids: list[str] = []
    type_only_item_ids: list[str] = []
    for item_id in sorted(displayed_item_ids):
        row = item_index.get(item_id)
        if row is None:
            item_details[item_id] = {"reason": "no saved-catalog metadata row"}
            continue
        catalog_matched += 1
        stat_id, template_id = _item_fields(row)
        saved_name = saved_item_names.get(item_id)
        template_name = _resolve_template_name(template_id, template_records) if template_id else None
        stats_name = item_stats.get(stat_id) if stat_id else None
        if saved_name:
            item_name, name_kind = saved_name, "localized"
        elif template_name:
            item_name, name_kind = template_name, "localized"
        elif stats_name:
            item_name, name_kind = stats_name, "localized"
            stat_fallback_ids.append(item_id)
        else:
            item_name = _ITEM_TYPE_LABELS.get(stat_id or "")
            name_kind = "type" if item_name else None
            if name_kind == "type":
                type_only_item_ids.append(item_id)
                item_details[item_id] = {
                    "reason": "generated name not read; showing a base type from the installed Stats family",
                    "stats_id": stat_id,
                    **({"template_id": template_id} if template_id else {}),
                }
            else:
                item_details[item_id] = {
                    "reason": "no localized display name or supported Stats-family base type",
                    **({"stats_id": stat_id} if stat_id else {}),
                    **({"template_id": template_id} if template_id else {}),
                }
        if item_name and name_kind:
            item_names[item_id] = item_name
            item_name_kinds[item_id] = name_kind
            if template_id and not saved_name and name_kind == "localized":
                item_templates[template_id] = template_name or stats_name or item_name

    status_name_aliases = {"LEADERSHIP": "SKILLBOOST_Leadership"}
    for status_id in snapshot_status_ids:
        if status_id not in statuses:
            alias = status_name_aliases.get(status_id)
            if alias:
                label = _localized(alias, status_id, bank_handles, translations)
                if label:
                    statuses[status_id] = label
    unresolved = {
        "characters": sorted(character_ids - character_names.keys()),
        "skills": sorted(party_skill_ids - skills.keys()),
        "items": sorted(displayed_item_ids - item_names.keys()),
        "statuses": sorted(snapshot_status_ids - statuses.keys()),
        "talents": sorted(visible_talent_ids - displayed_talents.keys()),
    }
    missing_positive_talents = sorted(positive_talent_ids - displayed_talents.keys())
    item_metadata = {item_id: item_index[item_id] for item_id in displayed_item_ids if item_id in item_index}
    item_template_ids = {
        template_id
        for row in item_metadata.values()
        for _, template_id in (_item_fields(row),)
        if template_id
    }
    template_unresolved = sorted(item_template_ids - item_templates.keys())

    evidence_paths = [catalog_path, party_snapshots_path, character_read_path, talent_evidence_path,
                      inventory_path, character_snapshot_path, save_path]
    source_files = [
        {"path": _source_path(path), "sha256": _sha256_file(path), "bytes": path.stat().st_size}
        for path in evidence_paths
    ]
    return {
        "language": "zh-CN",
        "provenance": {
            "method": "Installed Shared/Origins stats, localized string banks, Chinese XML, root and level-local templates, and saved catalog candidates.",
            "data_directory": str(data_dir.resolve()),
            "localization": localization_provenance,
            "packages": package_provenance,
            "template_readers": template_sources,
            "catalog_path": str(catalog_path.resolve()),
            "source_files": source_files,
            "saved_game": saved_game_provenance,
            "item_name_kinds": {
                "localized": "Saved ItemFactory DisplayName, template DisplayName, or installed localized item Stats name.",
                "type": "Base item type derived from the installed Stats family; generated item name was not read.",
            },
            "type_name_families": _ITEM_TYPE_LABELS,
            "lsb_string_extractor": {"command": strings_tool, "flags": ["-a", "-"]},
            "external_name_sources": list(_TALENT_NAME_SOURCES),
        },
        "characters": character_names,
        "skills": skills,
        "items": item_names,
        "item_name_kinds": item_name_kinds,
        "statuses": statuses,
        "talents": displayed_talents,
        "item_templates": item_templates,
        "item_stats": item_stats,
        "coverage": {
            "actual_displayed_ids": {
                "characters": sorted(character_ids),
                "skills": sorted(party_skill_ids),
                "items": sorted(displayed_item_ids),
                "statuses": sorted(snapshot_status_ids),
                "talents": sorted(visible_talent_ids),
            },
            "positive_native_talent_ids": sorted(positive_talent_ids),
            "candidate_party_inventory_ids": sorted(party_inventory_item_ids),
            "missing_actual_displayed_ids": unresolved,
            "missing_generated_item_names": sorted(type_only_item_ids),
            "missing_positive_talent_ids": missing_positive_talents,
            "type_only_item_ids": sorted(type_only_item_ids),
            "missing_item_details": item_details,
            "counts": {
                "characters": {"actual": len(character_ids), "mapped": len(character_names)},
                "skills": {"actual": len(party_skill_ids), "mapped": len(party_skill_ids & skills.keys())},
                "items": {
                    "actual_displayed": len(displayed_item_ids),
                    "current_snapshot": len(actual_item_ids),
                    "party_inventory_candidates": len(party_inventory_item_ids),
                    "catalog_matched": catalog_matched,
                    "mapped": len(item_names),
                    "localized": sum(kind == "localized" for kind in item_name_kinds.values()),
                    "type_only": len(type_only_item_ids),
                    "unmapped": len(displayed_item_ids - item_names.keys()),
                    "stat_name_fallback": len(stat_fallback_ids),
                },
                "statuses": {"actual": len(snapshot_status_ids), "mapped": len(snapshot_status_ids & statuses.keys())},
                "talents": {"visible_ui": len(visible_talent_ids),
                            "visible_ui_mapped": len(visible_talent_ids & displayed_talents.keys()),
                            "positive_native": len(positive_talent_ids),
                            "positive_native_mapped": len(positive_talent_ids & displayed_talents.keys())},
                "item_templates": {"actual": len(item_template_ids), "localized": len(item_templates),
                                   "without_template_name": len(template_unresolved)},
                "available_item_stats": len(item_stats),
            },
            "item_template_name_missing_ids": template_unresolved,
            "catalog_item_candidates": {
                "party_inventory_items": len(party_inventory_rows),
                "world_item_metadata_candidates": len(catalog.get("candidates", {}).get("world_item_metadata_candidates", [])),
            },
        }
    }


def _atomic_write(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("DOS2_DATA_DIR", DEFAULT_DATA_DIR)))
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--party-snapshots", type=Path, default=DEFAULT_PARTY_SNAPSHOTS)
    parser.add_argument("--character-read", type=Path, default=DEFAULT_CHARACTER_READ)
    parser.add_argument("--talent-evidence", type=Path, default=DEFAULT_TALENT_EVIDENCE)
    parser.add_argument("--inventory", type=Path, default=DEFAULT_INVENTORY)
    parser.add_argument("--character-snapshot", type=Path, default=DEFAULT_CHARACTER_SNAPSHOT)
    parser.add_argument("--save", type=Path, default=DEFAULT_SAVE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    try:
        document = _build_catalog(
            args.data_dir.expanduser().resolve(), args.catalog.expanduser().resolve(),
            args.party_snapshots.expanduser().resolve(), args.character_read.expanduser().resolve(),
            args.talent_evidence.expanduser().resolve(), args.inventory.expanduser().resolve(),
            args.character_snapshot.expanduser().resolve(), args.save.expanduser().resolve(),
        )
        _atomic_write(args.output.expanduser().resolve(), document)
    except (GameNamesError, OSError, ValueError, KeyError, ET.ParseError) as exc:
        parser.error(str(exc))
    missing = document["coverage"]["missing_actual_displayed_ids"]
    print(
        f"Wrote {args.output}: {sum(len(values) for values in (document['skills'], document['items'], document['statuses'], document['talents'], document['characters']))} names; "
        f"type-only item labels: {len(document['coverage']['type_only_item_ids'])}; "
        f"missing actual displayed IDs: " + ", ".join(f"{kind}={len(ids)}" for kind, ids in missing.items())
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
