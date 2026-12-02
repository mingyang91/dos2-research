"""Offline checks for the scheduled party-record publisher."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import controller
import steam_runtime
import validation_catalog


def ready_status(**overrides):
    status = {
        "ok": True,
        "ready": True,
        "clock_ns": "100000000000",
        "last_event_ns": "99000000000",
        "epoch": "8",
        "last_event_tid": "1234",
        "active_lifecycles": 0,
        "pending": False,
        "monitor": {"enabled": True},
        "player_snapshot": {"available": True, "guid": "host-guid"},
    }
    status.update(overrides)
    return status


def tiny_catalog(host="host-guid"):
    return {
        "candidates": {"party_characters": [{"guid": host}]},
        "queries": [
            {"key": "host-character", "name": "CharacterGetHostCharacter", "inputs": []},
            {"key": "party-character:a:CharacterGetLevel", "name": "CharacterGetLevel",
             "inputs": [host]},
            {"key": "party-character:a:quest:Q:1", "name": "QuestHasUpdate",
             "inputs": [host, "Q", "1"]},
            {"key": "party-item:i:ItemGetAmount", "name": "ItemGetAmount", "inputs": ["item-guid"]},
            {"key": "party-item:i:ItemIsContainer", "name": "ItemIsContainer",
             "inputs": ["item-guid"]},
        ],
    }


def batch_reply(info, command, **fields):
    assert command == "read_batch"
    return {
        "ok": True,
        "available": True,
        "request_id": fields["request_id"],
        "epoch": fields["expected_epoch"],
        "tid": fields["expected_tid"],
        "sampled_ns": "123",
        "results": [
            {"name": query["name"], "valid": True, "value": 1,
             "query_called": True, "query_handled": True}
            for query in fields["queries"]
        ],
    }


class PartyConfigTests(unittest.TestCase):
    def test_missing_file_uses_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            config = steam_runtime._party_config(Path(directory) / "missing.json")
        self.assertEqual(config, {"enabled": True, "interval_seconds": 300, "profile": "famer"})

    def test_reads_enabled_interval_and_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"enabled": False, "interval_seconds": 120,
                                        "profile": "other"}), encoding="utf-8")
            config = steam_runtime._party_config(path)
        self.assertEqual(config, {"enabled": False, "interval_seconds": 120, "profile": "other"})

    def test_interval_is_clamped_and_bad_values_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for value, expected in ((5, 60), (99999, 3600), ("300", 300), (True, 300)):
                path.write_text(json.dumps({"interval_seconds": value}), encoding="utf-8")
                self.assertEqual(steam_runtime._party_config(path)["interval_seconds"], expected)

    def test_malformed_config_keeps_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for text in ("{not json", "[]", "42"):
                path.write_text(text, encoding="utf-8")
                config = steam_runtime._party_config(path)
                self.assertTrue(config["enabled"])
                self.assertEqual(config["interval_seconds"], 300)

    def test_unsafe_profile_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for profile in ("../escape", "", "a/b"):
                path.write_text(json.dumps({"profile": profile}), encoding="utf-8")
                self.assertEqual(steam_runtime._party_config(path)["profile"], "famer")

    def test_config_path_sits_in_project_state(self):
        self.assertEqual(steam_runtime._party_config_path(),
                         controller.PROJECT / "state" / "party-publish.json")


class PartyReadyTests(unittest.TestCase):
    def test_ready_status_passes(self):
        self.assertEqual(steam_runtime._party_ready(ready_status()), (True, ""))

    def test_each_blocking_condition_is_reported(self):
        cases = {
            "observer status is unavailable": {"ok": False},
            "observer is not ready": {"ready": False},
            "player monitor is not running": {"monitor": {"enabled": False}},
            "a lifecycle is active": {"active_lifecycles": 1},
            "another read is pending": {"pending": True},
            "no recent story event": {"last_event_ns": "60000000000"},
            "no player snapshot for the current epoch": {"player_snapshot": {"available": False}},
        }
        for reason, override in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(steam_runtime._party_ready(ready_status(**override)),
                                 (False, reason))
        self.assertEqual(steam_runtime._party_ready(None)[0], False)


class PublishRecordTests(unittest.TestCase):
    def test_complete_read_replaces_the_file_atomically(self):
        catalog = tiny_catalog()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "party-latest.json"
            output.write_text('{"old": true}', encoding="utf-8")
            info = {"run_id": "test-run", "run_dir": directory}
            with mock.patch.object(controller, "observer_rpc", side_effect=batch_reply):
                summary = controller.publish_party_record(
                    info, catalog, ready_status(), timeout=5, output=output)
            published = json.loads(output.read_text(encoding="utf-8"))
            leftovers = sorted(path.name for path in Path(directory).iterdir())
        self.assertTrue(published["complete"])
        self.assertEqual(len(published["results"]), 3)
        self.assertEqual(summary["results"], 3)
        self.assertEqual(summary["characters"], 1)
        self.assertEqual(leftovers, ["party-latest.json"])

    def test_world_candidates_exclude_party_duplicates_and_junk(self):
        host = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        catalog = tiny_catalog(host)
        catalog["candidates"]["non_party_character_candidates_for_death_queries"] = [
            {"guid": host},
            {"guid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"},
            {"guid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"},
            {"guid": "not-a-guid"},
            {"guid": None},
            "row that is not an object",
        ]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "party-latest.json"
            info = {"run_id": "test-run", "run_dir": directory}
            status = ready_status(player_snapshot={"available": True, "guid": host})
            with mock.patch.object(controller, "observer_rpc", side_effect=batch_reply):
                summary = controller.publish_party_record(
                    info, catalog, status, timeout=5, output=output)
        self.assertEqual(summary["candidates"], ["bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"])

    def test_world_candidate_pool_is_not_truncated_to_sixty_four(self):
        host = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        catalog = tiny_catalog(host)
        catalog["candidates"]["non_party_character_candidates_for_death_queries"] = [
            {"guid": f"{index:08d}-0000-0000-0000-000000000000"} for index in range(192)]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "party-latest.json"
            info = {"run_id": "test-run", "run_dir": directory}
            status = ready_status(player_snapshot={"available": True, "guid": host})
            with mock.patch.object(controller, "observer_rpc", side_effect=batch_reply):
                summary = controller.publish_party_record(
                    info, catalog, status, timeout=5, output=output)
        self.assertEqual(len(summary["candidates"]), 192)

    def test_failed_read_keeps_the_previous_record(self):
        catalog = tiny_catalog()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "party-latest.json"
            output.write_text('{"old": true}', encoding="utf-8")
            info = {"run_id": "test-run", "run_dir": directory}
            with mock.patch.object(controller, "observer_rpc",
                                   side_effect=RuntimeError("observer went away")):
                with self.assertRaises(RuntimeError):
                    controller.publish_party_record(
                        info, catalog, ready_status(), timeout=5, output=output)
            self.assertEqual(output.read_text(encoding="utf-8"), '{"old": true}')
            leftovers = sorted(path.name for path in Path(directory).iterdir())
        self.assertEqual(leftovers, ["party-latest.json"])

    def test_save_without_the_current_host_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            info = {"run_id": "test-run", "run_dir": directory}
            status = ready_status(player_snapshot={"available": True, "guid": "other-guid"})
            with mock.patch.object(controller, "observer_rpc", side_effect=batch_reply):
                with self.assertRaises(RuntimeError):
                    controller.publish_party_record(
                        info, tiny_catalog(), status, timeout=5,
                        output=Path(directory) / "party-latest.json")
            self.assertFalse((Path(directory) / "party-latest.json").exists())

    def test_status_without_a_story_epoch_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            info = {"run_id": "test-run", "run_dir": directory}
            status = ready_status(epoch="", last_event_tid="")
            with self.assertRaises(RuntimeError):
                controller.publish_party_record(
                    info, tiny_catalog(), status, timeout=5,
                    output=Path(directory) / "party-latest.json")


class CatalogCacheTests(unittest.TestCase):
    def test_one_decode_per_save_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            save = Path(directory) / "QuickSave.lsv"
            save.write_bytes(b"save")
            cache: dict = {}
            with mock.patch.object(validation_catalog, "_build_catalog",
                                   return_value={"queries": []}) as build:
                controller.party_catalog(save, cache)
                controller.party_catalog(save, cache)
                self.assertEqual(build.call_count, 1)
                stamp = save.stat().st_mtime + 10
                os.utime(save, (stamp, stamp))
                controller.party_catalog(save, cache)
                self.assertEqual(build.call_count, 2)

    def test_historical_catalog_selection_is_stable(self):
        catalog_path = (controller.PROJECT / "runs/20261101_145839_50bfbb"
                        / "query-inputs/quick7-catalog.json")
        if not catalog_path.is_file():
            self.skipTest("historical catalog is not available")
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        queries = controller._party_queries(catalog)
        names = {}
        for query in queries:
            names[query["key"].split(":")[0]] = names.get(query["key"].split(":")[0], 0) + 1
        self.assertEqual(names.get("host-character"), 1)
        self.assertEqual(names.get("party-character"), 1692)
        self.assertEqual(names.get("party-item"), 353)
        self.assertEqual(len(queries), 2046)
        self.assertFalse(any(":quest" in query["key"] for query in queries))
        self.assertTrue(all(query["name"] == "ItemGetAmount"
                            for query in queries if query["key"].startswith("party-item:")))


class FakeProcess:
    def __init__(self, alive_polls):
        self.alive_polls = alive_polls
        self.polls = 0

    def poll(self):
        self.polls += 1
        return None if self.polls <= self.alive_polls else 0

    def wait(self):
        return 0


class FakeWakeup:
    def __init__(self):
        self.waits = []
        self.closed = False

    def wait(self, timeout):
        self.waits.append(timeout)
        time.sleep(min(timeout, 0.001))

    def close(self):
        self.closed = True


class PublishLoopTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Path(self.directory.name) / "config.json"
        self.config.write_text(json.dumps({"interval_seconds": 300}), encoding="utf-8")
        self.info = {"run_id": "loop-test", "run_dir": self.directory.name}
        patcher = mock.patch.multiple(
            steam_runtime,
            _PARTY_SKIP_DELAY=0.01, _PARTY_RETRY_BASE=0.01, _PARTY_RETRY_MAX=0.02,
            _PARTY_POLL_SLICE=0.01, _PARTY_LOG_INTERVAL=0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, process, observer, publish):
        wakeup = FakeWakeup()
        with mock.patch.object(steam_runtime, "observer_rpc", observer), \
                mock.patch.object(controller, "_newest_save",
                                  return_value=Path(self.directory.name) / "s.lsv"), \
                mock.patch.object(controller, "party_catalog", return_value=tiny_catalog()), \
                mock.patch.object(controller, "publish_party_record", publish):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = steam_runtime._publish_party_loop(process, self.info, wakeup, self.config)
        return code, stderr.getvalue(), wakeup

    def test_publishes_once_then_waits_for_the_interval(self):
        publish = mock.Mock(return_value={"characters": 4, "results": 10, "valid": 9,
                                          "elapsed_ms": 12})
        code, log, _ = self._run(FakeProcess(3), lambda *a, **k: ready_status(), publish)
        self.assertEqual(code, 0)
        self.assertEqual(publish.call_count, 1)
        self.assertIn("party record published", log)

    def test_skips_while_the_story_is_not_queryable(self):
        publish = mock.Mock()
        code, log, _ = self._run(FakeProcess(3), lambda *a, **k: ready_status(pending=True), publish)
        self.assertEqual(code, 0)
        self.assertEqual(publish.call_count, 0)
        self.assertIn("party publish deferred: another read is pending", log)

    def test_failure_backs_off_and_logs(self):
        publish = mock.Mock(side_effect=RuntimeError("read failed"))
        code, log, _ = self._run(FakeProcess(3), lambda *a, **k: ready_status(), publish)
        self.assertEqual(code, 0)
        self.assertGreaterEqual(publish.call_count, 1)
        self.assertIn("publish failed (read failed)", log)

    def test_disabled_config_never_publishes(self):
        self.config.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        publish = mock.Mock()
        code, log, _ = self._run(FakeProcess(3), lambda *a, **k: ready_status(), publish)
        self.assertEqual(code, 0)
        self.assertEqual(publish.call_count, 0)
        self.assertNotIn("party", log)

    def test_disabling_between_attempts_stops_further_publishes(self):
        publish = mock.Mock()

        def fail_once(*args, **kwargs):
            self.config.write_text(json.dumps({"enabled": False}), encoding="utf-8")
            raise RuntimeError("read failed")

        publish.side_effect = fail_once
        with mock.patch.multiple(steam_runtime, _PARTY_RETRY_BASE=0.0,
                                 _PARTY_RETRY_MAX=0.0, _PARTY_CONFIG_POLL=0.0):
            code, log, _ = self._run(FakeProcess(6), lambda *a, **k: ready_status(), publish)
        self.assertEqual(code, 0)
        self.assertEqual(publish.call_count, 1)

    def test_broken_status_is_deferred_not_fatal(self):
        publish = mock.Mock()

        def boom(*args, **kwargs):
            raise OSError("socket missing")

        code, log, _ = self._run(FakeProcess(3), boom, publish)
        self.assertEqual(code, 0)
        self.assertEqual(publish.call_count, 0)
        self.assertIn("observer status failed", log)

    def test_serve_party_closes_the_wakeup(self):
        wakeup = FakeWakeup()
        with mock.patch.object(steam_runtime, "_party_config_path", return_value=self.config), \
                mock.patch.object(steam_runtime, "_party_seed_path",
                                  return_value=Path(self.directory.name) / "seed.json"), \
                mock.patch.object(steam_runtime, "observer_rpc",
                                  side_effect=lambda *a, **k: ready_status(pending=True)), \
                mock.patch.object(controller, "_newest_save",
                                  return_value=Path(self.directory.name) / "s.lsv"), \
                mock.patch.object(controller, "party_catalog", return_value=tiny_catalog()), \
                mock.patch.object(controller, "publish_party_record", mock.Mock()):
            with contextlib.redirect_stderr(io.StringIO()):
                code = steam_runtime._serve_party(FakeProcess(1), self.info, wakeup)
        self.assertEqual(code, 0)
        self.assertTrue(wakeup.closed)


if __name__ == "__main__":
    unittest.main()
