#!/usr/bin/env python3
"""Keep live/webui.py answering on a fixed port, outside any tool session.

launchd runs this script (see the user's LaunchAgents plist). Each cycle:

  * if /api/state already answers with the expected keys, do nothing;
  * otherwise start webui.py, wait for it to answer, and start it again when
    it exits; a viewer that stays alive but stops answering is stopped and
    replaced.

Every start, exit and replacement is written to the supervisor log with the
child's exit status, so a viewer that goes away leaves a record of when and
why. The viewer keeps its own output in state/steam-webui.log.

This replaces the older habit of starting the viewer by hand and adopting it
as an omp service: those services are session-scoped (proc:// shows
mode=session) and are stopped when the adopting session ends.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import urlopen

STATE_KEYS = ("connection", "live", "sources")


def probe(port: int, host: str = "127.0.0.1", timeout: float = 2.0) -> dict | None:
    """Return /api/state when a valid viewer answers on the port, else None."""
    try:
        with urlopen(f"http://{host}:{port}/api/state", timeout=timeout) as response:
            if response.status != 200:
                return None
            state = json.loads(response.read(1 << 20).decode("utf-8"))
    except (URLError, OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(state, dict) or any(key not in state for key in STATE_KEYS):
        return None
    return state


def port_in_use(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    """True when another process holds the port without answering our probe.

    SO_REUSEADDR mirrors what webui.py's server does, so a port that only has
    TIME_WAIT leftovers from a viewer that already exited reads as free.
    """
    with socket.socket() as probe_socket:
        probe_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe_socket.settimeout(timeout)
        try:
            probe_socket.bind((host, port))
        except OSError:
            return True
    return False


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Supervisor:
    """Run one webui.py child and replace it whenever it stops working."""

    def __init__(self, python: Path, script: Path, port: int, project: Path,
                 webui_log: Path, log_path: Path, *, poll: float = 2.0,
                 start_timeout: float = 30.0, unhealthy_after: int = 5,
                 backoff: float = 1.0, max_backoff: float = 60.0) -> None:
        self.python = Path(python)
        self.script = Path(script)
        self.port = port
        self.project = Path(project)
        self.webui_log = Path(webui_log)
        self.log_path = Path(log_path)
        self.poll = poll
        self.start_timeout = start_timeout
        self.unhealthy_after = unhealthy_after
        self.backoff = backoff
        self.max_backoff = max_backoff
        self._stop = threading.Event()
        self._child: subprocess.Popen | None = None

    def log(self, message: str) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(f"{_now()} {message}\n")

    def stop(self) -> None:
        self._stop.set()
        self._stop_child()

    def _stop_child(self) -> None:
        child, self._child = self._child, None
        if child is None or child.poll() is not None:
            return
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    def _spawn(self) -> subprocess.Popen:
        self.webui_log.parent.mkdir(parents=True, exist_ok=True)
        log_fd = os.open(self.webui_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        environment = os.environ.copy()
        environment.pop("DYLD_INSERT_LIBRARIES", None)
        try:
            child = subprocess.Popen(
                [str(self.python), "-B", str(self.script), "--port", str(self.port)],
                cwd=self.project, env=environment, stdin=subprocess.DEVNULL,
                stdout=log_fd, stderr=subprocess.STDOUT, start_new_session=True,
            )
        finally:
            os.close(log_fd)
        self._child = child
        self.log(f"viewer start pid={child.pid} port={self.port}")
        return child

    def run(self) -> int:
        self.log(f"supervisor start port={self.port} python={self.python}")
        delay = self.backoff
        misses = 0
        started = 0.0
        ready_logged = False
        idle_logged = False
        held_logged = False
        while not self._stop.is_set():
            child = self._child
            if child is None:
                if probe(self.port) is not None:
                    if not idle_logged:
                        self.log("a viewer is already serving; supervisor idle")
                        idle_logged = True
                    self._stop.wait(self.poll)
                    continue
                idle_logged = False
                if port_in_use(self.port):
                    if not held_logged:
                        self.log(f"port {self.port} is held by a process that never answers; waiting")
                        held_logged = True
                    self._stop.wait(self.poll)
                    continue
                held_logged = False
                ready_logged = False
                try:
                    child = self._spawn()
                except OSError as error:
                    self.log(f"viewer failed to start: {error}; retry in {delay:.0f}s")
                    self._stop.wait(delay)
                    delay = min(self.max_backoff, delay * 2)
                    continue
                started = time.monotonic()
                misses = 0
                self._stop.wait(self.poll)
                continue

            status = child.poll()
            if status is not None:
                uptime = time.monotonic() - started
                self._child = None
                self.log(f"viewer exit pid={child.pid} status={status} uptime={uptime:.0f}s")
                if uptime >= self.max_backoff:
                    delay = self.backoff
                self._stop.wait(delay)
                delay = min(self.max_backoff, delay * 2)
                continue

            if probe(self.port) is not None:
                if not ready_logged:
                    self.log(f"viewer ready pid={child.pid} after {time.monotonic() - started:.1f}s")
                    ready_logged = True
                misses = 0
                delay = self.backoff
            elif time.monotonic() - started >= self.start_timeout:
                misses += 1
                if misses >= self.unhealthy_after:
                    self.log(f"viewer stopped answering pid={child.pid}; replacing it")
                    self._stop_child()
                    misses = 0
                    self._stop.wait(delay)
                    delay = min(self.max_backoff, delay * 2)
                    continue
            self._stop.wait(self.poll)

        self._stop_child()
        self.log("supervisor stop")
        return 0


def main(argv: list[str] | None = None) -> int:
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--python", default=str(project / ".venv-web/bin/python"))
    parser.add_argument("--script", default=str(project / "live/webui.py"))
    parser.add_argument("--project", default=str(project))
    parser.add_argument("--webui-log", default=str(project / "state/steam-webui.log"))
    parser.add_argument("--log", default=str(project / "state/webui-supervisor.log"))
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    supervisor = Supervisor(Path(args.python), Path(args.script), args.port,
                            Path(args.project), Path(args.webui_log), Path(args.log))

    def handle(_number, _frame):
        supervisor.stop()

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, handle)
    try:
        return supervisor.run()
    except KeyboardInterrupt:
        supervisor.stop()
        return 0


if __name__ == "__main__":
    sys.exit(main())
