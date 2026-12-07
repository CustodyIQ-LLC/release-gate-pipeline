# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The skip proof: SKIP only on a proven full-suite pass of the same tree; any doubt is a full suite."""

import os
import tempfile
import time
import unittest
from pathlib import Path

from support import GATE, FakeGitHub, commit, git, load, new_repo

sp = load(GATE / "skip_proof.py")
REPO = "octo/site"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class SkipProof(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = new_repo(Path(self.tmp.name) / "r")
        self.c1 = commit(self.repo, "one", {"a.txt": "1"})
        self.c2 = commit(self.repo, "two (same tree)")
        self.tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        self.old = os.getcwd()
        os.chdir(self.repo)
        self.now = time.time()

    def tearDown(self):
        os.chdir(self.old)
        self.tmp.cleanup()

    def env(self, **kw):
        return {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": self.c2, "GITHUB_RUN_ID": "555", **kw}

    def proving(self, run=None, job=None, log=None):
        run = {"id": 101, "head_sha": self.c1, "path": ".github/workflows/ci.yml", "event": "push", "run_attempt": 1,
               "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
               "run_started_at": iso(self.now - 3600), **(run or {})}
        job = {"id": 9001, "name": "test suite", "status": "completed", "conclusion": "success", "run_attempt": 1,
               "head_sha": self.c1, "steps": [{"name": "Full test suite", "status": "completed", "conclusion": "success"}],
               **(job or {})}
        if log is None:
            log = (f"2026-01-01T00:00:00.1234567Z printf '%s commit=%s tree=%s\\n' RGP_SUITE_RECORD ...\n"
                   f"2026-01-01T00:00:01.0000000Z RGP_SUITE_RECORD commit={self.c1} tree={self.tree}\n"
                   "2026-01-01T00:00:09.0000000Z RGP_COMMIT_GUARD system_wrapper=LIVE unmarked=0 unattributed=0 problems=0\n"
                   "2026-01-01T00:00:09.1000000Z RGP_TESTS full ran=120 passed=120 failed=0 errors=0 skipped=0\n")
        return {f"GET /repos/{REPO}/actions/runs?head_sha={self.c2}&per_page=100": (200, {"workflow_runs": []}),
                f"GET /repos/{REPO}/actions/runs?head_sha={self.c1}&per_page=100": (200, {"workflow_runs": [run]}),
                f"GET /repos/{REPO}/actions/runs/101/jobs?filter=all&per_page=100": (200, {"jobs": [job]}),
                f"GET /repos/{REPO}/actions/jobs/9001/logs": (302, b"", {"Location": "{base}/blob/9001"}),
                "GET /blob/9001": (200, log.encode())}

    def decide(self, routes, **env):
        with FakeGitHub(routes) as gh:
            api = sp.Api(gh.url, REPO, "tkn", time.monotonic() + 30)
            out = sp.decide(self.env(**env), api=api, now=self.now)
            self.requests = gh.requests
        return out

    def test_a_proven_full_pass_on_the_same_tree_skips_and_names_the_subset(self):
        out = self.decide(self.proving())
        self.assertEqual((out["decision"], out["proof_run"], out["proof_tree"], out["subset"]),
                         ("SKIP", "101", self.tree, "commit_dependent"))

    def test_the_log_is_fetched_from_storage_without_the_token(self):
        self.decide(self.proving())
        blob = [r for r in self.requests if r["path"] == "/blob/9001"]
        self.assertEqual(len(blob), 1)
        self.assertNotIn("Authorization", blob[0]["headers"])
        self.assertTrue(all(r["headers"].get("Authorization") == "Bearer tkn" for r in self.requests if r["path"].startswith("/repos/")))

    def assertFull(self, out, why):
        self.assertEqual(out["decision"], "FULL", out)
        self.assertIn(why, out["reason"])
        self.assertEqual((out["proof_run"], out["subset"]), ("", ""))

    def test_a_rerun_of_this_run_runs_the_full_suite(self):
        self.assertFull(self.decide(self.proving(), GITHUB_RUN_ATTEMPT="2"), "attempt")

    def test_a_checkout_that_is_not_the_commit_or_has_changes_runs_the_full_suite(self):
        self.assertFull(self.decide(self.proving(), GITHUB_SHA=self.c1), "not GITHUB_SHA")
        (self.repo / "a.txt").write_text("changed")
        self.assertFull(self.decide(self.proving()), "differs from its commit")

    def test_a_code_change_can_never_be_proven(self):
        commit(self.repo, "three", {"a.txt": "3"})
        out = self.decide(self.proving(), GITHUB_SHA=git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(out["decision"], "FULL")

    def test_every_doubt_about_the_proving_run_runs_the_full_suite(self):
        cases = [
            ({"run": {"run_attempt": 2}}, "a rerun proves nothing"),
            ({"run": {"event": "pull_request"}}, "event"),
            ({"run": {"path": ".github/workflows/other.yml"}}, "unknown workflow"),
            ({"run": {"repository": {"full_name": "someone/fork"}}}, "repository"),
            ({"run": {"run_started_at": iso(self.now - 8 * 24 * 3600)}}, "older than"),
            ({"run": {"id": 555}}, "not another run"),
            ({"job": {"conclusion": "failure"}}, "test job not a completed success"),
            ({"job": {"steps": [{"name": "Full test suite", "status": "completed", "conclusion": "skipped"}]}}, "a skip never proves a skip"),
            ({"log": "RGP_COMMIT_GUARD system_wrapper=LIVE unmarked=0 unattributed=0 problems=0\n"}, "0 suite record lines"),
        ]
        for kw, why in cases:
            with self.subTest(why=why):
                self.assertFull(self.decide(self.proving(**kw)), why)

    def test_log_lines_that_do_not_prove_a_clean_full_suite_run_the_full_suite(self):
        rec = f"RGP_SUITE_RECORD commit={self.c1} tree={self.tree}\n"
        guard = "RGP_COMMIT_GUARD system_wrapper=LIVE unmarked=0 unattributed=0 problems=0\n"
        good = "RGP_TESTS full ran=120 passed=120 failed=0 errors=0 skipped=0\n"
        cases = [
            (rec + rec + guard + good, "2 suite record lines"),
            (f"RGP_SUITE_RECORD commit={self.c1} tree={'0' * 40}\n" + guard + good, "another commit or tree"),
            (rec + guard.replace("LIVE", "ABSENT") + good, "commit-guard"),
            (rec + guard.replace("unmarked=0", "unmarked=1") + good, "commit-guard"),
            (rec + guard + good.replace("failed=0", "failed=1"), "failed=1"),
            (rec + guard + good.replace("full", "subset"), "0 full-suite summary lines"),
        ]
        for log, why in cases:
            with self.subTest(why=why):
                self.assertFull(self.decide(self.proving(log=log)), why)

    def test_an_api_failure_or_no_token_runs_the_full_suite(self):
        routes = self.proving()
        routes[f"GET /repos/{REPO}/actions/runs?head_sha={self.c1}&per_page=100"] = (500, {})
        self.assertFull(self.decide(routes), "GET /actions/runs")
        out = sp.decide(self.env(), api=None, now=self.now)
        self.assertFull(out, "no token")


if __name__ == "__main__":
    unittest.main()
