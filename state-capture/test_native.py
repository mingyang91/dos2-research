"""Darwin integration regression: safe bootstrap, seek-aware tee, and bounded exit."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parent


@unittest.skipUnless(sys.platform == "darwin", "Native capture requires macOS")
class NativeCaptureTests(unittest.TestCase):
    def test_stdio_and_descriptor_outputs_survive_header_backfills_and_exit(self) -> None:
        library = PROJECT / "build/libdos2capture.dylib"
        fixture = PROJECT / "build/native-smoke"
        if not library.is_file() or not fixture.is_file():
            self.skipTest("Run make test to build the native fixture")
        with tempfile.TemporaryDirectory(prefix="dos2-native-", dir="/tmp") as temporary:
            root = Path(temporary)
            game = root / "game"
            output = root / "output"
            game.mkdir()
            output.mkdir()
            source = root / "source.lsv"
            payload = bytes(range(256)) * 4096
            source.write_bytes(payload)
            environment = {key: value for key, value in os.environ.items() if not key.startswith("DYLD_")}
            environment.update({"DOS2_CAPTURE_ROOT": str(game), "DOS2_CAPTURE_DIR": str(output),
                                "DOS2_CAPTURE_SOCKET": str(root / "control.sock"),
                                "DYLD_INSERT_LIBRARIES": str(library)})
            execution = subprocess.run(
                [str(fixture), str(source), str(game / "QuickSave_stdio.lsv"), str(game / "QuickSave_fd.lsv")],
                env=environment, text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(execution.returncode, 0, execution.stderr)
            events = [json.loads(line) for line in (output / "events.jsonl").read_text().splitlines()]
            completed = {Path(event["source"]).name: event for event in events
                         if event["event"] == "capture_closed" and event["complete"]}
            self.assertEqual(set(completed), {"QuickSave_stdio.lsv", "QuickSave_fd.lsv"})
            expected = hashlib.sha256(payload).digest()
            for source_name, event in completed.items():
                self.assertEqual(hashlib.sha256((game / source_name).read_bytes()).digest(), expected)
                self.assertEqual(hashlib.sha256(Path(event["path"]).read_bytes()).digest(), expected)
            self.assertEqual([event for event in events if event["event"] == "capture_failed"], [])
            self.assertFalse((root / "control.sock").exists(), "Native listener was not cleaned up")


if __name__ == "__main__":
    unittest.main()
