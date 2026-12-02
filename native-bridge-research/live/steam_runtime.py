"""Read-only observer setup for a game process launched by Steam."""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
import uuid

import controller
from controller import observer_rpc


_WAIT_SLICE = 0.25
_STATUS_INTERVAL = 1.0
_MAX_EVENT_LINE = 64 * 1024
_MAX_EVENT_CHUNK = 256 * 1024
_MAX_NESTING = 64

# Party record publishing: one attempt after the monitor starts, then every
# interval_seconds while the story stays queryable.
_PARTY_CONFIG_NAME = Path("state/party-publish.json")
_PARTY_DEFAULT_INTERVAL = 300
_PARTY_MIN_INTERVAL = 60
_PARTY_MAX_INTERVAL = 3600
_PARTY_EVENT_WINDOW_NS = 30_000_000_000
_PARTY_SKIP_DELAY = 15.0
_PARTY_RETRY_BASE = 15.0
_PARTY_RETRY_MAX = 60.0
_PARTY_POLL_SLICE = 1.0
_PARTY_CONFIG_POLL = 30.0
_PARTY_LOG_INTERVAL = 300.0
_PARTY_CONFIG_REPORTED: dict[str, tuple[str, float]] = {}

# The live party frame can only show the party the observer has been told about:
# Osiris cannot list characters, so the party GUIDs come from the newest save.
# The scheduled party record publish above decodes the whole save and reads
# ~2,400 queries before it says a word, which leaves the page with the selected
# character alone for minutes after a launch. The seed below sends the party
# GUIDs on their own: one deserialization, one RPC, no engine reads.
_PARTY_SEED_NAME = Path("state/party-watch-seed.json")
_PARTY_SEED_CAP = 8          # the observer keeps at most eight watched GUIDs
_PARTY_SEED_POLL = 10.0
_PARTY_SEED_FIRST_DELAY = 0.0
_PARTY_SEED_RETRY = 3.0


def _log(info: dict, message: str) -> None:
    run_id = info.get("run_id", "unknown")
    print(f"[steam-live:{run_id}] {message}", file=sys.stderr, flush=True)


def _decimal(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            pass
    return None


def _small_int(value, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def _finite_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


class _EventEvidence:
    """Incrementally pair native records and retain only the latest safe event."""

    def __init__(self) -> None:
        self._event_stacks: dict[int, list[dict]] = {}
        self._lifecycle_stacks: dict[int, list[tuple[str, int]]] = {}
        self._lifecycle_serial = 0
        self._lifecycle_epoch: int | None = None
        self._dropped: int | None = None
        self._cycle_serial = 0
        self.latest_cycle: tuple[int, int, int] | None = None

    def reset(self) -> None:
        self._event_stacks.clear()
        self._lifecycle_stacks.clear()
        self._lifecycle_serial = 0
        self._lifecycle_epoch = None
        self._dropped = None
        self.latest_cycle = None

    def _break_chain(self) -> None:
        self.reset()

    def feed(self, row: dict) -> None:
        kind = row.get("kind")
        if kind not in ("event_enter", "event_exit", "lifecycle_enter", "lifecycle_exit"):
            return

        dropped = _decimal(row.get("dropped"))
        if dropped is not None:
            if self._dropped is not None and dropped > self._dropped:
                self._break_chain()
            self._dropped = dropped

        tid = _decimal(row.get("tid"))
        epoch = _decimal(row.get("epoch"))
        depth = _small_int(row.get("depth"), minimum=1)
        if tid is None or tid == 0 or epoch is None or depth is None:
            self._break_chain()
            return

        if kind.startswith("lifecycle_"):
            function = row.get("function")
            if not isinstance(function, str) or not function:
                self._break_chain()
                return
            key = (function, depth)
            stack = self._lifecycle_stacks.setdefault(tid, [])
            if kind == "lifecycle_enter":
                if len(stack) >= _MAX_NESTING:
                    self._break_chain()
                    return
                stack.append(key)
                return
            if not stack or stack[-1] != key:
                self._break_chain()
                return
            stack.pop()
            self._lifecycle_serial += 1
            self._lifecycle_epoch = epoch
            return

        event_id = _small_int(row.get("event_id"))
        if event_id is None:
            self._break_chain()
            return
        stack = self._event_stacks.setdefault(tid, [])
        if kind == "event_enter":
            if len(stack) >= _MAX_NESTING:
                self._break_chain()
                return
            stack.append({
                "event_id": event_id,
                "depth": depth,
                "outer": not stack,
                "lifecycle_serial": self._lifecycle_serial,
            })
            return

        if not stack or stack[-1]["event_id"] != event_id or stack[-1]["depth"] != depth:
            self._break_chain()
            return
        frame = stack.pop()
        active_lifecycles = _small_int(row.get("active_lifecycles"))
        if (frame["outer"] and active_lifecycles == 0
                and self._lifecycle_serial > 0
                and self._lifecycle_epoch == epoch
                and self._lifecycle_serial >= frame["lifecycle_serial"]):
            self._cycle_serial += 1
            self.latest_cycle = (tid, epoch, self._cycle_serial)


class _EventStream:
    """Bounded JSONL reader that leaves an unfinished last line for later."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.partial = bytearray()
        self.identity: tuple[int, int] | None = None

    def read_available(self) -> tuple[list[dict], bool]:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return [], False
        identity = (stat.st_dev, stat.st_ino)
        reset = False
        if identity != self.identity or stat.st_size < self.offset:
            reset = self.identity is not None
            self.identity = identity
            self.offset = 0
            self.partial.clear()
        try:
            with self.path.open("rb") as source:
                source.seek(self.offset)
                chunk = source.read(_MAX_EVENT_CHUNK)
                self.offset += len(chunk)
        except FileNotFoundError:
            return [], reset
        if not chunk:
            return [], reset

        data = self.partial + chunk
        lines = data.split(b"\n")
        self.partial = bytearray(lines.pop())
        if len(self.partial) > _MAX_EVENT_LINE:
            self.partial.clear()
            return [], True

        rows: list[dict] = []
        invalid = False
        for line in lines:
            if not line:
                continue
            if len(line) > _MAX_EVENT_LINE:
                reset = True
                invalid = True
                continue
            try:
                row = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                reset = True
                invalid = True
                continue
            if isinstance(row, dict):
                rows.append(row)
            else:
                reset = True
                invalid = True
        return ([] if invalid else rows), reset


class _Wakeup:
    """Use kqueue for log changes and child exit, with timed polling as fallback."""

    def __init__(self, process: subprocess.Popen, event_path: Path, info: dict) -> None:
        self.queue = None
        self._watch_fd: int | None = None
        self._watch_path: Path | None = None
        self._watch_identity: tuple[int, int] | None = None
        self._event_path = event_path
        self._info = info
        self._reported_failure = False
        if not hasattr(select, "kqueue"):
            return
        try:
            self.queue = select.kqueue()
            self.queue.control([select.kevent(
                process.pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                fflags=select.KQ_NOTE_EXIT,
            )], 0, 0)
            self._refresh_file_watch()
        except (AttributeError, OSError, ValueError) as error:
            self._disable(error)

    def _replace_watch(self, path: Path, identity: tuple[int, int]) -> None:
        if (self.queue is None
                or (path == self._watch_path and identity == self._watch_identity)):
            return
        self._close_watch()
        descriptor: int | None = None
        try:
            flags = getattr(os, "O_EVTONLY", os.O_RDONLY) | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(path, flags)
            event_flags = select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR
            notes = 0
            for name in ("KQ_NOTE_WRITE", "KQ_NOTE_EXTEND", "KQ_NOTE_RENAME", "KQ_NOTE_DELETE"):
                notes |= getattr(select, name, 0)
            self.queue.control([select.kevent(
                descriptor,
                filter=select.KQ_FILTER_VNODE,
                flags=event_flags,
                fflags=notes,
            )], 0, 0)
            self._watch_fd = descriptor
            self._watch_path = path
            self._watch_identity = identity
            descriptor = None
        except (AttributeError, OSError, ValueError):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            self._close_watch()
            raise

    def _refresh_file_watch(self) -> None:
        try:
            stat = self._event_path.stat()
            path = self._event_path
        except FileNotFoundError:
            path = self._event_path.parent
            stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        if path != self._watch_path or identity != self._watch_identity:
            self._replace_watch(path, identity)

    def _close_watch(self) -> None:
        if self._watch_fd is not None:
            if self.queue is not None:
                try:
                    self.queue.control([select.kevent(
                        self._watch_fd, filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_DELETE,
                    )], 0, 0)
                except (AttributeError, OSError, ValueError):
                    pass
            try:
                os.close(self._watch_fd)
            except OSError:
                pass
        self._watch_fd = None
        self._watch_path = None
        self._watch_identity = None

    def _disable(self, error: Exception) -> None:
        if not self._reported_failure:
            _log(self._info, f"kqueue notification setup failed ({error}); continuing with bounded polling while leaving the game running")
            self._reported_failure = True
        self._close_watch()
        if self.queue is not None:
            self.queue.close()
            self.queue = None

    def wait(self, timeout: float) -> None:
        if self.queue is None:
            time.sleep(timeout)
            return
        try:
            self.queue.control(None, 16, timeout)
            self._refresh_file_watch()
        except (AttributeError, OSError, ValueError) as error:
            self._disable(error)

    def close(self) -> None:
        self._close_watch()
        if self.queue is not None:
            self.queue.close()
            self.queue = None


def _status_pid_matches(status: dict, pid: int) -> bool:
    value = status.get("pid")
    return (isinstance(value, int) and not isinstance(value, bool) and value == pid)


def _status_ready(status: dict, pid: int) -> bool:
    return (_status_pid_matches(status, pid) and status.get("ok") is True
            and status.get("ready") is True and status.get("log_ready") is True)


def _status_matches(status: dict, pid: int, tid: int, epoch: int) -> bool:
    return (_status_ready(status, pid)
            and _decimal(status.get("epoch")) == epoch
            and _small_int(status.get("active_lifecycles")) == 0
            and status.get("pending") is False)


def _usable_player_sample(row: dict, tid: int, epoch: int) -> bool:
    native = row.get("native_result")
    if not isinstance(native, dict):
        return False
    host = native.get("host")
    vitality = native.get("vitality")
    return (_decimal(row.get("tid")) == tid and _decimal(row.get("epoch")) == epoch
            and row.get("status") == "Ok"
            and isinstance(row.get("guid"), str) and bool(row["guid"])
            and _finite_number(row.get("vitality_pct"))
            and isinstance(host, dict) and host.get("handled") is True and host.get("valid") is True
            and isinstance(vitality, dict) and vitality.get("handled") is True
            and vitality.get("valid") is True)


def _usable_manual_snapshot(status: dict, tid: int, epoch: int) -> bool:
    snapshot = status.get("player_snapshot")
    if not isinstance(snapshot, dict):
        return False
    return (_decimal(snapshot.get("tid")) == tid and _decimal(snapshot.get("epoch")) == epoch
            and snapshot.get("available") is True and snapshot.get("mode") == "manual"
            and snapshot.get("status") == "Ok"
            and isinstance(snapshot.get("guid"), str) and bool(snapshot["guid"])
            and _finite_number(snapshot.get("vitality_pct")))


def _monitor_matches(status: dict, tid: int, epoch: int) -> bool:
    monitor = status.get("monitor")
    return (_decimal(status.get("epoch")) == epoch and isinstance(monitor, dict)
            and monitor.get("enabled") is True and _decimal(monitor.get("tid")) == tid
            and monitor.get("interval_ms") == 250 and monitor.get("follow_reloads") is True)


def _wait_for_exit(process: subprocess.Popen) -> int:
    return int(process.wait())


def _party_config_path() -> Path:
    return controller.PROJECT / _PARTY_CONFIG_NAME


def _log_config_problem(info: dict, path, message: str) -> None:
    key = str(path)
    now = time.monotonic()
    previous = _PARTY_CONFIG_REPORTED.get(key)
    if previous is not None and previous[0] == message and now - previous[1] < _PARTY_LOG_INTERVAL:
        return
    _PARTY_CONFIG_REPORTED[key] = (message, now)
    _log(info, message)


def _party_config(path, info: dict | None = None) -> dict:
    config = {"enabled": True, "interval_seconds": _PARTY_DEFAULT_INTERVAL, "profile": "famer"}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return config
    except (OSError, ValueError) as error:
        if info is not None:
            _log_config_problem(info, path, f"party publish config is unreadable ({error}); using defaults")
        return config
    if not isinstance(raw, dict):
        if info is not None:
            _log_config_problem(info, path, "party publish config must be a JSON object; using defaults")
        return config
    if isinstance(raw.get("enabled"), bool):
        config["enabled"] = raw["enabled"]
    profile = raw.get("profile")
    if (isinstance(profile, str) and profile and profile.isprintable()
            and "/" not in profile and profile not in (".", "..")):
        config["profile"] = profile
    interval = raw.get("interval_seconds")
    if isinstance(interval, int) and not isinstance(interval, bool) and interval > 0:
        config["interval_seconds"] = max(_PARTY_MIN_INTERVAL, min(interval, _PARTY_MAX_INTERVAL))
    return config


def _party_ready(status) -> tuple[bool, str]:
    """Publish only while a loaded story is dispatching Events we can read on."""
    if not isinstance(status, dict) or status.get("ok") is not True:
        return False, "observer status is unavailable"
    if status.get("ready") is not True:
        return False, "observer is not ready"
    monitor = status.get("monitor")
    if not isinstance(monitor, dict) or monitor.get("enabled") is not True:
        return False, "player monitor is not running"
    if _small_int(status.get("active_lifecycles")) != 0:
        return False, "a lifecycle is active"
    if status.get("pending") is not False:
        return False, "another read is pending"
    clock = _decimal(status.get("clock_ns"))
    last = _decimal(status.get("last_event_ns"))
    if clock is None or last is None or clock < last or clock - last > _PARTY_EVENT_WINDOW_NS:
        return False, "no recent story event"
    snapshot = status.get("player_snapshot")
    if not isinstance(snapshot, dict) or snapshot.get("available") is not True:
        return False, "no player snapshot for the current epoch"
    return True, ""


def _party_seed_path() -> Path:
    return Path(__file__).resolve().parents[1] / _PARTY_SEED_NAME


def _log_quiet(info: dict, message: str) -> None:
    """Log from the seed thread without ever taking the session down."""
    try:
        _log(info, message)
    except Exception:  # a closed stderr is not worth an exception in a helper thread
        pass


def _valid_party_guid(value) -> bool:
    return (isinstance(value, str) and 8 <= len(value) <= 40
            and all(c in "0123456789abcdefABCDEF-" for c in value))


def _read_seed_hint(path) -> list[str]:
    """The party the previous session last seeded, as a hint before the save is read."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    guids = raw.get("guids") if isinstance(raw, dict) else None
    if not isinstance(guids, list):
        return []
    seen: set[str] = set()
    result = []
    for value in guids:
        if _valid_party_guid(value) and value not in seen:
            seen.add(value)
            result.append(value)
    return result[:_PARTY_SEED_CAP]


def _write_seed_hint(path, guids: list[str], *, save=None, epoch=None) -> None:
    payload = {"recorded_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
               "save": str(save) if save is not None else None,
               "epoch": epoch, "guids": list(guids)}
    path = Path(path)
    temp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass


def _send_party_watch(info: dict, guids: list[str], timeout: float = 2.0) -> str | None:
    """Watch the given party GUIDs; the nearby candidate pool is left untouched.

    The observer treats a missing "candidates" field as "keep the pool", so
    seeding the party never pushes the distance probes out of the pool and never
    rewinds its rolling cursor.
    """
    reply = observer_rpc(info, "party_watch", guids=guids, timeout=timeout)
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        error = reply.get("error") if isinstance(reply, dict) else "invalid reply"
        return str(error)
    return None


def _seed_party_watch_loop(process, info: dict, stop: threading.Event) -> None:
    """Keep the observer's watched party in step with the newest local save.

    Runs beside the party record publisher and only ever sends GUIDs. It
    re-seeds on a new story (epoch change, so a loaded save returns at once) and
    on a changed save (so a swapped or newly joined companion returns within one
    poll); a save whose party does not hold the current host is left alone, the
    same refusal the party record publish makes.
    """
    cache: dict = {}
    hint_path = _party_seed_path()
    hint = _read_seed_hint(hint_path)
    hint_sent = False
    seeded: tuple | None = None
    refused: tuple | None = None
    wait = _PARTY_SEED_FIRST_DELAY
    config = _party_config(_party_config_path(), info)
    config_at = time.monotonic()
    while not stop.is_set():
        if wait:
            if stop.wait(wait):
                return
        wait = _PARTY_SEED_POLL
        if process.poll() is not None:
            return
        if time.monotonic() - config_at >= _PARTY_CONFIG_POLL:
            config = _party_config(_party_config_path(), info)
            config_at = time.monotonic()
        if not config["enabled"]:
            # state/party-publish.json is the one switch for reading the save on a
            # schedule; the one-off seed follows it rather than surprising anyone.
            if refused != ("disabled",):
                refused = ("disabled",)
                _log_quiet(info, "party watch seed is off (party record publishing is disabled)")
            continue
        try:
            status = observer_rpc(info, "status", timeout=2)
        except Exception:
            continue
        if not isinstance(status, dict) or status.get("ok") is not True:
            continue
        snapshot = status.get("player_snapshot")
        host = snapshot.get("guid") if isinstance(snapshot, dict) else None
        if not _valid_party_guid(host):
            continue                      # no monitored host yet; nothing to match
        epoch = status.get("epoch")
        if not hint_sent and hint and host in hint:
            try:
                error = _send_party_watch(info, hint)
            except Exception as error:  # transport problems are retried
                _log_quiet(info, f"party watch hint failed ({error})")
            else:
                hint_sent = True
                if error is None:
                    _log_quiet(info, f"party watch seeded from the previous session: "
                                     f"{len(hint)} characters (epoch {epoch})")
                else:
                    _log_quiet(info, f"party watch hint was not accepted ({error})")
        try:
            save = controller._newest_save(profile=config["profile"])
            stat = save.stat()
            identity = (str(save), stat.st_mtime_ns, stat.st_size, str(epoch))
        except (OSError, RuntimeError, ValueError) as error:
            key = ("save", str(error))
            if refused != key:
                refused = key
                _log_quiet(info, f"party watch seed skipped: {error}")
            continue
        if seeded == identity:
            continue
        try:
            guids = controller.save_party_guids(save, cache)
        except Exception as error:
            key = ("decode", str(save), str(error))
            if refused != key:
                refused = key
                _log_quiet(info, f"party watch seed could not read {save.name} ({error})")
            wait = _PARTY_SEED_RETRY
            continue
        if host not in guids:
            key = ("host", identity)
            if refused != key:
                refused = key
                _log_quiet(info, f"party watch seed skipped: {save.name} does not hold the current host; "
                                 "leaving the watched party as it is")
            continue
        try:
            error = _send_party_watch(info, guids[:_PARTY_SEED_CAP])
        except Exception as error:
            _log_quiet(info, f"party watch seed failed ({error})")
            wait = _PARTY_SEED_RETRY
            continue
        if error is not None:
            key = ("rpc", identity, error)
            if refused != key:
                refused = key
                _log_quiet(info, f"party watch seed was not accepted ({error})")
            continue
        seeded = identity
        hint_sent = True
        _write_seed_hint(hint_path, guids[:_PARTY_SEED_CAP], save=save, epoch=epoch)
        _log_quiet(info, f"party watch seeded: {len(guids[:_PARTY_SEED_CAP])} characters from "
                         f"{save.name} (epoch {epoch})")


def _publish_party_loop(process, info: dict, wakeup, config_path) -> int:
    """Publish the party record on a schedule until the game exits."""
    cache: dict = {}
    next_at = time.monotonic()
    failures = 0
    last_wait_log: tuple[str, float] | None = None
    config = _party_config(config_path, info)
    config_at = time.monotonic()

    def note_wait(reason: str) -> None:
        nonlocal last_wait_log
        now = time.monotonic()
        if last_wait_log is not None and last_wait_log[0] == reason and now - last_wait_log[1] < _PARTY_LOG_INTERVAL:
            return
        last_wait_log = (reason, now)
        _log(info, f"party publish deferred: {reason}")

    while process.poll() is None:
        now = time.monotonic()
        if now - config_at >= _PARTY_CONFIG_POLL:
            config = _party_config(config_path, info)
            config_at = now
        if now < next_at:
            wakeup.wait(max(0.05, min(_PARTY_POLL_SLICE, next_at - now)))
            continue
        if not config["enabled"]:
            next_at = time.monotonic() + _PARTY_SKIP_DELAY
            continue
        try:
            status = observer_rpc(info, "status", timeout=2)
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            note_wait(f"observer status failed ({error})")
            next_at = time.monotonic() + _PARTY_SKIP_DELAY
            continue
        ready, reason = _party_ready(status)
        if not ready:
            note_wait(reason)
            next_at = time.monotonic() + _PARTY_SKIP_DELAY
            continue
        try:
            save = controller._newest_save(profile=config["profile"])
            catalog = controller.party_catalog(save, cache)
            summary = controller.publish_party_record(
                info, catalog, status, timeout=min(60.0, max(30.0, config["interval_seconds"] / 2)))
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            failures += 1
            delay = min(float(config["interval_seconds"]), _PARTY_RETRY_MAX,
                        _PARTY_RETRY_BASE * 2 ** min(failures - 1, 3))
            note_wait(f"publish failed ({error}); retrying in {delay:.0f} s")
            next_at = time.monotonic() + delay
            continue
        failures = 0
        last_wait_log = None
        try:
            reply = observer_rpc(info, "party_watch", guids=summary.get("guids") or [],
                                 candidates=summary.get("candidates") or [], timeout=2)
            if not (isinstance(reply, dict) and reply.get("ok") is True):
                error = reply.get("error") if isinstance(reply, dict) else "invalid reply"
                _log(info, f"party watch was not accepted ({error}); the live frame relies on seen characters")
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            _log(info, f"party watch failed ({error}); the live frame relies on seen characters")
        _log(info, f"party record published from {save.name}: {summary['characters']} characters, "
                   f"{summary['results']} rows ({summary['valid']} valid) in "
                   f"{summary['elapsed_ms']} ms; next in {config['interval_seconds']} s")
        next_at = time.monotonic() + config["interval_seconds"]
    return int(process.wait())


def _serve_party(process, info: dict, wakeup) -> int:
    stop = threading.Event()
    seed = threading.Thread(target=_seed_party_watch_loop, args=(process, info, stop),
                            name="dos2-party-watch-seed", daemon=True)
    try:
        seed.start()
        return _publish_party_loop(process, info, wakeup, _party_config_path())
    finally:
        stop.set()
        wakeup.close()


def _monitor_game(process: subprocess.Popen, info: dict, on_ready=None) -> int:
    event_path = Path(info["events"])
    run_dir = Path(info["run_dir"]).resolve()
    if event_path.resolve().parent != run_dir:
        raise ValueError("native event log is outside this run directory")

    stream = _EventStream(event_path)
    evidence = _EventEvidence()
    wakeup = _Wakeup(process, event_path, info)
    warnings: set[str] = set()

    def warn_once(key: str, message: str) -> None:
        if key not in warnings:
            warnings.add(key)
            _log(info, message)

    def ready() -> None:
        if on_ready is not None:
            try:
                on_ready()
            except Exception as error:  # the game must never depend on helpers such as the viewer
                warn_once(f"on-ready:{error}", f"post-monitor helper failed ({error}); the game keeps running")

    sample_request: dict | None = None
    sample_result: dict | None = None
    sample_identity: tuple[int, int] | None = None
    latest_status: dict | None = None
    last_attempt_cycle = 0
    sample_failures = 0
    next_sample_at = 0.0
    next_status_at = 0.0
    next_monitor_at = 0.0
    monitor_attempts = 0

    try:
        if process.poll() is not None:
            return int(process.wait())
        while process.poll() is None:
            now = time.monotonic()
            rows, reset = stream.read_available()
            if reset:
                evidence.reset()
                warn_once("event-log-reset", "native event log was truncated, replaced, or contained an invalid/oversized line; waiting for a fresh lifecycle and event")
            for row in rows:
                evidence.feed(row)
                if row.get("kind") == "player_sample_result" and sample_request is not None:
                    if row.get("request_id") != sample_request["request_id"]:
                        continue
                    expected_tid, expected_epoch = sample_request["identity"]
                    if (_decimal(row.get("tid")) != expected_tid
                            or _decimal(row.get("epoch")) != expected_epoch):
                        _log(info, "manual player sample returned a stale or mismatched TID/epoch; it will not enable monitoring")
                        sample_request = None
                        sample_result = None
                        sample_identity = None
                        sample_failures += 1
                        next_sample_at = now + min(60.0, 5.0 * (2 ** min(sample_failures - 1, 4)))
                        continue
                    sample_result = row
                    sample_request = None
                    next_status_at = min(next_status_at, now)

            if process.poll() is not None:
                break

            if now >= next_status_at:
                try:
                    status = observer_rpc(info, "status", timeout=2)
                    next_status_at = time.monotonic() + _STATUS_INTERVAL
                    if not isinstance(status, dict):
                        raise RuntimeError("observer status is not a JSON object")
                    if not _status_pid_matches(status, process.pid):
                        latest_status = None
                        warn_once("wrong-pid", f"observer status PID does not match this game process ({process.pid}); refusing setup against the stale socket")
                    else:
                        latest_status = status
                        if not _status_ready(status, process.pid):
                            warn_once("not-ready", "waiting for matching native control and event-log readiness")
                        else:
                            warnings.discard("not-ready")
                except (OSError, RuntimeError, ValueError, TimeoutError) as error:
                    latest_status = None
                    next_status_at = time.monotonic() + _STATUS_INTERVAL
                    warn_once(f"status:{error}", f"observer status is not ready ({error}); keeping the game running and retrying")

            if process.poll() is not None:
                break

            candidate = evidence.latest_cycle
            status = latest_status
            if status is not None:
                current_epoch = _decimal(status.get("epoch"))
                if (sample_request is not None and current_epoch is not None
                        and current_epoch != sample_request["identity"][1]):
                    _log(info, "pending manual sample was cancelled by a lifecycle change; waiting for the next completed outer event")
                    sample_request = None
                    sample_failures = 0
                    next_sample_at = 0.0
                elif (sample_request is not None and current_epoch == sample_request["identity"][1]
                      and status.get("pending") is False
                      and time.monotonic() - sample_request["started_at"] >= 5.0 + _STATUS_INTERVAL):
                    _log(info, "manual sample produced no matching result after its pending request cleared; waiting for a newer outer event")
                    sample_request = None
                    sample_failures += 1
                    if evidence.latest_cycle is not None:
                        last_attempt_cycle = max(last_attempt_cycle, evidence.latest_cycle[2])
                    next_sample_at = time.monotonic() + min(60.0, 5.0 * (2 ** min(sample_failures - 1, 4)))
                if sample_identity is not None and current_epoch is not None and current_epoch != sample_identity[1]:
                    sample_result = None
                    sample_identity = None
                    sample_failures = 0
                    monitor_attempts = 0
                    next_sample_at = 0.0
                    next_monitor_at = 0.0

                monitor = status.get("monitor")
                if isinstance(monitor, dict) and monitor.get("enabled") is True:
                    identity = sample_identity
                    if identity is not None and _monitor_matches(status, *identity):
                        _log(info, f"native observer monitor is active for TID {identity[0]} epoch {identity[1]}")
                        ready()
                        return _serve_party(process, info, wakeup)
                    warn_once("unexpected-monitor", "native monitor is already enabled with a different or unverified TID/epoch; leaving it untouched and tracking game exit")
                    ready()
                    return _serve_party(process, info, wakeup)

                if (candidate is not None and _status_matches(status, process.pid, candidate[0], candidate[1])
                        and sample_request is None and sample_result is None
                        and sample_identity is None and candidate[2] > last_attempt_cycle
                        and now >= next_sample_at):
                    tid, epoch, cycle = candidate
                    request_id = uuid.uuid4().hex
                    last_attempt_cycle = cycle
                    sample_request = {"request_id": request_id, "identity": (tid, epoch),
                                      "started_at": now}
                    try:
                        reply = observer_rpc(
                            info, "player_sample", timeout=5,
                            expected_tid=str(tid), expected_epoch=str(epoch),
                            request_id=request_id, timeout_ms=5000,
                        )
                        if (not isinstance(reply, dict) or reply.get("ok") is not True
                                or reply.get("accepted") is not True
                                or reply.get("request_id") != request_id):
                            error = reply.get("error", "observer did not accept the matching sample") if isinstance(reply, dict) else "invalid player_sample reply"
                            _log(info, f"manual player sample was not accepted ({error}); monitoring remains off")
                            sample_request = None
                            sample_failures += 1
                            next_sample_at = time.monotonic() + min(60.0, 5.0 * (2 ** min(sample_failures - 1, 4)))
                        else:
                            sample_request["started_at"] = time.monotonic()
                    except (OSError, RuntimeError, ValueError, TimeoutError) as error:
                        _log(info, f"manual player sample request failed ({error}); keeping the game running and awaiting its result or a later lifecycle")
                        # A transport failure may follow native admission. Keep its unique ID
                        # outstanding so the same getter is not submitted repeatedly.

                if (sample_result is not None and sample_identity is None):
                    tid = _decimal(sample_result.get("tid"))
                    epoch = _decimal(sample_result.get("epoch"))
                    if tid is not None and epoch is not None:
                        if _usable_player_sample(sample_result, tid, epoch):
                            sample_identity = (tid, epoch)
                            sample_failures = 0
                            next_monitor_at = 0.0
                        else:
                            _log(info, f"manual player sample failed with status {sample_result.get('status', 'unknown')}; monitoring remains off")
                            sample_result = None
                            sample_failures += 1
                            next_sample_at = time.monotonic() + min(60.0, 5.0 * (2 ** min(sample_failures - 1, 4)))

                if sample_identity is not None:
                    tid, epoch = sample_identity
                    if (_status_matches(status, process.pid, tid, epoch)
                            and _usable_manual_snapshot(status, tid, epoch)
                            and time.monotonic() >= next_monitor_at):
                        try:
                            reply = observer_rpc(
                                info, "monitor_start", timeout=5,
                                expected_tid=str(tid), expected_epoch=str(epoch),
                                follow_reloads=True, interval_ms=250,
                            )
                            if (isinstance(reply, dict) and reply.get("ok") is True
                                    and reply.get("monitoring") is True
                                    and _decimal(reply.get("tid")) == tid
                                    and _decimal(reply.get("epoch")) == epoch
                                    and reply.get("interval_ms") == 250
                                    and reply.get("follow_reloads") is True):
                                _log(info, f"native observer monitor started for TID {tid} epoch {epoch}; follow_reloads=true interval_ms=250")
                                ready()
                                return _serve_party(process, info, wakeup)
                            error = reply.get("error", "observer did not confirm the requested monitor") if isinstance(reply, dict) else "invalid monitor_start reply"
                            _log(info, f"monitor activation failed ({error}); leaving the game running and waiting for a valid observer state")
                            monitor_attempts += 1
                            next_monitor_at = time.monotonic() + min(30.0, 2.0 * (2 ** min(monitor_attempts - 1, 3)))
                        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
                            _log(info, f"monitor activation RPC failed ({error}); checking native status before any retry")
                            monitor_attempts += 1
                            next_monitor_at = time.monotonic() + min(30.0, 2.0 * (2 ** min(monitor_attempts - 1, 3)))

            if process.poll() is not None:
                break
            delay = max(0.01, min(_WAIT_SLICE, next_status_at - time.monotonic()))
            wakeup.wait(delay)

        exit_code = int(process.wait())
        _log(info, f"game process exited with code {exit_code} before observer monitoring became active")
        return exit_code
    finally:
        wakeup.close()


def monitor_game(process: subprocess.Popen, info: dict, on_ready=None) -> int:
    """Prime the read-only observer, then return this owned game's exit code."""
    try:
        return _monitor_game(process, info, on_ready)
    except Exception as error:
        _log(info, f"observer setup failed ({error}); the game will not be stopped, and its process will still be tracked")
        return _wait_for_exit(process)
