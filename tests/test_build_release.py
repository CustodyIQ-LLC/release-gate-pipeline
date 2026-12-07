# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The build: descent from the running release (the state record), the operation from the content, the sealed
manifest; refusals for everything else."""

import hashlib
import json
import sys
import unittest
from pathlib import Path

from release_fixture import STATE0, Release, scratch
from support import GATE, commit, git, run


class Build(unittest.TestCase):
    def setUp(self):
        self.t, self.dir = scratch()

    def tearDown(self):
        self.t.cleanup()

    def test_the_first_release_builds_with_a_sealed_manifest_of_every_site_file(self):
        rel = Release(self.dir)
        r = rel.build()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("BUILD=OK operation=pages-deploy", r.stdout)
        m_bytes = (rel.rel / "MANIFEST.json").read_bytes()
        digest = hashlib.sha256(m_bytes).hexdigest()
        self.assertEqual((rel.rel / "MANIFEST.sha256").read_text(), f"{digest}  MANIFEST.json\n")
        self.assertEqual(rel.built, {"operation": "pages-deploy", "manifest_sha256": digest,
                                     "site_tree": git(rel.repo, "rev-parse", f"{rel.merge}:site"), "commit": rel.merge})
        m = json.loads(m_bytes)
        self.assertEqual((m["commit"], m["running_commit"], m["running_label"]), (rel.merge, None, "none"))
        self.assertEqual([f["path"] for f in m["files"]], ["index.html", "style.css"])
        self.assertEqual((rel.rel / "site" / "index.html").read_text(), "<html><body>v2</body></html>\n")

    def test_an_unchanged_site_is_a_noop_probe(self):
        state = dict(STATE0)
        rel = Release(self.dir / "x", head_files={"README.md": "notes\n"})
        tree = git(rel.repo, "rev-parse", f"{rel.base}:site")
        # record the base as the running release (a commit on main, merged with the work)
        git(rel.repo, "checkout", "-q", "main")
        commit(rel.repo, "release state", {"release-state.json": json.dumps(
            {**state, "running_commit": rel.base, "running_label": "r1", "site_tree": tree})})
        git(rel.repo, "checkout", "-q", "release/pages")
        git(rel.repo, "merge", "-q", "--no-ff", "-m", "again", "main")
        rel.merge = git(rel.repo, "rev-parse", "HEAD")
        rel.rel = self.dir / "x" / "release2"
        r = rel.build()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(rel.built["operation"], "noop-probe")

    def test_a_release_that_does_not_descend_from_the_running_commit_is_refused(self):
        rel = Release(self.dir)
        git(rel.repo, "checkout", "-q", "-b", "side", rel.base)
        side = commit(rel.repo, "side", {"other.txt": "z"})
        git(rel.repo, "checkout", "-q", "main")
        commit(rel.repo, "state", {"release-state.json": json.dumps(
            {**STATE0, "running_commit": side, "running_label": "r1", "site_tree": "e" * 40})})
        git(rel.repo, "checkout", "-q", "release/pages")
        git(rel.repo, "merge", "-q", "--no-ff", "-m", "m2", "main")
        rel.merge = git(rel.repo, "rev-parse", "HEAD")
        r = rel.build()
        self.assertEqual(r.returncode, 1)
        self.assertIn("BUILD=REFUSED descent", r.stdout)

    def build_at(self, rel, out, commit_sha):
        return run([sys.executable, "-B", "-I", str(GATE / "build_release.py"), "--out", str(out), "--commit", commit_sha],
                   cwd=rel.repo)

    def test_a_checkout_that_is_not_the_commit_or_has_changes_is_refused(self):
        rel = Release(self.dir)
        r = self.build_at(rel, self.dir / "o1", rel.head)
        self.assertIn("BUILD=REFUSED the checkout is not the commit to build", r.stdout)
        (rel.repo / "site" / "index.html").write_text("dirty")
        r = self.build_at(rel, self.dir / "o2", rel.merge)
        self.assertIn("BUILD=REFUSED the checkout differs from its commit", r.stdout)

    def test_a_malformed_state_a_missing_index_a_link_or_a_used_output_directory_is_refused(self):
        cases = [({"release-state.json": json.dumps({**STATE0, "running_label": "r1"})}, "state:"),
                 ({"release-state.json": "{"}, "BUILD=REFUSED"),
                 ({"site/index.html": None}, "index.html missing")]
        for n, (files, why) in enumerate(cases):
            with self.subTest(why=why):
                rel = Release(self.dir / str(n))
                git(rel.repo, "checkout", "-q", "main")
                for k, v in files.items():
                    if v is None:
                        git(rel.repo, "rm", "-q", k)
                    else:
                        (rel.repo / k).write_text(v)
                commit(rel.repo, "change")
                git(rel.repo, "checkout", "-q", "release/pages")
                git(rel.repo, "merge", "-q", "--no-ff", "-m", "m", "main")
                r = self.build_at(rel, self.dir / str(n) / "o", git(rel.repo, "rev-parse", "HEAD"))
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(why, r.stdout)
        rel = Release(self.dir / "link")
        git(rel.repo, "checkout", "-q", "main")
        (rel.repo / "site" / "link.html").symlink_to("index.html")
        commit(rel.repo, "link")
        git(rel.repo, "checkout", "-q", "release/pages")
        git(rel.repo, "merge", "-q", "--no-ff", "-m", "m", "main")
        r = self.build_at(rel, self.dir / "link" / "o", git(rel.repo, "rev-parse", "HEAD"))
        self.assertIn("is not a plain file", r.stdout)
        clean = Release(self.dir / "clean")
        used = self.dir / "used"
        used.mkdir()
        (used / "x").write_text("x")
        r = self.build_at(clean, used, clean.merge)
        self.assertIn("output directory is not empty", r.stdout)


if __name__ == "__main__":
    unittest.main()
