# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The practice outside the workflow: prediction filing, sweep, status gate, pre-merge check and merge, approval
name in advance, read once, receipt compare, and the state record."""

import contextlib
import hashlib
import io
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from release_fixture import Release, vr
from support import PRACTICE, FakeGitHub, commit, git, load, new_repo, zip_bytes

predict = load(PRACTICE / "predict.py")
sweep = load(PRACTICE / "sweep.py")
status_gate = load(PRACTICE / "status_gate.py")
premerge = load(PRACTICE / "premerge_check.py")
nia = load(PRACTICE / "name_in_advance.py")
read_once = load(PRACTICE / "read_once.py")
compare = load(PRACTICE / "compare.py")
record_state = load(PRACTICE / "record_state.py")
gh_mod = sweep._gh          # the one _gh module every practice script imported (its ReadError is theirs)
REPO = "octo/site"
A, B = "a" * 40, "b" * 40


def quiet(fn, *a, **k):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*a, **k)
    return code, buf.getvalue()


def api(gh):
    return gh_mod.Api(REPO, token="tkn", base=gh.url)


def empty_sweep():
    return {f"GET /repos/{REPO}/actions/runs?status={s}&per_page=100": (200, {"workflow_runs": []}) for s in sweep.BUSY}


class Predict(unittest.TestCase):
    def test_a_prediction_is_filed_once_read_only_and_indexed(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / "p.json"
            src.write_text(json.dumps(predict.TEMPLATE))
            d = new_repo(Path(t) / "preds")
            code, out = quiet(predict.main, ["file", str(src), "--dir", str(d), "--git"])
            self.assertEqual(code, 0, out)
            filed = list(d.glob("*_release-r2-deploy-run.json"))
            self.assertEqual(len(filed), 1)
            self.assertFalse(filed[0].stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
            digest = hashlib.sha256(filed[0].read_bytes()).hexdigest()
            self.assertIn(f"sha256 {digest}", out)
            self.assertTrue((d / "INDEX.txt").read_text().endswith(f" {digest} {filed[0].name}\n"))
            self.assertEqual(git(d, "log", "--format=%s"), f"prediction release-r2-deploy-run {digest[:8]}")
            code, out = quiet(predict.main, ["file", str(src), "--dir", str(d)])
            self.assertEqual(code, 1)
            self.assertIn("already filed", out)
            src.write_text(json.dumps({**predict.TEMPLATE, "name": "x", "filed_at": "2026-01-01T00:00:00Z"}))
            self.assertEqual(quiet(predict.main, ["file", str(src), "--dir", str(d)])[0], 1)


class Sweep(unittest.TestCase):
    def test_clear_busy_and_unreadable(self):
        routes = {**empty_sweep(), f"GET /repos/{REPO}/branches/release/pages": (200, {"commit": {"sha": A}})}
        with FakeGitHub(routes) as gh:
            code, out = quiet(sweep.main, ["--repo", REPO, "--branch", "release/pages"], api=api(gh))
        self.assertEqual(code, 0)
        self.assertIn(f"TIP release/pages {A}", out)
        routes[f"GET /repos/{REPO}/actions/runs?status=waiting&per_page=100"] = (200, {"workflow_runs": [
            {"id": 9, "path": ".github/workflows/deploy.yml", "head_sha": A}]})
        with FakeGitHub(routes) as gh:
            code, out = quiet(sweep.main, ["--repo", REPO], api=api(gh))
        self.assertEqual(code, 1)
        self.assertIn("BUSY run 9 waiting", out)
        with FakeGitHub({}) as gh:
            self.assertEqual(quiet(sweep.main, ["--repo", REPO], api=api(gh))[0], 2)


class StatusGate(unittest.TestCase):
    OK = {"components": [{"name": "Actions", "status": "operational"}, {"name": "Webhooks", "status": "operational"}],
          "incidents": []}

    def test_go_hold_and_unreadable(self):
        self.assertEqual(quiet(status_gate.main, [], reader=lambda u: self.OK)[0], 0)
        degraded = {**self.OK, "components": [{"name": "Actions", "status": "degraded_performance"}]}
        self.assertEqual(quiet(status_gate.main, [], reader=lambda u: degraded)[0], 1)
        hooks = {**self.OK, "incidents": [{"name": "Delayed webhooks", "status": "investigating", "components": []}]}
        code, out = quiet(status_gate.main, [], reader=lambda u: hooks)
        self.assertEqual(code, 1)
        self.assertIn("Delayed webhooks", out)

        def broken(u):
            raise OSError("down")
        self.assertEqual(quiet(status_gate.main, [], reader=broken)[0], 2)

    def test_waiting_reads_on_a_set_period_until_go_or_the_limit(self):
        answers = [{**self.OK, "incidents": [{"name": "Actions delays"}]}, self.OK]
        clock = [0.0]
        code, _ = quiet(status_gate.main, ["--every", "300", "--up-to", "7200"], reader=lambda u: answers.pop(0),
                        sleep=lambda s: clock.__setitem__(0, clock[0] + s), now=lambda: clock[0])
        self.assertEqual((code, clock[0]), (0, 300))
        code, _ = quiet(status_gate.main, ["--every", "300", "--up-to", "600"],
                        reader=lambda u: {**self.OK, "incidents": [{"name": "Actions delays"}]},
                        sleep=lambda s: clock.__setitem__(0, clock[0] + s), now=lambda: clock[0])
        self.assertEqual(code, 1)


class PreMerge(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.intent = {"schema": vr.SCHEMA, "environment": "github-pages", "branch": "release/pages",
                       "operation": "pages-deploy", "base_commit": A, "head_commit": B, "running_label": "none",
                       "target_label": "r1", "baseline": "none",
                       "exceptions": "baseline-none,pipeline-changed,workflows-changed"}
        self.msg = Path(self.t.name) / "MSG"
        self.msg.write_text(vr.message(self.intent))

    def tearDown(self):
        self.t.cleanup()

    def routes(self, pr=None, runs=None, tip=A, busy=False):
        pr = {"state": "open", "mergeable": True, "head": {"sha": B, "repo": {"full_name": REPO}},
              "base": {"ref": "release/pages"}, **(pr or {})}
        runs = runs if runs is not None else [
            {"path": ".github/workflows/ci.yml", "event": "push", "status": "completed", "conclusion": "success"},
            {"path": ".github/workflows/run-watcher.yml", "event": "pull_request", "status": "completed", "conclusion": "success"}]
        r = {f"GET /repos/{REPO}/pulls/5": (200, pr),
             f"GET /repos/{REPO}/actions/runs?head_sha={B}&per_page=100": (200, {"workflow_runs": runs}),
             f"GET /repos/{REPO}/branches/release/pages": (200, {"commit": {"sha": tip}}), **empty_sweep(),
             f"PUT /repos/{REPO}/pulls/5/merge": (200, {"merged": True, "sha": "d" * 40})}
        if busy:
            r[f"GET /repos/{REPO}/actions/runs?status=queued&per_page=100"] = (200, {"workflow_runs": [{"id": 1}]})
        return r

    def go(self, routes, *extra):
        with FakeGitHub(routes) as gh:
            code, out = quiet(premerge.main, ["--repo", REPO, "--pr", "5", "--sha", B, "--message-file", str(self.msg), *extra],
                              api=api(gh))
            return code, out, [q for q in gh.requests if q["method"] == "PUT"]

    def test_all_checks_pass_and_only_merge_merges_with_the_intent_as_message(self):
        code, out, puts = self.go(self.routes())
        self.assertEqual((code, puts), (0, []), out)
        self.assertEqual(out.count("CHECK"), 12)
        code, out, puts = self.go(self.routes(), "--merge")
        self.assertEqual(code, 0, out)
        body = json.loads(puts[0]["body"])
        title, block = vr.render(self.intent)
        self.assertEqual(body, {"sha": B, "merge_method": "merge", "commit_title": title, "commit_message": block})
        self.assertEqual(vr.parse(f"{title}\n\n{block}"), self.intent)       # the merge commit GitHub will write

    def test_any_failed_check_merges_nothing(self):
        failing = [self.routes(pr={"head": {"sha": A, "repo": {"full_name": REPO}}}),
                   self.routes(pr={"mergeable": None}),
                   self.routes(pr={"base": {"ref": "main"}}),
                   self.routes(runs=[{"path": ".github/workflows/ci.yml", "event": "push", "status": "completed",
                                      "conclusion": "success"}]),
                   self.routes(runs=[{"path": ".github/workflows/ci.yml", "event": "push", "status": "completed",
                                      "conclusion": "failure"},
                                     {"path": ".github/workflows/run-watcher.yml", "event": "pull_request",
                                      "status": "completed", "conclusion": "success"}]),
                   self.routes(tip="e" * 40),
                   self.routes(busy=True)]
        for n, routes in enumerate(failing):
            with self.subTest(case=n):
                code, out, puts = self.go(routes, "--merge")
                self.assertEqual((code, puts), (1, []), out)
                self.assertIn("PREMERGE=FAIL nothing merged", out)
        self.msg.write_text(vr.message(self.intent).replace("RELEASE ", "Release "))
        code, out, puts = self.go(self.routes(), "--merge")
        self.assertEqual((code, puts), (1, []))


class NameInAdvance(unittest.TestCase):
    def test_the_predicted_name_is_verify_s_name_and_compare_is_exact(self):
        with tempfile.TemporaryDirectory() as t:
            rel = Release(Path(t))
            self.assertEqual(rel.build().returncode, 0)
            name = nia.predict_name(rel.repo, rel.merge)
            self.assertEqual(name, vr.approval_name(rel.intent, rel.built["manifest_sha256"], set()))
            f = Path(t) / "NAME_PREDICTED.txt"
            f.write_text(name + "\n")
            jobs = {f"GET /repos/{REPO}/actions/runs/7/jobs?filter=latest&per_page=100":
                    (200, {"jobs": [{"name": "verify"}, {"name": name}]})}
            with FakeGitHub(jobs) as gh:
                self.assertEqual(quiet(nia.main, ["compare", "--name-file", str(f), "--repo", REPO, "--run-id", "7"],
                                       api=api(gh))[0], 0)
            jobs[f"GET /repos/{REPO}/actions/runs/7/jobs?filter=latest&per_page=100"] = (200, {"jobs": [{"name": name[:-1]}]})
            with FakeGitHub(jobs) as gh:
                self.assertEqual(quiet(nia.main, ["compare", "--name-file", str(f), "--repo", REPO, "--run-id", "7"],
                                       api=api(gh))[0], 1)


class ReadOnce(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.p = Path(self.t.name) / "p.json"
        self.pred = {**predict.TEMPLATE, "repo": REPO, "head_sha": B, "filed_at": "2026-01-01T00:00:00Z",
                     "expect": {"conclusion": "success", "jobs": {"gate": "success", "test / test suite": "success"},
                                "job_log_lines": {"test / test suite": [r"^RGP_TESTS full ran=\d+ passed=\d+ failed=0"]},
                                "approval_name": None, "receipt": {}}}
        self.p.write_text(json.dumps(self.pred))

    def tearDown(self):
        self.t.cleanup()

    def routes(self, created="2026-01-01T00:05:00Z", conclusion="success", log="RGP_TESTS full ran=5 passed=5 failed=0 errors=0 skipped=0\n"):
        run = {"id": 7, "path": ".github/workflows/deploy.yml", "event": "push", "head_branch": "release/pages",
               "head_sha": B, "status": "completed", "conclusion": conclusion, "created_at": created}
        return {f"GET /repos/{REPO}/actions/runs/7": (200, run),
                f"GET /repos/{REPO}/actions/runs?branch=release%2Fpages&event=push&per_page=50": (200, {"workflow_runs": [run]}),
                f"GET /repos/{REPO}/actions/runs/7/jobs?filter=latest&per_page=100": (200, {"jobs": [
                    {"id": 1, "name": "gate", "conclusion": "success"}, {"id": 2, "name": "test / test suite", "conclusion": "success"}]}),
                f"GET /repos/{REPO}/actions/jobs/2/logs": (302, b"", {"Location": "{base}/blob/2"}),
                "GET /blob/2": (200, ("2026-01-01T00:06:00.0000000Z " + log).encode())}

    def go(self, routes, *args, sleep=None):
        with FakeGitHub(routes) as gh:
            r = quiet(read_once.main, ["--prediction", str(self.p), "--repo", REPO, *args], api=api(gh), sleep=sleep)
            self.reqs = gh.requests
            return r

    def test_a_run_that_matches_its_prediction_reads_match(self):
        code, out = self.go(self.routes(), "--run-id", "7")
        self.assertEqual(code, 0, out)
        self.assertIn("READ=MATCH run 7", out)
        self.assertTrue(all("Authorization" not in q["headers"] for q in self.reqs if q["path"] == "/blob/2"))
        self.assertEqual(self.go(self.routes(), "--find")[0], 0)

    def test_any_difference_stops(self):
        for routes, why in ((self.routes(conclusion="failure"), "conclusion"),
                            (self.routes(created="2025-12-31T23:00:00Z"), "prediction filed before the run"),
                            (self.routes(log="RGP_TESTS full ran=5 passed=4 failed=1 errors=0 skipped=0\n"), "log of")):
            with self.subTest(why=why):
                code, out = self.go(routes, "--run-id", "7")
                self.assertEqual(code, 1)
                self.assertIn(f"DIFF {why}", out)

    def test_it_sleeps_once_until_the_set_time_and_refuses_an_unfiled_prediction(self):
        slept = []
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 120))
        self.go(self.routes(), "--run-id", "7", "--at", at, sleep=slept.append)
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 100)
        self.p.write_text(json.dumps({k: v for k, v in self.pred.items() if k != "filed_at"}))
        self.assertEqual(self.go(self.routes(), "--run-id", "7")[0], 1)


def receipt(files: dict) -> bytes:
    files = {k: (v if isinstance(v, bytes) else v.encode()) for k, v in files.items()}
    sums = "".join(f"{hashlib.sha256(v).hexdigest()}  {k}\n" for k, v in sorted(files.items()))
    return zip_bytes({**files, "SHA256SUMS": sums})


class Receipts(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.d = Path(self.t.name)
        self.files = {"STATUS.txt": "DEPLOYED\n", "BINDING.json": json.dumps({"verdict": "PASS", "commit": B,
                                                                              "manifest_sha256": "c" * 64, "target_label": "r2"}),
                      "MANIFEST.json": json.dumps({"commit": B, "site_tree": "e" * 40}),
                      "APPROVAL.json": json.dumps({"run_id": "77", "verdict": "PASS"})}
        (self.d / "r.zip").write_bytes(receipt(self.files))
        (self.d / "p.json").write_text(json.dumps({"expect": {"receipt": {"STATUS.txt": "DEPLOYED",
                                                                          "BINDING.json:verdict": "PASS"}}}))

    def tearDown(self):
        self.t.cleanup()

    def test_compare_matches_and_reports_the_zip_digest(self):
        code, out = quiet(compare.main, ["--prediction", str(self.d / "p.json"), "--receipt", str(self.d / "r.zip")])
        self.assertEqual(code, 0, out)
        self.assertIn(hashlib.sha256((self.d / "r.zip").read_bytes()).hexdigest(), out)

    def test_compare_finds_a_different_value_and_refuses_a_damaged_receipt(self):
        (self.d / "r.zip").write_bytes(receipt({**self.files, "STATUS.txt": "ROLLED_BACK\n"}))
        self.assertEqual(quiet(compare.main, ["--prediction", str(self.d / "p.json"), "--receipt", str(self.d / "r.zip")])[0], 1)
        damaged = receipt(self.files).replace(b"DEPLOYED", b"DEPLOYEE")
        (self.d / "r.zip").write_bytes(damaged)
        self.assertEqual(quiet(compare.main, ["--prediction", str(self.d / "p.json"), "--receipt", str(self.d / "r.zip")])[0], 2)

    def test_compare_downloads_the_receipt_without_sending_the_token_to_storage(self):
        routes = {f"GET /repos/{REPO}/actions/runs/77/artifacts?name=receipt-77-1": (200, {"artifacts": [{"id": 3}]}),
                  f"GET /repos/{REPO}/actions/artifacts/3/zip": (302, b"", {"Location": "{base}/blob/3"}),
                  "GET /blob/3": (200, receipt(self.files))}
        with FakeGitHub(routes) as gh:
            code, _ = quiet(compare.main, ["--prediction", str(self.d / "p.json"), "--repo", REPO, "--run-id", "77"], api=api(gh))
            self.assertEqual(code, 0)
            self.assertNotIn("Authorization", [q for q in gh.requests if q["path"] == "/blob/3"][0]["headers"])


class StateRecord(unittest.TestCase):
    def test_a_released_commit_becomes_the_running_state_and_only_a_descendant_may_follow(self):
        with tempfile.TemporaryDirectory() as t:
            repo = new_repo(Path(t) / "r")
            c1 = commit(repo, "one", {"release-state.json": json.dumps({"about": "x", "schema": "rgp-release-state/1",
                                                                        "running_commit": None, "running_label": "none",
                                                                        "site_tree": None, "recorded_from_run": None})})
            c2 = commit(repo, "two", {"f": "2"})
            files = {"STATUS.txt": "DEPLOYED\n", "MANIFEST.json": json.dumps({"commit": c2, "site_tree": "e" * 40}),
                     "BINDING.json": json.dumps({"verdict": "PASS", "commit": c2, "manifest_sha256": "c" * 64,
                                                 "target_label": "r2"}),
                     "APPROVAL.json": json.dumps({"run_id": "77"})}
            z = Path(t) / "r.zip"
            z.write_bytes(receipt(files))
            state = repo / "release-state.json"
            code, out = quiet(record_state.main, ["--receipt", str(z), "--state", str(state), "--git"])
            self.assertEqual(code, 0, out)
            s = json.loads(state.read_text())
            self.assertEqual((s["about"], s["running_commit"], s["running_label"], s["recorded_from_run"]), ("x", c2, "r2", "77"))
            self.assertEqual(git(repo, "log", "-1", "--format=%s"), f"release state: r2 {c2[:8]}")
            files["MANIFEST.json"] = json.dumps({"commit": c1, "site_tree": "e" * 40})
            files["BINDING.json"] = json.dumps({"verdict": "PASS", "commit": c1, "manifest_sha256": "c" * 64,
                                                "target_label": "r3"})
            z.write_bytes(receipt(files))
            code, out = quiet(record_state.main, ["--receipt", str(z), "--state", str(state)])
            self.assertEqual(code, 1)
            self.assertIn("does not descend", out)
            z.write_bytes(receipt({**files, "STATUS.txt": "ROLLED_BACK\n"}))
            self.assertEqual(quiet(record_state.main, ["--receipt", str(z), "--state", str(state)])[0], 1)


if __name__ == "__main__":
    unittest.main()
