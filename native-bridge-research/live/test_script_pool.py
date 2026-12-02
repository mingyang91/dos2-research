"""Checks for the scripted-character pool: the GUID list and the distance sweep."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import script_pool


class FakeGame:
    def __init__(self, distances):
        self.distances = dict(distances)
        self.batches = 0

    def __call__(self, info, command, **fields):
        self.batches += 1
        results = []
        for query in fields.get("queries") or []:
            guid = query["inputs"][-1]
            value = self.distances.get(guid)
            results.append({"name": query["name"], "valid": value is not None,
                            "value": value if value is not None else 0.0})
        return {"ok": True, "results": results}


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.original = script_pool.__dict__["guids"]
        self.addCleanup(setattr, script_pool, "guids", self.original)
        import controller

        self.original_rpc = controller.observer_rpc
        self.addCleanup(setattr, controller, "observer_rpc", self.original_rpc)

    def test_only_characters_inside_the_radius_come_back(self):
        script_pool.guids = lambda **fields: ["a", "b", "c"]
        import controller

        controller.observer_rpc = FakeGame({"a": 5.0, "b": 45.0, "c": None})
        near = script_pool.measure_near({}, "host", "1", "1", 40.0)
        self.assertEqual(near, {"a": 5.0})

    def test_a_missing_object_is_not_an_error(self):
        script_pool.guids = lambda **fields: ["gone"]
        import controller

        controller.observer_rpc = FakeGame({})
        self.assertEqual(script_pool.measure_near({}, "host", "1", "1", 40.0), {})


class CacheTests(unittest.TestCase):
    def test_a_cached_pool_is_reused_until_the_pak_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pak = root / "Origins.pak"
            pak.write_bytes(b"not a pak")
            stat = pak.stat()
            stamp = f"{pak.name}:{stat.st_size}:{stat.st_mtime_ns}"
            cached = {"status": "ok", "stamp": stamp, "pak": pak.name,
                      "guids": {"aaaa": {"script": "RC_DW_X.txt", "name": "S_X"}}, "count": 1}
            target = root / "scripted.json"
            target.write_text(json.dumps(cached), encoding="utf-8")
            loaded = script_pool.build(data=root, cache_path=target)
            self.assertEqual(loaded["count"], 1)
            self.assertIn("aaaa", loaded["guids"])

    def test_a_missing_pak_reads_as_unavailable(self):
        with tempfile.TemporaryDirectory() as folder:
            loaded = script_pool.build(data=Path(folder), cache_path=Path(folder) / "x.json")
            self.assertEqual(loaded["status"], "unavailable")


class ShippedTests(unittest.TestCase):
    def test_the_installed_pak_yields_a_pool(self):
        document = script_pool.build()
        if document.get("status") != "ok":
            self.skipTest("game data not installed on this machine")
        self.assertGreater(document["count"], 1000)
        self.assertTrue(all(len(guid) > 30 for guid in list(document["guids"])[:20]))


if __name__ == "__main__":
    unittest.main()
