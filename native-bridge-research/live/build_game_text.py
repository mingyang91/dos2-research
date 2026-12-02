#!/usr/bin/env python3
"""Build live/game-text.json: Chinese status, talent and character names.

Every name here comes out of the installed game.  The chain is the same one
game_names.py already uses for items:

    stat entry            -> data "DisplayName" "<key>"
    <key>                 -> localization .lsb string bank -> contentuid
    contentuid            -> Localization/Chinese/chinese.xml -> Chinese text

Statuses carry their key in the stats text, so they resolve end to end.
Character names do not: a character stat entry has no DisplayName.  The name
lives on the character template that points at the stat (`Stats` attribute), so
the generator walks every `/characters/*.lsf` member of Shared.pak and
Origins.pak and joins template DisplayName to stat id.  A stat id shared by
several templates with different names is kept aside as ambiguous instead of
guessing one.

Talents are the exception.  They are engine built-ins: no stats text defines
one, and no localization bank in any readable package carries the display key
(see scan_talent_members.py: every member of every readable package, scanned).
What the install does carry is (a) the talent ids it actually uses, in NPC
`Talents` stat fields, character-creation presets and story `CharacterHasTalent`
calls, and (b) the English display text, in english.xml plus the client's
built-in table, which joins to chinese.xml.  So the id set comes from the
install, the id -> English step is the game's own camel-case naming convention
(or the small curated map for the ids that were renamed), and every Chinese
value is looked up in the string table.  The ids the install uses but whose
English text cannot be matched are listed in `coverage.talents.missing_ids`
rather than guessed.

The output is deterministic: packages and members are sorted, JSON is written
with sort_keys, and the sha256 of the result is printed.  Run it twice and the
two files are byte-identical.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = LIVE_DIR.parent
for import_path in (PROJECT_DIR, LIVE_DIR):
    if str(import_path) not in sys.path:
        sys.path.insert(0, str(import_path))

import game_names  # type: ignore[import-not-found]
import journal_catalog  # type: ignore[import-not-found]
import pak_resources  # type: ignore[import-not-found]

DEFAULT_DATA_DIR = game_names.DEFAULT_DATA_DIR
DEFAULT_OUTPUT = LIVE_DIR / "game-text.json"

# The two packages that carry the base game's stats, localization banks and
# character templates.  Level-local character templates live inside them too.
PACKAGES = ("Shared.pak", "Origins.pak")

# Talent ids seen on a party in this save, with the English text the game shows
# for them.  The ids come from the save and from the documented identifier list
# (https://gist.github.com/LaughingLeader/3186b12b94e92dd192c970fa44d0f00b,
# already listed as an external source in game_names.py); the English text is
# what `english.xml` / the client's built-in string table gives that id.
# Nothing below is a Chinese name: the Chinese is looked up in the string table.
TALENT_ENGLISH_NAMES = {
    "AnimalEmpathy": "Pet Pal",
    "AttackOfOpportunity": "Opportunist",
    "Elf_CorpseEating": "Corpse Eater",
    "Elf_Lore": "Ancestral Knowledge",
    "Human_Civil": "Thrifty",
    "Human_Inventive": "Ingenious",
    "Lizard_Persuasion": "Spellsong",
    "Lizard_Resistance": "Refined",
    "Memory": "Mnemonic",
    "Quest_SpidersKiss_Null": "Kissed by the Spider",
    "QuickStep": "Quick Step",
    "Raistlin": "Glass Cannon",
    "ResistDead": "Comeback Kid",
    "Stench": "Stench",
    "Zombie": "Zombie",
    # Renamed talents the install itself uses (NPC blocks and presets); the
    # English text is the game's own, the Chinese still comes from the table.
    "FaroutDude": "Far Out Man",
    "NoAttackOfOpportunity": "Avoid Opportunists",
    "RangerLoreArrowRecover": "Arrow Recovery",
    "Dwarf_Sturdy": "Sturdy",
    "Dwarf_Sneaking": "Dwarven Guile",
}

# The game's own talent panel, captured in runs/20261101_145839_50bfbb/
# talent-ui-verification.json (screenshot talents-ui-verified.png).  Used only
# to break a tie when several installed strings translate the same English
# talent name differently; the value still has to be one the string table
# produced, never a new one.
TALENT_PANEL_NAMES = {
    "AnimalEmpathy": "动物密友",
    "Human_Civil": "开源节流",
    "Human_Inventive": "心灵手巧",
    "Quest_SpidersKiss_Null": "蜘蛛之吻",
    "QuickStep": "轻兵锐卒",
    "ResistDead": "命不该绝",
}

# Origin characters are not named by a character template: the saved
# PlayerCustomData carries the origin tag instead.  The tag is a localized
# string key, so it resolves through the same bank.
ORIGIN_TAGS = {
    "RC_Beast": "Beast",
    "RC_Fane": "Fane",
    "RC_Ifan": "Ifan",
    "RC_Lohse": "Lohse",
    "RC_RedPrince": "RedPrince",
    "RC_Sebille": "Sebille",
}

# Some translated strings keep the game's formatting marks, so the display text
# is the same word with bars or brackets around it.
NAME_VARIANTS = ("{name}", "|{name}|", "[{name}]")


class GameTextError(ValueError):
    """Installed localization could not be read."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(PROJECT_DIR.resolve()))
    except ValueError:
        return str(path.resolve())


def _read_english(data_dir: Path) -> tuple[dict[str, str], dict[str, Any]]:
    """contentuid -> English text from the installed English localization."""
    package_path = data_dir / "Localization/English.pak"
    member = "Localization/English/english.xml"
    if not package_path.is_file():
        raise GameTextError(f"English localization package is missing: {package_path}")
    try:
        with pak_resources.PakResources(package_path) as archive:
            raw = archive.read(member)
        root = ET.fromstring(raw)
    except (OSError, KeyError, ValueError, ET.ParseError) as exc:
        raise GameTextError(f"cannot read English localization member {member}: {exc}") from exc
    translations: dict[str, str] = {}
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
        "member_sha256": _sha256(raw),
        "member_bytes": len(raw),
        "translation_entries": len(translations),
    }


def _read_client_strings(
    data_dir: Path
) -> tuple[dict[str, list[str]], dict[str, Any]]:
    """English text -> contentuids from the client's built-in string table.

    Some strings that chinese.xml translates never reach english.xml; the client
    carries them in a flat table of NUL-terminated strings where each text is
    followed by its contentuid (the same shape a localization .lsb has).  The
    table is scanned in place and only exact text matches are used, so a
    misaligned pair elsewhere in the file cannot produce a name.
    """
    executable = data_dir.parent / "MacOS/Divinity - Original Sin 2"
    if not executable.is_file():
        return {}, {"path": str(executable), "status": "missing"}
    raw = executable.read_bytes()
    handle = game_names._HANDLE
    by_text: dict[str, list[str]] = {}
    tokens = raw.split(b"\x00")
    pairs = 0
    for index in range(len(tokens) - 1):
        content_uid = tokens[index].decode("ascii", "ignore")
        if not content_uid or not handle.fullmatch(content_uid):
            continue
        # The client's table is contentuid first, text second: the entry reads
        # h8637e196...\0Pet Pal\0.
        text = tokens[index + 1].decode("utf-8", "ignore").strip()
        if not text or len(text) > 120 or handle.fullmatch(text):
            continue
        pairs += 1
        bucket = by_text.setdefault(text, [])
        if content_uid not in bucket:
            bucket.append(content_uid)
    return by_text, {
        "path": str(executable.resolve()),
        "bytes": len(raw),
        "sha256": _sha256(raw),
        "text_handle_pairs": pairs,
        "distinct_texts": len(by_text),
        "method": "NUL-separated tokens; a contentuid token followed by a text token is a pair.",
    }


def _read_stat_definitions(
    data_dir: Path,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    definitions: dict[str, list[dict[str, Any]]] = {}
    provenance: list[dict[str, Any]] = []
    for package_name in PACKAGES:
        package_path = data_dir / package_name
        if not package_path.is_file():
            if package_name == "Shared.pak":
                raise GameTextError(f"installed base package is missing: {package_path}")
            continue
        members_used: list[dict[str, Any]] = []
        with pak_resources.PakResources(package_path) as archive:
            for member in sorted(archive.entries):
                lower = member.casefold()
                if "/stats/generated/" not in lower or not lower.endswith(".txt"):
                    continue
                raw = archive.read(member)
                members_used.append({"name": member, "bytes": len(raw), "sha256": _sha256(raw)})
                source = f"{package_name}:{member}"
                for record in game_names._parse_stats(raw.decode("utf-8-sig"), source):
                    definitions.setdefault(record["id"], []).append(record)
        stat = package_path.stat()
        provenance.append({
            "name": package_name,
            "path": str(package_path.resolve()),
            "bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "stats_members": members_used,
        })
    return definitions, provenance


def _read_string_banks(
    data_dir: Path, strings_tool: str
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """key -> contentuid from every localization .lsb member of both packages."""
    bank_handles: dict[str, str] = {}
    provenance: list[dict[str, Any]] = []
    for package_name in PACKAGES:
        package_path = data_dir / package_name
        if not package_path.is_file():
            continue
        members_used: list[dict[str, Any]] = []
        with pak_resources.PakResources(package_path) as archive:
            for member in sorted(archive.entries):
                lower = member.casefold()
                if "/localization/" not in lower or not lower.endswith(".lsb"):
                    continue
                raw = archive.read(member)
                members_used.append({"name": member, "bytes": len(raw), "sha256": _sha256(raw)})
                bank_handles.update(
                    game_names._localized_bank_map(game_names._extract_lsb_strings(raw, strings_tool))
                )
        provenance.append({"name": package_name, "members": members_used})
    return bank_handles, provenance


def _read_character_templates(
    data_dir: Path,
    bank_handles: dict[str, str],
    translations: dict[str, str],
) -> tuple[dict[str, set[str]], dict[str, str], dict[str, Any]]:
    """Join character template DisplayName to the stat id it points at."""
    stat_names: dict[str, set[str]] = {}
    template_names: dict[str, str] = {}
    scanned = 0
    unreadable: list[str] = []
    templates_used: list[dict[str, Any]] = []
    for package_name in PACKAGES:
        package_path = data_dir / package_name
        if not package_path.is_file():
            continue
        members_used: list[dict[str, Any]] = []
        with pak_resources.PakResources(package_path) as archive:
            for member in sorted(archive.entries):
                lower = member.casefold()
                if "/characters/" not in lower or not lower.endswith(".lsf"):
                    continue
                raw = archive.read(member)
                members_used.append({"name": member, "bytes": len(raw), "sha256": _sha256(raw)})
                try:
                    document = pak_resources._codec.LsfDocument(raw)
                except (AttributeError, ValueError) as exc:
                    unreadable.append(f"{package_name}:{member}: {exc}")
                    continue
                scanned += 1
                for node in document.nodes:
                    values = game_names._attribute_values(node)
                    name = game_names._template_name(node, bank_handles, translations)
                    template_id = game_names._template_identifier(values)
                    if template_id and name:
                        template_names.setdefault(template_id, name)
                    stat_id = values.get("stats")
                    if isinstance(stat_id, str) and stat_id and name:
                        stat_names.setdefault(stat_id, set()).add(name)
        templates_used.append({"name": package_name, "members": members_used})
    return stat_names, template_names, {
        "template_files_scanned": scanned,
        "unreadable_files": unreadable,
        "packages": templates_used,
    }


def _string_lookup(
    translations: dict[str, str], bank_handles: dict[str, str], key: str | None, identifier: str
) -> str | None:
    return game_names._localized(key, identifier, bank_handles, translations)


def _localized_statuses(
    definitions: dict[str, list[dict[str, Any]]],
    bank_handles: dict[str, str],
    translations: dict[str, str],
) -> tuple[dict[str, str], dict[str, Any]]:
    statuses: dict[str, str] = {}
    total = 0
    missing: list[str] = []
    for stat_id in sorted(definitions):
        fields, stat_type = game_names._resolve_stat(stat_id, definitions)
        if (stat_type or "").casefold() != "statusdata":
            continue
        total += 1
        name = _string_lookup(translations, bank_handles, fields.get("DisplayName"), stat_id)
        if name:
            statuses[stat_id] = name
        else:
            missing.append(stat_id)
    return statuses, {"installed": total, "mapped": len(statuses), "missing_ids": missing}


def _localized_characters(
    definitions: dict[str, list[dict[str, Any]]],
    stat_names: dict[str, set[str]],
    template_names: dict[str, str],
    scan: dict[str, Any],
    bank_handles: dict[str, str],
    translations: dict[str, str],
) -> tuple[dict[str, str], dict[str, Any]]:
    character_ids = [
        stat_id for stat_id in sorted(definitions)
        if (game_names._resolve_stat(stat_id, definitions)[1] or "").casefold() == "character"
    ]
    names: dict[str, str] = {}
    ambiguous: dict[str, list[str]] = {}
    for stat_id, found in sorted(stat_names.items()):
        if len(found) == 1:
            names[stat_id] = next(iter(found))
        else:
            ambiguous[stat_id] = sorted(found)
    for stat_id, origin in sorted(ORIGIN_TAGS.items()):
        localized = game_names._origin_tag_name(origin, bank_handles, translations)
        if localized:
            names.setdefault(stat_id, localized)
    missing = [stat_id for stat_id in character_ids if stat_id not in names and stat_id not in ambiguous]
    return names, {
        "installed_stat_ids": len(character_ids),
        "template_names": len(stat_names),
        "mapped": len(names),
        "ambiguous_ids": sorted(ambiguous),
        "ambiguous": ambiguous,
        "without_template_name": len(missing),
        "without_template_name_ids": missing,
        **scan,
    }


def _camel_spaced(identifier: str) -> str:
    """WalkItOff -> Walk It Off.  The game names talents in camel case."""
    words: list[str] = []
    current = ""
    for index, char in enumerate(identifier):
        if char in "_-":
            if current:
                words.append(current)
            current = ""
            continue
        if current and char.isupper() and not current[-1].isupper():
            words.append(current)
            current = char
        elif current and char.isupper() and current[-1].isupper() and index + 1 < len(identifier) \
                and identifier[index + 1].islower():
            words.append(current)
            current = char
        else:
            current += char
    if current:
        words.append(current)
    return " ".join(words)


def _english_name_candidates(talent_id: str) -> list[str]:
    """The English spellings to try for a talent id, most specific first."""
    candidates = [talent_id]
    curated = TALENT_ENGLISH_NAMES.get(talent_id)
    if curated:
        candidates.insert(0, curated)
    spaced = _camel_spaced(talent_id)
    if spaced != talent_id:
        candidates.append(spaced)
    return candidates


def _read_installed_talent_ids(
    data_dir: Path, definitions: dict[str, list[dict[str, Any]]]
) -> tuple[set[str], dict[str, Any]]:
    """The talent ids the installed game itself uses.

    Three places name talents without naming them for the player: NPC stat
    blocks carry `data "Talents" "A;B;"`, the character-creation presets carry
    `id="Talent"` attributes, and the story goals test them with
    `CharacterHasTalent(_Char,"<id>",1)`.  Those ids are what a frame can
    report, so they are the key set the table has to answer for.
    """
    found: set[str] = set()
    sources: dict[str, Any] = {"stat_entries": 0, "preset_members": [], "story_members": []}
    for stat_id in definitions:
        fields, _stat_type = game_names._resolve_stat(stat_id, definitions)
        value = fields.get("Talents")
        if not isinstance(value, str):
            continue
        before = len(found)
        for piece in value.split(";"):
            piece = piece.strip()
            if piece:
                found.add(piece)
        if len(found) > before:
            sources["stat_entries"] += 1
    pattern = re.compile(rb'CharacterHasTalent\s*\(\s*[^,]{1,40},\s*"([A-Za-z0-9_]+)"')
    preset_pattern = re.compile(r'<attribute\s+id="Talent"\s+value="([^"]+)"')
    for package_name in PACKAGES:
        package_path = data_dir / package_name
        if not package_path.is_file():
            continue
        with pak_resources.PakResources(package_path) as archive:
            for member in sorted(archive.entries):
                lower = member.casefold()
                if lower.endswith(".lsx") and "preset" in lower:
                    raw = archive.read(member).decode("utf-8-sig", "replace")
                    values = {value for value in preset_pattern.findall(raw) if value.strip()}
                    if values:
                        found |= values
                        sources["preset_members"].append(
                            {"member": f"{package_name}:{member}", "ids": len(values)}
                        )
                elif "/story/" in lower or "goals" in lower:
                    raw = archive.read(member)
                    values = {hit.decode() for hit in pattern.findall(raw)}
                    if values:
                        found |= values
                        sources["story_members"].append(
                            {"member": f"{package_name}:{member}", "ids": len(values)}
                        )
    return found, sources


def _localized_talents(
    english: dict[str, str],
    client_strings: dict[str, list[str]],
    translations: dict[str, str],
    installed_ids: set[str],
) -> tuple[dict[str, str], dict[str, list[str]], dict[str, Any]]:
    """Talent id -> one installed Chinese string, or nothing."""
    by_text: dict[str, list[str]] = {}
    for content_uid, text in english.items():
        by_text.setdefault(text, []).append(content_uid)
    for text, handles in sorted(client_strings.items()):
        # english.xml is the authored table; the client copy only fills in names
        # english.xml does not carry.
        bucket = by_text.get(text)
        if bucket is None:
            by_text[text] = list(handles)
    talents: dict[str, str] = {}
    ambiguous: dict[str, list[str]] = {}
    missing: list[str] = []
    methods: dict[str, str] = {}
    for talent_id in sorted(installed_ids | set(TALENT_ENGLISH_NAMES)):
        candidates: list[str] = []
        spelling = ""
        for english_name in _english_name_candidates(talent_id):
            local: list[str] = []
            for variant in NAME_VARIANTS:
                for content_uid in by_text.get(variant.format(name=english_name), []):
                    chinese = translations.get(content_uid)
                    if chinese and chinese not in local:
                        local.append(chinese)
                if local:
                    # The bare name and the marked-up forms are alternatives, not
                    # extra candidates: the first spelling that has a translation
                    # decides, so a different string with the same text elsewhere
                    # in the game does not widen the candidate list.
                    break
            if local:
                candidates = local
                spelling = english_name
                break
        if not candidates:
            missing.append(talent_id)
            continue
        if len(candidates) == 1:
            talents[talent_id] = candidates[0]
            methods[talent_id] = "install string table" if spelling != talent_id else "install string table (id spelled out)"
            continue
        chosen = TALENT_PANEL_NAMES.get(talent_id)
        if chosen in candidates:
            talents[talent_id] = chosen
            ambiguous[talent_id] = candidates
            methods[talent_id] = "install string table, tie broken by the talent panel capture"
            continue
        ambiguous[talent_id] = candidates
        missing.append(talent_id)
    return talents, ambiguous, {
        "mapped": len(talents),
        "missing_ids": missing,
        "methods": methods,
        "installed_ids": len(installed_ids),
    }


def _build(data_dir: Path) -> dict[str, Any]:
    strings_tool = shutil.which("strings")
    if not strings_tool:
        raise GameTextError("the system 'strings' utility is required to index installed LSB banks")

    translations, localization_provenance = journal_catalog._read_chinese(data_dir)
    english, english_provenance = _read_english(data_dir)
    client_strings, client_provenance = _read_client_strings(data_dir)
    bank_handles, bank_provenance = _read_string_banks(data_dir, strings_tool)
    definitions, stat_provenance = _read_stat_definitions(data_dir)

    statuses, status_coverage = _localized_statuses(definitions, bank_handles, translations)
    installed_talent_ids, talent_id_sources = _read_installed_talent_ids(data_dir, definitions)
    stat_names, template_names, template_scan = _read_character_templates(
        data_dir, bank_handles, translations
    )
    characters, character_coverage = _localized_characters(
        definitions, stat_names, template_names, template_scan, bank_handles, translations
    )
    character_scan = character_coverage
    talents, talents_ambiguous, talent_coverage = _localized_talents(
        english, client_strings, translations, installed_talent_ids
    )

    return {
        "language": "zh-CN",
        "provenance": {
            "method": (
                "Installed stats text (DisplayName key) and installed localization .lsb banks "
                "(key -> contentuid) joined to chinese.xml, plus character template DisplayName "
                "for stats that carry no name of their own."
            ),
            "data_directory": str(data_dir.resolve()),
            "localization": localization_provenance,
            "english_localization": english_provenance,
            "client_strings": client_provenance,
            "packages": stat_provenance,
            "string_banks": bank_provenance,
            "lsb_string_extractor": {"command": strings_tool, "flags": ["-a", "-"]},
            "talent_names": {
                "english_names": TALENT_ENGLISH_NAMES,
                "identifier_source": "https://gist.github.com/LaughingLeader/3186b12b94e92dd192c970fa44d0f00b",
                "panel_evidence": "runs/20261101_145839_50bfbb/talent-ui-verification.json",
                "note": (
                    "No installed stats text or localization bank carries a talent display key; "
                    "the id -> display-name link exists only in the client's compiled data, so the "
                    "id -> English text step is supplied here and every Chinese value still comes "
                    "from the installed string table."
                ),
            },
            "origin_tags": ORIGIN_TAGS,
        },
        "statuses": statuses,
        "talents": talents,
        "talents_ambiguous": talents_ambiguous,
        "characters": {key: value for key, value in sorted(characters.items())},
        "characters_ambiguous": character_coverage["ambiguous"],
        "character_templates": {key: value for key, value in sorted(template_names.items())},
        "coverage": {
            "statuses": status_coverage,
            "talents": {
                **talent_coverage,
                "english_names_supplied": len(TALENT_ENGLISH_NAMES),
                "talent_id_sources": talent_id_sources,
                "ambiguous_ids": sorted(talents_ambiguous),
            },
            "characters": {
                key: value for key, value in character_scan.items() if key != "ambiguous"
            },
        },
    }


def _atomic_write(path: Path, document: dict[str, Any]) -> str:
    payload = (json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return _sha256(payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("DOS2_DATA_DIR", DEFAULT_DATA_DIR)))
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    try:
        document = _build(args.data_dir.expanduser().resolve())
        digest = _atomic_write(args.output.expanduser().resolve(), document)
    except (GameTextError, OSError, ValueError, KeyError, ET.ParseError) as exc:
        parser.error(str(exc))
    coverage = document["coverage"]
    print(
        f"Wrote {args.output}: sha256 {digest}; "
        f"statuses {coverage['statuses']['mapped']}/{coverage['statuses']['installed']}; "
        f"talents {coverage['talents']['mapped']}/{coverage['talents']['installed_ids']} installed ids "
        f"({len(coverage['talents']['missing_ids'])} without an installed English text); "
        f"characters {coverage['characters']['mapped']}/{coverage['characters']['installed_stat_ids']}"
        f" (ambiguous {len(coverage['characters']['ambiguous_ids'])})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
