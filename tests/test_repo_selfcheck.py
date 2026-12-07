# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""This repository builds: the build of the checked-out commit seals a manifest naming that commit. It reads this
repository's Git metadata, so it is marked commit_dependent and runs on every skip too."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import GATE, ROOT, commit_dependent, env


class SelfCheck(unittest.TestCase):
    @commit_dependent
    def test_the_checked_out_commit_builds_to_a_manifest_that_names_it(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        with tempfile.TemporaryDirectory() as t:
            r = subprocess.run([sys.executable, "-B", "-I", str(GATE / "build_release.py"), "--out", str(Path(t) / "rel"),
                                "--commit", head], cwd=ROOT, capture_output=True, text=True, env=env())
            self.assertEqual(r.returncode, 0, r.stdout)
            m = json.loads((Path(t) / "rel" / "MANIFEST.json").read_text())
        self.assertEqual(m["commit"], head)
        self.assertIn("index.html", [f["path"] for f in m["files"]])


if __name__ == "__main__":
    unittest.main()
