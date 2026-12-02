#!/usr/bin/env python3
"""Index installed DOS2 journal IDs and their Chinese UI text without live state."""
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
import xml.etree.ElementTree as ET
from typing import Any

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = LIVE_DIR.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

# PakResources uses the existing state-capture codec for LSPK decompression.
# The journal prototypes inside these packages are LSX XML, not LSF documents.
import pak_resources as resource_reader  # type: ignore[import-not-found]

BASE_PACKAGES = ("Shared.pak", "Origins.pak")
JOURNAL_SOURCE_SUFFIXES = {
    "quest_prototypes.lsx",
    "objective_prototypes.lsx",
    "questcategory_prototypes.lsx",
    "mystery_prototypes.lsx",
}
TITLE_HANDLE_ANCHOR = "he68c0356gcba4g43d3g993eg3c4d1753989c"
OBJECTIVE_ID_ANCHOR = "RC_DW_Meistr_Heist_Meistr"

# These calls declare QuestID/UpdateID pairs in the installed Osiris story.
# Match only active, line-start declarations; comment lines are not candidates.
_JOURNAL_DECLARATION = re.compile(
    r'^\s*DB_QuestDef_(State|UpdateEvent)\s*\(\s*"([^"\\]+)"\s*,\s*"([^"\\]+)"\s*(?:,\s*([^,)]+))?',
    re.MULTILINE,
)


class JournalCatalogError(ValueError):
    """An installed journal or localization resource is missing or malformed."""


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _data_dir() -> Path:
    configured = os.environ.get("DOS2_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return (
        Path.home()
        / "Library/Application Support/Steam/steamapps/common/Divinity Original Sin 2"
        / "Divinity - Original Sin 2.app/Contents/Data"
    )


def _attribute_map(node: ET.Element) -> dict[str, dict[str, str]]:
    return {
        attribute.get("id", ""): dict(attribute.attrib)
        for attribute in node.findall("attribute")
        if attribute.get("id")
    }


def _read_sources(data_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    prototype_documents: list[dict[str, Any]] = []
    script_definitions: list[dict[str, Any]] = []
    package_provenance = []

    for package_name in BASE_PACKAGES:
        package_path = data_dir / package_name
        if not package_path.is_file():
            raise JournalCatalogError(f"installed base-game package is missing: {package_path}")
        try:
            with resource_reader.PakResources(package_path) as archive:
                names = sorted(archive.entries)
                selected_journal_members = [
                    name for name in names
                    if "/story/journal/" in name.casefold()
                    and Path(name).name.casefold() in JOURNAL_SOURCE_SUFFIXES
                ]
                selected_goal_members = [
                    name for name in names
                    if "/story/rawfiles/goals/" in name.casefold()
                    and name.casefold().endswith(".txt")
                ]

                package_members = []
                for member in selected_journal_members:
                    raw = archive.read(member)
                    try:
                        root = ET.fromstring(raw)
                    except ET.ParseError as exc:
                        raise JournalCatalogError(f"cannot parse LSX journal member {member}: {exc}") from exc
                    prototype_documents.append({
                        "package": package_name,
                        "member": member,
                        "sha256": _sha256_bytes(raw),
                        "bytes": len(raw),
                        "root": root,
                    })
                    package_members.append({"name": member, "sha256": _sha256_bytes(raw), "bytes": len(raw)})

                for member in selected_goal_members:
                    raw = archive.read(member)
                    text = raw.decode("utf-8-sig", errors="replace")
                    matches = list(_JOURNAL_DECLARATION.finditer(text))
                    if not matches:
                        continue
                    script_definitions.append({
                        "package": package_name,
                        "member": member,
                        "sha256": _sha256_bytes(raw),
                        "bytes": len(raw),
                        "definitions": [match.groups() for match in matches],
                    })
                    package_members.append({"name": member, "sha256": _sha256_bytes(raw), "bytes": len(raw)})

        except (OSError, KeyError, ValueError) as exc:
            if isinstance(exc, JournalCatalogError):
                raise
            raise JournalCatalogError(f"cannot read installed package {package_path}: {exc}") from exc

        stat = package_path.stat()
        package_provenance.append({
            "name": package_name,
            "path": str(package_path.resolve()),
            "bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "members_used": package_members,
        })

    return prototype_documents, script_definitions, {
        "data_directory": str(data_dir),
        "packages": package_provenance,
        "member_hash_note": "SHA-256 hashes cover decompressed LSX/XML or goal-text member bytes.",
    }


def _read_chinese(data_dir: Path) -> tuple[dict[str, str], dict[str, Any]]:
    package_path = data_dir / "Localization/Chinese/Chinese.pak"
    if not package_path.is_file():
        raise JournalCatalogError(f"Chinese localization package is missing: {package_path}")
    member = "Localization/Chinese/chinese.xml"
    try:
        with resource_reader.PakResources(package_path) as archive:
            raw = archive.read(member)
        root = ET.fromstring(raw)
    except (OSError, KeyError, ValueError, ET.ParseError) as exc:
        raise JournalCatalogError(f"cannot read Chinese localization member {member}: {exc}") from exc

    translations = {}
    for entry in root.iter("content"):
        content_uid = entry.get("contentuid")
        if not content_uid:
            continue
        text = "".join(entry.itertext()).strip()
        if text:
            translations[content_uid] = text

    stat = package_path.stat()
    return translations, {
        "package_path": str(package_path.resolve()),
        "package_bytes": stat.st_size,
        "package_mtime_ns": stat.st_mtime_ns,
        "member": member,
        "member_sha256": _sha256_bytes(raw),
        "member_bytes": len(raw),
        "translation_entries": len(translations),
    }


def _localized_field(attribute: dict[str, str] | None, translations: dict[str, str]) -> dict[str, Any] | None:
    if attribute is None:
        return None
    handle = attribute.get("handle") or None
    source_text = attribute.get("value", "")
    translated = translations.get(handle) if handle else None
    return {
        "handle": handle,
        "source_text": source_text,
        "zh_cn": translated,
        "display_text": translated if translated is not None else source_text,
        "translation_status": "translated" if translated is not None else "source_text_fallback",
    }


def _parse_prototypes(
    documents: list[dict[str, Any]],
    translations: dict[str, str],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    quests: dict[str, dict[str, Any]] = {}
    objectives: dict[str, list[dict[str, Any]]] = {}
    categories = []

    for document in documents:
        member = document["member"]
        package = document["package"]
        root = document["root"]
        basename = Path(member).name.casefold()

        if basename == "objective_prototypes.lsx":
            for node in root.iter("node"):
                if node.get("id") != "Objective":
                    continue
                attributes = _attribute_map(node)
                objective_id = attributes.get("ObjectiveID", {}).get("value")
                if not objective_id:
                    continue
                objectives.setdefault(objective_id, []).append({
                    "objective_id": objective_id,
                    "description": _localized_field(attributes.get("Description"), translations),
                    "priority": attributes.get("Priority", {}).get("value"),
                    "package": package,
                    "member": member,
                })
            continue

        if basename == "questcategory_prototypes.lsx":
            for node in root.iter("node"):
                if node.get("id") not in {"Category", "QuestCategory"}:
                    continue
                attributes = _attribute_map(node)
                category_id = attributes.get("CategoryID", {}).get("value") or attributes.get("ID", {}).get("value")
                if not category_id:
                    continue
                label_field = next((attributes[key] for key in ("Description", "CategoryName", "Name", "Title") if key in attributes), None)
                categories.append({
                    "category_id": category_id,
                    "label": _localized_field(label_field, translations),
                    "package": package,
                    "member": member,
                })
            continue

        if basename == "quest_prototypes.lsx":
            for node in root.iter("node"):
                if node.get("id") != "Quest":
                    continue
                attributes = _attribute_map(node)
                quest_id = attributes.get("QuestID", {}).get("value")
                if not quest_id:
                    continue
                quest = quests.setdefault(quest_id, {
                    "quest_id": quest_id,
                    "titles": [],
                    "category_ids": [],
                    "main_quest_values": [],
                    "prototype_members": [],
                    "updates": {},
                })
                title = _localized_field(attributes.get("QuestTitle"), translations)
                if title is not None and title not in quest["titles"]:
                    quest["titles"].append(title)
                category_id = attributes.get("CategoryID", {}).get("value")
                if category_id and category_id not in quest["category_ids"]:
                    quest["category_ids"].append(category_id)
                main_quest = attributes.get("MainQuest", {}).get("value")
                if main_quest is not None and main_quest not in quest["main_quest_values"]:
                    quest["main_quest_values"].append(main_quest)
                if member not in quest["prototype_members"]:
                    quest["prototype_members"].append(member)

                for state in node.findall("./children/node"):
                    if state.get("id") != "QuestState":
                        continue
                    state_attributes = _attribute_map(state)
                    update_id = state_attributes.get("Status", {}).get("value")
                    if not update_id:
                        continue
                    objective_id = state_attributes.get("Objective", {}).get("value") or None
                    objective_rows = objectives.get(objective_id, []) if objective_id else []
                    row = {
                        "quest_id": quest_id,
                        "update_id": update_id,
                        "act": state_attributes.get("Act", {}).get("value"),
                        "state_description": _localized_field(state_attributes.get("Description"), translations),
                        "objective_id": objective_id,
                        "objective_texts": [item["description"] for item in objective_rows],
                        "prototype_member": member,
                        "script_definitions": [],
                    }
                    quest["updates"].setdefault(update_id, []).append(row)

    for quest in quests.values():
        for update_rows in quest["updates"].values():
            for row in update_rows:
                obj_id = row["objective_id"]
                if obj_id and not row["objective_texts"] and obj_id in objectives:
                    row["objective_texts"] = [item["description"] for item in objectives[obj_id]]
    return quests, objectives, categories


def _merge_script_definitions(
    quests: dict[str, dict[str, Any]],
    script_sources: list[dict[str, Any]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    definitions: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for source in script_sources:
        for kind, quest_id, update_id, raw_extra in source["definitions"]:
            key = (quest_id, update_id)
            extra = (raw_extra or "").strip()
            event_name = extra[1:-1] if kind == "UpdateEvent" and len(extra) >= 2 and extra[0] == '"' and extra[-1] == '"' else None
            definition = {
                "kind": "DB_QuestDef_" + kind,
                "event_name": event_name,
                "extra_argument": extra or None,
                "package": source["package"],
                "member": source["member"],
            }
            definitions.setdefault(key, []).append(definition)

    prototype_pairs = set()
    for quest_id, quest in quests.items():
        for update_id, rows in quest["updates"].items():
            prototype_pairs.add((quest_id, update_id))
            for row in rows:
                row["script_definitions"] = definitions.get((quest_id, update_id), [])

    for quest_id, update_id in sorted(set(definitions) - prototype_pairs):
        quest = quests.setdefault(quest_id, {
            "quest_id": quest_id,
            "titles": [],
            "category_ids": [],
            "main_quest_values": [],
            "prototype_members": [],
            "updates": {},
        })
        quest["updates"][update_id] = [{
            "quest_id": quest_id,
            "update_id": update_id,
            "act": None,
            "state_description": None,
            "objective_id": None,
            "objective_texts": [],
            "prototype_member": None,
            "script_definitions": definitions[(quest_id, update_id)],
            "text_status": "script_definition_without_quest_prototype_text",
        }]
    return definitions


def _build_catalog() -> dict[str, Any]:
    data_dir = _data_dir()
    documents, script_sources, packages = _read_sources(data_dir)
    translations, localization = _read_chinese(data_dir)
    quests, objectives, categories = _parse_prototypes(documents, translations)
    script_definitions = _merge_script_definitions(quests, script_sources)

    category_labels: dict[str, list[dict[str, Any]]] = {}
    for item in categories:
        category_labels.setdefault(item["category_id"], []).append(item["label"])

    quest_rows = []
    update_rows = []
    for quest_id in sorted(quests):
        quest = quests[quest_id]
        quest_row = {
            "quest_id": quest_id,
            "titles": quest["titles"],
            "category_ids": quest["category_ids"],
            "category_labels": [
                label for category_id in quest["category_ids"]
                for label in category_labels.get(category_id, [])
            ],
            "main_quest_values": quest["main_quest_values"],
            "prototype_members": quest["prototype_members"],
            "updates": [],
        }
        for update_id in sorted(quest["updates"]):
            for row in quest["updates"][update_id]:
                quest_row["updates"].append(row)
                update_rows.append({
                    "quest_id": quest_id,
                    "update_id": update_id,
                    "quest_titles": quest["titles"],
                    "state_description": row["state_description"],
                    "objective_id": row["objective_id"],
                    "objective_texts": row["objective_texts"],
                    "act": row["act"],
                    "prototype_member": row["prototype_member"],
                    "script_definitions": row["script_definitions"],
                    "text_status": row.get("text_status", "prototype_text_available"),
                })
        quest_rows.append(quest_row)

    objective_rows = [
        item
        for objective_id in sorted(objectives)
        for item in objectives[objective_id]
    ]
    quest_id_by_title_handle = {}
    for quest in quest_rows:
        for title in quest["titles"]:
            if title and title.get("handle"):
                quest_id_by_title_handle.setdefault(title["handle"], quest["quest_id"])
    anchor_updates = [
        row for row in update_rows
        if row["objective_id"] == OBJECTIVE_ID_ANCHOR
    ]
    anchor = {
        "strong_awakening": {
            "title_handle": TITLE_HANDLE_ANCHOR,
            "quest_id": quest_id_by_title_handle.get(TITLE_HANDLE_ANCHOR),
            "quest": next((quest for quest in quest_rows if quest["quest_id"] == quest_id_by_title_handle.get(TITLE_HANDLE_ANCHOR)), None),
        },
        "meistr_list_update": anchor_updates,
    }

    codec_module = getattr(resource_reader, "_codec", None)
    codec_path = Path(codec_module.__file__).resolve() if codec_module is not None else None
    reader_path = Path(resource_reader.__file__).resolve()
    return {
        "schema_version": 1,
        "catalog_kind": "installed static journal text index",
        "live_state_included": False,
        "lookup_contract": {
            "quest_key": "QuestID from live QuestAccepted/QuestHasUpdate candidate queries",
            "update_key": "QuestState.Status / UpdateID; the matching QuestID+UpdateID row supplies translated state and objective text",
            "note": "This file describes installed static definitions only. It contains no save-derived or live values.",
        },
        "provenance": {
            "packages": packages["packages"],
            "data_directory": packages["data_directory"],
            "localization": localization,
            "pak_reader_path": str(reader_path),
            "pak_reader_sha256": _sha256_file(reader_path),
            "codec_path": str(codec_path) if codec_path else None,
            "codec_sha256": _sha256_file(codec_path) if codec_path else None,
            "source_format_note": "PakResources and the existing state-capture codec decompress LSPK members. Quest/Objective prototypes are LSX XML and are parsed as XML; no LSV/LSF decoder is duplicated.",
            "goal_definition_member_count": len(script_sources),
            "goal_definition_members": [
                {"package": item["package"], "member": item["member"], "sha256": item["sha256"], "bytes": item["bytes"]}
                for item in script_sources
            ],
        },
        "quests": quest_rows,
        "quest_update_index": update_rows,
        "objectives": objective_rows,
        "categories": categories,
        "anchors": anchor,
        "counts": {
            "quest_ids": len(quest_rows),
            "quest_update_pairs": len({(row['quest_id'], row['update_id']) for row in update_rows}),
            "quest_update_rows": len(update_rows),
            "objective_ids": len(objectives),
            "script_defined_pairs": len(script_definitions),
            "translated_quest_titles": sum(1 for quest in quest_rows for title in quest["titles"] if title and title.get("zh_cn") is not None),
            "translated_state_descriptions": sum(1 for row in update_rows if row["state_description"] and row["state_description"].get("zh_cn") is not None),
            "translated_objectives": sum(1 for item in objective_rows if item["description"] and item["description"].get("zh_cn") is not None),
        },
        "coverage": {
            "definition_scope": "All Journal LSX prototype members in installed Shared.pak and Origins.pak, plus active DB_QuestDef_State/DB_QuestDef_UpdateEvent declarations in their Story/RawFiles/Goals text members.",
            "text_links": "QuestTitle and QuestState.Description handles link to Chinese localization contentuid entries; QuestState.Objective links to ObjectiveID and objective Description handles.",
            "missing_translation_behavior": "Missing Chinese contentuid entries retain the source English value and are labeled source_text_fallback; no Chinese text is invented.",
            "gaps": [
                "Quest/update declarations without a Journal prototype remain in quest_update_index with no title/objective translation and are marked script_definition_without_quest_prototype_text.",
                "The scan covers base Shared/Origins packages and the installed Chinese locale only; other mods, localization languages, and runtime-generated journal state are not included.",
                "Some QuestState rows may share an update ID but differ by Act or objective; rows are kept separately rather than merged into a single guessed display string.",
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
    parser.add_argument("--output", metavar="JSON", default=str(LIVE_DIR / "journal_catalog.json"), help="write static journal ID/text catalog here")
    args = parser.parse_args(argv)
    try:
        output_path = Path(args.output).expanduser().absolute()
        catalog = _build_catalog()
        _atomic_write(output_path, catalog)
        anchor = catalog["anchors"]["strong_awakening"]
        print(
            f"Indexed {catalog['counts']['quest_ids']} quests and "
            f"{catalog['counts']['quest_update_pairs']} quest/update pairs; "
            f"Strong Awakening={anchor['quest_id']}; output: {output_path}"
        )
    except (JournalCatalogError, OSError, ValueError) as exc:
        parser.exit(2, f"journal catalog error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
