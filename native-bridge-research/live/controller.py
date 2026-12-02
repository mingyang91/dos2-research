#!/usr/bin/env python3
"""Run the native observer in a separate Foundation home, without requesting saves."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

PROJECT = Path(__file__).resolve().parents[1]
CAPTURE = PROJECT.parent / "state-capture"
SESSION = PROJECT / "state/live-session.json"


def load_capture_module():
    spec = importlib.util.spec_from_file_location("_dos2_capture_runtime", CAPTURE / "capture.py")
    if spec is None or spec.loader is None:
        raise ImportError("Cannot load the local capture controller")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


capture = load_capture_module()


def emit(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)


def file_hash(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def session():
    return json.loads(SESSION.read_text(encoding="utf-8"))


def observer_rpc(info, command, *, timeout=None, **fields):
    allowance = timeout if timeout is not None else (65 if command in ("read_batch", "character_view", "inventory_view") else 5)
    deadline = time.monotonic() + allowance
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(_remaining_read_budget(deadline))
        client.connect(info["observer_socket"])
        client.settimeout(_remaining_read_budget(deadline))
        client.sendall((json.dumps({"command": command, **fields}, allow_nan=False) + "\n").encode())
        data = bytearray()
        while b"\n" not in data:
            client.settimeout(_remaining_read_budget(deadline))
            chunk = client.recv(4096)
            if not chunk:
                raise RuntimeError("Observer closed the connection without a reply")
            data.extend(chunk)
            if len(data) > 128 * 1024:
                raise RuntimeError("Oversized observer reply")
    reply = json.loads(bytes(data).split(b"\n", 1)[0])
    if not isinstance(reply, dict):
        raise RuntimeError("Observer reply is not a JSON object")
    return reply


def ui_rpc(info, command, **fields):
    return capture.rpc({"socket": info["capture_socket"]}, command, **fields)


def backup_metadata(root, profile, backup):
    paths = [path for path in (root / "PlayerProfiles" / profile).iterdir() if path.is_file()]
    paths += [root / name for name in ("playerprofiles.lsb", "PlayerProfiles/playerprofiles.lsb", "graphicSettings.lsx") if (root / name).is_file()]
    entries = []
    for source in paths:
        relative = source.relative_to(root)
        target = backup / "profile-metadata" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        digest = file_hash(source)
        if digest != file_hash(target):
            raise RuntimeError(f"Metadata changed during backup: {source}")
        entries.append({"path": str(source), "relative_path": str(relative), "sha256": digest})
    capture.atomic_json(backup / "metadata-manifest.json", {"files": entries})


def copy_test_home(previous_session, destination, run):
    previous_session = previous_session.expanduser().resolve()
    previous = json.loads(previous_session.read_text(encoding="utf-8"))
    previous_run = Path(previous["run_dir"]).resolve()
    previous_home = Path(previous["home"]).resolve()
    source = Path(previous["game_root"]).resolve()
    if (previous_run.parent != (PROJECT / "runs").resolve()
            or previous_home != previous_run / "home"
            or source != previous_home / "Documents/Larian Studios/Divinity Original Sin 2 Definitive Edition"):
        raise RuntimeError("The source is not a recorded local test home")
    if not source.is_dir():
        raise RuntimeError("The recorded test directory is missing")

    def skip_transient(directory, names):
        return set(names) & {"Temp", "LevelCache", "SaveBackups"} if Path(directory) == source else set()

    shutil.copytree(source, destination, dirs_exist_ok=True, ignore=skip_transient)
    files = []
    for copied in destination.rglob("*"):
        if not copied.is_file():
            continue
        relative = copied.relative_to(destination)
        original = source / relative
        digest = file_hash(copied)
        if digest != file_hash(original):
            raise RuntimeError(f"Source changed while copying the test home: {original}")
        files.append({"path": str(relative), "sha256": digest, "bytes": copied.stat().st_size})
    manifest = {"source_session": str(previous_session), "source_root": str(source),
                "destination": str(destination), "files": files}
    capture.atomic_json(run / "test-home-copy.json", manifest)
    return {"session": str(previous_session), "game_root": str(source), "files": len(files)}


def launch(args):
    app = args.app.expanduser().resolve()
    source_root = args.source_root.expanduser().resolve()
    if capture.game_pids(app):
        raise RuntimeError("Game already running; it was not stopped")
    observer = PROJECT / "bin/libdos2live.dylib"
    capture_library = CAPTURE / "build/libdos2capture.dylib"
    if not observer.is_file() or not capture_library.is_file():
        raise RuntimeError("Build the observer and capture libraries before launch")
    native_library = app / "Contents/Frameworks/libOsirisDLL.dylib"
    expected = json.loads((PROJECT / "verification.json").read_text())["game_library_sha256"]
    if file_hash(native_library) != expected:
        raise RuntimeError("Native Osiris library differs from the validated build")
    executable = app / "Contents/MacOS/Divinity - Original Sin 2"
    binary_evidence = json.loads((PROJECT.parent / "memory-assistant-20261030/builtin-api-strings.json").read_text())
    if file_hash(executable) != binary_evidence["sha256"]:
        raise RuntimeError("Game executable differs from the researched build")

    backup = capture.backup_saves(source_root, args.profile)
    backup_metadata(source_root, args.profile, backup)
    backup_manifest = json.loads((backup / "manifest.json").read_text())
    backup_manifest["purpose"] = "Before isolated native observer validation; no automatic quicksave requests"
    capture.atomic_json(backup / "manifest.json", backup_manifest)

    run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    run = PROJECT / "runs" / run_id
    run.mkdir(parents=True, mode=0o700)
    build_dir = run / "build"
    build_dir.mkdir(mode=0o700)
    build_files = {}
    for source in (observer, capture_library):
        target = build_dir / source.name
        shutil.copy2(source, target)
        digest = file_hash(source)
        if digest != file_hash(target):
            raise RuntimeError("Diagnostic library changed while preparing the session")
        build_files[source.name] = digest
    for name in ("live_api.h", "query_probe.cpp", "observer.mm", "controller.py"):
        source = PROJECT / "live" / name
        shutil.copy2(source, build_dir / name)
        build_files[name] = file_hash(build_dir / name)
    capture.atomic_json(build_dir / "manifest.json", {"files": build_files})
    observer = build_dir / observer.name
    capture_library = build_dir / capture_library.name
    home = run / "home"
    game_root = home / "Documents/Larian Studios/Divinity Original Sin 2 Definitive Edition"
    game_root.mkdir(parents=True, mode=0o700)
    copied_home = None
    if args.copy_session:
        copied_home = copy_test_home(args.copy_session, game_root, run)
    else:
        graphics = source_root / "graphicSettings.lsx"
        if graphics.is_file():
            shutil.copy2(graphics, game_root / graphics.name)
    capture_dir = run / "capture"
    capture_dir.mkdir(mode=0o700)
    socket_dir = Path(tempfile.mkdtemp(prefix=f"dos2-live-{os.getuid()}-", dir="/tmp"))
    info = {
        "run_id": run_id, "run_dir": str(run), "home": str(home),
        "game_root": str(game_root), "source_root": str(source_root),
        "backup": str(backup), "source_profile": args.profile, "app": str(app),
        "capture_socket": str(socket_dir / "capture.sock"),
        "observer_socket": str(socket_dir / "observer.sock"),
        "events": str(run / "native-events.jsonl"),
        "started_at": dt.datetime.now().astimezone().isoformat(),
        "isolation_verified_in_game": False,
        "copied_test_home": copied_home,
        "observer_library": str(observer), "capture_library": str(capture_library),
        "build_manifest": str(build_dir / "manifest.json"),
    }
    environment = {
        **os.environ, "HOME": str(home), "CFFIXED_USER_HOME": str(home),
        "DOS2_CAPTURE_ROOT": str(game_root), "DOS2_CAPTURE_DIR": str(capture_dir),
        "DOS2_CAPTURE_SOCKET": info["capture_socket"],
        "DOS2_LIVE_LOG": info["events"], "DOS2_LIVE_SOCKET": info["observer_socket"],
        "DOS2_LIVE_OSIRIS_LIBRARY": str(native_library),
        "DYLD_INSERT_LIBRARIES": f"{capture_library}:{observer}",
        "SteamAppId": "435150", "SteamGameId": "435150",
    }
    if capture.game_pids(app):
        raise RuntimeError("Game started during preparation; no new instance was launched")
    log_fd = os.open(run / "game.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(log_fd, "ab", buffering=0) as game_log:
        process = subprocess.Popen([str(executable)], cwd=executable.parent, env=environment,
                                   stdout=game_log, stderr=subprocess.STDOUT, start_new_session=True)
    info["pid"] = process.pid
    SESSION.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    capture.atomic_json(SESSION, info)
    capture.atomic_json(run / "session.json", info)
    deadline = time.monotonic() + args.timeout
    last = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Game launcher exited {process.returncode}; inspect {run / 'game.log'}")
        try:
            observer_state = observer_rpc(info, "status")
            ui_state = ui_rpc(info, "status")
            if (observer_state.get("ready") and observer_state.get("log_ready")
                    and ui_state.get("ready") and ui_state.get("window_ready")):
                if observer_state.get("pid") != ui_state.get("pid"):
                    raise RuntimeError("Observer and UI controller report different processes")
                info["pid"] = observer_state["pid"]
                capture.atomic_json(SESSION, info)
                capture.atomic_json(run / "session.json", info)
                capture.activate_game()
                emit({"event": "live_validation_launched", **info,
                      "observer": observer_state, "ui": ui_state})
                return
            last = {"observer": observer_state, "ui": ui_state}
        except (OSError, RuntimeError) as error:
            last = str(error)
        time.sleep(0.25)
    raise RuntimeError(f"Startup timed out: {last}; game was not killed; inspect {run}")


def seed_save(args):
    info = session()
    profiles = Path(info["game_root"]) / "PlayerProfiles"
    profile = (profiles / args.profile).resolve()
    if profile.parent != profiles.resolve() or not (profile / "profile.lsb").is_file():
        raise RuntimeError("Create the test profile in the isolated game first")
    source = args.capture.expanduser().resolve()
    if source.suffix.lower() != ".lsv":
        raise RuntimeError("The test source must be an existing LSV capture")
    target_dir = profile / "Savegames/Story/NativeProbe"
    target_dir.mkdir(parents=True, exist_ok=False)
    target = target_dir / "NativeProbe.lsv"
    shutil.copy2(source, target)
    digest = file_hash(source)
    if digest != file_hash(target):
        raise RuntimeError("Test save copy does not match its source")
    info.update({"test_profile": args.profile, "test_save": str(target),
                 "test_save_source": str(source), "test_save_sha256": digest,
                 "isolation_verified_in_game": True})
    capture.atomic_json(SESSION, info)
    capture.atomic_json(Path(info["run_dir"]) / "session.json", info)
    emit({"event": "test_save_seeded", "target": str(target), "sha256": digest})


def _offline_record(previous, run_id, error):
    record = {"run_id": run_id,
              "received_at": dt.datetime.now().astimezone().isoformat(),
              "observer_available": False, "error": str(error),
              "last_observer_received_at": None, "player_snapshot": None}
    if previous is None:
        return record
    record["last_observer_received_at"] = (
        previous.get("received_at") if previous.get("observer_available") is True
        else previous.get("last_observer_received_at"))
    snapshot = previous.get("player_snapshot")
    if isinstance(snapshot, dict):
        last_age = snapshot.get("age_ms")
        if last_age is None:
            last_age = snapshot.get("last_known_age_ms")
        record["player_snapshot"] = {
            **{key: snapshot.get(key) for key in ("sampled_ns", "sequence", "epoch", "tid")},
            # The observer clock is unavailable; retain its last age without advancing it.
            "age_ms": None, "last_known_age_ms": last_age,
            "available": False, "fresh": False,
            "mode": "offline", "status": "ObserverUnavailable",
            "guid": None, "guid_output_type": None, "vitality_pct": None,
            "armor_pct": None, "magic_armor_pct": None, "native_result": None,
        }
    return record


def watch_state(args):
    info = session()
    output = args.output or Path(info["run_dir"]) / "player-latest.json"
    history = args.history or Path(info["run_dir"]) / "player-history.jsonl"
    try:
        previous = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if not isinstance(previous, dict) or previous.get("run_id") != info["run_id"]:
        previous = None
    history.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.duration
    last_key = None
    records = 0
    with history.open("a", encoding="utf-8", buffering=1) as stream:
        while time.monotonic() < deadline:
            try:
                state = observer_rpc(info, "status")
                if state.get("ok") is not True:
                    raise RuntimeError(state.get("error", "Observer status was not available"))
            except (OSError, RuntimeError) as error:
                failed = _offline_record(previous, info["run_id"], error)
                capture.atomic_json(output, failed)
                stream.write(json.dumps(failed, ensure_ascii=False) + "\n")
                emit(failed)
                raise RuntimeError("Observer connection ended during monitoring") from error
            snapshot = state.get("player_snapshot")
            monitor = state.get("monitor")
            record = {"run_id": info["run_id"],
                      "received_at": dt.datetime.now().astimezone().isoformat(),
                      "observer_available": True, "clock_ns": state.get("clock_ns"),
                      "current_epoch": state.get("epoch"), "monitor": monitor,
                      "player_snapshot": snapshot, "dropped_count": state.get("dropped_count")}
            capture.atomic_json(output, record)
            previous = record
            snapshot_key = snapshot or {}
            key = (state.get("epoch"), snapshot_key.get("sequence"), snapshot_key.get("status"),
                   snapshot_key.get("available"), snapshot_key.get("fresh"),
                   (monitor or {}).get("enabled"))
            if key != last_key:
                stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                emit(record)
                last_key = key
                records += 1
            time.sleep(min(args.interval, max(0, deadline - time.monotonic())))
    emit({"event": "watch_finished", "records": records, "output": str(output), "history": str(history)})


def _decimal(value):
    if isinstance(value, bool):
        return None
    return int(value) if isinstance(value, str) and value.isdecimal() else None


def _manual_sample_ready(status, tid, epoch):
    snapshot = status.get("player_snapshot")
    return (isinstance(snapshot, dict)
            and _decimal(snapshot.get("epoch")) == epoch
            and _decimal(snapshot.get("tid")) == tid
            and snapshot.get("mode") == "manual"
            and snapshot.get("status") == "Ok"
            and isinstance(snapshot.get("guid"), str) and bool(snapshot["guid"]))


def rebind(args, info):
    """Re-attach the player monitor to the current story without restarting the game.

    The native monitor samples on one Event thread. A load can move Event dispatch
    to a new thread, and the monitor then keeps counting skips forever. A new
    observer re-binds itself and resolves the function-id mapping again on the
    spot; an older observer is rebuilt from a fresh manual sample.
    """
    deadline = time.monotonic() + args.timeout
    last_error = None
    while time.monotonic() < deadline:
        status = observer_rpc(info, "status")
        if status.get("ok") is not True or status.get("ready") is not True:
            raise RuntimeError(status.get("error", "Observer is not ready"))
        monitor = status.get("monitor")
        if isinstance(monitor, dict) and monitor.get("enabled") is True:
            reply = observer_rpc(info, "monitor_refresh")
            if reply.get("ok") is True:
                emit({"event": "monitor_refreshed", "tid": reply.get("tid"),
                      "epoch": reply.get("epoch"), "run_id": info["run_id"]})
                return
            last_error = reply.get("error", "observer refused monitor_refresh")
            if "unknown command" not in str(last_error):
                raise RuntimeError(f"Observer refused monitor_refresh: {last_error}")
        tid = _decimal(status.get("last_event_tid"))
        epoch = _decimal(status.get("epoch"))
        if tid in (None, 0) or epoch is None:
            raise RuntimeError("Observer status has no current event thread or epoch")
        observer_rpc(info, "monitor_stop")
        request_id = uuid.uuid4().hex
        reply = observer_rpc(info, "player_sample", expected_tid=str(tid),
                             expected_epoch=str(epoch), request_id=request_id,
                             timeout_ms=5000)
        if reply.get("ok") is not True or reply.get("accepted") is not True:
            last_error = reply.get("error", "observer did not accept the manual sample")
            time.sleep(0.25)
            continue
        sampled = False
        sample_deadline = min(deadline, time.monotonic() + 10)
        while time.monotonic() < sample_deadline:
            time.sleep(0.1)
            current = observer_rpc(info, "status")
            if (_decimal(current.get("epoch")) != epoch
                    or _decimal(current.get("last_event_tid")) != tid):
                last_error = "story changed before the manual sample completed"
                break
            if _manual_sample_ready(current, tid, epoch):
                sampled = True
                break
        if not sampled:
            last_error = last_error or "manual player sample did not complete"
            time.sleep(0.25)
            continue
        reply = observer_rpc(info, "monitor_start", expected_tid=str(tid),
                             expected_epoch=str(epoch), interval_ms=250,
                             follow_reloads=True)
        if (reply.get("ok") is True and reply.get("monitoring") is True
                and _decimal(reply.get("tid")) == tid
                and _decimal(reply.get("epoch")) == epoch):
            emit({"event": "monitor_rebound", "tid": str(tid), "epoch": str(epoch),
                  "run_id": info["run_id"]})
            return
        last_error = reply.get("error", "observer did not confirm monitor_start")
        time.sleep(0.25)
    raise RuntimeError(f"Could not rebind the player monitor: {last_error}")


def _publish_read_failure(info, output, error, **identity):
    previous = None
    if output:
        try:
            previous = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    last_observed = None
    if isinstance(previous, dict) and previous.get("run_id") == info["run_id"]:
        sample = previous
        batches = previous.get("batches")
        if isinstance(batches, list) and batches:
            sample = batches[-1]
        if isinstance(sample, dict) and sample.get("sampled_ns") not in (None, 0, "0"):
            last_observed = {key: sample.get(key) for key in ("sampled_ns", "epoch", "tid")}
            last_observed.update({"received_at": previous.get("received_at"), "guid": previous.get("guid")})
        else:
            last_observed = previous.get("last_observed")
    failed = {"run_id": info["run_id"], "received_at": dt.datetime.now().astimezone().isoformat(),
              "ok": False, "available": False, "complete": False, "status": "ReadFailed",
              "error": str(error), "data": None, "results": [], "sampled_ns": None,
              "age_ms": None, "last_observed": last_observed, **identity}
    if output:
        capture.atomic_json(output, failed)
    return failed


def _remaining_read_budget(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Read deadline exceeded")
    return remaining


def _read_budget_fields(deadline):
    remaining = _remaining_read_budget(deadline)
    return {"timeout": remaining, "timeout_ms": max(1, min(60000, int(remaining * 1000)))}


def _check_read_reply(reply, request_id, tid, epoch):
    if reply.get("request_id") != request_id or reply.get("epoch") != epoch or reply.get("tid") != tid:
        raise RuntimeError("Read reply belongs to another request, thread or epoch")
    if not isinstance(reply.get("sampled_ns"), str) or not reply["sampled_ns"].isdecimal():
        raise RuntimeError("Read reply has no valid sampling timestamp")


def read_object(args, info, command):
    request_id = uuid.uuid4().hex
    deadline = time.monotonic() + 60
    try:
        result = observer_rpc(info, command, guid=args.guid,
                              expected_tid=args.tid, expected_epoch=args.epoch,
                              request_id=request_id, **_read_budget_fields(deadline))
        _remaining_read_budget(deadline)
        if result.get("ok") is True and result.get("available") is True:
            _check_read_reply(result, request_id, args.tid, args.epoch)
            if not isinstance(result.get("data"), dict):
                raise RuntimeError("Object snapshot has malformed data")
    except (OSError, RuntimeError, ValueError) as error:
        _publish_read_failure(info, args.output, error, guid=args.guid,
                              expected_epoch=args.epoch, expected_tid=args.tid)
        raise
    if result.get("ok") is not True or result.get("available") is not True:
        _publish_read_failure(info, args.output, result.get("error", result.get("status", "Unavailable")),
                              guid=args.guid, expected_epoch=args.epoch, expected_tid=args.tid,
                              native_reply=result)
        raise RuntimeError("Native object snapshot is unavailable")
    result["run_id"] = info["run_id"]
    result["received_at"] = dt.datetime.now().astimezone().isoformat()
    if args.output:
        capture.atomic_json(args.output, result)
    emit(result)


def _read_query_group(info, group, tid, epoch, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 60
    request_id = uuid.uuid4().hex
    reply = observer_rpc(info, "read_batch", expected_tid=tid, expected_epoch=epoch,
                         request_id=request_id, **_read_budget_fields(deadline),
                         queries=[{"name": q["name"], "inputs": q["inputs"]} for q in group])
    _remaining_read_budget(deadline)
    if reply.get("ok") is not True or reply.get("available") is not True:
        raise RuntimeError(f"Read batch failed: {reply}")
    _check_read_reply(reply, request_id, tid, epoch)
    if not isinstance(reply.get("results"), list) or len(reply["results"]) != len(group):
        raise RuntimeError("Read batch returned a mismatched result count")
    for query, row in zip(group, reply["results"]):
        if (not isinstance(row, dict) or row.get("name") != query["name"] or
                not isinstance(row.get("valid"), bool) or "value" not in row):
            raise RuntimeError("Read batch returned a malformed result row")
    return reply


def read_inventory(args):
    info = session()
    started = time.monotonic()
    deadline = started + 60
    requested_at = dt.datetime.now().astimezone().isoformat()
    pending = [args.guid]
    visited = set()
    items = {}
    containers = []
    sampled_times = []
    try:
        while pending:
            holder = pending.pop()
            if holder in visited:
                raise RuntimeError("Inventory graph contains a repeated container")
            if len(visited) >= 64:
                raise RuntimeError("Inventory tree exceeds the 64-container bound")
            visited.add(holder)
            request_id = uuid.uuid4().hex
            view = observer_rpc(info, "inventory_view", guid=holder,
                                expected_tid=args.tid, expected_epoch=args.epoch,
                                request_id=request_id, **_read_budget_fields(deadline))
            _remaining_read_budget(deadline)
            if view.get("available") is not True or view.get("complete") is not True:
                raise RuntimeError(f"Inventory container unavailable: {view}")
            _check_read_reply(view, request_id, args.tid, args.epoch)
            data = view.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("inventory_present"), bool):
                raise RuntimeError("Inventory snapshot has malformed data")
            identifiers = data.get("item_ids")
            if not isinstance(identifiers, list) or any(not isinstance(value, str) or not value for value in identifiers):
                raise RuntimeError("Inventory snapshot has malformed item identifiers")
            if len(items) + len(identifiers) > 4096:
                raise RuntimeError("Inventory tree exceeds the 4096-item bound")
            sampled_times.append(int(view["sampled_ns"]))
            containers.append({"guid": holder, "item_count": len(identifiers),
                               "sampled_ns": view["sampled_ns"],
                               "inventory_present": view["data"]["inventory_present"]})
            queries = []
            for identifier in identifiers:
                if identifier in items:
                    raise RuntimeError("An item appeared in multiple containers during the scan")
                items[identifier] = {"guid": identifier, "container_guid": holder,
                                     "discovered_ns": view["sampled_ns"]}
                queries.extend([{"name": "ItemGetAmount", "inputs": [identifier]},
                                {"name": "ItemIsContainer", "inputs": [identifier]}])
            for offset in range(0, len(queries), 64):
                group = queries[offset:offset + 64]
                reply = _read_query_group(info, group, args.tid, args.epoch, deadline)
                sampled_times.append(int(reply["sampled_ns"]))
                for query, row in zip(group, reply["results"]):
                    if not row["valid"] or not isinstance(row["value"], int) or isinstance(row["value"], bool):
                        raise RuntimeError(f"Inventory item became unavailable: {query['inputs'][0]}")
                    if row["value"] < 0 or (query["name"] == "ItemIsContainer" and row["value"] not in (0, 1)):
                        raise RuntimeError("Inventory item returned an invalid quantity or container flag")
                    item = items[query["inputs"][0]]
                    item["sampled_ns"] = reply["sampled_ns"]
                    if query["name"] == "ItemGetAmount":
                        item["amount"] = row["value"]
                    else:
                        item["is_container"] = row["value"] == 1
                        if item["is_container"]:
                            pending.append(item["guid"])
        _remaining_read_budget(deadline)
        result = {"run_id": info["run_id"], "guid": args.guid, "ok": True,
                  "available": True, "complete": True, "epoch": args.epoch,
                  "tid": args.tid, "requested_at": requested_at,
                  "received_at": dt.datetime.now().astimezone().isoformat(),
                  "sampled_ns": str(max(sampled_times)),
                  "oldest_sampled_ns": str(min(sampled_times)),
                  "sample_span_ms": (max(sampled_times) - min(sampled_times)) / 1_000_000,
                  "elapsed_ms": (time.monotonic() - started) * 1000,
                  "discovery": "native ItemsBySlot; no save-derived item IDs",
                  "data": {"containers": containers, "items": list(items.values())}}
        if args.output:
            capture.atomic_json(args.output, result)
    except (OSError, RuntimeError, ValueError) as error:
        _publish_read_failure(info, args.output, error, guid=args.guid,
                              expected_epoch=args.epoch, expected_tid=args.tid)
        raise
    emit(result)


def _publish_query_batches(info, queries, tid, epoch, output, budget=60, extra=None):
    requested_at = dt.datetime.now().astimezone().isoformat()
    started = time.monotonic()
    deadline = started + budget
    published = {"run_id": info["run_id"], "requested_at": requested_at,
                 "expected_epoch": epoch, "expected_tid": tid,
                 "available": False, "complete": False, "batches": [], "results": []}
    if isinstance(extra, dict):
        published.update(extra)
    for offset in range(0, len(queries), 64):
        group = queries[offset:offset + 64]
        reply = _read_query_group(info, group, tid, epoch, deadline)
        rows = reply["results"]
        published["batches"].append({key: value for key, value in reply.items() if key != "results"})
        for query, row in zip(group, rows):
            published["results"].append({**row, "key": query.get("key"), "inputs": query["inputs"],
                                         "sampled_ns": reply["sampled_ns"], "epoch": reply["epoch"]})
        complete = offset + len(group) == len(queries)
        published.update({"received_at": dt.datetime.now().astimezone().isoformat(),
                          "elapsed_ms": (time.monotonic() - started) * 1000,
                          "available": complete, "complete": complete})
        if output:
            capture.atomic_json(output, published)
    return published


def read_batch(args):
    info = session()
    try:
        catalog = json.loads(args.queries.read_text(encoding="utf-8"))
        queries = catalog.get("queries") if isinstance(catalog, dict) else catalog
        if not isinstance(queries, list) or not queries:
            raise ValueError("Query file must contain a non-empty query list")
        for entry in queries:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not isinstance(entry.get("inputs"), list):
                raise ValueError("Each query requires a name and inputs array")
        published = _publish_query_batches(info, queries, args.tid, args.epoch, args.output)
    except (OSError, RuntimeError, ValueError) as error:
        _publish_read_failure(info, args.output, error, expected_epoch=args.epoch,
                              expected_tid=args.tid)
        raise
    emit(published)


def _newest_save(root=None, profile="famer"):
    saves_root = (root or capture.DEFAULT_ROOT) / "PlayerProfiles" / profile / "Savegames"
    candidates = [path for path in saves_root.glob("**/*.lsv") if path.is_file()]
    if not candidates:
        raise RuntimeError("No local .lsv save was found; pass --save")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def save_party_guids(save, cache=None):
    """Active-party creator UUIDs from one save, decoding nothing else.

    The observer cannot list characters through Osiris, so the save is the only
    source of the party GUIDs. A full validation catalog costs about five
    seconds (world records, item and quest candidates); the party list alone is
    one deserialization and is what the live frame needs before the first party
    record publish.
    """
    cache = cache if cache is not None else {}
    try:
        stat = save.stat()
        key = (str(save), stat.st_mtime_ns, stat.st_size)
    except OSError as error:
        raise RuntimeError(f"Save package is unavailable: {error}") from error
    entry = cache.get("party_guids")
    if entry is not None and entry[0] == key:
        return list(entry[1])
    capture_dir = str(CAPTURE)
    if capture_dir not in sys.path:
        sys.path.insert(0, capture_dir)
    import decoder as state_decoder  # type: ignore[import-not-found]

    decoded = state_decoder.decode_capture(save)
    guids = []
    for record in decoded.get("characters") or []:
        identity = record.get("identity") if isinstance(record, dict) else None
        guid = identity.get("uuid") if isinstance(identity, dict) else None
        if (not isinstance(guid, str) or not 8 <= len(guid) <= 40
                or not all(c in "0123456789abcdefABCDEF-" for c in guid)):
            continue
        if guid not in guids:
            guids.append(guid)
    cache["party_guids"] = (key, list(guids))
    return guids


def _party_queries(catalog):
    """Characters and item quantities from a validation catalog, without quest rows."""
    queries = catalog.get("queries") if isinstance(catalog, dict) else catalog
    if not isinstance(queries, list) or not queries:
        raise ValueError("The catalog has no query list")
    selected = []
    for entry in queries:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key") or ""
        name = entry.get("name")
        if key == "host-character" or (key.startswith("party-character:") and ":quest" not in key):
            selected.append({"key": key, "name": name, "inputs": entry.get("inputs")})
        elif key.startswith("party-item:") and name == "ItemGetAmount":
            selected.append({"key": key, "name": name, "inputs": entry.get("inputs")})
    if not selected:
        raise ValueError("The catalog has no party character or item rows")
    return selected


PARTY_NAME = "party-latest.json"


def save_identity(save):
    """(path, mtime, size): what makes a save package a different save."""
    try:
        stat = Path(save).stat()
    except OSError as error:
        raise RuntimeError(f"Save package is unavailable: {error}") from error
    return (str(save), stat.st_mtime_ns, stat.st_size)


# The equipment slots a saved item record can sit in.  The numbers are the save's
# own: on the four party characters every Slot from 1 to 10 is worn exactly once
# and the item's own category names the body part (1 胸甲, 2 腿甲, 3 主手, 4 副手,
# 5/10 戒指, 6 腰带, 7 靴子, 8 手套, 9 项链).  Slots 15 and up are grid cells inside
# containers and bags, so they are not equipment and are skipped.
GEAR_SLOTS = {1: "胸甲", 2: "腿甲", 3: "主手", 4: "副手", 5: "戒指",
              6: "腰带", 7: "靴子", 8: "手套", 9: "项链", 10: "戒指"}
VALUE_CATALOG = Path(__file__).resolve().parent / "item-values.json"
_GEAR_VALUES: dict = {"key": None, "index": {}}


def _gear_values():
    """Stats id -> name, base value and base armour, reloaded when the file changes."""
    try:
        stamp = VALUE_CATALOG.stat().st_mtime_ns
    except OSError:
        return {}
    if _GEAR_VALUES["key"] == stamp:
        return _GEAR_VALUES["index"]
    try:
        document = json.loads(VALUE_CATALOG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    index = {}
    for row in document.get("items") or []:
        stats_id = row.get("stats_id")
        if not isinstance(stats_id, str) or not stats_id:
            continue
        defense = row.get("defense") if isinstance(row.get("defense"), dict) else {}
        index[stats_id] = {
            "name": row.get("name_zh") or row.get("name_en"),
            "type": row.get("type"),
            "value": row.get("value"),
            "armor": defense.get("armor"),
            "magic_armor": defense.get("magic_armor"),
        }
    _GEAR_VALUES.update({"key": stamp, "index": index})
    return index


def equipped_gear(catalog):
    """What each character has on, from the save's own item records, by GUID.

    The save stores an item's worn slot as `Slot` and reaches its owner through
    the inventory graph, so every character whose inventory the save holds gets
    the same list -- the party, and also merchants and enemies.  The item's own
    level is not in the save and no allowlisted read query returns it (round 14
    finding), so a row says `level_basis: "unreadable"` instead of inventing a
    number.  Armour is the stats row's base value (`armor_basis: "base"`), not
    the per-instance value the engine computes from a curve that is not
    installed.
    """
    candidates = catalog.get("candidates") if isinstance(catalog, dict) else {}
    candidates = candidates if isinstance(candidates, dict) else {}
    rows = candidates.get("world_item_metadata_candidates") or []
    parents = candidates.get("inventory_parent_by_handle") or {}
    handle_guid = {}
    for group in ("party_characters", "non_party_character_candidates_for_death_queries"):
        for row in candidates.get(group) or []:
            if not isinstance(row, dict):
                continue
            handle, guid = row.get("handle"), row.get("guid")
            if handle in (None, "") or not isinstance(guid, str) or not guid:
                continue
            handle_guid.setdefault(str(handle), guid)
    inventory_by_owner: dict = {}
    for inventory, owner in parents.items():
        inventory_by_owner.setdefault(str(owner), []).append(str(inventory))
    items_by_inventory: dict = {}
    for row in rows:
        attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
        parent = attributes.get("Parent")
        if parent in (None, 0, ""):
            continue
        items_by_inventory.setdefault(str(parent), []).append(row)
    values = _gear_values()
    gear = {}
    for handle, guid in handle_guid.items():
        collected = []
        for inventory in inventory_by_owner.get(handle, []):
            for row in items_by_inventory.get(inventory, []):
                attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                slot = attributes.get("Slot")
                if not isinstance(slot, int) or isinstance(slot, bool) or slot not in GEAR_SLOTS:
                    continue
                stats_id = row.get("stats_id") or attributes.get("Stats")
                known = values.get(stats_id) if isinstance(stats_id, str) else None
                known = known if isinstance(known, dict) else {}
                entry = {
                    "guid": row.get("guid"),
                    "slot": slot,
                    "slot_label": GEAR_SLOTS[slot],
                    "slot_placement": "equipment",
                    "stats_id": stats_id if isinstance(stats_id, str) else None,
                    "name": known.get("name"),
                    "type": known.get("type"),
                    "value": known.get("value"),
                    "rarity": attributes.get("ItemType"),
                    "armor": known.get("armor"),
                    "magic_armor": known.get("magic_armor"),
                    "armor_basis": "base",
                    "level_basis": "unreadable",
                }
                collected.append({key: value for key, value in entry.items()
                                  if value is not None and value != ""})
        if collected:
            collected.sort(key=lambda entry: (entry.get("slot", 0), str(entry.get("name") or "")))
            gear[guid] = collected
    return gear


class SaveCatalogLoader:
    """Decode one save package at a time, off the caller's thread when possible.

    `party_catalog` already decodes a save once per identity, but the decode
    itself is not cheap: 4.5 s for a 9.8 MB QuickSave, measured 2026-11-28, and
    the game writes a new autosave about once a minute.  Paying that inside a
    publish round holds the page at the previous snapshot for the length of the
    decode.  So a new save is decoded in a thread and the round keeps publishing
    from the last catalog until the new one lands.

    The first call has nothing to publish from and waits; every later call
    returns immediately, with `fresh` saying whether the answer belongs to this
    save or to the previous one.
    """

    def __init__(self, decode=None):
        self._decode = decode
        self._lock = threading.Lock()
        self._key = None
        self._catalog = None
        self._thread = None
        self._error = None
        self._decode_ms = None

    def state(self) -> dict:
        with self._lock:
            return {"decoding": self._thread is not None,
                    "catalog_save": None if self._key is None else self._key[0],
                    "decode_ms": self._decode_ms,
                    "error": self._error}

    def get(self, save, *, blocking: bool = True):
        """(catalog, fresh); a None catalog means no decode has ever landed."""
        key = save_identity(save)
        while True:
            with self._lock:
                if self._key == key and self._catalog is not None and self._thread is None:
                    return self._catalog, True
                thread = self._thread
                if thread is None:
                    thread = threading.Thread(target=self._work, args=(Path(save), key),
                                              name="save-catalog", daemon=True)
                    self._thread = thread
                    thread.start()
                    self._error = None
                catalog = self._catalog
                error = self._error
            if catalog is not None:
                # Something is always better than nothing to publish from: keep the
                # previous catalog while this save decodes.
                return catalog, False
            if not blocking:
                return None, False
            thread.join()
            with self._lock:
                if self._catalog is not None:
                    continue
                raise RuntimeError(f"save catalog decode failed: {self._error or error}")
            return catalog, False

    def _work(self, save: Path, key) -> None:
        started = time.monotonic()
        catalog = None
        error = None
        try:
            catalog = self._decode(save) if self._decode is not None else party_catalog(save)
        except Exception as failure:  # noqa: BLE001 - the caller reports, this must not die
            error = f"{type(failure).__name__}: {failure}"
        with self._lock:
            if catalog is not None:
                self._key = key
                self._catalog = catalog
                self._decode_ms = round((time.monotonic() - started) * 1000)
                self._error = None
            else:
                self._error = error
            self._thread = None


def catalog_loader(cache):
    """The process-wide loader for this cache dictionary."""
    loader = cache.get("save_catalog_loader")
    if not isinstance(loader, SaveCatalogLoader):
        loader = SaveCatalogLoader()
        cache["save_catalog_loader"] = loader
    return loader


def party_catalog(save, cache=None):
    """Decode a save package once per save identity; reuse it for later publishes."""
    cache = cache if cache is not None else {}
    try:
        stat = save.stat()
        key = (str(save), stat.st_mtime_ns, stat.st_size)
    except OSError as error:
        raise RuntimeError(f"Save package is unavailable: {error}") from error
    entry = cache.get("catalog")
    if entry is not None and entry[0] == key:
        return entry[1]
    import validation_catalog

    catalog = validation_catalog._build_catalog(save)
    cache["catalog"] = (key, catalog)
    return catalog


def publish_party_record(info, catalog, status, *, tid=None, epoch=None,
                         output=None, timeout=60):
    """Publish one party record atomically; only a complete read replaces the file."""
    if not isinstance(status, dict) or status.get("ok") is not True:
        raise RuntimeError("Observer status is unavailable")
    tid = str(tid if tid is not None else status.get("last_event_tid") or "")
    epoch = str(epoch if epoch is not None else status.get("epoch") or "")
    if not tid.isdecimal() or tid == "0" or not epoch.isdecimal():
        raise RuntimeError("Observer has no current event thread or epoch")
    party_guids = {row.get("guid") for row in catalog["candidates"]["party_characters"]}
    host = (status.get("player_snapshot") or {}).get("guid")
    if isinstance(host, str) and host and host not in party_guids:
        raise RuntimeError("The save does not hold the current host character")
    queries = _party_queries(catalog)
    # The equipment comes from the save's own item records, not from a read query:
    # the record already names the worn slot, and the catalogue supplies the base
    # armour.  Putting it in the same document keeps one file for the page.
    gear = equipped_gear(catalog)
    final = Path(output) if output is not None else Path(info["run_dir"]) / PARTY_NAME
    temp = final.with_name(final.name + ".tmp")
    try:
        published = _publish_query_batches(info, queries, tid, epoch, temp, budget=timeout,
                                          extra={"equipped": gear})
        if not (published["available"] and published["complete"]):
            raise RuntimeError("Party record was not complete")
        os.replace(temp, final)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
    results = published["results"]
    candidates = []
    world = ((catalog.get("candidates") or {}).get(
        "non_party_character_candidates_for_death_queries") or [])
    for row in world:
        guid = row.get("guid") if isinstance(row, dict) else None
        if (isinstance(guid, str) and 32 <= len(guid) <= 40 and guid not in party_guids
                and all(c in "0123456789abcdefABCDEF-" for c in guid)):
            candidates.append(guid)
    return {"output": str(final), "characters": len(party_guids), "queries": len(queries),
            "results": len(results),
            "equipped_characters": len(gear),
            "equipped_pieces": sum(len(rows) for rows in gear.values()),
            "valid": sum(1 for row in results if row.get("valid") is True),
            "guids": sorted(guid for guid in party_guids if isinstance(guid, str)),
            "candidates": sorted(set(candidates))[:256],
            "elapsed_ms": round(published.get("elapsed_ms") or 0)}


def party(args, info):
    """Publish one party record (members and items) for the current story.

    Party GUIDs and saved item GUIDs come from the newest local save; the values
    are read from the running observer, so this never writes to the game.
    """
    started = time.monotonic()
    save = (args.save or _newest_save(profile=args.profile)).expanduser().resolve(strict=True)
    if save.suffix.lower() != ".lsv" or not save.is_file():
        raise RuntimeError("--save must point at a .lsv save package")
    catalog = party_catalog(save)
    status = observer_rpc(info, "status")
    if status.get("ok") is not True or status.get("ready") is not True:
        raise RuntimeError(status.get("error", "Observer is not ready"))
    summary = publish_party_record(info, catalog, status, tid=args.tid, epoch=args.epoch,
                                   output=args.output, timeout=args.timeout)
    emit({"event": "party_published", "save": str(save), "output": summary["output"],
          "characters": summary["characters"], "queries": summary["queries"],
          "results": summary["results"], "valid": summary["valid"], "available": True,
          "elapsed_ms": round((time.monotonic() - started) * 1000)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("launch")
    start.add_argument("--app", type=Path, default=capture.DEFAULT_APP)
    start.add_argument("--source-root", type=Path, default=capture.DEFAULT_ROOT)
    start.add_argument("--profile", default="famer", help="Original profile to back up, not the test profile")
    start.add_argument("--timeout", type=capture.positive, default=120)
    start.add_argument("--copy-session", type=Path, help="Copy a previous local test home; never modify it")
    sub.add_parser("status")
    sub.add_parser("activate")
    keys = sub.add_parser("key")
    keys.add_argument("keycode", type=int, choices=[36, 53, 123, 124, 125, 126])
    seed = sub.add_parser("seed-save")
    seed.add_argument("profile")
    seed.add_argument("capture", type=Path)
    arithmetic = sub.add_parser("sum")
    arithmetic.add_argument("a", type=int)
    arithmetic.add_argument("b", type=int)
    arithmetic.add_argument("--tid", required=True)
    arithmetic.add_argument("--epoch", required=True)
    arithmetic.add_argument("--request-id", default=None)
    player = sub.add_parser("player-sample")
    player.add_argument("--tid", required=True)
    player.add_argument("--epoch", required=True)
    player.add_argument("--request-id", default=None)
    batch = sub.add_parser("read-batch")
    batch.add_argument("queries", type=Path)
    batch.add_argument("--tid", required=True)
    batch.add_argument("--epoch", required=True)
    batch.add_argument("--output", type=Path)
    character = sub.add_parser("character")
    character.add_argument("guid")
    character.add_argument("--tid", required=True)
    character.add_argument("--epoch", required=True)
    character.add_argument("--output", type=Path)
    inventory = sub.add_parser("inventory")
    inventory.add_argument("guid")
    inventory.add_argument("--tid", required=True)
    inventory.add_argument("--epoch", required=True)
    inventory.add_argument("--output", type=Path)
    monitor = sub.add_parser("monitor-start")
    monitor.add_argument("--tid", required=True)
    monitor.add_argument("--epoch", required=True)
    monitor.add_argument("--interval-ms", type=int, default=250)
    monitor.add_argument("--follow-reloads", action="store_true")
    sub.add_parser("monitor-stop")
    rebind_parser = sub.add_parser("rebind")
    rebind_parser.add_argument("--timeout", type=capture.positive, default=30)
    party_parser = sub.add_parser("party")
    party_parser.add_argument("--save", type=Path, default=None,
                              help="Save package holding the party GUIDs; default: the newest local save")
    party_parser.add_argument("--profile", default="famer")
    party_parser.add_argument("--tid", default=None)
    party_parser.add_argument("--epoch", default=None)
    party_parser.add_argument("--output", type=Path, default=None)
    party_parser.add_argument("--timeout", type=capture.positive, default=60)
    watch = sub.add_parser("watch")
    watch.add_argument("--duration", type=capture.positive, default=60)
    watch.add_argument("--interval", type=capture.positive, default=0.25)
    watch.add_argument("--output", type=Path)
    watch.add_argument("--history", type=Path)
    sub.add_parser("stop")
    args = parser.parse_args()
    if args.command == "launch":
        launch(args)
    elif args.command == "seed-save":
        seed_save(args)
    elif args.command == "watch":
        watch_state(args)
    elif args.command == "inventory":
        read_inventory(args)
    elif args.command == "read-batch":
        read_batch(args)
    else:
        info = session()
        if args.command == "status":
            emit({"session": info, "observer": observer_rpc(info, "status"), "ui": ui_rpc(info, "status")})
        elif args.command == "activate":
            capture.activate_game()
            emit({"ok": True})
        elif args.command == "key":
            emit(ui_rpc(info, "key", keycode=args.keycode))
        elif args.command == "sum":
            emit(observer_rpc(info, "integer_sum", a=args.a, b=args.b,
                              expected_tid=args.tid, expected_epoch=args.epoch,
                              request_id=args.request_id or uuid.uuid4().hex))
        elif args.command == "player-sample":
            emit(observer_rpc(info, "player_sample", expected_tid=args.tid,
                              expected_epoch=args.epoch, request_id=args.request_id or uuid.uuid4().hex))
        elif args.command == "character":
            read_object(args, info, "character_view")
        elif args.command == "monitor-start":
            emit(observer_rpc(info, "monitor_start", expected_tid=args.tid,
                              expected_epoch=args.epoch, interval_ms=args.interval_ms,
                              follow_reloads=args.follow_reloads))
        elif args.command == "monitor-stop":
            emit(observer_rpc(info, "monitor_stop"))
        elif args.command == "rebind":
            rebind(args, info)
        elif args.command == "party":
            party(args, info)
        elif args.command == "stop":
            emit(observer_rpc(info, "stop"))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        emit({"ok": False, "error": str(error)})
        raise SystemExit(1)
