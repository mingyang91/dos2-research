#!/usr/bin/env python3
"""Decode DOS2 global LSV/LSF captures into a JSON-safe state snapshot."""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
from pathlib import Path, PurePosixPath
import tempfile
from typing import Any

from codec import CodecError, LsfDocument, Package


class DecodeError(ValueError):
    """The capture is unsupported, incomplete, or structurally inconsistent."""


_REQUIRED_GLOBAL_ROOTS = ("Characters", "Items", "Inventories", "PartyManager", "Journal")
_SAFE_JSON_INTEGER = (1 << 53) - 1
_HANDLE_FIELDS = {
    "handle", "parent", "inventory", "party", "owner", "statussource", "source",
    "inflicter", "disputetarget", "originalownercharacter", "overrideweaponhandle",
}
_CHARACTER_ATTRIBUTES = ("Vitality", "Armor", "MagicArmor", "ActionPoints", "MaxVitalityPatchCheck")
_ITEM_ATTRIBUTES = (
    "CurrentTemplate", "CurrentTemplateType", "Stats", "Parent", "Slot", "Amount", "Inventory",
    "Vitality", "Armor", "LifeTime", "MaxVitalityPatchCheck", "MaxDurabilityPatchCheck",
    "owner", "OriginalOwnerCharacter", "ItemType",
    # World placement. `Level` is the level name an item serializes when it sits
    # in the world; a carried item serializes an empty Level and can still keep a
    # stale, non-zero `Translate`, so Level -- not the coordinate -- tells the two
    # apart. `Rotate`/`Scale` are kept beside it so one record describes a whole
    # world transform.
    "Translate", "Rotate", "Scale", "Level",
)
_SKILL_ATTRIBUTES = ("MapKey", "IsLearned", "IsActivated", "ActiveCooldown")


def _json_value(value: Any, field_name: str | None = None) -> Any:
    """Convert codec values without losing large IDs or hiding serialized bytes."""
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        field_key = field_name.casefold() if field_name else ""
        if field_key in _HANDLE_FIELDS or field_key.endswith("handle") or abs(value) > _SAFE_JSON_INTEGER:
            return str(value)
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DecodeError(f"non-finite serialized number in {field_name or 'value'}")
        return value
    if isinstance(value, (tuple, list)):
        return [_json_value(part) for part in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item, str(key)) for key, item in value.items()}
    raise DecodeError(f"unsupported decoded value type {type(value).__name__} in {field_name or 'value'}")


def _id(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return str(value)
    return str(value)


def _value(doc: LsfDocument, node_index: int, name: str, default: Any = None) -> Any:
    attr = doc.nodes[node_index].attrs.get(name)
    return attr.value if attr is not None else default


def _has(doc: LsfDocument, node_index: int, name: str) -> bool:
    return name in doc.nodes[node_index].attrs


def _attributes(doc: LsfDocument, node_index: int, names: tuple[str, ...] | None = None) -> dict[str, Any]:
    node = doc.nodes[node_index]
    selected = node.attrs.items() if names is None else ((name, node.attrs[name]) for name in names if name in node.attrs)
    return {name: _json_value(attr.value, name) for name, attr in selected}


def _children_named(doc: LsfDocument, children: list[list[int]], node_index: int, name: str) -> list[int]:
    return [child for child in children[node_index] if doc.nodes[child].name == name]


def _single_child(
    doc: LsfDocument,
    children: list[list[int]],
    node_index: int,
    name: str,
    *,
    required: bool = False,
) -> int | None:
    matches = _children_named(doc, children, node_index, name)
    if len(matches) > 1 or (required and not matches):
        raise DecodeError(f"expected one {name!r} node below {doc.nodes[node_index].name}, found {len(matches)}")
    return matches[0] if matches else None


def _root_nodes(doc: LsfDocument) -> tuple[dict[str, int], list[list[int]]]:
    children = [[] for _ in doc.nodes]
    roots = {}
    for index, node in enumerate(doc.nodes):
        if node.parent == -1:
            if node.name in roots:
                raise DecodeError(f"global LSF has duplicate root node {node.name!r}")
            roots[node.name] = index
        else:
            children[node.parent].append(index)
    missing = [name for name in _REQUIRED_GLOBAL_ROOTS if name not in roots]
    if missing:
        raise DecodeError("LSF is not a global save capture; missing required global roots: " + ", ".join(missing))
    return roots, children


def _record_pairs(
    doc: LsfDocument,
    children: list[list[int]],
    root_index: int,
    factory_name: str,
    values_name: str,
    value_node_name: str,
) -> list[tuple[int, int]]:
    factory = _single_child(doc, children, root_index, factory_name, required=True)
    creators_node = _single_child(doc, children, factory, "Creators", required=True)
    values_node = _single_child(doc, children, factory, values_name, required=True)
    creators = children[creators_node]
    values = children[values_node]
    if any(doc.nodes[index].name != "Creator" for index in creators):
        raise DecodeError(f"{factory_name}.Creators contains a non-Creator record")
    if any(doc.nodes[index].name != value_node_name for index in values):
        raise DecodeError(f"{factory_name}.{values_name} contains a non-{value_node_name} record")
    if len(creators) != len(values):
        raise DecodeError(f"{factory_name} Creator/value count differs")
    return list(zip(creators, values))


def _records_by_handle(
    doc: LsfDocument,
    pairs: list[tuple[int, int]],
    record_name: str,
) -> dict[Any, dict[str, Any]]:
    records = {}
    for creator, node in pairs:
        handle = _value(doc, creator, "Handle")
        if handle is None:
            raise DecodeError(f"{record_name} creator has no Handle")
        if handle in records:
            raise DecodeError(f"duplicate {record_name} handle {_id(handle)}")
        records[handle] = {"handle": handle, "creator": creator, "node": node}
    return records


def _active_party(
    doc: LsfDocument,
    children: list[list[int]],
    roots: dict[str, int],
    characters: dict[Any, dict[str, Any]],
) -> tuple[int, list[Any]]:
    party_manager = roots["PartyManager"]
    candidates = []
    for party_node in _children_named(doc, children, party_manager, "Party"):
        party_handle = _value(doc, party_node, "Handle")
        roster_node = _single_child(doc, children, party_node, "Characters")
        if roster_node is None:
            continue
        references = [
            _value(doc, ref, "Handle")
            for ref in children[roster_node]
            if doc.nodes[ref].name == "Character"
        ]
        if not references:
            continue
        if any(handle is None for handle in references) or len(set(references)) != len(references):
            continue
        valid = True
        for handle in references:
            record = characters.get(handle)
            if record is None:
                valid = False
                break
            node = record["node"]
            stats = _single_child(doc, children, node, "Stats")
            if (
                stats is None
                or _value(doc, stats, "InParty") is not True
                or _value(doc, node, "Party") != party_handle
            ):
                valid = False
                break
        if valid:
            candidates.append((party_node, references))
    if len(candidates) != 1:
        raise DecodeError(f"could not resolve exactly one active PartyManager roster; found {len(candidates)}")
    return candidates[0]


def _serialize_node_tree(doc: LsfDocument, children: list[list[int]], node_index: int) -> dict[str, Any]:
    node = doc.nodes[node_index]
    return {
        "name": node.name,
        "attributes": _attributes(doc, node_index),
        "children": [_serialize_node_tree(doc, children, child) for child in children[node_index]],
    }


def _character_statuses(doc: LsfDocument, children: list[list[int]], character_node: int) -> list[dict[str, Any]]:
    statuses = []
    for manager in _children_named(doc, children, character_node, "StatusManager"):
        pending_meta: dict[Any, list[int]] = {}
        for child in children[manager]:
            node = doc.nodes[child]
            if node.name == "StatusMeta":
                status_id = _value(doc, child, "ID")
                pending_meta.setdefault(status_id, []).append(child)
            elif node.name == "STATUS":
                status_id = _value(doc, child, "ID")
                meta = pending_meta.get(status_id, [])
                metadata = _attributes(doc, meta.pop(0)) if meta else None
                statuses.append({
                    "attributes": _attributes(doc, child),
                    "metadata": metadata,
                    "children": [_serialize_node_tree(doc, children, nested) for nested in children[child]],
                })
            else:
                # A nested STATUS record is retained even if a later save format wraps it.
                stack = list(children[child])
                while stack:
                    nested = stack.pop()
                    stack.extend(children[nested])
                    if doc.nodes[nested].name == "STATUS":
                        statuses.append({
                            "attributes": _attributes(doc, nested),
                            "metadata": None,
                            "children": [_serialize_node_tree(doc, children, item) for item in children[nested]],
                        })
    return statuses


def _character_skills(doc: LsfDocument, children: list[list[int]], character_node: int) -> list[dict[str, Any]]:
    skills = []
    for manager in _children_named(doc, children, character_node, "SkillManager"):
        for skill_node in _children_named(doc, children, manager, "Skills"):
            skills.append(_attributes(doc, skill_node, _SKILL_ATTRIBUTES))
    return skills


def _inventory_indexes(
    doc: LsfDocument,
    children: list[list[int]],
    roots: dict[str, int],
) -> tuple[dict[Any, dict[str, Any]], dict[Any, list[dict[str, Any]]], dict[Any, list[Any]], int]:
    inventory_pairs = _record_pairs(
        doc, children, roots["Inventories"], "InventoryFactory", "Inventories", "Inventory"
    )
    inventories = _records_by_handle(doc, inventory_pairs, "inventory")
    inventories_by_parent: dict[Any, list[Any]] = {}
    for handle, inventory in inventories.items():
        parent = _value(doc, inventory["node"], "Parent")
        inventories_by_parent.setdefault(parent, []).append(handle)
    item_pairs = _record_pairs(doc, children, roots["Items"], "ItemFactory", "Items", "Item")
    items = _records_by_handle(doc, item_pairs, "item")
    items_by_parent: dict[Any, list[dict[str, Any]]] = {}
    for item in items.values():
        parent = _value(doc, item["node"], "Parent")
        if parent is not None:
            items_by_parent.setdefault(parent, []).append(item)
    return inventories, items_by_parent, inventories_by_parent, len(items)


def _inventory_tree(
    doc: LsfDocument,
    children: list[list[int]],
    inventory_handle: Any,
    inventories: dict[Any, dict[str, Any]],
    inventories_by_parent: dict[Any, list[Any]],
    items_by_parent: dict[Any, list[dict[str, Any]]],
    visited: set[Any],
    item_counts: dict[str, int],
    *,
    expected_parent: Any,
    owner_type: str,
) -> dict[str, Any]:
    inventory = inventories.get(inventory_handle)
    if inventory is None:
        raise DecodeError(f"missing inventory record {_id(inventory_handle)}")
    if inventory_handle in visited:
        raise DecodeError(f"inventory cycle or repeated ownership at {_id(inventory_handle)}")
    visited.add(inventory_handle)
    inventory_node = inventory["node"]
    parent = _value(doc, inventory_node, "Parent")
    if parent != expected_parent:
        raise DecodeError(f"inventory {_id(inventory_handle)} owner does not match its serialized Parent")
    owner_key = "character_id" if owner_type == "character" else "item_id"
    output = {
        "id": _id(inventory_handle),
        "EquipmentSlots": _json_value(_value(doc, inventory_node, "EquipmentSlots"), "EquipmentSlots"),
        "owner": {"type": owner_type, owner_key: _id(expected_parent)},
        "items": [],
    }
    slots = _value(doc, inventory_node, "EquipmentSlots")
    for item in items_by_parent.get(inventory_handle, []):
        node = item["node"]
        handle = item["handle"]
        slot = _value(doc, node, "Slot")
        is_equipment_slot = isinstance(slot, int) and not isinstance(slot, bool) and isinstance(slots, int) and 0 <= slot < slots
        is_inventory_slot = isinstance(slot, int) and not isinstance(slot, bool) and isinstance(slots, int) and slot >= slots
        item_record: dict[str, Any] = {
            "id": _id(handle),
            "template_id": _id(_value(doc, node, "CurrentTemplate")),
            "stats_id": _value(doc, node, "Stats"),
            "display_name": None,
            "attributes": _attributes(doc, node, _ITEM_ATTRIBUTES),
            "slot_placement": "equipment" if is_equipment_slot else "inventory" if is_inventory_slot else "unspecified",
            "container_inventory": None,
        }
        nested_handles = inventories_by_parent.get(handle, [])
        if len(nested_handles) > 1:
            raise DecodeError(f"item {_id(handle)} owns multiple inventory records")
        declared_inventory = _value(doc, node, "Inventory")
        if declared_inventory not in (None, 0, "") and nested_handles != [declared_inventory]:
            raise DecodeError(f"item {_id(handle)} inventory reference disagrees with Inventory.Parent")
        if nested_handles:
            nested = _inventory_tree(
                doc, children, nested_handles[0], inventories, inventories_by_parent,
                items_by_parent, visited, item_counts, expected_parent=handle, owner_type="container",
            )
            item_record["container_inventory"] = nested
            item_counts["nested_inventories"] += 1
        item_counts["items"] += 1
        if owner_type == "container":
            item_counts["nested_items"] += 1
        output["items"].append(item_record)
    return output


def _journal(doc: LsfDocument, children: list[list[int]], root_index: int) -> dict[str, Any]:
    quests_root = _single_child(doc, children, root_index, "Quests", required=True)
    scopes = []
    for scope_node in _children_named(doc, children, quests_root, "Quests"):
        raw_character = _value(doc, scope_node, "Character")
        scope_character = _id(raw_character)
        accepted_quests = []
        for accepted in _children_named(doc, children, scope_node, "AcceptedQuest"):
            accepted_record = _attributes(doc, accepted)
            map_values = []
            for map_value in _children_named(doc, children, accepted, "MapValue"):
                quest_records = []
                for quest in _children_named(doc, children, map_value, "Quest"):
                    record = _attributes(doc, quest)
                    for child_name in ("ActivatedState", "ActivatedCharacters"):
                        records = _children_named(doc, children, quest, child_name)
                        if records:
                            record[child_name] = [_attributes(doc, item) for item in records]
                    quest_records.append(record)
                map_values.append({
                    "attributes": _attributes(doc, map_value),
                    "Quest": quest_records,
                })
            accepted_record["MapValue"] = map_values
            accepted_quests.append(accepted_record)
        scopes.append({
            "Character": _json_value(raw_character, "Character"),
            "scope": {
                "type": "global" if raw_character in (None, "") else "character",
                "character_id": None if raw_character in (None, "") else scope_character,
            },
            "AcceptedQuest": accepted_quests,
        })
    return {
        "CurrentGameTime": _json_value(_value(doc, root_index, "CurrentGameTime"), "CurrentGameTime"),
        "Quests": scopes,
    }


def _capture_lsf(path: Path) -> tuple[bytes, str]:
    try:
        blob = path.read_bytes()
    except OSError as exc:
        raise DecodeError(f"cannot read capture {path}: {exc}") from exc
    if blob[:4] == b"LSOF":
        return blob, "lsf"
    try:
        package = Package(blob)
    except CodecError as exc:
        raise DecodeError(f"unsupported capture package or LSF: {exc}") from exc
    matches = [
        name for name in package.files
        if PurePosixPath(name.replace("\\", "/")).name.casefold() == "globals.lsf"
    ]
    if len(matches) != 1:
        if not matches:
            raise DecodeError("LSPK capture has no globals.lsf member; it is not a supported global save capture")
        raise DecodeError("LSPK capture has multiple globals.lsf members; global document is ambiguous")
    return package.files[matches[0]], "lsv"


def decode_capture(path: str | os.PathLike, *, source: str | os.PathLike | None = None, request_id: str | None = None) -> dict[str, Any]:
    """Decode a captured global LSV package or direct globals LSF into schema version 1."""
    capture_path = Path(path).expanduser()
    try:
        global_lsf, kind = _capture_lsf(capture_path)
        doc = LsfDocument(global_lsf)
    except CodecError as exc:
        raise DecodeError(f"unsupported global LSF encoding: {exc}") from exc
    roots, children = _root_nodes(doc)

    character_pairs = _record_pairs(
        doc, children, roots["Characters"], "CharacterFactory", "Characters", "Character"
    )
    characters = _records_by_handle(doc, character_pairs, "character")
    inventories, items_by_parent, inventories_by_parent, global_item_count = _inventory_indexes(doc, children, roots)
    party_node, roster = _active_party(doc, children, roots, characters)
    party_handle = _value(doc, party_node, "Handle")
    visited_inventories: set[Any] = set()
    inventory_counts = {"items": 0, "nested_items": 0, "nested_inventories": 0}
    party_characters = []
    root_inventory_count = 0
    for handle in roster:
        character = characters[handle]
        node = character["node"]
        creator = character["creator"]
        stats_node = _single_child(doc, children, node, "Stats", required=True)
        inventory_handle = _value(doc, node, "Inventory")
        if inventory_handle is None:
            matching = [
                inv_handle for inv_handle, inv in inventories.items()
                if _value(doc, inv["node"], "Parent") == handle
            ]
            if len(matching) != 1:
                raise DecodeError(f"could not identify exactly one inventory for party character {_id(handle)}")
            inventory_handle = matching[0]
        inventory = _inventory_tree(
            doc, children, inventory_handle, inventories, inventories_by_parent, items_by_parent,
            visited_inventories, inventory_counts, expected_parent=handle, owner_type="character",
        )
        root_inventory_count += 1
        identity = {
            "uuid": _id(_value(doc, creator, "UUID")),
            "template_id": _id(_value(doc, creator, "TemplateID")),
            "current_template_id": _id(_value(doc, node, "CurrentTemplate")),
            "stats_id": _value(doc, node, "Stats"),
            "display_name": None,
        }
        party_characters.append({
            "handle": _id(handle),
            "identity": identity,
            "stats_flags": _attributes(doc, stats_node, ("IsPlayer", "InParty")),
            "attributes": _attributes(doc, node, _CHARACTER_ATTRIBUTES),
            "statuses": _character_statuses(doc, children, node),
            "skills": _character_skills(doc, children, node),
            "inventory": inventory,
        })

    journal = _journal(doc, children, roots["Journal"])
    capture = {
        "path": str(capture_path.absolute()),
        "source": str(source) if source is not None else None,
        "request_id": request_id,
        "kind": kind,
    }
    return {
        "schema_version": 1,
        "capture": capture,
        "game_time": {"CurrentGameTime": journal["CurrentGameTime"]},
        "party": {
            "handle": _id(party_handle),
            "id": _id(_value(doc, party_node, "ID")),
            "PartyExperience": _json_value(_value(doc, party_node, "PartyExperience"), "PartyExperience"),
            "characters": [_id(handle) for handle in roster],
        },
        "counts": {
            "global": {
                "characters": len(characters),
                "items": global_item_count,
                "inventories": len(inventories),
            },
            "party": {
                "characters": len(party_characters),
                "root_inventories": root_inventory_count,
                "nested_inventories": inventory_counts["nested_inventories"],
                "inventory_items": inventory_counts["items"],
                "nested_inventory_items": inventory_counts["nested_items"],
            },
        },
        "characters": party_characters,
        "journal": journal,
    }


def _atomic_json_write(path: Path, document: dict[str, Any]) -> None:
    destination = path.expanduser().absolute()
    destination.parent.stat()
    payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    fd, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, destination)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _summary(document: dict[str, Any]) -> str:
    counts = document["counts"]["party"]
    return (
        f"Decoded {document['capture']['kind']} capture: {counts['characters']} party characters, "
        f"{counts['inventory_items']} party inventory items including nested containers."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="captured .lsv package or direct globals.lsf path")
    parser.add_argument("--output", metavar="JSON", help="atomically write JSON here and print a short summary")
    args = parser.parse_args(argv)
    try:
        document = decode_capture(args.path)
        if args.output:
            capture_path = Path(args.path).expanduser().resolve()
            output_path = Path(args.output).expanduser().resolve()
            if capture_path == output_path:
                raise DecodeError("--output must not overwrite the captured save")
            _atomic_json_write(Path(args.output), document)
            print(f"{_summary(document)} Output: {Path(args.output).expanduser().absolute()}")
        else:
            print(json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False))
    except (CodecError, DecodeError, OSError, ValueError) as exc:
        parser.exit(2, f"decoder error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
