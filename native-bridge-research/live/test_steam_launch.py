"""Reader setup failures may recover; an existing game must never launch twice."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest


_DRIVER = r'''
import hashlib, os, pathlib, sys
from contextlib import ExitStack
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import steam_launch
root = pathlib.Path(sys.argv[2])
scenario = sys.argv[3]
app = root / "Game.app"
executable = app / "Contents/MacOS/Divinity - Original Sin 2"
observer = root / "observer.dylib"
digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
steam_launch.PROJECT = root / "project"
steam_launch.SESSION = steam_launch.PROJECT / "state/live-session.json"
plan = {
    "app": str(app), "executable": str(executable), "argv": [str(executable)],
    "executable_sha256": digest(executable), "home": os.environ.get("HOME", ""),
    "game_root": None, "observer": {"path": str(observer), "sha256": digest(observer)},
    "osiris_library": {"path": str(observer), "sha256": digest(observer)}, "libraries": [],
}
mark = pathlib.Path(os.environ["DOS2_TEST_STARTS"])
def record(what):
    with open(mark, "a") as handle:
        handle.write(what + "\n")
class Viewer:
    def __init__(self): record("viewer-start")
    def poll(self): return None
    def terminate(self): record("viewer-stop")
    def wait(self, timeout=None): return 0
    def kill(self): raise AssertionError("an orderly stop must not need a kill")
with ExitStack() as stack:
    stack.enter_context(patch.object(steam_launch, "_validated_plan", return_value=plan))
    stack.enter_context(patch.object(steam_launch, "_game_pids", return_value=[123] if scenario == "already-running" else []))
    if scenario == "reader-unavailable":
        stack.enter_context(patch.object(steam_launch, "_ensure_webui", side_effect=RuntimeError("reader unavailable")))
    elif scenario == "viewer-stopped":
        stack.enter_context(patch.object(steam_launch, "_ensure_webui", side_effect=Viewer))
    else:
        stack.enter_context(patch.object(steam_launch, "_ensure_webui", return_value=None))
    if scenario == "publish-failed":
        stack.enter_context(patch.object(steam_launch, "_publish", side_effect=OSError("publication unavailable")))
    stack.enter_context(patch.object(steam_launch, "monitor_game", side_effect=lambda process, info, on_ready=None: (record("monitor-ready"), on_ready() if on_ready else None, process.wait())[-1]))
    code = steam_launch.main(["--", str(executable)])
raise SystemExit(code)
'''


@unittest.skipUnless(os.name == "posix", "requires a real POSIX child process")
class StartupRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="dos2-startup-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        contents = self.root / "Game.app/Contents"
        (contents / "MacOS").mkdir(parents=True)
        (contents / "Info.plist").write_text("<plist/>")
        executable = contents / "MacOS/Divinity - Original Sin 2"
        executable.write_text('#!/bin/sh\nprintf "started\\n" >> "$DOS2_TEST_STARTS"\nexit 2\n')
        executable.chmod(0o700)
        (self.root / "observer.dylib").write_bytes(b"inert fixture; no engine code")
        self.starts = self.root / "starts.txt"

    def run_scenario(self, scenario: str) -> tuple[int, list[str]]:
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("DOS2_", "DYLD_")) and key != "CFFIXED_USER_HOME"}
        environment["DOS2_TEST_STARTS"] = str(self.starts)
        result = subprocess.run(
            [sys.executable, "-B", "-c", _DRIVER, str(Path(__file__).parent), str(self.root), scenario],
            env=environment, capture_output=True, text=True, timeout=15,
        )
        starts = self.starts.read_text().splitlines() if self.starts.exists() else []
        self.assertEqual(result.returncode, 2, result.stderr)
        return result.returncode, starts

    def test_reader_unavailable_still_starts_original_game(self) -> None:
        _, starts = self.run_scenario("reader-unavailable")
        self.assertIn("started", starts)
        self.assertEqual([line for line in starts if line != "started"], ["monitor-ready"])

    def test_viewer_starts_after_the_monitor_and_stops_with_the_game(self) -> None:
        _, starts = self.run_scenario("viewer-stopped")
        self.assertIn("started", starts)
        self.assertEqual([line for line in starts if line != "started"],
                         ["monitor-ready", "viewer-start", "viewer-stop"])

    def test_game_exit_two_does_not_trigger_a_second_launch(self) -> None:
        _, starts = self.run_scenario("game-exit-two")
        self.assertEqual(starts.count("started"), 1)

    def test_post_spawn_publication_failure_does_not_restart_game(self) -> None:
        _, starts = self.run_scenario("publish-failed")
        self.assertEqual(starts.count("started"), 1)

    def test_already_running_game_prevents_recovery_launch(self) -> None:
        _, starts = self.run_scenario("already-running")
        self.assertEqual(starts, [])


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64",
                     "requires Apple Silicon and its installed command-line tools")
class RosettaValidationTests(unittest.TestCase):
    def test_architecture_check_from_an_intel_shell(self) -> None:
        code = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
                "import steam_launch; steam_launch._validate_architecture(Path('/bin/sh'), 'shell')")
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("DOS2_", "DYLD_"))}
        result = subprocess.run(
            ["/usr/bin/arch", "-x86_64", "/bin/sh", "-c", 'exec "$@"', "rosetta-check",
             sys.executable, "-B", "-c", code, str(Path(__file__).parent)],
            env=environment, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
