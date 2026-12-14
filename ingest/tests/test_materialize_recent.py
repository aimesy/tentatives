"""Keep captures from the current harvest when fetching older, unparsed files."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "materialize_recent.py"


class HarvestCheckout(unittest.TestCase):
    def test_old_and_new_captures_survive_sparse_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args):
                subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

            def commit():
                git("add", "--sparse", "--", "archive")
                git("-c", "user.email=test@example.org", "-c", "user.name=Test", "commit", "-qm", "capture")

            county = root / "archive" / "sample"
            now = datetime.now(timezone.utc)

            def capture(content, days):
                sha = hashlib.sha256(content).hexdigest()
                path = county / sha[:2] / f"{sha}.pdf"
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(content)
                row = {"source_sha256": sha, "fetched_at": (now - timedelta(days=days)).isoformat()}
                with (county / "captures.ndjson").open("a") as log:
                    log.write(json.dumps(row) + "\n")
                return path

            git("init", "-q")
            earlier = capture(b"previous run", 1)
            old = capture(b"old capture", 30)
            commit()
            command = [sys.executable, str(SCRIPT)]
            subprocess.run(command, cwd=root, check=True, capture_output=True)
            self.assertTrue(old.exists(), "a full clone should stay full")

            git("sparse-checkout", "set", "--no-cone", "/archive/*/*.ndjson")
            self.assertFalse(earlier.exists())

            # The live run commits new files before the parse step.
            latest = capture(b"current run", 0)
            commit()
            self.assertTrue(latest.exists())
            subprocess.run([*command, "--dry-run"], cwd=root, check=True, capture_output=True)
            self.assertFalse(earlier.exists())
            subprocess.run(command, cwd=root, check=True, capture_output=True)
            git("sparse-checkout", "reapply")
            self.assertEqual(earlier.read_bytes(), b"previous run")
            self.assertTrue(latest.exists(), "adding prior sources removed the new capture")
            self.assertEqual(latest.read_bytes(), b"current run")
            self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
