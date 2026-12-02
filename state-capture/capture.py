#!/usr/bin/env python3
"""Launch DOS2 with a transparent save tee and request serialized quicksave snapshots."""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid

PROJECT = Path(__file__).resolve().parent
STATE = PROJECT / "state"
SESSION = STATE / "session.json"
DEFAULT_ROOT = Path.home() / "Documents/Larian Studios/Divinity Original Sin 2 Definitive Edition"
DEFAULT_APP = Path.home() / "Library/Application Support/Steam/steamapps/common/Divinity Original Sin 2/Divinity - Original Sin 2.app"


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def emit(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)


def load_session() -> dict:
    if not SESSION.exists():
        raise RuntimeError("No capture session. Run capture.py launch first.")
    return json.loads(SESSION.read_text(encoding="utf-8"))


def rpc(session: dict, command: str, timeout: float = 10, **fields) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(session["socket"])
        client.sendall((json.dumps({"command": command, **fields}) + "\n").encode())
        data = bytearray()
        while b"\n" not in data:
            chunk = client.recv(4096)
            if not chunk:
                raise RuntimeError("Capture library closed the control connection without a reply")
            data.extend(chunk)
            if len(data) > 65536:
                raise RuntimeError("Oversized control reply")
    return json.loads(bytes(data).split(b"\n", 1)[0])


def game_pids(app: Path) -> list[int]:
    executable = str(app / "Contents/MacOS/Divinity - Original Sin 2")
    result = subprocess.run(["pgrep", "-f", "^" + re.escape(executable) + "( |$)"],
                            capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.strip() or "Could not inspect running game processes")
    return [int(pid) for pid in result.stdout.split()]


def backup_saves(root: Path, profile: str) -> Path:
    story = root / "PlayerProfiles" / profile / "Savegames/Story"
    if not story.is_dir():
        raise RuntimeError(f"Save directory is missing: {story}")
    destination = root / "SaveBackups" / ("BeforeAutoCapture_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                                          + "_" + uuid.uuid4().hex[:6])
    sources = {"documents": story}
    userdata = Path.home() / "Library/Application Support/Steam/userdata"
    if userdata.is_dir():
        for match in userdata.glob(f"*/435150/remote/_SAVE_{profile}/Savegames/Story"):
            sources[f"steam-{match.relative_to(userdata).parts[0]}"] = match
    entries = []
    for label, source in sources.items():
        target = destination / label
        shutil.copytree(source, target)
        for save in source.rglob("*.lsv"):
            copied = target / save.relative_to(source)
            current_hash = hashlib.sha256(save.read_bytes()).hexdigest()
            copied_hash = hashlib.sha256(copied.read_bytes()).hexdigest()
            if current_hash != copied_hash:
                raise RuntimeError(f"Save changed while backing up: {save}; game has not been launched")
            entries.append({"location": label, "relative_path": str(save.relative_to(source)),
                            "bytes": copied.stat().st_size, "sha256": copied_hash})
    atomic_json(destination / "manifest.json", {"created_at": dt.datetime.now().isoformat(),
                "purpose": "Before native capture and automated in-game quicksaving",
                "source_roots": {name: str(path) for name, path in sources.items()}, "saves": entries})
    return destination


def activate_game() -> None:
    result = subprocess.run(["osascript", "-e", 'tell application id "com.larian.dos2" to activate'],
                            capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Could not activate the game window")


def build() -> None:
    subprocess.run(["make"], cwd=PROJECT, check=True)


def launch(args) -> None:
    root, app = args.game_root.expanduser().resolve(), args.app.expanduser().resolve()
    existing = game_pids(app)
    if existing and args.wait_for_exit:
        import select
        emit({"event": "waiting_for_game_exit", "pids": existing})
        with select.kqueue() as queue:
            waiting = set()
            for pid in existing:
                event = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                                      flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                      fflags=select.KQ_NOTE_EXIT)
                try:
                    queue.control([event], 0, 0)
                    waiting.add(pid)
                except ProcessLookupError:
                    pass
            while waiting:
                for event in queue.control(None, len(waiting), None):
                    if event.fflags & select.KQ_NOTE_EXIT:
                        waiting.discard(event.ident)
    if game_pids(app):
        raise RuntimeError("The game is already running. Save and exit normally before launching with capture.")
    library = PROJECT / "build/libdos2capture.dylib"
    if not library.is_file():
        raise RuntimeError("Capture library is missing. Run capture.py build first.")
    if args.existing_backup:
        backup = args.existing_backup.expanduser().resolve()
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("source_roots", {}).get("documents") != str(root / "PlayerProfiles" / args.profile / "Savegames/Story"):
            raise RuntimeError("The supplied backup does not cover this profile")
    else:
        backup = backup_saves(root, args.profile)
    run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    run = PROJECT / "runs" / run_id
    run.mkdir(parents=True, mode=0o700)
    sock_dir = Path("/tmp") / f"dos2-capture-{os.getuid()}-{run_id}"
    sock_dir.mkdir(mode=0o700)
    sock = sock_dir / "control.sock"
    env = {**os.environ, "DOS2_CAPTURE_ROOT": str(root), "DOS2_CAPTURE_DIR": str(run),
           "DOS2_CAPTURE_SOCKET": str(sock), "DYLD_INSERT_LIBRARIES": str(library),
           "SteamAppId": "435150", "SteamGameId": "435150"}
    executable = app / "Contents/MacOS/Divinity - Original Sin 2"
    with (run / "game.log").open("ab", buffering=0) as log:
        process = subprocess.Popen([str(executable)], cwd=executable.parent, env=env,
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    session = {"run_id": run_id, "run_dir": str(run), "socket": str(sock), "pid": process.pid,
               "app": str(app), "game_root": str(root), "profile": args.profile,
               "backup": str(backup), "started_at": dt.datetime.now().isoformat()}
    atomic_json(SESSION, session)
    deadline = time.monotonic() + args.timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            status = rpc(session, "status", timeout=2)
            if status.get("ready"):
                session["pid"] = status.get("pid", process.pid)
                atomic_json(SESSION, session)
                activate_game()
                emit({"event": "launched", **session, "native_status": status,
                      "next": "Load the intended save, then use capture.py once or capture.py watch."})
                return
            last_error = status
        except (OSError, RuntimeError) as exc:
            last_error = str(exc)
        if process.poll() is not None:
            raise RuntimeError(f"Game launcher exited ({process.returncode}); capture did not become ready. "
                               f"Inspect {run / 'game.log'}; possible Steam relaunch without the capture library.")
        time.sleep(0.25)
    raise RuntimeError(f"Capture did not become ready: {last_error}. Game was not killed; log: {run / 'game.log'}")


class EventReader:
    def __init__(self, path: Path):
        self.path = path
        self.offset = path.stat().st_size if path.exists() else 0
        self.pending = b""

    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self.path.open("rb") as source:
            if source.seek(0, os.SEEK_END) < self.offset:
                raise RuntimeError("Capture event log was truncated during a request")
            source.seek(self.offset)
            data = source.read()
            self.offset += len(data)
        lines = (self.pending + data).split(b"\n")
        self.pending = lines.pop()
        return [json.loads(line) for line in lines if line.strip()]


def capture_path(run: Path, value: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = run / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to((run / "captures").resolve()):
        raise RuntimeError(f"Capture path escaped the run directory: {candidate}")
    return candidate


def is_quicksave(record: dict) -> bool:
    return record.get("kind", "").lower() == "lsv" and bool(
        re.search(r"(?:^|[/\\])QuickSave[^/\\]*\.lsv$", record.get("source", ""), re.I))


def retain_snapshots(run: Path, keep: int) -> None:
    snapshots = sorted((run / "snapshots").glob("*.json"), reverse=True)
    preserved = set()
    for snapshot in snapshots[:keep]:
        record = json.loads(snapshot.read_text(encoding="utf-8"))
        preserved.add(Path(record["capture"]["path"]).resolve())
    for snapshot in snapshots[keep:]:
        snapshot.unlink()
    events = run / "events.jsonl"
    if events.exists():
        with events.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                record = json.loads(line)
                if record.get("event") != "capture_closed" or not record.get("complete"):
                    continue
                path = capture_path(run, record["path"])
                if path not in preserved:
                    path.unlink(missing_ok=True)


class CaptureBusy(RuntimeError):
    """Another request already owns this session's save-and-decode transaction."""


def capture_once(session: dict, timeout: float, keep: int) -> dict:
    with (Path(session["run_dir"]) / "capture.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CaptureBusy("Another save-and-decode request is still running")
        return _capture_once(session, timeout, keep)


def _capture_once(session: dict, timeout: float, keep: int) -> dict:
    from decoder import decode_capture

    run = Path(session["run_dir"])
    status = rpc(session, "status")
    if not status.get("ready") or status.get("capture_error"):
        raise RuntimeError(f"Native capture is not ready: {status}")
    if not status.get("window_ready") or not status.get("app_active"):
        raise RuntimeError("The game must be active with a loaded game window. No key was sent.")
    reader = EventReader(run / "events.jsonl")
    request_id = uuid.uuid4().hex
    started_ns = time.time_ns()
    reply = rpc(session, "quicksave", request_id=request_id)
    if not reply.get("ok") or not reply.get("accepted"):
        raise RuntimeError(f"The game did not accept a quicksave key request: {reply}")
    emit({"event": "quicksave_requested", "request_id": request_id})
    deadline = time.monotonic() + timeout
    errors = []
    while time.monotonic() < deadline:
        stop_request = run / "stop-request"
        if stop_request.exists() and stop_request.stat().st_mtime_ns >= started_ns:
            raise InterruptedError("Capture requests stopped")
        for record in reader.read():
            if record.get("request_id") != request_id:
                continue
            if record.get("event") == "capture_failed":
                errors.append(record)
                continue
            if record.get("event") != "capture_closed" or not record.get("complete") or not is_quicksave(record):
                continue
            captured = capture_path(run, record["path"])
            try:
                result = decode_capture(captured, source=record.get("source"), request_id=request_id)
            except (ValueError, OSError, RuntimeError) as exc:
                errors.append({"event": "decode_failed", "path": str(captured), "error": str(exc)})
                continue
            result["capture"] = {"id": record["id"], "path": str(captured), "source": record.get("source"),
                                 "request_id": request_id, "requested_at_ns": started_ns,
                                 "captured_at_ns": record.get("timestamp_ns"),
                                 "decoded_at_ns": time.time_ns(), "method": "in-process-write-tee",
                                 "sha256": hashlib.sha256(captured.read_bytes()).hexdigest(),
                                 "bytes": captured.stat().st_size, "warnings": errors}
            snapshot = run / "snapshots" / f"{started_ns}_{request_id}.json"
            atomic_json(snapshot, result)
            atomic_json(run / "latest.json", result)
            retain_snapshots(run, keep)
            emit({"event": "snapshot_ready", "request_id": request_id, "snapshot": str(snapshot),
                  "raw_capture": str(captured), "source": record.get("source"),
                  "elapsed_seconds": round((time.time_ns() - started_ns) / 1e9, 3)})
            return result
        time.sleep(0.1)
    raise RuntimeError(f"No completed captured QuickSave arrived within {timeout:g}s. "
                       f"The game may be in a menu, loading, or refusing saves. No file-reader fallback was used. Errors: {errors}")


def watch(args) -> None:
    session = load_session()
    run = Path(session["run_dir"])
    run.mkdir(parents=True, exist_ok=True)
    stop = run / "stop-request"
    stopping = False
    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True
        stop.touch()
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    with (run / "watch.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("This session already has an automatic capture watcher")
        stop.unlink(missing_ok=True)
        atomic_json(run / "watch-status.json", {"running": True, "pid": os.getpid(),
                    "interval_seconds": args.interval, "started_at": dt.datetime.now().isoformat()})
        completed = 0
        next_capture = time.monotonic() if args.immediate else time.monotonic() + args.interval
        emit({"event": "watching", "run_dir": str(run), "interval_seconds": args.interval,
              "keep_snapshots": args.keep, "count_limit": args.count})
        try:
            while not stopping and not stop.exists() and (not args.count or completed < args.count):
                if time.monotonic() < next_capture:
                    time.sleep(min(0.25, next_capture - time.monotonic()))
                    continue
                status = rpc(session, "status")
                if not status.get("ready") or status.get("capture_error"):
                    raise RuntimeError(f"Native capture unavailable: {status}")
                if not status.get("app_active") or not status.get("window_ready"):
                    next_capture = time.monotonic() + 1
                    continue
                try:
                    capture_once(session, args.timeout, args.keep)
                except CaptureBusy:
                    next_capture = time.monotonic() + 1
                    continue
                completed += 1
                next_capture = time.monotonic() + args.interval
        except InterruptedError:
            pass
        finally:
            atomic_json(run / "watch-status.json", {"running": False, "completed": completed,
                        "stopped_at": dt.datetime.now().isoformat()})
            emit({"event": "watch_stopped", "completed": completed})


def positive(value: str) -> float:
    parsed = float(value)
    if not 0 < parsed < float("inf"):
        raise argparse.ArgumentTypeError("Must be a finite positive number")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="Build the x86_64 capture dylib")
    launch_parser = sub.add_parser("launch", help="Back up saves and launch the game with capture")
    launch_parser.add_argument("--game-root", type=Path, default=DEFAULT_ROOT)
    launch_parser.add_argument("--app", type=Path, default=DEFAULT_APP)
    launch_parser.add_argument("--profile", default="famer")
    launch_parser.add_argument("--existing-backup", type=Path)
    launch_parser.add_argument("--timeout", type=positive, default=90)
    launch_parser.add_argument("--wait-for-exit", action="store_true",
                               help="Wait for an already running game to exit normally before launching")
    sub.add_parser("status")
    sub.add_parser("activate", help="Bring the game window forward once")
    keys = sub.add_parser("key", help="Send a menu-navigation key to this game only")
    keys.add_argument("keycode", type=int, choices=[36, 53, 123, 124, 125, 126])
    once = sub.add_parser("once", help="Request and decode one captured quicksave")
    once.add_argument("--timeout", type=positive, default=45)
    once.add_argument("--keep", type=int, default=3)
    timer = sub.add_parser("watch", help="Periodically request and decode quicksaves while the game is active")
    timer.add_argument("--interval", type=positive, default=60)
    timer.add_argument("--timeout", type=positive, default=45)
    timer.add_argument("--keep", type=int, default=3)
    timer.add_argument("--count", type=int, default=0, help="0 runs until stopped")
    timer.add_argument("--immediate", action="store_true")
    sub.add_parser("stop", help="Stop automatic requests without closing the game")
    args = parser.parse_args()
    if getattr(args, "keep", 1) < 1 or getattr(args, "count", 0) < 0:
        parser.error("--keep must be positive and --count must not be negative")
    STATE.mkdir(parents=True, exist_ok=True)
    try:
        if args.command == "build":
            build()
        elif args.command == "launch":
            launch(args)
        elif args.command == "status":
            session = load_session()
            watch_file = Path(session["run_dir"]) / "watch-status.json"
            watch_state = json.loads(watch_file.read_text(encoding="utf-8")) if watch_file.exists() else None
            emit({"session": session, "native": rpc(session, "status"), "watch": watch_state})
        elif args.command == "activate":
            activate_game()
            emit({"event": "activated"})
        elif args.command == "key":
            emit(rpc(load_session(), "key", keycode=args.keycode))
        elif args.command == "once":
            session = load_session()
            capture_once(session, args.timeout, args.keep)
        elif args.command == "watch":
            watch(args)
        elif args.command == "stop":
            session = load_session()
            (Path(session["run_dir"]) / "stop-request").touch()
            emit({"event": "stop_requested", "game_left_running": True})
        return 0
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        emit({"event": "error", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
