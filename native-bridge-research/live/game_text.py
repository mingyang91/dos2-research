#!/usr/bin/env python3
"""Chinese names for statuses, talents and characters, from game-text.json.

`build_game_text.py` produces the table out of the installed game; this module
only answers questions about it.  The three functions take the identifier the
game hands out (a status stat id such as ``BLIND``, a talent id such as
``AnimalEmpathy``, a character stat id such as ``RC_Lohar`` — or, for
characters, a saved GUID) and return one Chinese string.  When the table has
nothing, the caller's fallback comes back unchanged: an empty string is never
invented, so a page can tell "no name" from "a name that happens to be blank".

The table is reloaded when game-text.json changes on disk, so a regenerated
table is picked up without restarting the reader.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_TABLE = Path(__file__).resolve().parent / "game-text.json"

_CACHE: dict[str, Any] = {"key": None, "table": None}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def load(path: str | Path | None = None) -> dict[str, Any]:
    """The parsed table, re-read when the file changes."""
    target = Path(path) if path is not None else DEFAULT_TABLE
    try:
        stamp = target.stat().st_mtime_ns
    except OSError:
        return {}
    key = (str(target), stamp)
    if _CACHE["key"] == key:
        return _CACHE["table"]
    try:
        table = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        table = {}
    if not isinstance(table, dict):
        table = {}
    _CACHE["key"] = key
    _CACHE["table"] = table
    return table


def _section(name: str, path: str | Path | None) -> dict[str, str]:
    section = load(path).get(name)
    return section if isinstance(section, dict) else {}


def _resolve(
    section: str, identifier: Any, fallback: Any, path: str | Path | None, *, upper: bool = False
) -> Any:
    value = _text(identifier).strip()
    if not value:
        return fallback
    table = _section(section, path)
    name = table.get(value)
    if isinstance(name, str) and name:
        return name
    if upper:
        name = table.get(value.upper())
        if isinstance(name, str) and name:
            return name
    return fallback


def status_name(identifier: Any, fallback: Any = "", *, path: str | Path | None = None) -> Any:
    """Chinese name of a status stat id ("BLIND" -> "失明").

    The game spells some statuses in upper case and some as written in the stats
    file, so an upper-case retry follows the exact one.  On a miss the fallback
    is returned unchanged.
    """
    return _resolve("statuses", identifier, fallback, path, upper=True)


def talent_name(identifier: Any, fallback: Any = "", *, path: str | Path | None = None) -> Any:
    """Chinese name of a talent id ("AnimalEmpathy" -> "动物密友")."""
    return _resolve("talents", identifier, fallback, path)


def character_name(stat_or_guid: Any, fallback: Any = "", *, path: str | Path | None = None) -> Any:
    """Chinese name of a character stat id or template id ("RC_Lohar" -> "洛哈").

    Character templates are keyed by GUID, so a template id is looked up like any
    other key.  A *saved* GUID is not: the save carries the player's own name in
    PlayerCustomData, and the installed game has no GUID -> name table, so such a
    value finds nothing and comes back as the fallback.  Stat ids shared by
    several templates with different names are also left to the fallback rather
    than picking one of the candidates.
    """
    value = _text(stat_or_guid).strip()
    if not value:
        return fallback
    name = _resolve("characters", value, "", path)
    if name:
        return name
    name = _resolve("character_templates", value, "", path)
    return name if name else fallback


def status_names(path: str | Path | None = None) -> dict[str, str]:
    """The whole status table, for callers that want to show a list."""
    return dict(_section("statuses", path))


def talent_names(path: str | Path | None = None) -> dict[str, str]:
    return dict(_section("talents", path))


def character_names(path: str | Path | None = None) -> dict[str, str]:
    return dict(_section("characters", path))


if __name__ == "__main__":  # a quick look, not a test
    print(json.dumps({
        "statuses": len(status_names()),
        "talents": len(talent_names()),
        "characters": len(character_names()),
        "samples": [
            status_name("BLIND"), talent_name("AnimalEmpathy"), character_name("RC_Lohar"),
        ],
    }, ensure_ascii=False))
