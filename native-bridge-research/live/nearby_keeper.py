#!/usr/bin/env python3
"""Keep the live frame's nearby candidate pool pointed at the closest characters.

The observer build loaded in the running game accepts at most 64 nearby
candidate GUIDs and probes eight of them per live frame against a 30 m radius.
The save holds roughly 192 non-party characters, so a pool filled in GUID order
never probes the characters standing next to the host and the page's nearby
section stays empty.

Every interval this keeper reads the current host from the observer, takes every
non-party character GUID from the newest local save, probes the distance from
the host to each one, sorts them nearest first and re-sends `party_watch`. The
observer's own rolling scan then looks at the closest characters first; party
members are never put into the candidate list.

The ranking reads the engine for seconds at a time, so the party is sent
first on its own (`party_watch` without a candidate list keeps the pool): the
page has the whole team while the distances are still being measured.

Only observer memory changes. No save is written, no game file is touched, no
window is focused. The process exits only on SIGTERM; when the game is not
running it waits quietly for the next launch.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

BASE = Path.home() / "Documents/DOS2-Research/native-bridge-research"
LIVE = BASE / "live"
sys.path.insert(0, str(LIVE))

import controller  # noqa: E402
import nearby_items  # noqa: E402
import script_pool  # noqa: E402

SESSION_FILE = BASE / "state/live-session.json"
RUNS = BASE / "runs"
LOG_FILE = BASE / "state/nearby-keeper.log"
STATUS_FILE = BASE / "state/nearby-keeper.json"
DISTANCE_QUERY = "GetDistanceTo"
READ_GROUP = 64
# How often the keeper looks at the frame by default.  A round now reads the
# frame's own distances instead of sweeping the pool, so the gap is a freshness
# choice; the observer's scan runs every frame either way.
DEFAULT_INTERVAL = 5.0
MIN_INTERVAL = 1.0
# The live frame holds 16 slots and fills them in list order, so only the order of
# the first sixteen matters to what the page sees.
WATCH_HEAD_LIMIT = 16
# Re-send the candidate pool even when its order holds still, so a pool that
# changed while nobody moved is still picked up.
WATCH_RESEND_SECONDS = 15.0
# The scripted-GUID sweep behind the save costs about two thousand reads; it runs
# as a slow refresh even though rounds come every five seconds.
SCRIPT_SWEEP_SECONDS = 60.0


def stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def log(message: str) -> None:
    """Append one line to the fixed log; also echo it when run from a terminal.

    Under launchd stdout is the same file, so echoing there would double every
    line; the file is the single record either way.
    """
    line = f"{stamp()} {message}"
    if sys.stdout.isatty():
        print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def has_observer(info: dict) -> bool:
    pid = info.get("pid")
    sock = info.get("observer_socket")
    return (isinstance(pid, int) and pid_alive(pid)
            and isinstance(sock, str) and sock != "" and Path(sock).exists())


def resolve_session() -> dict | None:
    """The live session recorded by the launch chain, else the newest live run."""
    candidates = []
    if SESSION_FILE.is_file():
        candidates.append(SESSION_FILE)
    try:
        candidates.extend(sorted(RUNS.glob("*/session.json"),
                                 key=lambda path: path.stat().st_mtime, reverse=True))
    except OSError:
        pass
    for path in candidates:
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(info, dict) and has_observer(info):
            return info
    return None


def candidates_from_save(cache: dict) -> tuple[Path, list[str], list[str]]:
    save = controller._newest_save()
    # A new autosave costs about five seconds to decode.  The keeper only needs the
    # party and the character GUIDs, which change slowly, so a decode in flight
    # does not hold the round: the previous catalog answers until it lands.
    catalog, _ = controller.catalog_loader(cache).get(save, blocking=False)
    if catalog is None:
        catalog, _ = controller.catalog_loader(cache).get(save)
    rows = catalog["candidates"]
    party = sorted({row.get("guid") for row in rows.get("party_characters") or []
                    if isinstance(row.get("guid"), str) and row["guid"]})
    seen = set(party)
    world = []
    for row in rows.get("non_party_character_candidates_for_death_queries") or []:
        guid = row.get("guid") if isinstance(row, dict) else None
        if (isinstance(guid, str) and 32 <= len(guid) <= 40 and guid not in seen
                and all(c in "0123456789abcdefABCDEF-" for c in guid)):
            seen.add(guid)
            world.append(guid)
    return save, party, world


def measure(info: dict, host: str, guids: list[str], tid: str, epoch: str) -> dict[str, float]:
    distances: dict[str, float] = {}
    for start in range(0, len(guids), READ_GROUP):
        group = guids[start:start + READ_GROUP]
        reply = controller.observer_rpc(
            info, "read_batch", timeout=120,
            expected_tid=tid, expected_epoch=epoch, request_id=uuid.uuid4().hex,
            timeout_ms=60000,
            queries=[{"name": DISTANCE_QUERY, "inputs": [host, guid]} for guid in group])
        if reply.get("ok") is not True:
            raise RuntimeError(f"distance read failed: {reply.get('error') or reply}")
        results = reply.get("results")
        if not isinstance(results, list) or len(results) != len(group):
            raise RuntimeError("distance read returned a mismatched result count")
        for guid, row in zip(group, results):
            if (isinstance(row, dict) and row.get("name") == DISTANCE_QUERY
                    and row.get("valid") is True
                    and isinstance(row.get("value"), (int, float))):
                distances[guid] = float(row["value"])
    return distances


def send_watch(info: dict, party: list[str], ranked: list[str],
               cap: int | None) -> tuple[dict, int, int | None]:
    """Send party_watch, learning the observer's candidate cap from its refusal.

    An unknown cap is probed with the full list; a refusal naming its limit is
    answered by a second call with that many candidates. The learned cap is
    returned so later rounds skip the refused attempt.
    """
    limit = len(ranked) if cap is None else min(cap, len(ranked))
    reply = controller.observer_rpc(info, "party_watch", guids=party,
                                    candidates=ranked[:limit], timeout=5)
    learned = None
    if reply.get("ok") is not True and cap is None:
        match = re.search(r"at most (\d+) candidate", str(reply.get("error") or ""))
        if match:
            learned = int(match.group(1))
            limit = min(learned, len(ranked))
            reply = controller.observer_rpc(info, "party_watch", guids=party,
                                           candidates=ranked[:limit], timeout=5)
    return reply, limit, learned


def write_status(payload: dict) -> None:
    temp = STATUS_FILE.with_name(STATUS_FILE.name + ".tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, STATUS_FILE)
    except OSError as error:
        log(f"status write failed ({error})")


def apply_once(info: dict, cache: dict, cap: int | None) -> tuple[int | None, str | None]:
    started = time.monotonic()
    status = controller.observer_rpc(info, "status", timeout=5)
    if status.get("ok") is not True or status.get("ready") is not True:
        raise RuntimeError(f"observer not ready: {status.get('error') or status.get('ready')}")
    host = (status.get("player_snapshot") or {}).get("guid")
    if not isinstance(host, str) or not host:
        raise RuntimeError("observer has no current host character yet")
    tid = str(status.get("last_event_tid") or "")
    epoch = str(status.get("epoch") or "")
    if not tid.isdecimal() or tid == "0" or not epoch.isdecimal():
        raise RuntimeError("observer has no current event thread or epoch")

    save, party, world = candidates_from_save(cache)
    party_set = set(party)
    save_pool = [guid for guid in world if guid not in party_set and guid != host]
    # The engine's own character list comes first: it holds everyone the world
    # has, including bodies and enemies that never reached the save.  The saved
    # and scripted pools are what remains when the read cannot answer.
    pool_guids, pool_report = nearby_items.character_pool(info, host, tid, epoch)
    if pool_report.get("available"):
        candidates = [guid for guid in pool_guids
                      if guid not in party_set and guid != host]
        characters_source = "pool"
    else:
        candidates = save_pool
        characters_source = "save"
    # Each candidate costs a distance query; the cap keeps one round bounded even
    # on a level that holds thousands of characters.
    candidates_capped = max(0, len(candidates) - nearby_items.POOL_CANDIDATE_LIMIT)
    candidates = candidates[:nearby_items.POOL_CANDIDATE_LIMIT]
    # The distances the live frame already measured.  Its rolling scan walks this
    # same candidate pool inside the frame budget the page already pays for, so a
    # round that reads them here needs no sweep of its own: the ones that matter
    # -- whoever stands next to the host -- are the ones the scan reports.
    frame_entries, frame_age = nearby_items.frame_characters(status)
    frame_distances = {entry["guid"]: entry["distance"] for entry in frame_entries}
    remembered = cache.get("keeper_distances")
    if not isinstance(remembered, dict):
        remembered = {}
        cache["keeper_distances"] = remembered
    distances: dict[str, float] = dict(frame_distances)
    swept = 0
    if distances:
        # Ordering is all this list needs, and the frame's own numbers are the
        # freshest ones available.  Old ones fill the tail so the next round's
        # ordering does not lose what an earlier frame saw.
        for guid, value in remembered.items():
            distances.setdefault(guid, value)
    else:
        # No frame to read: fall back to measuring the pool ourselves.  This is
        # what every round used to do, at about two seconds a round.
        distances = measure(info, host, candidates, tid, epoch)
        swept = len(candidates)
    # Tell the observer the party before anything that reads the engine.
    early = None
    if party:
        try:
            reply = controller.observer_rpc(info, "party_watch", guids=party, timeout=5)
            early = reply.get("ok") is True
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            log(f"early party watch failed ({type(error).__name__}: {error})")
            early = False
    remembered.update(distances)
    # Monsters an encounter instantiates are not in the save, so the saved pool
    # cannot contain them.  The level's scripted GUIDs can, and one batched
    # distance sweep tells which of them exist right now.  They go to the front of
    # the list because the observer's live frame has only 16 slots and fills them
    # in list order.
    scripted: dict[str, float] = {}
    if characters_source != "pool":
        # The scripted GUIDs are the sweep that finds what neither the save nor the
        # event stream has mentioned.  It costs about two thousand reads, so it is
        # run as a slow refresh and not once per round: the frame's own scan is
        # what a five-second round orders by.
        last_sweep = float(cache.get("script_swept_at") or 0.0)
        due = time.monotonic() - last_sweep >= SCRIPT_SWEEP_SECONDS
        if due or not distances:
            try:
                scripted = script_pool.measure_near(info, host, tid, epoch, 40.0)
            except (OSError, RuntimeError, ValueError, TimeoutError) as error:
                log(f"script pool sweep failed ({type(error).__name__}: {error})")
            cache["script_swept_at"] = time.monotonic()
            cache["scripted"] = dict(scripted)
        else:
            scripted = dict(cache.get("scripted") or {})
        for guid, distance in scripted.items():
            distances.setdefault(guid, distance)
    scripted_near = sorted(scripted, key=lambda guid: scripted[guid])
    if characters_source == "pool":
        # Everyone the engine holds, nearest first; the party keeps its place at
        # the front of the watch list.
        ranked = sorted(candidates, key=lambda guid: distances.get(guid, float("inf")))
    else:
        ranked = scripted_near + [guid for guid in
                                  sorted(candidates,
                                         key=lambda guid: distances.get(guid, float("inf")))
                                  if guid not in scripted]
    # Only a changed list is worth sending.  The observer keeps the candidate pool
    # it was last given, so re-sending the same order every five seconds would be
    # a socket round trip and nothing else.
    head = ranked[:WATCH_HEAD_LIMIT]
    previous = cache.get("last_watch") or {}
    unchanged = bool(previous) and (previous.get("ranked") == head
                                    and previous.get("party") == party
                                    and previous.get("ok") is True
                                    and time.monotonic() - float(previous.get("at") or 0)
                                    < WATCH_RESEND_SECONDS)
    if unchanged:
        reply, sent, learned = ({"ok": True, "unchanged": True},
                                int(previous.get("sent_count") or 0), None)
    else:
        reply, sent, learned = send_watch(info, party, ranked, cap)
        if reply.get("ok") is not True:
            raise RuntimeError(f"party_watch rejected: {reply.get('error') or reply}")
        cache["last_watch"] = {"ranked": head, "party": list(party),
                               "sent_count": sent, "ok": True, "at": time.monotonic()}

    known = [distances[guid] for guid in ranked[:sent] if guid in distances]
    elapsed = time.monotonic() - started
    summary = {
        "applied_at": stamp(), "run_id": info.get("run_id"), "save": save.name,
        "host": host, "host_is_party": host in party_set, "party_guids": party,
        "party": len(party), "candidates": len(candidates),
        "characters_source": characters_source,
        "candidates_capped": candidates_capped,
        "character_pool": pool_report,
        "scripted_near": len(scripted_near),
        "sent": sent, "cap": learned if learned is not None else cap,
        "party_watch": reply,
        "early_party_watch": early,
        "measured": len(distances),
        "swept": swept,
        "frame_age_ms": frame_age,
        "frame_characters": len(frame_entries),
        "min_distance": round(min(known), 2) if known else None,
        "nearby_list_has_party": [guid for guid in ranked[:sent] if guid in party_set],
        "within_30": sum(1 for value in distances.values() if value <= 30.0),
        "nearest": [{"guid": guid, "distance": round(distances[guid], 2)}
                    for guid in ranked[:8] if guid in distances],
        "elapsed_ms": round(elapsed * 1000),
    }
    write_status(summary)
    log("apply host={host} party={party} source={characters_source} candidates={candidates} "
        "scripted={scripted_near} sent={sent} "
        "measured={measured} swept={swept} frame={frame_characters}/{frame_age_ms}ms "
        "min={min_distance}m within30={within_30} elapsed={elapsed_ms}ms "
        "watched={party_watch} early={early_party_watch}".format(**summary))
    return learned, host


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                        help="seconds between recomputes (a round reads the frame, "
                             "so this is a freshness choice, not a cost choice)")
    parser.add_argument("--once", action="store_true", help="apply one round and exit")
    args = parser.parse_args()

    log(f"keeper start interval={args.interval:g}s pid={os.getpid()}")
    cache: dict = {}
    cap: int | None = None
    last_host: str | None = None
    last_error: str | None = None

    while True:
        info = resolve_session()
        if info is None:
            if last_error != "no session":
                log("no live game session; waiting")
                last_error = "no session"
            if args.once:
                return 1
            time.sleep(15)
            continue
        ok = False
        attempts = 0
        while True:
            try:
                used_cap, host = apply_once(info, cache, cap)
                if used_cap is not None:
                    cap = used_cap
                if last_host is not None and host != last_host:
                    log(f"host changed {last_host} -> {host}; distances recomputed against the new host")
                last_host = host
                last_error = None
                ok = True
                break
            except (OSError, RuntimeError, ValueError, TimeoutError) as error:
                message = f"{type(error).__name__}: {error}"
                attempts += 1
                if message != last_error:
                    log(f"apply failed ({message}); retrying")
                last_error = message
                # The observer runs one read batch at a time; a sample or a
                # party publish in flight refuses ours for a moment.
                if args.once or attempts >= 4:
                    break
                time.sleep(3)
        if args.once:
            return 0 if ok else 1
        time.sleep(max(MIN_INTERVAL, args.interval))


if __name__ == "__main__":
    sys.exit(main())
