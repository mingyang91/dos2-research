"""Which list the live watch is built from: the component pool, or the fallback.

The observer's frame holds 16 slots and fills them in the order the keeper sends.
So "the component pool is the source" is a decision made here, in the watch list,
not in the page: if the pool answered, its GUIDs are ranked and sent; the saved
and scripted pools only answer when the pool read refused.  These cases pin that
down without the game running.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import nearby_keeper

HOST = "c8d55eaf-e4eb-466a-8f0d-6a9447b5b24c"
MATE = "02a77f1f-872b-49ca-91ab-32098c443beb"
SAVED_ENEMY = "ad9a3327-4456-42a7-9bf4-7ad60cc9e54f"
POOLED_ENEMY = "33333333-3333-4333-8333-333333333333"
FAR_ENEMY = "44444444-4444-4444-8444-444444444444"
SCRIPTED = "55555555-5555-4555-8555-555555555555"

SAVE = Path("/tmp/QuickSave_7.lsv")


class StubPool:
    """Stands in for nearby_items: only character_pool, the frame and the cap are used here."""

    POOL_CANDIDATE_LIMIT = 512

    def __init__(self, guids, report, frame=(), frame_age=None):
        self.guids = guids
        self.report = report
        self.frame = list(frame)
        self.frame_age = frame_age
        self.calls = 0

    def character_pool(self, info, host, tid, epoch):
        self.calls += 1
        return list(self.guids), dict(self.report)

    def frame_characters(self, status):
        return list(self.frame), self.frame_age


class StubScriptPool:
    def __init__(self, near):
        self.near = near
        self.calls = 0

    def measure_near(self, info, host, tid, epoch, radius):
        self.calls += 1
        return dict(self.near)


class KeeperSourceTests(unittest.TestCase):
    def run_apply(self, pool):
        """Run one keeper round against stubs; return what it decided."""
        sent = {}

        def fake_send_watch(info, party, ranked, cap):
            sent["party"] = list(party)
            sent["ranked"] = list(ranked)
            sent["cap"] = cap
            return {"ok": True, "watched": len(ranked)}, min(len(ranked), 16), None
        self.original = {
            "nearby_items": nearby_keeper.nearby_items,
            "candidates_from_save": nearby_keeper.candidates_from_save,
            "measure": nearby_keeper.measure,
            "send_watch": nearby_keeper.send_watch,
            "write_status": nearby_keeper.write_status,
            "log": nearby_keeper.log,
            "script_pool": nearby_keeper.script_pool,
        }

        def restore():
            for name, value in self.original.items():
                setattr(nearby_keeper, name, value)
        self.addCleanup(restore)

        distances = {SAVED_ENEMY: 9.0, POOLED_ENEMY: 4.0, FAR_ENEMY: 120.0, SCRIPTED: 12.0}
        measured_guids = {}

        def fake_measure(info, host, guids, tid, epoch):
            measured_guids["guids"] = list(guids)
            return {guid: distances[guid] for guid in guids if guid in distances}

        self.status_written = {}
        nearby_keeper.nearby_items = pool
        nearby_keeper.candidates_from_save = lambda cache: (SAVE, [HOST, MATE],
                                                           [HOST, MATE, SAVED_ENEMY])
        nearby_keeper.measure = fake_measure
        nearby_keeper.send_watch = fake_send_watch
        nearby_keeper.write_status = self.status_written.update
        nearby_keeper.log = lambda message: None
        stub_script = StubScriptPool({SCRIPTED: 12.0})
        nearby_keeper.script_pool = stub_script
        nearby_keeper.apply_once({"run_id": "r", "observer_socket": "/tmp/x"}, getattr(self, "cache", {}), None)
        return sent, measured_guids, stub_script, self.status_written

    def keeper_status(self):
        def status(info, command, *, timeout=None, **fields):
            if command == "status":
                return {"ok": True, "ready": True, "epoch": "8", "last_event_tid": "42",
                        "player_snapshot": {"available": True, "guid": HOST}}
            if command == "party_watch":
                return {"ok": True}
            raise AssertionError(f"unexpected rpc {command}")
        return status

    def setUp(self):
        self.original_rpc = nearby_keeper.controller.observer_rpc
        self.addCleanup(setattr, nearby_keeper.controller, "observer_rpc", self.original_rpc)
        nearby_keeper.controller.observer_rpc = self.keeper_status()

    def test_the_pool_decides_the_watch_list_when_it_answers(self):
        pool = StubPool([HOST, MATE, POOLED_ENEMY, SAVED_ENEMY, FAR_ENEMY],
                        {"status": "Ok", "available": True, "guid_count": 5,
                         "pool_index": 14, "components": 5, "stable_passes": 2})
        sent, measured, script, written = self.run_apply(pool)
        self.assertEqual(sorted(measured["guids"]), sorted([POOLED_ENEMY, SAVED_ENEMY, FAR_ENEMY]))
        self.assertEqual(sent["ranked"], [POOLED_ENEMY, SAVED_ENEMY, FAR_ENEMY])
        self.assertEqual(sent["party"], [HOST, MATE])
        self.assertEqual(script.calls, 0, "the scripted pool is not consulted when the pool answers")
        self.assertEqual(written["characters_source"], "pool")
        self.assertEqual(written["character_pool"]["guid_count"], 5)

    def test_a_refused_pool_falls_back_to_save_and_script(self):
        pool = StubPool([], {"status": "HostNotFound", "available": False,
                             "error": "no pool holds the host"})
        sent, measured, script, written = self.run_apply(pool)
        self.assertEqual(script.calls, 1)
        # The scripted GUID leads, then the saved ones by distance.
        self.assertEqual(sent["ranked"][0], SCRIPTED)
        self.assertEqual(sent["ranked"][1:], [SAVED_ENEMY])
        self.assertEqual(written["characters_source"], "save")
        self.assertEqual(written["character_pool"]["status"], "HostNotFound")

    def test_the_party_is_never_dropped_from_the_watch_list(self):
        pool = StubPool([POOLED_ENEMY], {"status": "Ok", "available": True})
        sent, _, _, _ = self.run_apply(pool)
        self.assertEqual(sent["party"], [HOST, MATE])
        self.assertEqual(sent["ranked"], [POOLED_ENEMY])

    def test_a_pooled_character_without_a_distance_sorts_last(self):
        pool = StubPool([POOLED_ENEMY, "66666666-6666-4666-8666-666666666666"],
                        {"status": "Ok", "available": True})
        sent, _, _, _ = self.run_apply(pool)
        self.assertEqual(sent["ranked"][0], POOLED_ENEMY)
        self.assertEqual(sent["ranked"][-1], "66666666-6666-4666-8666-666666666666")

    def test_the_frame_answers_and_no_sweep_is_sent(self):
        """The live frame already measured the neighbours; a round only orders them."""
        frame = [{"guid": POOLED_ENEMY, "distance": 3.5, "dead": False, "party": False},
                 {"guid": FAR_ENEMY, "distance": 120.0, "dead": False, "party": False}]
        pool = StubPool([HOST, MATE, POOLED_ENEMY, SAVED_ENEMY, FAR_ENEMY],
                        {"status": "Ok", "available": True}, frame=frame, frame_age=800)
        sent, measured, script, written = self.run_apply(pool)
        self.assertNotIn("guids", measured, "no distance sweep when the frame answered")
        self.assertEqual(sent["ranked"][0], POOLED_ENEMY)
        self.assertEqual(written["swept"], 0)
        self.assertEqual(written["measured"], 2)
        self.assertEqual(written["frame_age_ms"], 800)

    def test_an_unchanged_list_is_not_re_sent(self):
        """Re-sending the same order every few seconds would be a socket round trip."""
        cache = {}
        frame = [{"guid": POOLED_ENEMY, "distance": 3.5, "dead": False, "party": False}]
        pool = StubPool([POOLED_ENEMY], {"status": "Ok", "available": True},
                        frame=frame, frame_age=500)
        first = self.run_apply_with_cache(pool, cache)
        second = self.run_apply_with_cache(pool, cache)
        third = self.run_apply_with_cache(pool, cache)
        self.assertNotIn("unchanged", first[3]["party_watch"])
        self.assertTrue(second[3]["party_watch"].get("unchanged"))
        self.assertTrue(third[3]["party_watch"].get("unchanged"))

    def run_apply_with_cache(self, pool, cache):
        self.cache = cache
        return self.run_apply(pool)


if __name__ == "__main__":
    unittest.main()
