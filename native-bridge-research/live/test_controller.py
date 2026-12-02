"""Publication must retain timing, but invalidate values, when the observer disappears."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import controller


class OfflinePublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="dos2-watch-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.info = {"run_id": "session-A", "run_dir": str(self.root)}
        self.output = self.root / "latest.json"
        self.history = self.root / "history.jsonl"
        self.args = argparse.Namespace(output=self.output, history=self.history,
                                       duration=1, interval=0.01)
        self.state = {
            "ok": True, "epoch": "18", "clock_ns": "8025000000",
            "monitor": {"enabled": True}, "dropped_count": 0,
            "player_snapshot": {
                "sampled_ns": "8000000000", "age_ms": 25, "sequence": "7",
                "epoch": "18", "tid": "42", "available": True, "fresh": True,
                "mode": "monitor", "status": "Ok",
                "guid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "guid_output_type": 6,
                "vitality_pct": 50, "armor_pct": 75, "magic_armor_pct": 100,
                "native_result": {"host": {"valid": True}},
            },
        }

    def run_until_disconnect(self, replies):
        with patch.object(controller, "session", return_value=self.info), \
                patch.object(controller, "observer_rpc", side_effect=replies), \
                patch.object(controller.time, "monotonic", return_value=0), \
                patch.object(controller.time, "sleep"), patch.object(controller, "emit"):
            with self.assertRaises(RuntimeError):
                controller.watch_state(self.args)
        return json.loads(self.output.read_text())

    def test_disconnect_preserves_sample_time_but_invalidates_live_values(self) -> None:
        result = self.run_until_disconnect([self.state, OSError("connection lost")])
        first_contact = json.loads(self.history.read_text().splitlines()[0])["received_at"]
        self.assertFalse(result["observer_available"])
        self.assertEqual(result["last_observer_received_at"], first_contact)
        snapshot = result["player_snapshot"]
        self.assertEqual(snapshot["sampled_ns"], "8000000000")
        self.assertEqual(snapshot["last_known_age_ms"], 25)
        self.assertIsNone(snapshot["age_ms"])
        self.assertEqual(snapshot["status"], "ObserverUnavailable")
        self.assertFalse(snapshot["available"])
        self.assertFalse(snapshot["fresh"])
        for field in ("guid", "guid_output_type", "vitality_pct", "armor_pct",
                      "magic_armor_pct", "native_result"):
            self.assertIsNone(snapshot[field], field)

    def test_restarting_offline_retains_original_contact_and_zero_age(self) -> None:
        self.state["player_snapshot"]["age_ms"] = 0
        previous = {"run_id": "session-A", "observer_available": True,
                    "received_at": "2026-01-01T01:02:03+00:00",
                    "player_snapshot": self.state["player_snapshot"]}
        self.output.write_text(json.dumps(previous))
        first = self.run_until_disconnect([FileNotFoundError("observer socket")])
        second = self.run_until_disconnect([FileNotFoundError("observer socket")])
        for result in (first, second):
            self.assertEqual(result["last_observer_received_at"], previous["received_at"])
            self.assertEqual(result["player_snapshot"]["sampled_ns"], "8000000000")
            self.assertEqual(result["player_snapshot"]["last_known_age_ms"], 0)
            self.assertIsNone(result["player_snapshot"]["age_ms"])
            self.assertFalse(result["player_snapshot"]["fresh"])

    def test_startup_failure_never_uses_unscoped_or_other_session_data(self) -> None:
        for run_id in ("session-B", None):
            with self.subTest(run_id=run_id):
                previous = {"observer_available": True,
                            "received_at": "2026-01-01T01:02:03+00:00",
                            "player_snapshot": self.state["player_snapshot"]}
                if run_id is not None:
                    previous["run_id"] = run_id
                self.output.write_text(json.dumps(previous))
                result = self.run_until_disconnect([OSError("not connected")])
                self.assertIsNone(result["player_snapshot"])
                self.assertIsNone(result["last_observer_received_at"])
                self.assertFalse(result["observer_available"])

    def test_startup_failure_without_prior_output_has_no_sample_time(self) -> None:
        result = self.run_until_disconnect([OSError("not connected")])
        self.assertIsNone(result["player_snapshot"])
        self.assertIsNone(result["last_observer_received_at"])
        self.assertFalse(result["observer_available"])


class ExpandedPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="dos2-expanded-output-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "latest.json"
        self.queries = self.root / "queries.json"
        self.info = {"run_id": "expanded-A"}
        self.guid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.args = argparse.Namespace(output=self.output, queries=self.queries,
                                       guid=self.guid, tid="42", epoch="13")
        self.output.write_text(json.dumps({
            "run_id": "expanded-A", "available": True, "complete": True,
            "sampled_ns": "8000000000", "epoch": "13", "tid": "42",
            "received_at": "2026-01-01T01:02:03+00:00", "guid": self.guid,
            "data": {"vitality_current": 123},
        }))

    def test_object_disconnect_clears_values_without_losing_last_observed_time(self) -> None:
        for _ in range(2):
            with patch.object(controller, "observer_rpc", side_effect=ConnectionError("lost")):
                with self.assertRaises(ConnectionError):
                    controller.read_object(self.args, self.info, "character_view")
            failed = json.loads(self.output.read_text())
            self.assertFalse(failed["available"])
            self.assertFalse(failed["complete"])
            self.assertIsNone(failed["data"])
            self.assertIsNone(failed["age_ms"])
            self.assertEqual(failed["last_observed"]["sampled_ns"], "8000000000")
            self.assertEqual(failed["last_observed"]["received_at"], "2026-01-01T01:02:03+00:00")

    def test_failed_second_batch_never_leaves_partial_values_available(self) -> None:
        queries = [{"name": "CharacterGetLevel", "inputs": [self.guid], "key": str(i)}
                   for i in range(65)]
        self.queries.write_text(json.dumps(queries))
        replies = 0

        def rpc(_info, _command, **request):
            nonlocal replies
            replies += 1
            if replies == 2:
                partial = json.loads(self.output.read_text())
                self.assertFalse(partial["available"])
                self.assertFalse(partial["complete"])
                raise ConnectionError("lost after first batch")
            return {"ok": True, "available": True, "epoch": "13", "tid": "42",
                    "request_id": request["request_id"], "sampled_ns": "9000000000",
                    "results": [{"name": "CharacterGetLevel", "value": 11, "valid": True}
                                for _ in range(64)]}

        with patch.object(controller, "session", return_value=self.info), \
                patch.object(controller, "observer_rpc", side_effect=rpc):
            with self.assertRaises(ConnectionError):
                controller.read_batch(self.args)
        failed = json.loads(self.output.read_text())
        self.assertFalse(failed["available"])
        self.assertFalse(failed["complete"])
        self.assertEqual(failed["results"], [])
        self.assertEqual(failed["last_observed"]["sampled_ns"], "9000000000")

    def test_other_request_or_epoch_is_not_published_as_current(self) -> None:
        self.queries.write_text(json.dumps([{"name": "CharacterGetLevel", "inputs": [self.guid]}]))
        for wrong_field in ("request_id", "epoch"):
            with self.subTest(wrong_field=wrong_field):
                def rpc(_info, _command, **request):
                    reply = {"ok": True, "available": True, "epoch": "13", "tid": "42",
                             "request_id": request["request_id"], "sampled_ns": "9000000000",
                             "results": [{"name": "CharacterGetLevel", "value": 11, "valid": True}]}
                    reply[wrong_field] = "another-request" if wrong_field == "request_id" else "14"
                    return reply
                with patch.object(controller, "session", return_value=self.info), \
                        patch.object(controller, "observer_rpc", side_effect=rpc):
                    with self.assertRaises(RuntimeError):
                        controller.read_batch(self.args)
                failed = json.loads(self.output.read_text())
                self.assertFalse(failed["available"])
                self.assertFalse(failed["complete"])
                self.assertEqual(failed["results"], [])


    def inventory_responder(self, graph, quantities):
        def rpc(_info, command, **request):
            metadata = {"ok": True, "available": True, "complete": True,
                        "epoch": "13", "tid": "42", "request_id": request["request_id"],
                        "sampled_ns": "9000000000"}
            if command == "inventory_view":
                return {**metadata, "data": {"item_ids": graph[request["guid"]], "inventory_present": True}}
            values = [{"name": query["name"], "valid": True,
                       "value": quantities[query["inputs"][0]] if query["name"] == "ItemGetAmount"
                       else int(query["inputs"][0] in graph)} for query in request["queries"]]
            return {**metadata, "results": values}
        return rpc

    def test_inventory_discovers_items_inside_a_current_container(self) -> None:
        bag, item = "bag-guid", "item-guid"
        responder = self.inventory_responder({self.guid: [bag], bag: [item]}, {bag: 1, item: 3})
        with patch.object(controller, "session", return_value=self.info), \
                patch.object(controller, "observer_rpc", side_effect=responder), patch.object(controller, "emit"):
            controller.read_inventory(self.args)
        result = json.loads(self.output.read_text())
        self.assertTrue(result["complete"])
        self.assertTrue(result["available"])
        items = {entry["guid"]: entry for entry in result["data"]["items"]}
        self.assertEqual(set(items), {bag, item})
        self.assertEqual(items[bag]["container_guid"], self.guid)
        self.assertEqual(items[item]["container_guid"], bag)
        self.assertEqual(items[item]["amount"], 3)

    def test_inventory_cycle_clears_previous_success(self) -> None:
        bag = "bag-guid"
        responder = self.inventory_responder({self.guid: [bag], bag: [self.guid]}, {bag: 1, self.guid: 1})
        with patch.object(controller, "session", return_value=self.info), \
                patch.object(controller, "observer_rpc", side_effect=responder):
            with self.assertRaises(RuntimeError):
                controller.read_inventory(self.args)
        result = json.loads(self.output.read_text())
        self.assertFalse(result["complete"])
        self.assertFalse(result["available"])
        self.assertIsNone(result["data"])

    def test_inventory_malformed_snapshot_clears_previous_success(self) -> None:
        def rpc(_info, _command, **request):
            return {"ok": True, "available": True, "complete": True, "epoch": "13", "tid": "42",
                    "request_id": request["request_id"], "sampled_ns": "9000000000", "data": {}}
        with patch.object(controller, "session", return_value=self.info), \
                patch.object(controller, "observer_rpc", side_effect=rpc):
            with self.assertRaises(RuntimeError):
                controller.read_inventory(self.args)
        result = json.loads(self.output.read_text())
        self.assertFalse(result["available"])
        self.assertIsNone(result["data"])

    def test_inventory_total_deadline_rejects_a_late_success(self) -> None:
        clock = [0.0]
        def rpc(_info, _command, **request):
            clock[0] = 61.0
            return {"ok": True, "available": True, "complete": True, "epoch": "13", "tid": "42",
                    "request_id": request["request_id"], "sampled_ns": "9000000000",
                    "data": {"item_ids": [], "inventory_present": True}}
        with patch.object(controller, "session", return_value=self.info), \
                patch.object(controller.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(controller, "observer_rpc", side_effect=rpc):
            with self.assertRaises(TimeoutError):
                controller.read_inventory(self.args)
        result = json.loads(self.output.read_text())
        self.assertFalse(result["available"])
        self.assertFalse(result["complete"])

    def test_unavailable_object_reply_keeps_diagnostic_but_not_old_values(self) -> None:
        reply = {"ok": True, "available": False, "status": "LifecycleChanged", "data": None}
        with patch.object(controller, "observer_rpc", return_value=reply):
            with self.assertRaises(RuntimeError):
                controller.read_object(self.args, self.info, "character_view")
        failed = json.loads(self.output.read_text())
        self.assertFalse(failed["available"])
        self.assertIsNone(failed["data"])
        self.assertEqual(failed["native_reply"]["status"], "LifecycleChanged")
        self.assertEqual(failed["last_observed"]["sampled_ns"], "8000000000")


class EquippedGearTests(unittest.TestCase):
    """The save's own item records supply what each character is wearing."""

    def catalog(self):
        return {"candidates": {
            "party_characters": [{"guid": "char-1", "handle": "11"}],
            "non_party_character_candidates_for_death_queries": [{"guid": "char-2", "handle": "12"}],
            "inventory_parent_by_handle": {"21": "11", "22": "12"},
            "world_item_metadata_candidates": [
                {"guid": "item-1", "stats_id": "ARM_Heavy_UpperBody",
                 "attributes": {"Parent": "21", "Slot": 1, "ItemType": "Rare"}},
                {"guid": "item-2", "stats_id": "WPN_Mace_1H",
                 "attributes": {"Parent": "21", "Slot": 3}},
                {"guid": "item-3", "stats_id": "ARM_Ring",
                 "attributes": {"Parent": "21", "Slot": 40}},
                {"guid": "item-4", "stats_id": "ARM_Belt",
                 "attributes": {"Parent": "21", "Slot": 6, "ItemType": ""}},
                {"guid": "item-5", "stats_id": "ARM_Light_UpperBody",
                 "attributes": {"Parent": "22", "Slot": 1, "ItemType": "Epic"}},
            ]}}

    def test_worn_slots_become_named_base_armour_rows(self):
        values = {
            "ARM_Heavy_UpperBody": {"name": "重型胸甲", "value": 900, "armor": 90, "magic_armor": 15},
            "WPN_Mace_1H": {"name": "单手锤", "value": 300, "armor": None, "magic_armor": None},
            "ARM_Belt": {"name": "腰带", "value": 100, "armor": 100, "magic_armor": 0},
            "ARM_Light_UpperBody": {"name": "轻型胸甲", "value": 500, "armor": 55, "magic_armor": 35},
        }
        with patch.object(controller, "_gear_values", return_value=values):
            gear = controller.equipped_gear(self.catalog())
        # A grid cell (Slot 40) is not a worn piece; merchants get the same rows.
        self.assertEqual(sorted(gear), ["char-1", "char-2"])
        rows = gear["char-1"]
        self.assertEqual([row["slot_label"] for row in rows], ["胸甲", "主手", "腰带"])
        chest = rows[0]
        self.assertEqual(chest["armor"], 90)
        self.assertEqual(chest["magic_armor"], 15)
        self.assertEqual(chest["armor_basis"], "base")
        self.assertEqual(chest["level_basis"], "unreadable")
        self.assertNotIn("level", chest)
        self.assertEqual(chest["rarity"], "Rare")
        self.assertNotIn("rarity", rows[2])
        self.assertEqual(gear["char-2"][0]["slot_label"], "胸甲")

    def test_the_real_catalogue_supplies_base_armour(self):
        # The shipped item-values.json carries the stats row's Armor Defence Value.
        values = controller._gear_values()
        self.assertEqual(values["ARM_Heavy_UpperBody"]["armor"], 90)
        self.assertEqual(values["ARM_Heavy_UpperBody"]["magic_armor"], 15)


if __name__ == "__main__":
    unittest.main()
