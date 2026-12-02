#!/usr/bin/env python3
"""The level's own item placements: the crates, plates and barrels the save never writes.

A DOS2 save only stores objects that drifted from the level's initial state (an
item that was moved, opened, taken, or put into a container).  Everything else
lives in the level file `Levels/<level>/Items/_merged.lsf`, which is what the
game loads on entry.  That is why a town full of crates can look empty to a
save-only reader: the panel knew 57 world items for the whole act while the level
places 36,204 objects.

What this module does:

  * reads that file out of the installed pak (`Origins.pak` for the main
    campaign) and pairs each `GameObjects` node with its `Transform`;
  * keeps the instance GUID (`MapKey`) -- verified live: `ObjectExists` answers 1
    for it and `GetDistanceTo` matches the file's own coordinates to the
    centimetre (2026-11-28, RC_Main, `probe-level-guids.json`);
  * caches the parsed list as JSON next to the reader state, keyed by the file
    in the pak, so the 15 MB LSF is parsed once per game version rather than
    once per publish;
  * says which object names look like loot (`CONT_Vase_Greek_Empty_A_007`) and
    which are level dressing (`NAT_Rock_...`, `BLD_...`, `FX_...`).

Whether an object still exists is a runtime fact -- the level file lists what
was placed, not what survived the fight -- so the publisher asks the game about
the handful of candidates this module hands it.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

BASE = Path.home() / "Documents/DOS2-Research/native-bridge-research"
STATE = BASE / "state"
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE.parent / "state-capture"))

DEFAULT_DATA_DIR = Path(
    "/Users/mingyang/Library/Application Support/Steam/steamapps/common/"
    "Divinity Original Sin 2/Divinity - Original Sin 2.app/Contents/Data")

# Object-name families that are things a player can pick up, open or take.
# Everything else in the level file is scenery: rocks, buildings, trees, lights,
# decals, doors, triggers.  `FUR_` is furniture, so only its chests are listed.
PICKABLE_PREFIXES = (
    "CONT_", "FUR_Chest", "JUNK_", "CON_", "GENERIC_", "GEN_ITEM", "POTION_",
    "SCROLL_", "SKILLBOOK_", "BOOK_", "TOOL_", "FOOD_", "LOOT_", "GRN_",
    "WPN_", "ARM_", "ITEM_", "KEY_", "PUZ_", "RUNE_", "QUEST_", "HAR_",
    "DK_CON_", "OBJ_Barrel", "OBJ_Crate",
)
# Names that stay out even inside a pickable family: indestructible scenery and
# the "Destruct" leftovers are not loot.
SCENERY_NAME_MARKERS = ("Indestructible", "_Corpse_", "WaypointShrine")


def data_dir() -> Path:
    configured = os.environ.get("DOS2_DATA_DIR")
    return Path(configured).expanduser() if configured else DEFAULT_DATA_DIR


def is_pickable(name: str) -> bool:
    """Whether an object's name sits in a family a player can take something out of."""
    if not name:
        return False
    if any(marker.casefold() in name.casefold() for marker in SCENERY_NAME_MARKERS):
        return False
    return name.startswith(PICKABLE_PREFIXES)


# What to call an object whose Stats id the value catalog does not know.  The
# level name is an internal name ("JUNK_GrainSack_B_007"), so the family is the
# honest label rather than a raw id.
FAMILY_LABELS = (
    ("CONT_", "容器"), ("FUR_Chest", "箱子"), ("JUNK_", "杂物"), ("CON_", "材料"),
    ("POTION_", "药剂"), ("SCROLL_", "卷轴"), ("SKILLBOOK_", "技能书"),
    ("BOOK_", "书"), ("TOOL_", "工具"), ("FOOD_", "食物"), ("LOOT_", "战利品"),
    ("GRN_", "投掷物"), ("WPN_", "武器"), ("ARM_", "护甲"), ("ITEM_", "物品"),
    ("KEY_", "钥匙"), ("PUZ_", "谜题物件"), ("RUNE_", "符文"), ("QUEST_", "任务物品"),
    ("HAR_", "采集物"), ("DK_CON_", "材料"), ("OBJ_Barrel", "木桶"), ("OBJ_Crate", "木箱"),
)


def fallback_label(name: str) -> str:
    """A readable family name for an object whose Stats id has no catalog row."""
    for prefix, label in FAMILY_LABELS:
        if name.startswith(prefix):
            return label
    return "物品"


def level_member(level: str, *, paks=None, data=None) -> tuple[Path, str] | None:
    """The `Items/_merged.lsf` member for this level, and the pak that holds it."""
    root = data or data_dir()
    candidates = list(paks or ("Origins.pak", "Shared.pak", "Game.pak"))
    wanted = f"/levels/{level.casefold()}/items/_merged.lsf"
    for pak_name in candidates:
        path = root / pak_name
        if not path.is_file():
            continue
        with _pak(path) as archive:
            for member in archive.entries:
                if member.casefold().endswith(wanted):
                    return path, member
    return None


def _pak(path: Path):
    import pak_resources

    return pak_resources.PakResources(path)


def cache_path(level: str) -> Path:
    return STATE / f"level-items-{level.replace('/', '_')}.json"


def load_level(level: str, *, data=None, cache_dir: Path | None = None) -> dict:
    """Every object the level places, as {guid, name, template, position}.

    Parsed from the pak once and cached on disk; the cache carries the pak's
    member name and size so a game update rebuilds it.
    """
    found = level_member(level, data=data)
    if found is None:
        return {"level": level, "status": "unavailable", "objects": [],
                "file": None, "detail": "这一层的 Items/_merged.lsf 没找到"}
    pak_path, member = found
    target = (cache_dir or STATE) / cache_path(level).name
    stat = pak_path.stat()
    stamp = f"{pak_path.name}:{stat.st_size}:{stat.st_mtime_ns}:{member}"
    if target.is_file():
        try:
            cached = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if isinstance(cached, dict) and cached.get("stamp") == stamp:
            return cached
    from codec import LsfDocument

    with _pak(pak_path) as archive:
        document = LsfDocument(archive.read(member))
    windows = [node for node in document.nodes if node.name == "GameObjects"]
    transforms = [node for node in document.nodes if node.name == "Transform"]
    objects = []
    for window, transform in zip(windows, transforms):
        position = transform.attrs.get("Position")
        key = window.attrs.get("MapKey")
        if position is None or key is None:
            continue
        name = window.attrs.get("Name")
        template = window.attrs.get("TemplateName")
        objects.append({
            "guid": str(key.value),
            "name": str(name.value) if name else "",
            "template": str(template.value) if template else None,
            "position": [float(value) for value in position.value],
        })
    payload = {
        "level": level,
        "status": "ok",
        "file": member,
        "pak": pak_path.name,
        "stamp": stamp,
        "objects": objects,
        "counts": {
            "objects": len(objects),
            "pickable": sum(1 for row in objects if is_pickable(row["name"])),
        },
        "built_at": _stamp(),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temp, target)
    except OSError:
        pass
    return payload


def _stamp() -> str:
    from datetime import datetime

    return datetime.now().astimezone().isoformat(timespec="seconds")


def near(objects, position, radius: float) -> list[dict]:
    """The pickable objects within `radius` of `position`, nearest first."""
    if not position:
        return []
    out = []
    for row in objects:
        if not is_pickable(row["name"]):
            continue
        dx = row["position"][0] - position[0]
        dy = row["position"][1] - position[1]
        dz = row["position"][2] - position[2]
        distance = (dx * dx + dy * dy + dz * dz) ** 0.5
        if distance <= radius:
            out.append({**row, "coarse_distance": round(distance, 2)})
    out.sort(key=lambda row: row["coarse_distance"])
    return out
