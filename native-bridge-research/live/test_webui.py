"""Consumer-facing boundary tests for the local state debugger transport."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

import webui


class StateDebuggerHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="dos2-webui-")
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)
        self.runs = self.project / "runs"
        self.runs.mkdir()
        self.state_dir = self.project / "state"
        self.state_dir.mkdir()
        self.web_dir = self.project / "live" / "web"
        self.web_dir.mkdir(parents=True)
        (self.web_dir / "index.html").write_text("debugger", encoding="utf-8")
        (self.web_dir / "app.js").write_text("app", encoding="utf-8")
        (self.web_dir / "styles.css").write_text("styles", encoding="utf-8")

        self.current_id = "current-A"
        self.old_id = "history-B"
        self.current_run = self.runs / self.current_id
        self.old_run = self.runs / self.old_id
        self.current_run.mkdir()
        self.old_run.mkdir()
        self.pid = 8123
        self.started = "2026-11-01T18:05:32+08:00"
        self.observer_dir = self.project / "observer"
        self.observer_dir.mkdir()
        self.observer_info = {
            "run_id": self.current_id,
            "run_dir": str(self.current_run),
            "pid": self.pid,
            "started_at": self.started,
            "observer_socket": str(self.observer_dir / "observer.sock"),
        }
        self._write_json(self.state_dir / "live-session.json", self.observer_info)
        self._write_session(self.current_run, self.current_id, self.started, self.pid)
        self._write_session(self.old_run, self.old_id, "2026-10-31T12:00:00+08:00", 7012)
        self._write_reader_files()

        self.rpc = Mock(return_value={"ok": True, "pid": self.pid, "epoch": "13",
                                      "tid": "18109568", "available": True})
        self.server = webui.create_server(project=self.project, port=0, rpc=self.rpc)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close_server)
        self.assertTrue(self.server._started.wait(timeout=3))
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def _close_server(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()

    @staticmethod
    def _write_json(path: Path, value: object) -> None:
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def _write_session(self, run: Path, run_id: str, started_at: str, pid: int) -> None:
        self._write_json(run / "session.json", {
            "run_id": run_id, "run_dir": str(run), "pid": pid,
            "started_at": started_at,
        })

    def _write_reader_files(self) -> None:
        self.player = {
            "run_id": self.current_id,
            "received_at": "2026-11-01T18:18:15+08:00",
            "observer_available": False,
            "player_snapshot": {
                "sampled_ns": "408321731139000", "sequence": "0", "epoch": "13",
                "tid": "18109568", "age_ms": None, "last_known_age_ms": 0,
                "available": False, "fresh": False, "mode": "offline",
                "guid": None, "vitality_pct": 0, "native_result": None,
            },
        }
        self.character = {
            "ok": True, "available": True, "received_at": "2026-11-01T18:13:14+08:00",
            "epoch": "8", "tid": "18109568",
            "data": {"vitality_current": 0, "vitality_max": 495,
                     "skills": [], "statuses": [], "status_manager_present": False},
        }
        self.inventory = {
            "run_id": self.current_id, "ok": True, "available": True,
            "complete": True, "received_at": "2026-11-01T18:17:23+08:00",
            "epoch": "13", "tid": "18109568",
            "data": {"containers": [{"item_count": 0}], "items": []},
        }
        self.stale_inventory = {
            "run_id": self.current_id, "received_at": "2026-11-01T18:17:19+08:00",
            "ok": False, "available": False, "complete": False, "status": "ReadFailed",
            "error": "Inventory container unavailable: expected_epoch is stale",
            "data": None, "results": [], "sampled_ns": None, "age_ms": None,
            "last_observed": None, "guid": "player-guid",
            "expected_epoch": "8", "expected_tid": "18109568",
        }
        self.generic_failure = {
            "run_id": self.current_id, "received_at": "2026-11-01T18:17:19+08:00",
            "ok": False, "available": False, "complete": False, "status": "ReadFailed",
            "error": "Native read failed: expected_epoch is stale", "data": None,
            "results": [], "expected_epoch": "8", "expected_tid": "18109568",
        }
        self.queries = {
            "run_id": self.current_id, "received_at": "2026-11-01T17:57:34+08:00",
            "expected_epoch": "8", "expected_tid": "18109568", "complete": True,
            "results": [{"name": "QuestHasUpdate", "function_id": 1754267650,
                         "inputs": ["guid", "quest", "flag"], "valid": False,
                         "value": 0, "status": "Unavailable"}],
        }
        for filename, payload in (
            ("player-latest.json", self.player),
            ("restored-character.json", self.character),
            ("final-inventory-after-reload.json", self.inventory),
            ("stale-inventory.json", self.stale_inventory),
            ("read-failed.json", self.generic_failure),
            ("journal-ui-results.json", self.queries),
            ("empty-query-results.json", {"run_id": self.current_id,
             "expected_epoch": "8", "expected_tid": "18109568", "results": []}),
            ("manifest.json", {"player_snapshot": {"available": True}}),
            ("backup-data.json", {"data": {"vitality_current": 1}}),
            ("research-notes.json", {"results": [{"name": "x", "valid": True}]}),
            ("configuration.json", {"data": {"items": [], "containers": []}}),
            ("unrelated.json", {"notes": "not a reader output"}),
        ):
            self._write_json(self.current_run / filename, payload)
        self._write_json(self.old_run / "character-read.json", {
            "run_id": self.old_id, "received_at": "2026-10-31T12:01:00+08:00",
            "data": {"vitality_current": 15, "skills": []},
        })

    def _get(self, path: str, headers: dict[str, str] | None = None):
        request = Request(self.base + path, headers=headers or {})
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            return error.code, json.loads(error.read()), error.headers
        with response:
            body = response.read()
            if response.headers.get_content_type() == "application/json":
                body = json.loads(body)
            return response.status, body, response.headers

    async def _receive_nonce(self, websocket, nonce: int) -> dict:
        deadline = asyncio.get_running_loop().time() + 5
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                self.fail(f"No WebSocket response arrived for nonce {nonce}")
            packet = json.loads(await asyncio.wait_for(websocket.recv(), remaining))
            if packet.get("nonce") == nonce:
                return packet

    def _websocket_uri(self) -> str:
        return self.base.replace("http://", "ws://", 1) + "/ws"

    def test_sessions_and_current_state_keep_contract_shapes(self) -> None:
        status, sessions, headers = self._get("/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(sessions["current"], self.current_id)
        self.assertEqual(sessions["sessions"][0], {
            "id": self.current_id, "started_at": self.started, "current": True,
        })
        self.assertEqual(set(sessions), {"current", "sessions"})
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

        self.rpc.reset_mock()
        self.rpc.return_value = {"ok": True, "pid": self.pid, "epoch": "0",
                                 "tid": "18109568", "zero": 0, "valid": False}
        status, state, _ = self._get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(set(state), {"session", "connection", "live", "sources", "error"})
        self.assertEqual(set(state["session"]), {"id", "pid", "started_at", "run_dir"})
        self.assertEqual(state["connection"]["state"], "connected")
        self.assertEqual(state["live"]["zero"], 0)
        self.assertIs(state["live"]["valid"], False)
        self.assertEqual(state["sources"], sorted(state["sources"],
                                                  key=lambda source: (source["recorded_at"], source["id"]),
                                                  reverse=True))
        by_id = {source["id"]: source for source in state["sources"]}
        self.assertEqual({source["kind"] for source in by_id.values()},
                         {"player", "character", "inventory", "queries"})
        self.assertNotIn("manifest.json", by_id)
        self.assertNotIn("backup-data.json", by_id)
        self.assertNotIn("research-notes.json", by_id)
        self.assertNotIn("configuration.json", by_id)
        self.assertNotIn("unrelated.json", by_id)
        self.assertTrue(all(source["historical"] is True for source in by_id.values()))
        self.assertEqual(set(by_id["player-latest.json"]), {
            "id", "name", "kind", "recorded_at", "modified_at", "size", "status", "historical",
        })
        self.assertEqual(by_id["player-latest.json"]["status"], "unavailable")
        self.assertEqual(by_id["stale-inventory.json"]["kind"], "inventory")
        self.assertEqual(by_id["stale-inventory.json"]["status"], "unavailable")
        self.assertEqual(by_id["read-failed.json"]["kind"], "queries")
        self.assertEqual(by_id["read-failed.json"]["status"], "unavailable")
        self.rpc.assert_called_once()
        args, kwargs = self.rpc.call_args
        self.assertEqual(args[0]["observer_socket"], self.observer_info["observer_socket"])
        self.assertEqual(args[1], "status")
        self.assertEqual(kwargs, {"timeout": 1})

    def test_snapshot_preserves_null_zero_invalid_and_empty_envelopes(self) -> None:
        for source_id, expected in (
            ("player-latest.json", self.player),
            ("restored-character.json", self.character),
            ("final-inventory-after-reload.json", self.inventory),
            ("journal-ui-results.json", self.queries),
        ):
            with self.subTest(source=source_id):
                status, result, _ = self._get("/api/snapshot?" + urlencode({"source": source_id}))
                self.assertEqual(status, 200)
                self.assertEqual(result["payload"], expected)
                self.assertEqual(result["source"]["id"], source_id)
                self.assertIsInstance(result["server_time"], str)
        status, stale, _ = self._get("/api/snapshot?" + urlencode({"source": "stale-inventory.json"}))
        self.assertEqual(status, 200)
        self.assertEqual(stale["payload"], self.stale_inventory)
        self.assertIn("expected_epoch is stale", stale["payload"]["error"])
        status, failure, _ = self._get("/api/snapshot?" + urlencode({"source": "read-failed.json"}))
        self.assertEqual(status, 200)
        self.assertEqual(failure["payload"], self.generic_failure)
        status, query, _ = self._get("/api/snapshot?" + urlencode({"source": "journal-ui-results.json"}))
        self.assertIs(query["payload"]["results"][0]["valid"], False)
        self.assertEqual(query["payload"]["results"][0]["value"], 0)
        status, empty, _ = self._get("/api/snapshot?" + urlencode({"source": "empty-query-results.json"}))
        self.assertEqual(status, 200)
        self.assertEqual(empty["payload"]["results"], [])
        self.assertIsNone(self.player["player_snapshot"]["age_ms"])
        self.assertEqual(self.player["player_snapshot"]["sequence"], "0")

    def test_historical_state_never_contacts_observer(self) -> None:
        status, state, _ = self._get("/api/state?" + urlencode({"session": self.old_id}))
        self.assertEqual(status, 200)
        self.assertEqual(state["connection"]["state"], "historical")
        self.assertIsNone(state["live"])
        self.assertEqual(state["session"]["id"], self.old_id)
        self.assertEqual([source["id"] for source in state["sources"]], ["character-read.json"])
        self.rpc.assert_not_called()

    def test_disconnect_timeout_and_pid_mismatch_clear_live_state(self) -> None:
        cases = ((OSError("socket is gone"), "offline"),
                 (TimeoutError("status timed out"), "timeout"))
        for error, expected_state in cases:
            with self.subTest(state=expected_state):
                self.rpc.side_effect = error
                status, state, _ = self._get("/api/state")
                self.assertEqual(status, 200)
                self.assertEqual(state["connection"]["state"], expected_state)
                self.assertIsNone(state["live"])
                self.assertIn(str(error), state["connection"]["error"])
        self.rpc.side_effect = None
        self.rpc.return_value = {"ok": True, "pid": self.pid + 1, "epoch": "8"}
        status, state, _ = self._get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["connection"]["state"], "error")
        self.assertIsNone(state["live"])
        self.rpc.return_value = {"ok": False, "pid": self.pid, "error": "native detail"}
        status, state, _ = self._get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["connection"]["error"], "native detail")
        self.assertIsNone(state["live"])

    def test_no_current_session_is_an_offline_state_not_http_error(self) -> None:
        (self.state_dir / "live-session.json").unlink()
        status, state, _ = self._get("/api/state")
        self.assertEqual(status, 200)
        self.assertIsNone(state["session"])
        self.assertEqual(state["connection"]["state"], "offline")
        self.assertIsNone(state["live"])
        self.assertEqual(state["sources"], [])
        self.assertIsInstance(state["error"], str)
        self.rpc.assert_not_called()

    def test_corrupt_and_missing_sources_never_fall_back_to_cached_payload(self) -> None:
        source_id = "restored-character.json"
        status, original, _ = self._get("/api/snapshot?" + urlencode({"source": source_id}))
        self.assertEqual(status, 200)
        (self.current_run / source_id).write_text("{invalid", encoding="utf-8")
        status, state, _ = self._get("/api/state")
        self.assertEqual(status, 200)
        metadata = next(source for source in state["sources"] if source["id"] == source_id)
        self.assertEqual(metadata["status"], "error")
        status, error, _ = self._get("/api/snapshot?" + urlencode({"source": source_id}))
        self.assertEqual(status, 422)
        self.assertIn("JSON file is invalid", error["error"])

        (self.current_run / source_id).unlink()
        status, state, _ = self._get("/api/state")
        metadata = next(source for source in state["sources"] if source["id"] == source_id)
        self.assertEqual(metadata["status"], "unavailable")
        status, error, _ = self._get("/api/snapshot?" + urlencode({"source": source_id}))
        self.assertEqual(status, 404)
        self.assertNotIn("payload", error)
        self.assertNotEqual(original["payload"], None)

    def test_oversized_known_source_is_blocked_without_cached_payload(self) -> None:
        source_id = "final-inventory-after-reload.json"
        self.assertEqual(self._get("/api/state")[0], 200)
        (self.current_run / source_id).write_bytes(b"x" * (webui.MAX_SOURCE_BYTES + 1))
        status, state, _ = self._get("/api/state")
        self.assertEqual(status, 200)
        metadata = next(source for source in state["sources"] if source["id"] == source_id)
        self.assertEqual(metadata["status"], "error")
        status, error, _ = self._get("/api/snapshot?" + urlencode({"source": source_id}))
        self.assertEqual(status, 422)
        self.assertNotIn("payload", error)

    def test_unchanged_snapshot_is_parsed_once(self) -> None:
        service = self.server.service
        original = service._json_loads
        source_parses = 0

        def count_source_parses(raw: bytes):
            nonlocal source_parses
            if b'"player_snapshot"' in raw:
                source_parses += 1
            return original(raw)

        with patch.object(service, "_json_loads", side_effect=count_source_parses):
            for _ in range(2):
                status, result, _ = self._get("/api/snapshot?source=player-latest.json")
                self.assertEqual(status, 200)
                self.assertFalse(result["payload"]["observer_available"])
        self.assertEqual(source_parses, 1)

    def test_session_and_source_traversal_symlinks_and_arbitrary_files_are_rejected(self) -> None:
        status, error, _ = self._get("/api/state?session=" + "%2e%2e%2foutside")
        self.assertEqual(status, 404)
        self.assertIn("session", error["error"])

        outside = self.project / "outside"
        outside.mkdir()
        external = outside / "player.json"
        self._write_json(external, {"player_snapshot": {"available": True}})
        (self.current_run / "escaped-player.json").symlink_to(external)
        (self.runs / "escaped-run").symlink_to(outside, target_is_directory=True)
        status, state, _ = self._get("/api/state")
        listed = {source["id"] for source in state["sources"]}
        self.assertNotIn("escaped-player.json", listed)
        status, error, _ = self._get("/api/snapshot?source=escaped-player.json")
        self.assertEqual(status, 404)
        status, error, _ = self._get("/api/state?session=escaped-run")
        self.assertEqual(status, 404)
        status, error, _ = self._get("/api/snapshot?source=unrelated.json")
        self.assertEqual(status, 404)

    def test_host_origin_and_fetch_site_boundaries_allow_only_local_same_origin(self) -> None:
        origin = self.base
        status, _, _ = self._get("/api/sessions", {
            "Origin": origin, "Sec-Fetch-Site": "same-origin",
        })
        self.assertEqual(status, 200)
        status, _, _ = self._get("/", {
            "Origin": "https://attacker.example", "Sec-Fetch-Site": "cross-site",
        })
        self.assertEqual(status, 200)
        status, _, _ = self._get("/", {"Host": "attacker.example"})
        self.assertEqual(status, 403)
        status, error, _ = self._get("/api/sessions", {"Host": "attacker.example"})
        self.assertEqual(status, 403)
        status, error, _ = self._get("/api/sessions", {"Origin": "https://attacker.example"})
        self.assertEqual(status, 403)
        status, error, _ = self._get("/api/sessions", {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        status, error, _ = self._get("/api/sessions", {"Sec-Fetch-Site": "same-site"})
        self.assertEqual(status, 403)

    def test_route_allowlist_query_validation_and_static_headers(self) -> None:
        for route, expected in (("/", "debugger"), ("/app.js", "app"),
                                ("/styles.css", "styles")):
            status, body, headers = self._get(route)
            self.assertEqual(status, 200)
            self.assertEqual(body, expected.encode())
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        for route in ("/controller.py", "/live-session.json", "/api/unknown",
                      "/api/sessions?session=ignored", "/api/state?session=current-A&session=history-B",
                      "/api/snapshot", "/api/snapshot?source=player-latest.json&other=x"):
            with self.subTest(route=route):
                status, error, _ = self._get(route)
                self.assertIn(status, (400, 404))
                self.assertIsInstance(error.get("error"), str)
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

        request = Request(self.base + "/api/state", data=b"", method="POST")
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            self.assertEqual(error.code, 405)
            self.assertIn("error", json.loads(error.read()))
            self.assertEqual(error.headers["Cache-Control"], "no-store")
            self.assertEqual(error.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(error.headers["Allow"], "GET")
        else:
            response.close()
            self.fail("POST unexpectedly succeeded")

    def test_websocket_drops_update_for_a_superseded_selection(self) -> None:
        rpc_entered = threading.Event()
        release_rpc = threading.Event()

        def delayed_rpc(info, command, timeout=1):
            rpc_entered.set()
            release_rpc.wait(timeout=3)
            return {"ok": True, "pid": self.pid, "epoch": "13",
                    "tid": "18109568", "available": True}

        self.rpc.side_effect = delayed_rpc

        async def exercise() -> None:
            async with connect(self._websocket_uri(), origin=self.base) as websocket:
                entered = await asyncio.wait_for(asyncio.to_thread(rpc_entered.wait, 3), 4)
                self.assertTrue(entered)
                await websocket.send(json.dumps({
                    "type": "select", "nonce": 21,
                    "session": self.old_id, "source": "character-read.json",
                }))
                expected = {"session": self.old_id, "source": "character-read.json"}
                deadline = asyncio.get_running_loop().time() + 2
                while True:
                    clients = tuple(self.server._clients)
                    if clients and clients[0].selection == expected:
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        self.fail("The server didn't accept the new selection")
                    await asyncio.sleep(0.01)
                release_rpc.set()
                packet = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
                self.assertEqual(packet["type"], "update")
                self.assertEqual(packet["nonce"], 21)
                self.assertEqual(packet["selection"], {
                    "session": self.old_id, "source": "character-read.json",
                })

        try:
            asyncio.run(exercise())
        finally:
            release_rpc.set()

    def test_websocket_selection_nonce_and_refresh(self) -> None:
        async def exercise() -> None:
            async with connect(self._websocket_uri(), origin=self.base) as websocket:
                await websocket.send(json.dumps({
                    "type": "select", "nonce": 41,
                    "session": self.old_id, "source": "character-read.json",
                }))
                historical = await self._receive_nonce(websocket, 41)
                self.assertEqual(historical["type"], "update")
                self.assertEqual(historical["selection"], {
                    "session": self.old_id, "source": "character-read.json",
                })

                await websocket.send(json.dumps({
                    "type": "select", "nonce": 42, "session": None, "source": None,
                }))
                live = await self._receive_nonce(websocket, 42)
                self.assertEqual(live["type"], "update")
                self.assertEqual(live["selection"], {"session": None, "source": None})

                await websocket.send(json.dumps({"type": "refresh", "nonce": 43}))
                refreshed = await self._receive_nonce(websocket, 43)
                self.assertEqual(refreshed["type"], "update")
                self.assertEqual(refreshed["selection"], {"session": None, "source": None})

        asyncio.run(exercise())

    def test_websocket_pushes_changed_reader_file_without_a_new_message(self) -> None:
        async def exercise() -> None:
            async with connect(self._websocket_uri(), origin=self.base) as websocket:
                selection = {"session": self.current_id, "source": "restored-character.json"}
                await websocket.send(json.dumps({
                    "type": "select", "nonce": 7, **selection,
                }))
                first = await self._receive_nonce(websocket, 7)
                self.assertEqual(first["type"], "update")
                self.assertEqual(first["selection"], selection)

                self.character["data"]["vitality_current"] = 27
                replacement = self.current_run / "pending.json"
                self._write_json(replacement, self.character)
                replacement.replace(self.current_run / "restored-character.json")
                pushed = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5))

                self.assertEqual(pushed["type"], "update")
                self.assertEqual(pushed["nonce"], 7)
                self.assertEqual(pushed["selection"], selection)
                self.assertNotEqual(pushed["view"], first["view"])

        asyncio.run(exercise())

    def test_websocket_pushes_atomic_name_map_changes(self) -> None:
        self.character["guid"] = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        self._write_json(self.current_run / "restored-character.json", self.character)
        async def exercise() -> None:
            async with connect(self._websocket_uri(), origin=self.base) as websocket:
                await websocket.send(json.dumps({"type": "select", "nonce": 8,
                    "session": self.current_id, "source": "restored-character.json"}))
                first = await self._receive_nonce(websocket, 8)
                self.assertEqual(first["type"], "update")
                replacement = self.project / "live/game-names.tmp"
                self._write_json(replacement, {"characters": {self.character["guid"]: "伊凡"}})
                replacement.replace(self.project / "live/game-names.json")
                pushed = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
                self.assertEqual(pushed["nonce"], 8)
                self.assertEqual(pushed["view"]["characters"][0]["name"], "伊凡")

        asyncio.run(exercise())

    def test_websocket_rejects_cross_origin_handshakes(self) -> None:
        async def exercise() -> None:
            with self.assertRaises(InvalidStatus) as rejected:
                async with connect(self._websocket_uri(), origin="http://attacker.example"):
                    pass
            self.assertEqual(rejected.exception.response.status_code, 403)

        asyncio.run(exercise())

    def test_file_watcher_stops_during_graceful_server_shutdown(self) -> None:
        self._close_server()
        self.assertTrue(self.server._watcher_task.done())



if __name__ == "__main__":
    unittest.main()
