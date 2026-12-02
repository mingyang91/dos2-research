#!/usr/bin/env python3
"""Serve the local, read-only DOS2 player state view."""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import email.utils
import http
import json
import os
from pathlib import Path
import re
import socket
import stat
import threading
from urllib.parse import parse_qs, urlsplit

from watchfiles import awatch
from websockets.asyncio.server import Server as WebSocketServer
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed
from websockets.server import ServerProtocol

import controller

MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_SESSION_BYTES = 1024 * 1024
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,250}\.json\Z")
_FORBIDDEN_STEMS = ("backup", "config", "manifest", "research")
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class StateService:
    """Project-scoped reader with signature-based source payload caching."""

    def __init__(self, project: Path, rpc=None):
        self.project = Path(project).resolve()
        self.rpc = rpc or controller.observer_rpc
        self._lock = threading.RLock()
        self._source_cache: dict[Path, dict] = {}
        self._known_sources: dict[tuple[str, str], dict] = {}

    @staticmethod
    def _now() -> str:
        return dt.datetime.now(dt.timezone.utc).isoformat()

    @staticmethod
    def _modified_at(mtime: float) -> str:
        return dt.datetime.fromtimestamp(mtime, dt.timezone.utc).isoformat()

    @staticmethod
    def _json_loads(raw: bytes):
        def reject_constant(value):
            raise ValueError(f"Invalid JSON numeric constant: {value}")

        return json.loads(raw.decode("utf-8"), parse_constant=reject_constant)

    def _root(self, name: str) -> Path:
        root = self.project / name
        if root.is_symlink():
            raise ApiError(403, f"The {name} directory may not be a symlink")
        try:
            resolved = root.resolve(strict=True)
        except FileNotFoundError as error:
            raise ApiError(404, f"The {name} directory is missing") from error
        if resolved.parent != self.project or not resolved.is_dir():
            raise ApiError(403, f"The {name} directory is outside the project")
        return resolved

    def _safe_child(self, parent: Path, name: str, *, directory: bool = False,
                    missing_status: int = 404) -> Path:
        if Path(name).name != name or name in ("", ".", "..") or "/" in name or "\\" in name:
            raise ApiError(404, "The requested path is not a direct child")
        path = parent / name
        if path.is_symlink():
            raise ApiError(403, "Symlink paths are not served")
        try:
            resolved = path.resolve(strict=True)
        except FileNotFoundError as error:
            raise ApiError(missing_status, "The requested file or directory is missing") from error
        if resolved.parent != parent:
            raise ApiError(403, "The requested path escapes its parent directory")
        if directory and not resolved.is_dir():
            raise ApiError(404, "The requested session directory is missing")
        return resolved

    def _read_regular(self, path: Path, parent: Path, limit: int) -> tuple[bytes, os.stat_result]:
        if path.is_symlink():
            raise ApiError(403, "Symlink files are not served")
        try:
            resolved = path.resolve(strict=True)
        except FileNotFoundError as error:
            raise ApiError(404, "The requested file is missing") from error
        if resolved.parent != parent:
            raise ApiError(403, "The requested file escapes its directory")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError as error:
            raise ApiError(404, "The requested file is missing") from error
        except OSError as error:
            raise ApiError(422, f"The file could not be read: {error}") from error
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise ApiError(422, "The requested path is not a regular file")
            if before.st_size > limit:
                raise ApiError(422, f"The file exceeds the {limit}-byte limit")
            chunks = bytearray()
            while len(chunks) <= limit:
                piece = os.read(descriptor, min(65536, limit + 1 - len(chunks)))
                if not piece:
                    break
                chunks.extend(piece)
            after = os.fstat(descriptor)
            if len(chunks) > limit:
                raise ApiError(422, f"The file exceeds the {limit}-byte limit")
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ApiError(422, "The file changed while it was being read")
            return bytes(chunks), after
        finally:
            os.close(descriptor)

    def _read_json(self, path: Path, parent: Path, limit: int) -> tuple[object, os.stat_result]:
        raw, info = self._read_regular(path, parent, limit)
        try:
            document = self._json_loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ApiError(422, f"The JSON file is invalid: {error}") from error
        return document, info

    @staticmethod
    def _session_metadata(run_id: str, run_dir: Path, value: object) -> dict | None:
        if not isinstance(value, dict) or value.get("run_id") != run_id:
            return None
        claimed_dir = value.get("run_dir")
        if not isinstance(claimed_dir, str):
            return None
        try:
            if Path(claimed_dir).resolve() != run_dir:
                return None
        except (OSError, RuntimeError):
            return None
        pid = value.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            pid = None
        started_at = value.get("started_at")
        if not isinstance(started_at, str):
            started_at = None
        return {"id": run_id, "pid": pid, "started_at": started_at,
                "run_dir": str(run_dir)}

    def _current_session(self, runs_root: Path) -> dict | None:
        state_root = self.project / "state"
        if state_root.is_symlink():
            return None
        try:
            state_dir = state_root.resolve(strict=True)
            if state_dir.parent != self.project or not state_dir.is_dir():
                return None
            descriptor, _ = self._read_json(state_dir / "live-session.json", state_dir,
                                             MAX_SESSION_BYTES)
        except (ApiError, OSError):
            return None
        if not isinstance(descriptor, dict):
            return None
        run_id = descriptor.get("run_id")
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            return None
        try:
            run_dir = self._safe_child(runs_root, run_id, directory=True)
        except ApiError:
            return None
        metadata = self._session_metadata(run_id, run_dir, descriptor)
        if metadata is not None:
            metadata["_observer_info"] = dict(descriptor)
        return metadata

    def _sessions(self) -> tuple[dict | None, list[dict]]:
        try:
            runs_root = self._root("runs")
        except ApiError as error:
            if error.status == 404:
                return None, []
            raise
        current = self._current_session(runs_root)
        sessions: dict[str, dict] = {}
        try:
            entries = tuple(runs_root.iterdir())
        except OSError as error:
            raise ApiError(422, f"The runs directory could not be read: {error}") from error
        for entry in entries:
            run_id = entry.name
            if not _RUN_ID.fullmatch(run_id) or entry.is_symlink() or not entry.is_dir():
                continue
            try:
                run_dir = self._safe_child(runs_root, run_id, directory=True)
                value, _ = self._read_json(run_dir / "session.json", run_dir,
                                           MAX_SESSION_BYTES)
            except ApiError:
                continue
            metadata = self._session_metadata(run_id, run_dir, value)
            if metadata is not None:
                sessions[run_id] = metadata
        if current is not None:
            sessions[current["id"]] = current
        historical = sorted((item for item in sessions.values()
                             if current is None or item["id"] != current["id"]),
                            key=lambda item: (item["started_at"] or "", item["id"]),
                            reverse=True)
        ordered = ([current] if current is not None else []) + historical
        return current, ordered

    @staticmethod
    def _public_session(session: dict) -> dict:
        return {key: session[key] for key in ("id", "pid", "started_at", "run_dir")}

    def sessions(self) -> dict:
        current, entries = self._sessions()
        current_id = current["id"] if current else None
        return {"current": current_id,
                "sessions": [{"id": item["id"], "started_at": item["started_at"],
                              "current": item["id"] == current_id} for item in entries]}

    def _selected_session(self, requested: str | None) -> tuple[dict | None, bool]:
        current, entries = self._sessions()
        if requested is None:
            if current is None:
                return None, False
            return current, True
        if not _RUN_ID.fullmatch(requested):
            raise ApiError(404, "The requested session was not found")
        selected = next((item for item in entries if item["id"] == requested), None)
        if selected is None:
            raise ApiError(404, "The requested session was not found")
        is_current = current is not None and selected["id"] == current["id"]
        return selected, is_current

    @staticmethod
    def _blocked_source(source_id: str) -> bool:
        stem = Path(source_id).stem.lower()
        return any(term in stem for term in _FORBIDDEN_STEMS)

    @staticmethod
    def _is_query_row(row: object) -> bool:
        return (isinstance(row, dict) and isinstance(row.get("name"), str)
                and any(key in row for key in ("function_id", "inputs", "query_called",
                                               "query_handled", "valid", "output_type")))

    @classmethod
    def _schema_kind(cls, source_id: str, value: object) -> str | None:
        if cls._blocked_source(source_id) or not isinstance(value, dict):
            return None
        snapshot = value.get("player_snapshot")
        if isinstance(snapshot, dict):
            return "player"
        data = value.get("data")
        if isinstance(data, dict):
            if (isinstance(data.get("items"), list)
                    and isinstance(data.get("containers"), list)):
                return "inventory"
            if "vitality_current" in data or "skills" in data:
                return "character"
        results = value.get("results")
        if isinstance(results, list):
            if results and all(cls._is_query_row(row) for row in results):
                return "queries"
            has_query_envelope = (
                isinstance(value.get("run_id"), str)
                and ((isinstance(value.get("batches"), list))
                     or ("expected_epoch" in value and "expected_tid" in value))
            )
            if (not results and has_query_envelope
                    and value.get("status") != "ReadFailed"):
                return "queries"
        failure_envelope = (
            value.get("ok") is False and value.get("available") is False
            and value.get("complete") is False and value.get("status") == "ReadFailed"
            and value.get("data") is None and value.get("results") == []
            and isinstance(value.get("error"), str)
            and isinstance(value.get("run_id"), str)
        )
        if failure_envelope:
            stem = Path(source_id).stem.lower()
            if "inventory" in stem:
                return "inventory"
            if "character" in stem:
                return "character"
            return "queries"
        return None

    @classmethod
    def _recorded_at(cls, payload: dict, info: os.stat_result) -> str:
        for key in ("received_at", "recorded_at", "requested_at"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
        return cls._modified_at(info.st_mtime)

    @staticmethod
    def _availability(payload: dict) -> str:
        if payload.get("available") is False or payload.get("observer_available") is False:
            return "unavailable"
        if payload.get("complete") is False:
            return "unavailable"
        snapshot = payload.get("player_snapshot")
        if isinstance(snapshot, dict) and snapshot.get("available") is False:
            return "unavailable"
        return "available"

    @staticmethod
    def _signature(info: os.stat_result) -> tuple[int, int]:
        return info.st_mtime_ns, info.st_size

    def _source_document(self, run_id: str, source_id: str, run_dir: Path,
                         path: Path, info: os.stat_result | None = None) -> tuple[object, dict]:
        if info is None:
            if path.is_symlink():
                raise ApiError(403, "Symlink files are not served")
            try:
                info = path.stat(follow_symlinks=False)
            except FileNotFoundError as error:
                raise ApiError(404, "The requested source file is missing") from error
        if not stat.S_ISREG(info.st_mode):
            raise ApiError(422, "The source is not a regular file")
        if info.st_size > MAX_SOURCE_BYTES:
            raise ApiError(422, f"The file exceeds the {MAX_SOURCE_BYTES}-byte limit")
        signature = self._signature(info)
        key = (run_id, source_id)
        with self._lock:
            cached = self._source_cache.get(path)
            if cached is not None and cached["signature"] == signature:
                if cached.get("error"):
                    raise ApiError(422, cached["error"])
                if cached.get("kind") is None:
                    raise ApiError(404, "The file is not a supported reader output")
                return cached["payload"], cached
            previous = self._known_sources.get(key)
            try:
                payload, current_info = self._read_json(path, run_dir, MAX_SOURCE_BYTES)
            except ApiError as error:
                entry = {"signature": signature, "payload": None,
                         "kind": previous.get("kind") if previous else None,
                         "name": previous.get("name") if previous else None,
                         "recorded_at": previous.get("recorded_at") if previous else None,
                         "modified_at": self._modified_at(info.st_mtime),
                         "size": info.st_size, "status": "error", "error": error.message}
                self._source_cache[path] = entry
                if previous is not None:
                    self._known_sources[key] = entry
                raise error
            kind = self._schema_kind(source_id, payload)
            if kind is None:
                entry = {"signature": self._signature(current_info), "payload": None,
                         "kind": None, "error": "The file is not a supported reader output"}
                self._source_cache[path] = entry
                self._known_sources.pop(key, None)
                raise ApiError(404, entry["error"])
            name = Path(source_id).stem.replace("-", " ").replace("_", " ")
            entry = {"signature": self._signature(current_info), "payload": payload,
                     "kind": kind, "name": name, "recorded_at": self._recorded_at(payload, current_info),
                     "modified_at": self._modified_at(current_info.st_mtime),
                     "size": current_info.st_size, "status": self._availability(payload),
                     "error": None}
            self._source_cache[path] = entry
            self._known_sources[key] = entry
            return payload, entry

    def _source_metadata(self, source_id: str, entry: dict) -> dict:
        return {"id": source_id, "name": entry["name"], "kind": entry["kind"],
                "recorded_at": entry["recorded_at"], "modified_at": entry["modified_at"],
                "size": entry["size"], "status": entry["status"], "historical": True}

    def _sources(self, session: dict) -> list[dict]:
        run_id = session["id"]
        runs_root = self._root("runs")
        run_dir = self._safe_child(runs_root, run_id, directory=True)
        try:
            entries = tuple(run_dir.iterdir())
        except OSError as error:
            raise ApiError(422, f"The session directory could not be read: {error}") from error
        found = set()
        result = []
        for path in entries:
            source_id = path.name
            if (not source_id.endswith(".json") or not _SOURCE_ID.fullmatch(source_id)
                    or source_id == "session.json" or self._blocked_source(source_id)
                    or path.is_symlink()):
                continue
            found.add(source_id)
            try:
                _, entry = self._source_document(run_id, source_id, run_dir, path)
            except ApiError as error:
                if error.status == 422:
                    known = self._known_sources.get((run_id, source_id))
                    if known is not None:
                        known["status"] = "error"
                        known["error"] = error.message
                        result.append(self._source_metadata(source_id, known))
                continue
            result.append(self._source_metadata(source_id, entry))
        with self._lock:
            for (known_run, source_id), known in tuple(self._known_sources.items()):
                if known_run != run_id or source_id in found:
                    continue
                missing = dict(known)
                missing["payload"] = None
                missing["status"] = "unavailable"
                missing["error"] = "The source file is missing"
                result.append(self._source_metadata(source_id, missing))
        result.sort(key=lambda source: (source["recorded_at"], source["id"]), reverse=True)
        return result

    def _live_status(self, session: dict) -> tuple[str, dict | None, str | None]:
        pid = session.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            return "offline", None, "The current session has no valid process id"
        info = session.get("_observer_info")
        socket_path = info.get("observer_socket") if isinstance(info, dict) else None
        if not isinstance(socket_path, str) or not Path(socket_path).is_absolute():
            return "offline", None, "The current session has no observer socket"
        info = dict(info)
        try:
            reply = self.rpc(info, "status", timeout=1)
        except (socket.timeout, TimeoutError) as error:
            return "timeout", None, str(error) or "Observer status timed out"
        except OSError as error:
            return "offline", None, str(error) or "Observer is offline"
        except Exception as error:
            return "error", None, str(error) or type(error).__name__
        if not isinstance(reply, dict):
            return "error", None, "Observer status was not a JSON object"
        if reply.get("ok") is not True:
            detail = reply.get("error")
            return "error", None, detail if isinstance(detail, str) else "Observer status was not ok"
        reply_pid = reply.get("pid")
        if isinstance(reply_pid, bool) or not isinstance(reply_pid, int) or reply_pid != pid:
            return "error", None, "Observer status pid did not match the current session"
        return "connected", reply, None

    def state(self, requested: str | None) -> dict:
        session, is_current = self._selected_session(requested)
        if session is None:
            now = self._now()
            message = "No current observer session is available"
            return {"session": None,
                    "connection": {"state": "offline", "checked_at": now, "error": message},
                    "live": None, "sources": [], "error": message}
        sources = self._sources(session)
        now = self._now()
        if not is_current:
            connection = {"state": "historical", "checked_at": now, "error": None}
            live = None
            error = None
        else:
            connection_state, live, detail = self._live_status(session)
            connection = {"state": connection_state, "checked_at": self._now(), "error": detail}
            error = detail
        return {"session": self._public_session(session), "connection": connection,
                "live": live, "sources": sources, "error": error}

    def snapshot(self, requested: str | None, source_id: str) -> dict:
        if not _SOURCE_ID.fullmatch(source_id) or self._blocked_source(source_id):
            raise ApiError(404, "The requested source was not found")
        session, _ = self._selected_session(requested)
        if session is None:
            raise ApiError(404, "No current session is available")
        sources = self._sources(session)
        metadata = next((item for item in sources if item["id"] == source_id), None)
        if metadata is None:
            raise ApiError(404, "The requested source was not found")
        if metadata["status"] == "error":
            entry = self._known_sources.get((session["id"], source_id), {})
            raise ApiError(422, entry.get("error") or "The source file is invalid")
        runs_root = self._root("runs")
        run_dir = self._safe_child(runs_root, session["id"], directory=True)
        path = run_dir / source_id
        try:
            payload, _ = self._source_document(session["id"], source_id, run_dir, path)
        except ApiError:
            raise
        if not isinstance(payload, dict):
            raise ApiError(422, "The reader output must be a JSON object")
        return {"source": metadata, "payload": payload, "server_time": self._now()}


class _ClientState:
    def __init__(self, websocket):
        self.websocket = websocket
        self.selection = {"session": None, "source": None}
        self.nonce = 0
        self.generation = 0
        self.refresh_event = asyncio.Event()
        self.send_event = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self.pending: tuple[int, dict] | None = None
        self.closed = False


class _HttpWebSocketProtocol(asyncio.Protocol):
    """Route GET through websockets; reject other HTTP methods as JSON."""

    MAX_REQUEST_LINE = 8192
    MAX_HEADERS_BYTES = 65536

    def __init__(self, server):
        self.server = server
        self.transport = None
        self.websocket = None
        self.buffer = bytearray()
        self.line_timeout = None

    def connection_made(self, transport) -> None:
        self.transport = transport
        self.server._connections.add(self)
        self.line_timeout = asyncio.get_running_loop().call_later(
            10, self._request_line_timed_out)

    def data_received(self, data: bytes) -> None:
        if self.websocket is not None:
            self.websocket.data_received(data)
            return
        self.buffer.extend(data)
        end = self.buffer.find(b"\r\n")
        if end < 0:
            if len(self.buffer) > self.MAX_REQUEST_LINE:
                self._reject(400, "Malformed request line")
            return
        request_line = bytes(self.buffer[:end])
        parts = request_line.split(b" ")
        if len(parts) != 3 or parts[2] != b"HTTP/1.1":
            self._reject(400, "Malformed request line")
            return
        if parts[0] != b"GET":
            if b"\r\n\r\n" in self.buffer:
                self._reject(405, "Only GET requests are allowed", allow_get=True,
                             omit_body=parts[0] == b"HEAD")
            elif len(self.buffer) > self.MAX_HEADERS_BYTES:
                self._reject(431, "The request headers are too large")
            return
        if self.line_timeout is not None:
            self.line_timeout.cancel()
            self.line_timeout = None
        self.websocket = self.server._new_websocket_connection(self.transport)
        self.websocket.data_received(bytes(self.buffer))
        self.buffer.clear()

    def _request_line_timed_out(self) -> None:
        self._reject(408, "The request line timed out")

    def _reject(self, status: int, message: str, *, allow_get: bool = False,
                omit_body: bool = False) -> None:
        if self.transport is None or self.transport.is_closing():
            return
        body = self.server._json_body({"error": message})
        self.server._write_http_response(
            self.transport, status, body, "application/json; charset=utf-8",
            allow_get=allow_get, omit_body=omit_body)
        self.server._connections.discard(self)

    def connection_lost(self, exc) -> None:
        if self.line_timeout is not None:
            self.line_timeout.cancel()
            self.line_timeout = None
        if self.websocket is not None:
            self.websocket.connection_lost(exc)
        self.server._connections.discard(self)

    def pause_writing(self) -> None:
        if self.websocket is not None:
            self.websocket.pause_writing()

    def resume_writing(self) -> None:
        if self.websocket is not None:
            self.websocket.resume_writing()


class WebUiServer:
    """One loopback listener for ordinary HTTP and standards-based WebSockets."""

    def __init__(self, project: Path, port: int, rpc=None):
        self.service = StateService(project, rpc=rpc)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind(("127.0.0.1", port))
        self._socket.listen(socket.SOMAXCONN)
        self._socket.setblocking(False)
        self.server_address = self._socket.getsockname()
        self.server_port = self.server_address[1]
        self._loop = None
        self._stop_event = None
        self._shutdown_requested = threading.Event()
        self._started = threading.Event()
        self._closed = threading.Event()
        self._http_server = None
        self._websocket_server = None
        self._watcher_task = None
        self._connections: set[_HttpWebSocketProtocol] = set()
        self._clients: set[_ClientState] = set()
        self._presenter = None
        self._presenter_lock = threading.RLock()

    @staticmethod
    def _authority(value: str, default_port: int) -> tuple[str, int] | None:
        try:
            parsed = urlsplit("//" + value)
            host = parsed.hostname
            port = parsed.port if parsed.port is not None else default_port
        except ValueError:
            return None
        if (not host or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment):
            return None
        host = host.lower()
        if host not in ("127.0.0.1", "localhost"):
            return None
        return host, port

    @staticmethod
    def _header(headers, name: str):
        try:
            return headers.get(name)
        except Exception:
            return False

    @staticmethod
    def _json_body(value: dict) -> bytes:
        return json.dumps(value, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")

    def _response(self, connection: ServerConnection, status: int, body: bytes,
                  content_type: str, *, allow_get: bool = False):
        response = connection.respond(status, "")
        for name in ("Content-Length", "Content-Type"):
            if name in response.headers:
                del response.headers[name]
        response.body = body
        response.headers["Content-Length"] = str(len(body))
        response.headers["Content-Type"] = content_type
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        if allow_get:
            response.headers["Allow"] = "GET"
        return response

    def _reject(self, connection: ServerConnection, status: int, message: str,
                *, allow_get: bool = False):
        return self._response(connection, status, self._json_body({"error": message}),
                              "application/json; charset=utf-8", allow_get=allow_get)

    @staticmethod
    def _write_http_response(transport, status: int, body: bytes, content_type: str,
                             *, allow_get: bool = False, omit_body: bool = False) -> None:
        status_line = http.HTTPStatus(status)
        headers = [
            f"HTTP/1.1 {status_line.value} {status_line.phrase}\r\n",
            f"Content-Length: {len(body)}\r\n",
            f"Content-Type: {content_type}\r\n",
            "Cache-Control: no-store\r\n",
            "X-Content-Type-Options: nosniff\r\n",
            "Content-Security-Policy: frame-ancestors 'none'\r\n",
            "Connection: close\r\n",
            f"Date: {email.utils.formatdate(usegmt=True)}\r\n",
        ]
        if allow_get:
            headers.append("Allow: GET\r\n")
        headers.append("\r\n")
        transport.write("".join(headers).encode("ascii") + (b"" if omit_body else body))
        transport.close()

    def _request_authority(self, headers) -> tuple[str, int] | None:
        host = self._header(headers, "Host")
        if not isinstance(host, str):
            return None
        authority = self._authority(host, 80)
        if authority is None or authority[1] != self.server_port:
            return None
        return authority

    def _api_origin_allowed(self, headers, request_authority: tuple[str, int]) -> bool:
        origin = self._header(headers, "Origin")
        if origin is False:
            return False
        if origin is not None:
            try:
                parsed = urlsplit(origin)
                origin_authority = self._authority(parsed.netloc, 80)
            except (TypeError, ValueError):
                return False
            if (parsed.scheme.lower() != "http" or parsed.path not in ("",)
                    or parsed.query or parsed.fragment or origin_authority != request_authority):
                return False
        fetch_site = self._header(headers, "Sec-Fetch-Site")
        return (fetch_site is not False and
                (fetch_site is None or fetch_site.lower() in ("same-origin", "none")))

    def _websocket_origin_allowed(self, headers,
                                 request_authority: tuple[str, int]) -> bool:
        origin = self._header(headers, "Origin")
        if not isinstance(origin, str):
            return False
        try:
            parsed = urlsplit(origin)
            origin_authority = self._authority(parsed.netloc, 80)
        except ValueError:
            return False
        if (parsed.scheme.lower() != "http" or parsed.path not in ("",)
                or parsed.query or parsed.fragment or origin_authority != request_authority):
            return False
        fetch_site = self._header(headers, "Sec-Fetch-Site")
        return (fetch_site is not False and
                (fetch_site is None or fetch_site.lower() in ("same-origin", "none")))

    @staticmethod
    def _query_params(query: str, allowed: set[str]) -> dict[str, str]:
        try:
            values = parse_qs(query, keep_blank_values=True, strict_parsing=True)
        except ValueError as error:
            raise ApiError(400, "Malformed query string") from error
        if any(key not in allowed for key in values):
            raise ApiError(400, "Unknown query parameter")
        result = {}
        for key, entries in values.items():
            if len(entries) != 1 or not entries[0]:
                raise ApiError(400, f"The {key} parameter must appear once and be non-empty")
            result[key] = entries[0]
        return result

    def _process_request(self, connection: ServerConnection, request):
        authority = self._request_authority(request.headers)
        if authority is None:
            return self._reject(connection, 403, "Only this loopback server Host is allowed")
        try:
            parsed = urlsplit(request.path)
            if parsed.path == "/ws":
                if parsed.query or parsed.fragment:
                    return self._reject(connection, 404, "The requested path was not found")
                if not self._websocket_origin_allowed(request.headers, authority):
                    return self._reject(connection, 403, "A same-origin WebSocket Origin is required")
                return None
            if (parsed.path.startswith("/api/")
                    and not self._api_origin_allowed(request.headers, authority)):
                return self._reject(connection, 403, "Cross-origin requests are not allowed")
            if parsed.path in _STATIC:
                if parsed.query:
                    raise ApiError(404, "The requested path was not found")
                name, content_type = _STATIC[parsed.path]
                web_root = self.service.project / "live" / "web"
                if web_root.is_symlink():
                    raise ApiError(404, "The web assets are unavailable")
                root = web_root.resolve(strict=True)
                if root.parent != self.service.project / "live":
                    raise ApiError(403, "The web assets escape their directory")
                body, _ = self.service._read_regular(root / name, root, 4 * 1024 * 1024)
                return self._response(connection, 200, body, content_type)
            if parsed.path == "/api/sessions":
                self._query_params(parsed.query, set())
                value = self.service.sessions()
            elif parsed.path == "/api/state":
                params = self._query_params(parsed.query, {"session"})
                value = self.service.state(params.get("session"))
            elif parsed.path == "/api/snapshot":
                params = self._query_params(parsed.query, {"session", "source"})
                if "source" not in params:
                    raise ApiError(400, "The source parameter is required")
                value = self.service.snapshot(params.get("session"), params["source"])
            else:
                raise ApiError(404, "The requested path was not found")
            return self._response(connection, 200, self._json_body(value),
                                  "application/json; charset=utf-8")
        except ApiError as error:
            return self._reject(connection, error.status, error.message)
        except FileNotFoundError:
            return self._reject(connection, 404, "The requested resource was not found")
        except (OSError, ValueError, TypeError) as error:
            return self._reject(connection, 422, f"The request could not be completed: {error}")
        except Exception as error:
            return self._reject(connection, 500, f"The server could not complete the request: {error}")

    def _new_websocket_connection(self, transport) -> ServerConnection:
        if self._websocket_server is None:
            transport.close()
            raise RuntimeError("WebSocket server is not ready")
        connection = ServerConnection(ServerProtocol(), self._websocket_server)
        connection.connection_made(transport)
        return connection

    async def _websocket_handler(self, websocket: ServerConnection) -> None:
        client = _ClientState(websocket)
        self._clients.add(client)
        client.refresh_event.set()
        tasks = {
            asyncio.create_task(self._receive_loop(client)),
            asyncio.create_task(self._send_loop(client)),
            asyncio.create_task(self._refresh_loop(client)),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except ConnectionClosed:
                    pass
        finally:
            client.closed = True
            self._clients.discard(client)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _receive_loop(self, client: _ClientState) -> None:
        while True:
            try:
                raw = await client.websocket.recv()
            except ConnectionClosed:
                return
            if not isinstance(raw, str):
                await self._queue_error(client, client.nonce,
                                        "请发送有效的状态选择或刷新请求。")
                continue
            try:
                message = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                await self._queue_error(client, client.nonce,
                                        "请发送有效的状态选择或刷新请求。")
                continue
            if not isinstance(message, dict):
                await self._queue_error(client, client.nonce,
                                        "请发送有效的状态选择或刷新请求。")
                continue
            nonce = message.get("nonce")
            if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce < 0:
                await self._queue_error(client, client.nonce,
                                        "状态请求编号无效，请重新选择。")
                continue
            kind = message.get("type")
            if kind == "select":
                session = message.get("session")
                source = message.get("source")
                if ((session is not None and (not isinstance(session, str) or not session))
                        or (source is not None and (not isinstance(source, str) or not source))):
                    await self._queue_error(client, nonce, "所选记录无效，请重新选择。")
                    continue
                await self._select(client, nonce, {"session": session, "source": source})
            elif kind == "refresh":
                await self._select(client, nonce, dict(client.selection))
            else:
                await self._queue_error(client, nonce, "请求类型无效，请重新选择。")

    async def _select(self, client: _ClientState, nonce: int, selection: dict) -> None:
        async with client.send_lock:
            client.generation += 1
            client.nonce = nonce
            client.selection = selection
            client.pending = None
            client.refresh_event.set()

    async def _queue_error(self, client: _ClientState, nonce: int, message: str) -> None:
        packet = {"type": "error", "nonce": nonce, "message": message}
        async with client.send_lock:
            client.generation += 1
            client.nonce = nonce
            client.pending = (client.generation, packet)
            client.send_event.set()

    async def _send_loop(self, client: _ClientState) -> None:
        while True:
            await client.send_event.wait()
            async with client.send_lock:
                client.send_event.clear()
                pending = client.pending
                if pending is None:
                    continue
                generation, packet = pending
                if generation != client.generation:
                    continue
                try:
                    await client.websocket.send(json.dumps(
                        packet, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
                except ConnectionClosed:
                    return
                if client.pending is pending:
                    client.pending = None

    def _present_update(self, selection: dict, nonce: int) -> dict:
        with self._presenter_lock:
            if self._presenter is None:
                from player_view import PlayerPresenter
                self._presenter = PlayerPresenter(self.service.project)
            sessions = self.service.sessions()
            state = self.service.state(selection["session"])
            snapshot = (self.service.snapshot(selection["session"], selection["source"])
                        if selection["source"] is not None else None)
            state["party_record"] = None
            if selection["source"] is None:
                records = [entry for entry in state.get("sources") or []
                           if entry.get("kind") == "queries" and entry.get("status") == "available"]
                records.sort(key=lambda entry: str(entry.get("recorded_at") or ""), reverse=True)
                if records:
                    try:
                        state["party_record"] = self.service.snapshot(selection["session"], records[0]["id"])
                    except ApiError:
                        pass
            return self._presenter.update(sessions, state, snapshot, selection, nonce)

    @staticmethod
    def _selection_error(error: Exception) -> str:
        if isinstance(error, ApiError):
            if error.status == 404:
                return "所选记录已不存在，请重新选择。"
            if error.status == 403:
                return "所选记录无法读取。"
            return "所选记录暂时无法读取，请稍后重试。"
        return "读取游戏状态时遇到问题，请稍后重试。"

    async def _refresh_loop(self, client: _ClientState) -> None:
        while True:
            await client.refresh_event.wait()
            client.refresh_event.clear()
            generation = client.generation
            nonce = client.nonce
            selection = dict(client.selection)
            try:
                packet = await asyncio.to_thread(self._present_update, selection, nonce)
            except Exception as error:
                packet = {"type": "error", "nonce": nonce,
                          "message": self._selection_error(error)}
            if client.closed or generation != client.generation:
                continue
            client.pending = (generation, packet)
            client.send_event.set()

    @staticmethod
    def _existing_project_dir(path: Path, project: Path) -> Path | None:
        if path.is_symlink():
            return None
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if resolved.parent != project or not resolved.is_dir():
            return None
        return resolved

    def _watch_configuration(self) -> dict:
        project = self.service.project
        paths = {project}
        state_path = project / "state"
        runs_path = project / "runs"
        live_path = project / "live"
        state_dir = self._existing_project_dir(state_path, project)
        live_dir = self._existing_project_dir(live_path, project)
        try:
            runs_dir = self.service._root("runs")
        except ApiError:
            runs_dir = None
        if state_dir is not None:
            paths.add(state_dir)
        if live_dir is not None:
            paths.add(live_dir)
        if runs_dir is not None:
            paths.add(runs_dir)
            try:
                for entry in runs_dir.iterdir():
                    if not _RUN_ID.fullmatch(entry.name) or entry.is_symlink():
                        continue
                    try:
                        run_dir = entry.resolve(strict=True)
                    except (OSError, RuntimeError):
                        continue
                    if run_dir.parent == runs_dir and run_dir.is_dir():
                        paths.add(run_dir)
            except OSError:
                pass

        socket_path = None
        socket_parent = None
        socket_watch_root = None
        if runs_dir is not None:
            try:
                current = self.service._current_session(runs_dir)
            except (ApiError, OSError):
                current = None
            observer = current.get("_observer_info") if isinstance(current, dict) else None
            raw_socket = observer.get("observer_socket") if isinstance(observer, dict) else None
            if isinstance(raw_socket, str) and Path(raw_socket).is_absolute():
                raw_path = Path(raw_socket)
                socket_parent = Path(os.path.realpath(raw_path.parent))
                socket_path = socket_parent / raw_path.name
                probe = socket_parent
                while True:
                    try:
                        if probe.is_dir() and not probe.is_symlink():
                            socket_watch_root = probe.resolve(strict=True)
                            break
                    except (OSError, RuntimeError):
                        pass
                    if probe.parent == probe:
                        break
                    probe = probe.parent
                if socket_watch_root is not None:
                    paths.add(socket_watch_root)
                    parent_watch = socket_parent.parent
                    if parent_watch.is_dir() and not parent_watch.is_symlink():
                        try:
                            paths.add(parent_watch.resolve(strict=True))
                        except (OSError, RuntimeError):
                            pass
        return {
            "paths": tuple(sorted(paths)),
            "state": state_dir or state_path,
            "runs": runs_dir or runs_path,
            "live": live_dir or live_path,
            "socket": socket_path,
            "socket_parent": socket_parent,
            "socket_watch_root": socket_watch_root,
        }

    def _watch_event_is_relevant(self, filename: str, config: dict) -> bool:
        path = Path(os.path.abspath(filename))
        project = self.service.project
        state_path = project / "state"
        runs_path = config["runs"]
        live_path = config["live"]
        if path in (state_path, runs_path, live_path):
            return True
        if path == state_path / "live-session.json":
            return True
        if path in (live_path / "game-names.json", live_path / "journal_catalog.json"):
            return True
        if path == runs_path:
            return True
        if path.parent == runs_path and _RUN_ID.fullmatch(path.name):
            return True
        if (path.parent.parent == runs_path and _RUN_ID.fullmatch(path.parent.name)
                and (path.name.endswith(".json") or path.name == "native-events.jsonl")):
            return True
        socket_path = config["socket"]
        socket_parent = config["socket_parent"]
        socket_watch_root = config["socket_watch_root"]
        if socket_path is not None and path == socket_path:
            return True
        if socket_parent is not None and path == socket_parent:
            return True
        if socket_parent is not None and socket_watch_root is not None:
            try:
                relative = socket_parent.relative_to(socket_watch_root)
            except ValueError:
                relative = ()
            if relative and relative.parts:
                first_path = socket_watch_root / relative.parts[0]
                if path == first_path:
                    return True
        return False

    async def _watch_files(self) -> None:
        while not self._stop_event.is_set():
            config = await asyncio.to_thread(self._watch_configuration)
            watcher = awatch(
                *(str(path) for path in config["paths"]),
                watch_filter=lambda change, filename: self._watch_event_is_relevant(
                    filename, config),
                debounce=200,
                step=50,
                stop_event=self._stop_event,
                rust_timeout=500,
                recursive=False,
                ignore_permission_denied=True,
                force_polling=False,
            )
            try:
                async for _ in watcher:
                    if self._stop_event.is_set():
                        break
                    for client in tuple(self._clients):
                        if not client.closed:
                            client.refresh_event.set()
                    latest = await asyncio.to_thread(self._watch_configuration)
                    if latest != config:
                        break
            except OSError:
                if self._stop_event.is_set():
                    break
                await asyncio.sleep(0.25)
            finally:
                await watcher.aclose()

    def _watcher_finished(self, task: asyncio.Task) -> None:
        # A stopped watcher must not leave a seemingly connected but frozen UI.
        if self._stop_event is not None and not self._stop_event.is_set():
            self._stop_event.set()

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        websocket_server = WebSocketServer(
            self._websocket_handler,
            process_request=self._process_request,
        )
        http_server = await self._loop.create_server(
            lambda: _HttpWebSocketProtocol(self), sock=self._socket)
        websocket_server.wrap(http_server)
        self._websocket_server = websocket_server
        self._http_server = http_server
        if self._shutdown_requested.is_set():
            self._stop_event.set()
        if not self._stop_event.is_set():
            self._watcher_task = asyncio.create_task(self._watch_files())
            self._watcher_task.add_done_callback(self._watcher_finished)
        self._started.set()
        try:
            await self._stop_event.wait()
        finally:
            self._stop_event.set()
            for protocol in tuple(self._connections):
                if protocol.websocket is None and protocol.transport is not None:
                    protocol.transport.close()
            websocket_server.close()
            await websocket_server.wait_closed()
            if self._watcher_task is not None:
                await self._watcher_task
            self._closed.set()

    def serve_forever(self) -> None:
        try:
            asyncio.run(self._serve())
        finally:
            self._socket.close()
            self._closed.set()

    def shutdown(self) -> None:
        self._shutdown_requested.set()
        if (self._loop is not None and not self._loop.is_closed()
                and self._stop_event is not None):
            self._loop.call_soon_threadsafe(self._stop_event.set)

    def server_close(self) -> None:
        self.shutdown()
        self._socket.close()


def create_server(project: Path | None = None, port: int = 8765, rpc=None):
    return WebUiServer(project or controller.PROJECT, port, rpc=rpc)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    server = create_server(port=args.port)
    address, actual_port = server.server_address[:2]
    try:
        print(f"DOS2_WEB_READY http://{address}:{actual_port}", flush=True)
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
