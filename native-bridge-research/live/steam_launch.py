#!/usr/bin/env python3
"""Launch the installed Steam game with the read-only native observer."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import errno
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True

import controller
from steam_runtime import monitor_game

PROJECT = controller.PROJECT
SESSION = controller.SESSION
GAME_EXECUTABLE = "Divinity - Original Sin 2"
OSIRIS_RELATIVE_PATH = Path("Contents/Frameworks/libOsirisDLL.dylib")
EXECUTABLE_EVIDENCE = PROJECT.parent / "memory-assistant-20261030/builtin-api-strings.json"
WEBUI_SCRIPT = PROJECT / "live/webui.py"
WEBUI_PYTHON = PROJECT / ".venv-web/bin/python"
WEBUI_LOG = PROJECT / "state/steam-webui.log"
WEBUI_HOST = "127.0.0.1"
WEBUI_PORT = 8765
WEBUI_START_TIMEOUT = 10.0
WEBUI_PROBE_TIMEOUT = 0.5

class _GameAlreadyRunning(RuntimeError):
    """A second game must not be started, including through recovery."""


class _GameStartedError(RuntimeError):
    """A game process existed; startup recovery must not launch another one."""


def _helper_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("DYLD_INSERT_LIBRARIES", None)
    environment.pop("DOS2_STEAM_INHERITED_LIBRARIES", None)
    return environment

def _game_pids(app: Path) -> list[int]:
    inherited = {name: os.environ.pop(name, None) for name in
                 ("DYLD_INSERT_LIBRARIES", "DOS2_STEAM_INHERITED_LIBRARIES")}
    try:
        return controller.capture.game_pids(app)
    finally:
        for name, value in inherited.items():
            if value is not None:
                os.environ[name] = value

def _validate_architecture(path: Path, description: str) -> None:
    try:
        result = subprocess.run(
            ["/usr/bin/arch", "-arm64", "/usr/bin/xcrun", "lipo", "-verify_arch", "x86_64", str(path)],
            capture_output=True, text=True, check=False, env=_helper_environment(),
        )
    except OSError as error:
        raise RuntimeError(f"Cannot validate {description} architecture with xcrun lipo: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "the x86_64 slice is missing"
        raise RuntimeError(f"Architecture verification failed for {description}: {detail}")


def _resolve_file(value: str | Path, description: str) -> Path:
    path = Path(value).expanduser()
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise RuntimeError(f"{description} does not exist: {path}") from error
    if not resolved.is_file():
        raise RuntimeError(f"{description} is not a regular file: {resolved}")
    if description == "Game executable" and not os.access(resolved, os.X_OK):
        raise RuntimeError(f"Game executable is not executable: {resolved}")
    if ":" in str(resolved):
        raise RuntimeError(f"{description} path cannot contain ':' because DYLD_INSERT_LIBRARIES uses ':' separators: {resolved}")
    return resolved

def _verify_hash(path: str | Path, expected: str, description: str) -> None:
    if controller.file_hash(path) != expected:
        raise RuntimeError(f"{description} changed after validation")


def _deduplicate_paths(paths: list[Path]) -> list[Path]:
    unique = []
    seen = set()
    for path in paths:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def _inherited_libraries() -> list[Path]:
    libraries = []
    for variable in ("DOS2_STEAM_INHERITED_LIBRARIES", "DYLD_INSERT_LIBRARIES"):
        inherited = os.environ.get(variable, "")
        if not inherited:
            continue
        entries = inherited.split(":")
        if any(not entry for entry in entries):
            raise RuntimeError(f"{variable} contains an empty library path")
        libraries.extend(_resolve_file(entry, f"Inherited {variable} entry") for entry in entries)
    return _deduplicate_paths(libraries)


def _validate_environment() -> None:
    forbidden = [name for name in os.environ
                 if name == "CFFIXED_USER_HOME" or name.startswith("DOS2_CAPTURE_")]
    if forbidden:
        names = ", ".join(sorted(forbidden))
        raise RuntimeError(f"Refusing a contaminated launch environment; unset {names}")


def _game_bundle(executable_argument: str) -> tuple[Path, Path]:
    executable = _resolve_file(executable_argument, "Game executable")
    if (executable.name != GAME_EXECUTABLE or executable.parent.name != "MacOS"
            or executable.parent.parent.name != "Contents"
            or executable.parent.parent.parent.suffix != ".app"):
        raise RuntimeError("Game executable must be <game>.app/Contents/MacOS/Divinity - Original Sin 2")
    app = executable.parent.parent.parent
    if not app.is_dir() or not (app / "Contents/Info.plist").is_file():
        raise RuntimeError(f"Game app bundle is incomplete: {app}")
    return app, executable


def _validated_plan(executable_argument: str, game_args: list[str], supplied: list[str]) -> dict:
    _validate_environment()
    app, executable = _game_bundle(executable_argument)

    observer_source = _resolve_file(PROJECT / "bin/libdos2live.dylib", "Observer dylib")
    osiris = _resolve_file(app / OSIRIS_RELATIVE_PATH, "Game libOsirisDLL.dylib")
    try:
        expected_osiris = json.loads((PROJECT / "verification.json").read_text(encoding="utf-8"))["game_library_sha256"]
        expected_executable = json.loads(EXECUTABLE_EVIDENCE.read_text(encoding="utf-8"))["sha256"]
    except (OSError, KeyError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Validated game hash evidence is unavailable: {error}") from error
    if controller.file_hash(osiris) != expected_osiris:
        raise RuntimeError("Native Osiris library differs from the validated build")
    if controller.file_hash(executable) != expected_executable:
        raise RuntimeError("Game executable differs from the researched build")

    requested_libraries = _deduplicate_paths(
        [_resolve_file(path, "Supplied --library") for path in supplied]
    )
    inherited_libraries = _inherited_libraries()
    library_records = []
    seen_libraries = {observer_source}
    library_sources = [(library, "supplied") for library in requested_libraries]
    library_sources.extend((library, "inherited") for library in inherited_libraries)
    for library, source in library_sources:
        if library in seen_libraries:
            continue
        seen_libraries.add(library)
        library_records.append({"path": str(library), "sha256": controller.file_hash(library),
                               "source": source})

    binaries = [(executable, "Game executable"), (osiris, "Game libOsirisDLL.dylib"),
                (observer_source, "Observer dylib")]
    binaries.extend((Path(item["path"]), f"{item['source']} library") for item in library_records)
    for binary, description in binaries:
        _validate_architecture(binary, description)

    if not WEBUI_SCRIPT.is_file():
        raise RuntimeError(f"WebUI script is missing: {WEBUI_SCRIPT}")
    if not WEBUI_PYTHON.is_file() or not os.access(WEBUI_PYTHON, os.X_OK):
        raise RuntimeError(f"WebUI Python is missing or not executable: {WEBUI_PYTHON}")

    home = os.environ.get("HOME", "")
    game_root = (Path(home) / "Documents/Larian Studios/Divinity Original Sin 2 Definitive Edition"
                 if home else None)
    inserted = [observer_source, *(Path(item["path"]) for item in library_records)]
    return {
        "app": str(app),
        "executable": str(executable),
        "argv": [str(executable), *game_args],
        "executable_sha256": expected_executable,
        "home": home,
        "game_root": str(game_root) if game_root is not None else None,
        "mode": "steam-live",
        "compatible_architectures": ["x86_64"],
        "observer": {"path": str(observer_source), "sha256": controller.file_hash(observer_source)},
        "osiris_library": {"path": str(osiris), "sha256": controller.file_hash(osiris)},
        "libraries": library_records,
        "dyld_insert_libraries": [str(path) for path in inserted],
        "webui": {"url": f"http://{WEBUI_HOST}:{WEBUI_PORT}/api/state",
                  "action": "reuse valid service or start live/webui.py"},
    }


def _read_webui_state() -> dict | None:
    connection = http.client.HTTPConnection(WEBUI_HOST, WEBUI_PORT, timeout=WEBUI_PROBE_TIMEOUT)
    try:
        connection.request("GET", "/api/state", headers={"Connection": "close"})
        response = connection.getresponse()
        body = response.read(1024 * 1024 + 1)
    except OSError as error:
        if getattr(error, "errno", None) == errno.ECONNREFUSED:
            return None
        raise RuntimeError(f"Could not inspect WebUI at http://{WEBUI_HOST}:{WEBUI_PORT}: {error}") from error
    except http.client.HTTPException as error:
        raise RuntimeError(f"Could not inspect WebUI at http://{WEBUI_HOST}:{WEBUI_PORT}: {error}") from error
    finally:
        connection.close()

    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        value = None
    if (response.status != 200 or len(body) > 1024 * 1024 or not isinstance(value, dict)
            or not isinstance(value.get("connection"), dict)
            or not isinstance(value.get("sources"), list)
            or "session" not in value or "live" not in value):
        raise RuntimeError(f"Port {WEBUI_PORT} is occupied by a service that does not provide a valid WebUI /api/state")
    return value


def _stop_owned_webui(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _ensure_webui() -> subprocess.Popen | None:
    state = _read_webui_state()
    if state is not None:
        return None

    web_environment = _helper_environment()
    log_fd = None
    try:
        WEBUI_LOG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        log_fd = os.open(WEBUI_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.chmod(WEBUI_LOG, 0o600)
        with os.fdopen(log_fd, "ab", buffering=0) as web_log:
            process = subprocess.Popen(
                [str(WEBUI_PYTHON), "-B", str(WEBUI_SCRIPT), "--port", str(WEBUI_PORT)],
                cwd=PROJECT, env=web_environment, stdin=subprocess.DEVNULL,
                stdout=web_log, stderr=subprocess.STDOUT, start_new_session=True,
            )
    except OSError as error:
        if log_fd is not None:
            try:
                os.close(log_fd)
            except OSError:
                pass
        raise RuntimeError(f"Could not start WebUI with {WEBUI_PYTHON}: {error}; log: {WEBUI_LOG}") from error

    try:
        deadline = time.monotonic() + WEBUI_START_TIMEOUT
        while time.monotonic() < deadline:
            state = _read_webui_state()
            if state is not None:
                if process.poll() is not None:
                    return None  # a concurrent starter bound the port first; reuse it without owning it
                return process
            return_code = process.poll()
            if return_code is not None:
                raise RuntimeError(f"WebUI exited during startup with status {return_code}; no game was launched; log: {WEBUI_LOG}")
            time.sleep(0.1)
        raise RuntimeError(f"WebUI did not become ready at http://{WEBUI_HOST}:{WEBUI_PORT}; no game was launched; log: {WEBUI_LOG}")
    except BaseException:
        _stop_owned_webui(process)
        raise


def _new_run() -> tuple[str, Path]:
    run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    run = PROJECT / "runs" / run_id
    run.mkdir(parents=True, mode=0o700)
    os.chmod(run, 0o700)
    return run_id, run


def _snapshot_observer(source: Path, run: Path, expected: str) -> tuple[Path, str]:
    snapshot = run / source.name
    _verify_hash(source, expected, "Observer dylib")
    shutil.copyfile(source, snapshot)
    os.chmod(snapshot, 0o700)
    if controller.file_hash(snapshot) != expected or controller.file_hash(source) != expected:
        raise RuntimeError("Observer dylib changed while creating the session snapshot")
    return snapshot, expected


def _make_info(plan: dict, run_id: str, run: Path, observer: Path,
               observer_hash: str, socket_dir: Path) -> dict:
    started_at = dt.datetime.now().astimezone().isoformat()
    return {
        "run_id": run_id,
        "run_dir": str(run),
        "pid": None,
        "app": plan["app"],
        "executable": plan["executable"],
        "home": plan["home"],
        "game_root": plan["game_root"],
        "observer_socket": str(socket_dir / "observer.sock"),
        "events": str(run / "native-events.jsonl"),
        "started_at": started_at,
        "mode": "steam-live",
        "observer_library": str(observer),
        "observer_sha256": observer_hash,
        "osiris_library": plan["osiris_library"]["path"],
        "libraries": plan["libraries"],
    }


def _publish(info: dict) -> None:
    run_session = Path(info["run_dir"]) / "session.json"
    controller.capture.atomic_json(run_session, info)
    os.chmod(run_session, 0o600)
    controller.capture.atomic_json(SESSION, info)


def _cleanup_socket_directory(socket_dir: Path | None) -> None:
    if socket_dir is not None:
        shutil.rmtree(socket_dir)


@contextmanager
def _forward_game_signals(process: subprocess.Popen):
    previous = {}

    def forward(number, _frame):
        try:
            process.send_signal(number)
        except ProcessLookupError:
            pass

    try:
        for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            previous[number] = signal.signal(number, forward)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def launch(plan: dict) -> int:
    app = Path(plan["app"])
    if _game_pids(app):
        raise _GameAlreadyRunning("Game already running; it was not stopped")

    webui = None
    webui_attempted = False

    def start_webui() -> None:
        nonlocal webui, webui_attempted
        if webui_attempted:
            return
        webui_attempted = True
        try:
            webui = _ensure_webui()
        except (OSError, RuntimeError, ValueError) as error:
            print(f"steam_launch: the web viewer is unavailable ({error}); the game keeps running",
                  file=sys.stderr, flush=True)

    run_id, run = _new_run()
    socket_dir = None
    process = None
    try:
        observer_source = Path(plan["observer"]["path"])
        observer, observer_hash = _snapshot_observer(observer_source, run, plan["observer"]["sha256"])
        socket_dir = Path(tempfile.mkdtemp(prefix=f"dos2-live-{os.getuid()}-", dir="/tmp"))
        os.chmod(socket_dir, 0o700)
        info = _make_info(plan, run_id, run, observer, observer_hash, socket_dir)

        game_environment = os.environ.copy()
        inserted = [observer, *(Path(item["path"]) for item in plan["libraries"])]
        game_environment["DYLD_INSERT_LIBRARIES"] = ":".join(str(path) for path in inserted)
        game_environment.pop("DOS2_STEAM_INHERITED_LIBRARIES", None)
        game_environment["DOS2_LIVE_LOG"] = info["events"]
        game_environment["DOS2_LIVE_SOCKET"] = info["observer_socket"]
        game_environment["DOS2_LIVE_OSIRIS_LIBRARY"] = plan["osiris_library"]["path"]

        if _game_pids(app):
            raise _GameAlreadyRunning("Game started during preparation; no new instance was launched")
        _verify_hash(plan["executable"], plan["executable_sha256"], "Game executable")
        _verify_hash(plan["osiris_library"]["path"], plan["osiris_library"]["sha256"],
                     "Native Osiris library")
        for library in plan["libraries"]:
            _verify_hash(library["path"], library["sha256"], f"{library['source']} library")
        log_fd = os.open(run / "game.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            with os.fdopen(log_fd, "ab", buffering=0) as game_log:
                process = subprocess.Popen(
                    plan["argv"], env=game_environment, stdout=game_log,
                    stderr=subprocess.STDOUT, start_new_session=True,
                )
        except BaseException:
            try:
                os.close(log_fd)
            except OSError:
                pass
            raise

        info["pid"] = process.pid
        with _forward_game_signals(process):
            publish_error = None
            try:
                _publish(info)
            except Exception as error:
                publish_error = error
                print(f"steam_launch: game started, but session publication failed: {error}",
                      file=sys.stderr, flush=True)
            try:
                try:
                    print(json.dumps({"event": "steam_live_started", "session": info}, ensure_ascii=False), flush=True)
                except BrokenPipeError:
                    pass
                exit_code = monitor_game(process, info, on_ready=start_webui)
            finally:
                if process.poll() is None:
                    process.wait()
                _cleanup_socket_directory(socket_dir)
                socket_dir = None
            if publish_error is not None:
                raise publish_error
            return exit_code
    except BaseException as error:
        try:
            if process is not None and process.poll() is None:
                process.wait()
            if socket_dir is not None:
                _cleanup_socket_directory(socket_dir)
        finally:
            if process is not None and isinstance(error, Exception):
                raise _GameStartedError(str(error)) from error
        raise
    finally:
        if webui is not None:
            _stop_owned_webui(webui)


def _start_without_reader(app: Path, executable: Path, arguments: list[str],
                          libraries: list[Path], error: Exception) -> int:
    if _game_pids(app):
        raise _GameAlreadyRunning("Game already running; recovery did not start another instance")
    environment = _helper_environment()
    for name in tuple(environment):
        if name.startswith("DOS2_LIVE_"):
            environment.pop(name)
    environment["DYLD_INSERT_LIBRARIES"] = ":".join(str(path) for path in libraries)
    print(f"DOS2_READER_SKIPPED: {error}; starting the game with its original fixes only",
          file=sys.stderr, flush=True)
    os.execve(executable, [str(executable), *arguments], environment)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="validate and print the launch plan without starting services")
    parser.add_argument("--library", action="append", default=[], metavar="PATH",
                        help="additional read-only dylib to insert into the game")
    parser.add_argument("game", nargs=argparse.REMAINDER,
                        help="game executable followed by its unchanged arguments; separate with --")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    game = list(args.game)
    if game and game[0] == "--":
        game.pop(0)
    if not game:
        parser.error("provide the game executable after --")
    try:
        _validate_environment()
        app, executable = _game_bundle(game[0])
        base_libraries = _deduplicate_paths(
            [_resolve_file(path, "Supplied --library") for path in args.library]
        )
        try:
            plan = _validated_plan(game[0], game[1:], args.library)
            if args.check:
                print(json.dumps({"ok": True, "plan": plan}, ensure_ascii=False, indent=2))
                return 0
            return launch(plan)
        except (_GameStartedError, _GameAlreadyRunning):
            raise
        except (OSError, RuntimeError, ValueError) as error:
            if args.check:
                raise
            return _start_without_reader(app, executable, game[1:], base_libraries, error)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"steam_launch: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    code = main()
    raise SystemExit(128 - code if code < 0 else code)
