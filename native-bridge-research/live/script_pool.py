#!/usr/bin/env python3
"""The characters the level's scripts place: GUIDs the save often does not hold.

A save keeps the characters it knows about, but an encounter's monsters are
scripted objects (`CHARACTERGUID_S_..._Undead_Scarecrow_A_...`) that the level
instantiates when it loads.  When they are not in the save, the only GUID source
left is the installed story scripts themselves: they name every scripted
character, and the engine answers `GetDistanceTo` for the ones that exist right
now.

Measured on 2026-11-28 during a fight: 900 RC_* script GUIDs, one distance sweep
0.48 s, 896 answered, six non-party characters within 35 m -- five undead
scarecrows, which the save did not contain at all.

The list is built once from `Origins.pak` (`Story/RawFiles/Goals/*.txt`), cached
next to the reader state, and rebuilt when the pak changes.
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path

BASE = Path.home() / "Documents/DOS2-Research/native-bridge-research"
STATE = BASE / "state"
sys.path.insert(0, str(BASE))

DEFAULT_DATA_DIR = Path(
    "/Users/mingyang/Library/Application Support/Steam/steamapps/common/"
    "Divinity Original Sin 2/Divinity - Original Sin 2.app/Contents/Data")
CACHE = STATE / "scripted-characters.json"
CHARACTER = re.compile(
    r"CHARACTERGUID_([A-Za-z0-9_.-]+?)"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
READ_GROUP = 32


def data_dir() -> Path:
    configured = os.environ.get("DOS2_DATA_DIR")
    return Path(configured).expanduser() if configured else DEFAULT_DATA_DIR


def build(*, data=None, cache_path: Path | None = None) -> dict:
    """Every scripted character GUID in the campaign's goal scripts, with its file."""
    from pak_resources import PakResources

    root = data or data_dir()
    pak = root / "Origins.pak"
    if not pak.is_file():
        return {"status": "unavailable", "guids": {}, "detail": f"{pak} 不存在"}
    stat = pak.stat()
    stamp = f"{pak.name}:{stat.st_size}:{stat.st_mtime_ns}"
    target = cache_path or CACHE
    if target.is_file():
        try:
            cached = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if isinstance(cached, dict) and cached.get("stamp") == stamp:
            return cached
    guids: dict[str, dict] = {}
    with PakResources(pak) as archive:
        members = [member for member in sorted(archive.entries)
                   if "/story/rawfiles/goals/" in member.casefold()
                   and member.casefold().endswith(".txt")]
        for member in members:
            text = archive.read(member).decode("utf-8-sig", errors="replace")
            script = member.rsplit("/", 1)[-1]
            for match in CHARACTER.finditer(text):
                name, guid = match.group(1), match.group(2)
                guids.setdefault(guid, {"script": script, "name": name})
    payload = {"status": "ok", "stamp": stamp, "pak": pak.name,
               "guids": guids, "count": len(guids)}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temp, target)
    except OSError:
        pass
    return payload


_CACHE: dict = {}


def guids(**fields) -> list[str]:
    """The cached GUID list, built on first use."""
    held = _CACHE.get("document")
    if held is None:
        held = build(**fields)
        _CACHE["document"] = held
    return sorted((held.get("guids") or {}).keys())


def measure_near(info: dict, host: str, tid: str, epoch: str, radius: float,
                 **fields) -> dict[str, float]:
    """Distance to every scripted character that still exists, kept to `radius`.

    One batched sweep: unusable answers mean the object was never spawned or is
    already gone, which is not an error.
    """
    import controller

    pool = guids(**fields)
    distances: dict[str, float] = {}
    for start in range(0, len(pool), READ_GROUP):
        group = pool[start:start + READ_GROUP]
        reply = controller.observer_rpc(
            info, "read_batch", timeout=60, expected_tid=tid, expected_epoch=epoch,
            request_id=uuid.uuid4().hex, timeout_ms=60000,
            queries=[{"name": "GetDistanceTo", "inputs": [host, guid]} for guid in group])
        if reply.get("ok") is not True:
            raise RuntimeError(f"script pool distance read failed: {reply.get('error') or reply}")
        for guid, row in zip(group, reply.get("results") or []):
            if (isinstance(row, dict) and row.get("valid") is True
                    and isinstance(row.get("value"), (int, float))
                    and float(row["value"]) <= radius):
                distances[guid] = float(row["value"])
    return distances
