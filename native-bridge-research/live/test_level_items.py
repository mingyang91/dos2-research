"""Checks for the level-file reader: what counts as loot, and how it is matched live."""
from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import level_items
import nearby_items


def object_row(guid, name, position, template=None):
    return {"guid": guid, "name": name, "template": template or guid,
            "position": list(position)}


class FamilyTests(unittest.TestCase):
    def test_a_container_vase_is_loot(self):
        self.assertTrue(level_items.is_pickable("CONT_Vase_Greek_Empty_A_007"))

    def test_a_rock_or_a_building_is_not(self):
        for name in ("NAT_Rock_Square_Big_C_365", "BLD_Humans_Farm_Hay_A_050",
                     "DCL_SpiderWeb_P_031", "FX_Fire_A_001", "Tree_Greenoak_A_002"):
            with self.subTest(name=name):
                self.assertFalse(level_items.is_pickable(name))

    def test_furniture_is_not_but_a_chest_is(self):
        self.assertFalse(level_items.is_pickable("FUR_Humans_Citz_Chair_Poor_A_065"))
        self.assertTrue(level_items.is_pickable("FUR_Chest_Strong_003"))

    def test_indestructible_scenery_stays_out_even_in_a_pickable_family(self):
        self.assertFalse(level_items.is_pickable("CONT_Crate_Indestructible_A_001"))

    def test_an_unknown_family_gets_a_readable_label(self):
        self.assertEqual(level_items.fallback_label("JUNK_GrainSack_B_007"), "杂物")
        self.assertEqual(level_items.fallback_label("CONT_Vase_Greek_Empty_A_007"), "容器")
        self.assertEqual(level_items.fallback_label("SomethingElse_001"), "物品")


class NearTests(unittest.TestCase):
    def test_radius_keeps_pickable_objects_nearest_first(self):
        objects = [object_row("a", "CONT_Vase_A", (0.0, 0.0, 5.0)),
                   object_row("b", "CONT_Vase_B", (0.0, 0.0, 2.0)),
                   object_row("c", "NAT_Rock_A", (0.0, 0.0, 1.0)),
                   object_row("d", "JUNK_Sack_A", (0.0, 0.0, 90.0))]
        rows = level_items.near(objects, (0.0, 0.0, 0.0), 10.0)
        self.assertEqual([row["guid"] for row in rows], ["b", "a"])
        self.assertEqual(rows[0]["coarse_distance"], 2.0)

    def test_no_position_means_no_candidates(self):
        self.assertEqual(level_items.near([object_row("a", "CONT_Vase_A", (0, 0, 0))], None, 10.0), [])


class CacheTests(unittest.TestCase):
    def test_a_cached_parse_is_reused_until_the_pak_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pak = root / "Origins.pak"
            pak.write_bytes(b"not really a pak")
            stat = pak.stat()
            member = "Mods/Origins/Levels/RC_Main/Items/_merged.lsf"
            stamp = f"{pak.name}:{stat.st_size}:{stat.st_mtime_ns}:{member}"
            cached = {"level": "RC_Main", "status": "ok", "stamp": stamp,
                      "objects": [object_row("a", "CONT_Vase_A", (1.0, 2.0, 3.0))],
                      "counts": {"objects": 1, "pickable": 1}}
            (root / "level-items-RC_Main.json").write_text(json.dumps(cached), encoding="utf-8")
            original = level_items.level_member
            level_items.level_member = lambda level, **fields: (pak, member)
            try:
                loaded = level_items.load_level("RC_Main", cache_dir=root)
            finally:
                level_items.level_member = original
            self.assertEqual(loaded["counts"]["objects"], 1)
            self.assertEqual(loaded["objects"][0]["name"], "CONT_Vase_A")


class PositionTests(unittest.TestCase):
    def test_three_distances_recover_the_point(self):
        truth = [10.0, -4.0, 3.0]
        references = [([0.0, 0.0, 0.0], math.dist(truth, [0.0, 0.0, 0.0])),
                      ([20.0, 0.0, 0.0], math.dist(truth, [20.0, 0.0, 0.0])),
                      ([0.0, 15.0, 0.0], math.dist(truth, [0.0, 15.0, 0.0])),
                      ([0.0, 0.0, 12.0], math.dist(truth, [0.0, 0.0, 12.0]))]
        position, residual = nearby_items.estimate_position(references, [0.0, 0.0, 0.0])
        self.assertIsNotNone(position)
        self.assertLess(max(abs(position[index] - truth[index]) for index in range(3)), 0.01)
        self.assertLess(residual, 0.01)

    def test_two_references_are_not_enough(self):
        references = [([0.0, 0.0, 0.0], 1.0), ([5.0, 0.0, 0.0], 1.0)]
        self.assertEqual(nearby_items.estimate_position(references, [0.0, 0.0, 0.0]), (None, None))


class FakeGame:
    """Answers distance, stats and container flags for level GUIDs."""

    def __init__(self, distances, stats, containers=()):
        self.distances = dict(distances)
        self.stats = dict(stats)
        self.containers = set(containers)

    def __call__(self, info, command, **fields):
        if command != "read_batch":
            raise AssertionError(command)
        results = []
        for query in fields.get("queries") or []:
            name, guid = query["name"], query["inputs"][-1]
            if name == "GetDistanceTo":
                value = self.distances.get(guid)
                results.append({"name": name, "valid": value is not None, "value": value or 0.0})
            elif name == "GetStatString":
                value = self.stats.get(guid)
                results.append({"name": name, "valid": value is not None and value != "",
                                "value": value or ""})
            elif name == "ItemIsContainer":
                results.append({"name": name, "valid": True,
                                "value": 1 if guid in self.containers else 0})
            else:
                raise AssertionError(name)
        return {"ok": True, "results": results}


class ReadLevelItemsTests(unittest.TestCase):
    def setUp(self):
        self.original_rpc = nearby_items.controller.observer_rpc
        self.original_load = nearby_items.level_items.load_level
        self.addCleanup(setattr, nearby_items.controller, "observer_rpc", self.original_rpc)
        self.addCleanup(setattr, nearby_items.level_items, "load_level", self.original_load)
        nearby_items.level_items.load_level = lambda level: {
            "level": level, "status": "ok", "objects": [
                object_row("vase", "CONT_Vase_Greek_A_1", (0.0, 0.0, 2.0)),
                object_row("crate", "JUNK_Crate_A_2", (0.0, 0.0, 4.0)),
                object_row("rock", "NAT_Rock_A_3", (0.0, 0.0, 1.0)),
                object_row("gone", "CONT_Vase_Greek_A_4", (0.0, 0.0, 3.0)),
                object_row("shrine", "ITEM_Waypoint_Shrine_A_5", (0.0, 0.0, 5.0)),
                object_row("saved", "CONT_Vase_Greek_A_6", (0.0, 0.0, 6.0)),
                object_row("far", "CONT_Vase_Greek_A_7", (0.0, 0.0, 120.0)),
            ], "counts": {"objects": 7, "pickable": 5}}

    def run_reader(self, *, containers=()):
        fake = FakeGame({"vase": 2.0, "crate": 4.0, "rock": 1.0, "shrine": 5.0,
                         "saved": 6.0}, {"vase": "CONT_Vase_Greek", "crate": "JUNK_Crate",
                                         "rock": "NAT_Rock", "shrine": "Gen_WaypointShrine",
                                         "saved": "CONT_Vase_Greek"}, containers)
        nearby_items.controller.observer_rpc = fake
        return nearby_items.read_level_items(
            {}, "host-guid", "RC_Main", [0.0, 0.0, 0.0], 30.0, {"saved"}, "1", "1")

    def test_the_live_answer_decides_what_is_listed(self):
        units, counts = self.run_reader()
        self.assertEqual([unit["level_row"]["guid"] for unit in units], ["vase", "crate"])
        self.assertEqual(counts["listed"], 2)
        self.assertEqual(counts["missing"], 1)      # the vase that is gone
        self.assertEqual(counts["scenery"], 1)      # the waypoint shrine
        self.assertEqual(counts["candidates"], 4)   # far away, scenery and the saved one are out

    def test_an_object_the_save_already_describes_is_not_duplicated(self):
        units, _ = self.run_reader()
        self.assertNotIn("saved", [unit["level_row"]["guid"] for unit in units])

    def test_a_container_is_marked_as_one(self):
        units, _ = self.run_reader(containers={"crate"})
        by_guid = {unit["level_row"]["guid"]: unit for unit in units}
        self.assertEqual(by_guid["crate"]["kind"], "container")
        self.assertEqual(by_guid["vase"]["kind"], "ground")

    def test_the_unit_carries_the_game_distance_not_the_coarse_one(self):
        units, _ = self.run_reader()
        by_guid = {unit["level_row"]["guid"]: unit for unit in units}
        self.assertEqual(by_guid["vase"]["distance"], 2.0)
        self.assertEqual(by_guid["vase"]["distance_source"], "osiris")


if __name__ == "__main__":
    unittest.main()
