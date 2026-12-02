"""Offline checks for the party-watch seed that feeds the live party frame."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import controller
import steam_runtime

HOST = "c8d55eaf-e4eb-466a-8f0d-6a9447b5b24c"
MATE = "02a77f1f-872b-49ca-91ab-32098c443beb"
OTHER = "ad9a3327-4456-42a7-9bf4-7ad60cc9e54f"
STRANGER = "11111111-1111-1111-1111-111111111111"


def status(**overrides):
    document = {
        "ok": True,
        "ready": True,
        "epoch": "8",
        "player_snapshot": {"available": True, "guid": HOST},
    }
    document.update(overrides)
    return document


class FakeProcess:
    def poll(self):
        return None


class FakeObserver:
    """Record every RPC; answer status and accept party_watch calls."""

    def __init__(self, document=None, watch_reply=None, status_failure=None):
        self.document = document if document is not None else status()
        self.watch_reply = watch_reply
        self.status_failure = status_failure
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, info, command, *, timeout=None, **fields):
        self.calls.append((command, fields))
        if command == "status":
            if self.status_failure is not None:
                raise self.status_failure
            return dict(self.document)
        if command == "party_watch":
            if self.watch_reply is not None:
                return dict(self.watch_reply)
            return {"ok": True, "count": len(fields.get("guids") or []), "candidates": 0}
        raise AssertionError(f"unexpected command {command}")

    def watches(self):
        return [fields for command, fields in self.calls if command == "party_watch"]

    def status_calls(self):
        return sum(1 for command, _ in self.calls if command == "status")


class SeedLoopTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.hint = self.root / "party-watch-seed.json"
        self.config = self.root / "party-publish.json"
        self.config.write_text(json.dumps({"profile": "famer"}), encoding="utf-8")
        self.save = self.root / "QuickSave_5.lsv"
        self.save.write_bytes(b"save")
        self.info = {"run_id": "seed-test", "run_dir": str(self.root / "run")}
        patcher = mock.patch.multiple(
            steam_runtime,
            _PARTY_SEED_POLL=0.005, _PARTY_SEED_RETRY=0.005,
            _PARTY_SEED_FIRST_DELAY=0.0, _PARTY_CONFIG_POLL=3600.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("_party_seed_path", lambda: self.hint),
                            ("_party_config_path", lambda: self.config)):
            patcher = mock.patch.object(steam_runtime, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_loop(self, observer, guids=(HOST, MATE, OTHER), new_save=None, until=None):
        process = new_save or (lambda: self.save)
        with mock.patch.object(steam_runtime, "observer_rpc", observer), \
                mock.patch.object(controller, "_newest_save", side_effect=lambda **kwargs: process()), \
                mock.patch.object(controller, "save_party_guids",
                                  side_effect=lambda save, cache=None: list(guids(save) if callable(guids) else guids)):
            stop = threading.Event()
            thread = threading.Thread(
                target=steam_runtime._seed_party_watch_loop,
                args=(FakeProcess(), self.info, stop), daemon=True)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                thread.start()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if until is not None and until():
                        break
                    if until is None and observer.watches():
                        break
                    time.sleep(0.005)
                stop.set()
                thread.join(3.0)
            self.assertFalse(thread.is_alive(), "the seed loop did not stop")
        return stderr.getvalue()

    def test_seeds_the_save_party_before_any_party_record(self):
        observer = FakeObserver()
        self.run_loop(observer, until=lambda: self.hint.exists())
        self.assertEqual(observer.watches(), [{"guids": [HOST, MATE, OTHER]}])
        # No candidate list: the observer keeps the ranked nearby pool.
        self.assertNotIn("candidates", observer.watches()[0])
        hint = json.loads(self.hint.read_text(encoding="utf-8"))
        self.assertEqual(hint["guids"], [HOST, MATE, OTHER])
        self.assertEqual(hint["epoch"], "8")
        self.assertTrue(hint["save"].endswith("QuickSave_5.lsv"))

    def test_one_seed_per_story_and_save(self):
        observer = FakeObserver()
        self.run_loop(observer, until=lambda: observer.status_calls() >= 4)
        self.assertEqual(len(observer.watches()), 1)
        self.assertGreaterEqual(observer.status_calls(), 4)

    def test_a_new_epoch_seeds_again(self):
        observer = FakeObserver()
        state = {"moved": False}

        def advance():
            if not state["moved"] and observer.watches():
                state["moved"] = True
                observer.document = status(epoch="9")
            return len(observer.watches()) >= 2

        self.run_loop(observer, until=advance)
        self.assertEqual([watch["guids"] for watch in observer.watches()],
                         [[HOST, MATE, OTHER], [HOST, MATE, OTHER]])

    def test_a_changed_save_seeds_again_so_a_swapped_companion_returns(self):
        observer = FakeObserver()
        state = {"save": self.save, "guids": [HOST, MATE, OTHER], "moved": False}

        def advance():
            if not state["moved"] and observer.watches():
                state["moved"] = True
                replacement = self.root / "QuickSave_6.lsv"
                replacement.write_bytes(b"newer save")
                state["save"] = replacement
                state["guids"] = [HOST, MATE, STRANGER]
            return len(observer.watches()) >= 2 and observer.watches()[-1]["guids"][-1] == STRANGER

        self.run_loop(observer, guids=lambda save: state["guids"],
                      new_save=lambda: state["save"], until=advance)
        self.assertEqual(observer.watches()[-1]["guids"], [HOST, MATE, STRANGER])

    def test_a_save_without_the_host_is_left_alone(self):
        observer = FakeObserver()
        log = self.run_loop(observer, guids=[OTHER, MATE], until=lambda: observer.status_calls() >= 3)
        self.assertEqual(observer.watches(), [])
        self.assertIn("does not hold the current host", log)
        self.assertFalse(self.hint.exists())

    def test_previous_session_hint_seeds_before_the_save_is_read(self):
        self.hint.write_text(json.dumps({"guids": [HOST, MATE, OTHER]}), encoding="utf-8")
        observer = FakeObserver()
        with mock.patch.object(steam_runtime, "observer_rpc", observer), \
                mock.patch.object(controller, "_newest_save",
                                  side_effect=RuntimeError("No local .lsv save was found")), \
                mock.patch.object(controller, "save_party_guids"):
            stop = threading.Event()
            thread = threading.Thread(target=steam_runtime._seed_party_watch_loop,
                                      args=(FakeProcess(), self.info, stop), daemon=True)
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                thread.start()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not observer.watches():
                    time.sleep(0.005)
                stop.set()
                thread.join(3.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(observer.watches(), [{"guids": [HOST, MATE, OTHER]}])
        self.assertIn("seeded from the previous session", stderr.getvalue())

    def test_a_stale_hint_is_not_sent(self):
        self.hint.write_text(json.dumps({"guids": [OTHER, STRANGER]}), encoding="utf-8")
        observer = FakeObserver()
        self.run_loop(observer, guids=[HOST, MATE], until=lambda: observer.status_calls() >= 3)
        self.assertNotIn(STRANGER, [guid for watch in observer.watches() for guid in watch["guids"]])

    def test_the_watched_party_is_capped_at_eight(self):
        observer = FakeObserver()
        guids = [HOST] + [f"{index:08d}-0000-0000-0000-000000000000" for index in range(12)]
        self.run_loop(observer, guids=guids)
        self.assertEqual(observer.watches()[0]["guids"], guids[:8])

    def test_the_publish_switch_turns_the_seed_off(self):
        self.config.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        observer = FakeObserver()
        log = self.run_loop(observer, until=lambda: observer.status_calls() >= 3)
        self.assertEqual(observer.watches(), [])
        self.assertIn("party watch seed is off", log)

    def test_a_broken_observer_is_retried_not_fatal(self):
        observer = FakeObserver(status_failure=OSError("socket missing"))
        log = self.run_loop(observer, until=lambda: observer.status_calls() >= 3)
        self.assertEqual(observer.watches(), [])
        self.assertEqual(log, "")

    def test_a_rejected_watch_is_logged_once_and_retried(self):
        observer = FakeObserver(watch_reply={"ok": False, "error": "at most 8 party GUIDs are supported"})
        log = self.run_loop(observer, until=lambda: observer.status_calls() >= 3)
        self.assertEqual(log.count("party watch seed was not accepted"), 1)
        self.assertFalse(self.hint.exists())


class SeedHintTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "seed.json"

    def test_missing_and_broken_hints_read_as_empty(self):
        self.assertEqual(steam_runtime._read_seed_hint(self.path), [])
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(steam_runtime._read_seed_hint(self.path), [])
        self.path.write_text(json.dumps({"guids": "nope"}), encoding="utf-8")
        self.assertEqual(steam_runtime._read_seed_hint(self.path), [])

    def test_hint_drops_duplicates_junk_and_overflow(self):
        guids = [HOST, HOST, "not-a-guid", ""] + [f"{index:08d}-0000-0000-0000-000000000000"
                                                  for index in range(10)]
        self.path.write_text(json.dumps({"guids": guids}), encoding="utf-8")
        hint = steam_runtime._read_seed_hint(self.path)
        self.assertEqual(hint, [HOST] + guids[4:11])

    def test_hint_is_written_atomically_without_a_temp_file_left(self):
        steam_runtime._write_seed_hint(self.path, [HOST], save=Path("/tmp/x.lsv"), epoch="3")
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["guids"], [HOST])
        self.assertEqual(payload["epoch"], "3")
        self.assertEqual([entry.name for entry in self.path.parent.iterdir()], [self.path.name])


if __name__ == "__main__":
    unittest.main()
