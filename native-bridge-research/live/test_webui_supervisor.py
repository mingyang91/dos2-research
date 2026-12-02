"""Behaviour tests for the launchd-side viewer supervisor."""
from __future__ import annotations

import http.server
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import socket
import unittest

import webui_supervisor


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="dos2-supervisor-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _serve(self, payload: bytes, status: int = 200):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_valid_state_is_returned(self) -> None:
        port = self._serve(json.dumps({"connection": {}, "live": {}, "sources": []}).encode())
        self.assertEqual(webui_supervisor.probe(port), {"connection": {}, "live": {}, "sources": []})

    def test_missing_keys_reject_a_foreign_service(self) -> None:
        port = self._serve(json.dumps({"hello": "world"}).encode())
        self.assertIsNone(webui_supervisor.probe(port))

    def test_non_json_body_is_rejected(self) -> None:
        port = self._serve(b"<html>nope</html>")
        self.assertIsNone(webui_supervisor.probe(port))

    def test_closed_port_has_no_viewer(self) -> None:
        with socket.socket() as probe_socket:
            probe_socket.bind(("127.0.0.1", 0))
            port = probe_socket.getsockname()[1]
        self.assertIsNone(webui_supervisor.probe(port, timeout=0.5))


class SupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="dos2-supervisor-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.marker = self.root / "starts.txt"
        self.log = self.root / "supervisor.log"

    def _free_port(self) -> int:
        with socket.socket() as probe_socket:
            probe_socket.bind(("127.0.0.1", 0))
            return probe_socket.getsockname()[1]

    def _fake_viewer(self, status: int) -> Path:
        script = self.root / "fake_webui.py"
        script.write_text(
            "import pathlib, signal, sys, time\n"
            f"marker = pathlib.Path({str(self.marker)!r})\n"
            "with marker.open('a') as handle:\n"
            "    handle.write('start\\n')\n"
            "time.sleep(0.05)\n"
            f"sys.exit({status})\n",
            encoding="utf-8",
        )
        return script

    def _run_until(self, supervisor: webui_supervisor.Supervisor, predicate, timeout: float = 8.0):
        thread = threading.Thread(target=supervisor.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if predicate():
                    return True
                time.sleep(0.02)
            return False
        finally:
            supervisor.stop()
            thread.join(timeout=5)

    def test_dead_child_is_restarted_and_its_status_logged(self) -> None:
        supervisor = webui_supervisor.Supervisor(
            python=Path(sys.executable), script=self._fake_viewer(3), port=self._free_port(),
            project=self.root, webui_log=self.root / "webui.log", log_path=self.log,
            poll=0.05, backoff=0.05, max_backoff=0.2,
        )
        started_twice = self._run_until(
            supervisor, lambda: self.marker.exists() and len(self.marker.read_text().split()) >= 2)
        log_text = self.log.read_text(encoding="utf-8") if self.log.exists() else "no supervisor log"
        self.assertTrue(started_twice, f"supervisor did not restart the exited viewer\n{log_text}")
        self.assertIn("status=3", self.log.read_text(encoding="utf-8"))

    def test_time_wait_leftovers_do_not_read_as_a_held_port(self) -> None:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        server_side, _ = listener.accept()
        server_side.close()  # the server closes first, leaving TIME_WAIT on this port
        client.close()
        listener.close()
        self.assertFalse(webui_supervisor.port_in_use(port))

    def test_live_listener_reads_as_held(self) -> None:
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)
        self.assertTrue(webui_supervisor.port_in_use(holder.getsockname()[1]))

    def test_port_held_by_silent_process_is_waited_on_not_duplicated(self) -> None:
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)
        supervisor = webui_supervisor.Supervisor(
            python=Path(sys.executable), script=self._fake_viewer(0),
            port=holder.getsockname()[1], project=self.root,
            webui_log=self.root / "webui.log", log_path=self.log, poll=0.05,
        )
        self._run_until(
            supervisor,
            lambda: self.log.exists() and "never answers" in self.log.read_text(encoding="utf-8"),
            timeout=8.0,
        )
        self.assertIn("never answers", self.log.read_text(encoding="utf-8"))
        self.assertFalse(self.marker.exists(), "supervisor started a doomed viewer on a held port")

    def test_healthy_viewer_is_not_started_a_second_time(self) -> None:
        payload = json.dumps({"connection": {}, "live": {}, "sources": []}).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        supervisor = webui_supervisor.Supervisor(
            python=Path(sys.executable), script=self._fake_viewer(0),
            port=server.server_address[1], project=self.root,
            webui_log=self.root / "webui.log", log_path=self.log, poll=0.05,
        )
        self._run_until(supervisor, lambda: "supervisor idle" in self.log.read_text(encoding="utf-8")
                        if self.log.exists() else False, timeout=3.0)
        self.assertFalse(self.marker.exists(), "supervisor started a viewer while one was serving")


if __name__ == "__main__":
    unittest.main()
