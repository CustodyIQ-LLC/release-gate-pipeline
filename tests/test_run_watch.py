# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The run watcher: "not yet" is a wait, "never" is a recorded NOT_STARTED, a failed read is UNREADABLE, no record
at all is MISSING, and the release check refuses anything but a confirmation (verify's side is in
test_verify_release.py)."""

import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

from support import GATE, FakeGitHub, commit, git, jobs, load, new_repo, outputs, run, steps, workflow, zip_bytes

rw = load(GATE / "run_watch.py")
REPO = "octo/site"
A, B, M = "a" * 40, "b" * 40, "c" * 40
CFG = {"limit_s": 600, "poll_s": 20, "read_timeout_s": 30, "alert_login": ""}
T0 = 1_800_000_000  # a fixed clock


def iso(t):
    return rw.iso(t)


def a_run(rid, path=rw.CI, sha=A, branch="main", created=T0 + 5, event="push", repo=REPO):
    return {"id": rid, "path": path, "event": event, "head_sha": sha, "head_branch": branch, "created_at": iso(created),
            "repository": {"full_name": repo}, "head_repository": {"full_name": repo}, "status": "queued"}


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class ListApi:
    """Answers both run lists from ``runs_at(t)``; ``fail_at(t)`` makes a read fail."""
    repo = REPO

    def __init__(self, clock, runs_at, fail_at=lambda t: False):
        self.clock, self.runs_at, self.fail_at = clock, runs_at, fail_at

    def get(self, q):
        if self.fail_at(self.clock.t):
            raise rw.ApiError("GET actions/runs: URLError")
        return {"workflow_runs": self.runs_at(self.clock.t)}


def head_exp(sha=A, branch="main", anchor=T0):
    return {"pr": 7, "action": "opened", "push": "head", "workflow": rw.workflow_for(branch),
            "kind": rw.KIND[rw.workflow_for(branch)], "event": "push", "head_sha": sha, "head_branch": branch,
            "anchor": iso(anchor)}


class Config(unittest.TestCase):
    def test_the_shipped_config_loads_with_a_ten_minute_limit_and_no_login(self):
        c = rw.load_config()
        self.assertEqual((c["limit_s"], c["poll_s"], c["alert_login"]), (600, 20, ""))

    def test_out_of_range_unknown_or_malformed_values_are_refused(self):
        base = json.loads((GATE / "run_watch.json").read_text())
        with tempfile.TemporaryDirectory() as t:
            for bad in ({"limit_s": 59}, {"limit_s": 3601}, {"limit_s": True}, {"poll_s": 4}, {"extra": 1},
                        {"alert_login": "-bad"}, {"alert_login": "a b"}, {"schema": "other/1"}):
                p = Path(t) / "c.json"
                p.write_text(json.dumps({**base, **bad}))
                with self.assertRaises(ValueError, msg=bad):
                    rw.load_config(p)


class Expectation(unittest.TestCase):
    def test_a_head_on_a_working_branch_expects_a_ci_push_run(self):
        e = rw.expectation({"action": "opened", "pull_request": {"number": 3, "updated_at": iso(T0),
                                                                 "head": {"sha": A, "ref": "main"}}})
        self.assertEqual((e["workflow"], e["kind"], e["head_sha"], e["head_branch"], e["push"]), (rw.CI, "ci", A, "main", "head"))

    def test_a_head_on_a_release_branch_expects_a_deploy_run(self):
        e = rw.expectation({"action": "synchronize", "pull_request": {"number": 3, "head": {"sha": A, "ref": "release/pages"}}})
        self.assertEqual(e["workflow"], rw.DEPLOY)

    def test_a_merge_expects_a_deploy_run_on_the_merge_commit_and_the_base_branch(self):
        e = rw.expectation({"action": "closed", "pull_request": {"number": 3, "merged": True, "merge_commit_sha": M,
                                                                 "merged_at": iso(T0), "base": {"ref": "release/pages"}}})
        self.assertEqual((e["workflow"], e["head_sha"], e["head_branch"], e["push"], e["anchor"]),
                         (rw.DEPLOY, M, "release/pages", "merge", iso(T0)))

    def test_closed_without_a_merge_expects_nothing_and_a_thin_payload_is_read_again(self):
        self.assertIsNone(rw.expectation({"action": "closed", "pull_request": {"number": 3, "merged": False}}))
        e = rw.expectation({"action": "closed", "pull_request": {"number": 3}},
                           fetch_pr=lambda n: {"merged": True, "merge_commit_sha": M, "base": {"ref": "release/pages"}})
        self.assertEqual(e["head_sha"], M)

    def test_unknown_actions_and_malformed_events_are_refused(self):
        for ev in ({"action": "labeled", "pull_request": {"number": 1}}, {"action": "opened"},
                   {"action": "opened", "pull_request": {"number": 1, "head": {"sha": "abc", "ref": "main"}}}):
            with self.assertRaises(ValueError):
                rw.expectation(ev)


class Watch(unittest.TestCase):
    def go(self, runs_at, fail_at=lambda t: False, exp=None):
        c = Clock(T0)
        return rw.watch(ListApi(c, runs_at, fail_at), exp or head_exp(), CFG, now=c.now, sleep=c.sleep, log=lambda s: None), c

    def test_a_run_already_there_is_confirmed_on_the_first_read(self):
        rec, _ = self.go(lambda t: [a_run(1)])
        self.assertEqual((rec["state"], rec["run"]["id"], rec["reads"]), ("CONFIRMED", 1, 1))

    def test_not_yet_is_a_wait_and_a_run_that_starts_before_the_deadline_is_confirmed(self):
        rec, c = self.go(lambda t: [a_run(2, created=T0 + 300)] if t >= T0 + 300 else [])
        self.assertEqual(rec["state"], "CONFIRMED")
        self.assertGreater(rec["reads"], 10)
        self.assertLess(c.t, T0 + 600)

    def test_never_is_not_started_after_the_deadline_and_a_late_run_is_kept_as_late(self):
        rec, c = self.go(lambda t: [a_run(3, created=T0 + 753)] if t >= T0 + 753 else [])
        self.assertEqual(rec["state"], "NOT_STARTED")
        self.assertEqual(rec["deadline"], iso(T0 + 600))
        self.assertEqual(rec["late_runs"], [])            # decided at the first complete read past the deadline
        rec2, _ = self.go(lambda t: [a_run(4, created=T0 + 601)] if t >= T0 + 600 else [])
        self.assertEqual((rec2["state"], [r["id"] for r in rec2["late_runs"]]), ("NOT_STARTED", [4]))

    def test_reads_that_fail_after_the_deadline_end_unreadable_never_not_started_or_confirmed(self):
        rec, _ = self.go(lambda t: [], fail_at=lambda t: True)
        self.assertEqual(rec["state"], "UNREADABLE")
        self.assertTrue(rec["read_errors"])

    def test_runs_of_another_workflow_branch_event_or_repository_do_not_count(self):
        others = [a_run(5, path=rw.DEPLOY), a_run(6, branch="other"), a_run(7, event="workflow_dispatch"),
                  a_run(8, repo="someone/fork"), a_run(9, sha=B)]
        rec, _ = self.go(lambda t: others)
        self.assertEqual(rec["state"], "NOT_STARTED")

    def test_an_anchor_in_the_future_falls_back_to_the_watch_start(self):
        rec, _ = self.go(lambda t: [a_run(1)], exp=head_exp(anchor=T0 + 3600))
        self.assertEqual(rec["anchor_source"], "watch start")


class RecordAndAlert(unittest.TestCase):
    def test_the_record_round_trips_and_a_changed_record_is_refused(self):
        with tempfile.TemporaryDirectory() as t:
            rw.write_record(Path(t), {"schema": rw.SCHEMA, "state": "CONFIRMED"})
            files = {n: (Path(t) / n).read_bytes() for n in ("RUN_WATCH.json", "SHA256SUMS")}
        self.assertEqual(rw.read_record(zip_bytes(files))["state"], "CONFIRMED")
        files["RUN_WATCH.json"] = files["RUN_WATCH.json"].replace(b"CONFIRMED", b"NOT_STARTED")
        with self.assertRaises(ValueError):
            rw.read_record(zip_bytes(files))

    def test_the_alert_names_the_owner_once_or_nobody(self):
        rec = {"expected": head_exp(), "state": "NOT_STARTED", "deadline": iso(T0 + 600), "limit_s": 600,
               "anchor": iso(T0), "late_runs": []}
        body = rw.alert_body(rec, "release-owner", "https://example.invalid/run/1")
        self.assertEqual(body.count("@release-owner"), 1)
        self.assertIn("NOT STARTED", body)
        self.assertNotIn("@", rw.alert_body(rec, "", "https://example.invalid/run/1"))
        self.assertIn("NO RECORD", rw.alert_body(None, "", "https://example.invalid/run/1"))


class FakeArtifacts:
    """actions/artifacts and actions/runs answers for parent_state, in memory."""
    repo = REPO

    def __init__(self, arts, runs, blobs, fail=False):
        self.arts, self.runs, self.blobs, self.fail = arts, runs, blobs, fail

    def get(self, q):
        if self.fail:
            raise rw.ApiError("GET actions/artifacts: URLError")
        if q.startswith("actions/artifacts?"):
            name = re.search(r"name=([^&]+)", q).group(1)
            return {"artifacts": [a for a in self.arts if a["name"] == name]}
        return self.runs[int(q.rsplit("/", 1)[1])]

    def download(self, path):
        return self.blobs[int(path.split("/")[2])]


def watched(art_id, run_id, sha, workflow, state, name=None, run_path=rw.WATCHER, event="pull_request", rec_run=None):
    kind = rw.KIND[workflow]
    rec = {"schema": rw.SCHEMA, "state": state, "expected": {"workflow": workflow, "head_sha": sha, "event": "push"},
           "watcher": {"run_id": rec_run if rec_run is not None else run_id}}
    text = (json.dumps(rec) + "\n").encode()
    art = {"id": art_id, "name": name or f"run-watch-{kind}-{sha}", "workflow_run": {"id": run_id}}
    run_ = {"id": run_id, "path": run_path, "event": event, "repository": {"full_name": REPO},
            "head_repository": {"full_name": REPO}}
    return art, run_, zip_bytes({"RUN_WATCH.json": text, "SHA256SUMS": f"{rw.sha256(text)}  RUN_WATCH.json\n"})


def fake(*items, fail=False):
    return FakeArtifacts([i[0] for i in items], {i[1]["id"]: i[1] for i in items}, {i[0]["id"]: i[2] for i in items}, fail)


class ReleaseCheck(unittest.TestCase):
    def test_both_parents_confirmed_is_confirmed(self):
        api = fake(watched(1, 11, A, rw.DEPLOY, "CONFIRMED"), watched(2, 12, B, rw.CI, "CONFIRMED"))
        self.assertEqual(rw.release_check(api, A, B)["state"], "CONFIRMED")

    def test_no_record_is_missing_and_missing_wins(self):
        api = fake(watched(2, 12, B, rw.CI, "NOT_STARTED"))
        out = rw.release_check(api, A, B)
        self.assertEqual((out["state"], out["parents"]["base"]["state"]), ("MISSING", "MISSING"))

    def test_a_recorded_not_started_wins_over_a_confirmation_of_the_same_push(self):
        api = fake(watched(1, 11, A, rw.DEPLOY, "CONFIRMED"), watched(3, 13, A, rw.DEPLOY, "NOT_STARTED"),
                   watched(2, 12, B, rw.CI, "CONFIRMED"))
        self.assertEqual(rw.release_check(api, A, B)["state"], "NOT_STARTED")

    def test_records_from_other_runs_or_for_other_commits_never_confirm(self):
        not_watcher = watched(1, 11, A, rw.DEPLOY, "CONFIRMED", run_path=rw.CI)
        self.assertEqual(rw.parent_state(fake(not_watcher), A, rw.DEPLOY)["state"], "MISSING")
        not_pr = watched(1, 11, A, rw.DEPLOY, "CONFIRMED", event="push")
        self.assertEqual(rw.parent_state(fake(not_pr), A, rw.DEPLOY)["state"], "MISSING")
        other_commit = watched(1, 11, B, rw.DEPLOY, "CONFIRMED", name=f"run-watch-deploy-{A}")
        self.assertEqual(rw.parent_state(fake(other_commit), A, rw.DEPLOY)["state"], "UNREADABLE")
        other_run = watched(1, 11, A, rw.DEPLOY, "CONFIRMED", rec_run=99)
        self.assertEqual(rw.parent_state(fake(other_run), A, rw.DEPLOY)["state"], "UNREADABLE")

    def test_an_expired_record_is_ignored_and_a_failed_listing_is_unreadable(self):
        art, run_, blob = watched(1, 11, A, rw.DEPLOY, "CONFIRMED")
        art["expired"] = True
        self.assertEqual(rw.parent_state(fake((art, run_, blob)), A, rw.DEPLOY)["state"], "MISSING")
        self.assertEqual(rw.parent_state(fake(fail=True), A, rw.DEPLOY)["state"], "UNREADABLE")


class Entry(unittest.TestCase):
    """main() as the workflow runs it: a subprocess, against a loopback fake of the GitHub API."""

    def test_watch_confirms_and_records_and_alert_posts_nothing(self):
        now = int(time.time())       # main() runs on the real clock
        with tempfile.TemporaryDirectory() as t, FakeGitHub({
                f"GET /repos/{REPO}/actions/runs": (200, {"workflow_runs": [a_run(41, created=now - 5)]})}) as gh:
            ev = Path(t) / "event.json"
            ev.write_text(json.dumps({"action": "opened", "pull_request": {"number": 5, "updated_at": iso(now - 10),
                                                                           "head": {"sha": A, "ref": "main"}}}))
            o = Path(t) / "out"
            r = run([sys.executable, "-B", "-I", str(GATE / "run_watch.py"), "watch"], cwd=Path(t), RGP_TOKEN="tkn",
                    GITHUB_API_URL=gh.url, GITHUB_REPOSITORY=REPO, GITHUB_EVENT_PATH=ev, GITHUB_OUTPUT=o,
                    RGP_RUN_WATCH_DIR=Path(t) / "rec", GITHUB_RUN_ID="77", GITHUB_RUN_ATTEMPT="1")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(outputs(o)["state"], "CONFIRMED")
            self.assertEqual(outputs(o)["artifact"], f"run-watch-ci-{A}")
            rec = json.loads((Path(t) / "rec" / "RUN_WATCH.json").read_text())
            self.assertEqual((rec["watcher"]["run_id"], rec["run"]["id"]), (77, 41))
            self.assertTrue(all(q["headers"].get("Authorization") == "Bearer tkn" for q in gh.requests))
            self.assertNotIn("tkn", r.stdout + r.stderr)
            r = run([sys.executable, "-B", "-I", str(GATE / "run_watch.py"), "alert"], cwd=Path(t), RGP_TOKEN="tkn",
                    GITHUB_API_URL=gh.url, GITHUB_REPOSITORY=REPO, GITHUB_EVENT_PATH=ev, RGP_RUN_WATCH_DIR=Path(t) / "rec")
            self.assertEqual(r.returncode, 0)
            self.assertFalse([q for q in gh.requests if q["method"] == "POST"])

    def test_a_watch_that_cannot_finish_still_writes_an_unreadable_record_and_alerts(self):
        with tempfile.TemporaryDirectory() as t, FakeGitHub({
                f"POST /repos/{REPO}/issues/5/comments": (201, {})}) as gh:
            ev = Path(t) / "event.json"
            ev.write_text(json.dumps({"action": "opened", "pull_request": {"number": 5, "head": {"sha": "zz", "ref": "main"}}}))
            common = dict(RGP_TOKEN="tkn", GITHUB_API_URL=gh.url, GITHUB_REPOSITORY=REPO, GITHUB_EVENT_PATH=ev,
                          RGP_RUN_WATCH_DIR=Path(t) / "rec", GITHUB_RUN_ID="78", GITHUB_RUN_ATTEMPT="1")
            r = run([sys.executable, "-B", "-I", str(GATE / "run_watch.py"), "watch"], cwd=Path(t), **common)
            self.assertEqual(r.returncode, 1)
            rec = json.loads((Path(t) / "rec" / "RUN_WATCH.json").read_text())
            self.assertEqual((rec["state"], rec["watcher"]["run_id"]), ("UNREADABLE", 78))
            r = run([sys.executable, "-B", "-I", str(GATE / "run_watch.py"), "alert"], cwd=Path(t), **common)
            self.assertEqual(r.returncode, 0, r.stdout)
            post = [q for q in gh.requests if q["method"] == "POST"]
            self.assertEqual(len(post), 1)
            self.assertIn("NO RECORD", json.loads(post[0]["body"])["body"])

    def test_release_check_reads_both_parents_and_never_sends_the_token_to_storage(self):
        with tempfile.TemporaryDirectory() as t:
            repo = new_repo(Path(t) / "r", "release/pages")
            a = commit(repo, "base", {"x": "1"})
            git(repo, "checkout", "-q", "-b", "main")
            b = commit(repo, "head", {"x": "2"})
            git(repo, "checkout", "-q", "release/pages")
            git(repo, "merge", "-q", "--no-ff", "-m", "merge", "main")
            m = git(repo, "rev-parse", "HEAD")
            routes = {}
            for art_id, run_id, sha, wf in ((1, 11, a, rw.DEPLOY), (2, 12, b, rw.CI)):
                art, run_, blob = watched(art_id, run_id, sha, wf, "CONFIRMED")
                routes[f"GET /repos/{REPO}/actions/artifacts?name={art['name']}&per_page=100"] = (200, {"artifacts": [art]})
                routes[f"GET /repos/{REPO}/actions/runs/{run_id}"] = (200, run_)
                routes[f"GET /repos/{REPO}/actions/artifacts/{art_id}/zip"] = (302, b"", {"Location": f"{{base}}/storage/{art_id}"})
                routes[f"GET /storage/{art_id}"] = (200, blob)
            with FakeGitHub(routes) as gh:
                o = Path(t) / "out"
                r = run([sys.executable, "-B", "-I", str(GATE / "run_watch.py"), "release-check"], cwd=repo,
                        RGP_TOKEN="tkn", GITHUB_API_URL=gh.url, GITHUB_REPOSITORY=REPO, GITHUB_SHA=m, GITHUB_OUTPUT=o,
                        RGP_VERIFY_RECORD_DIR=Path(t) / "v")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(outputs(o), {"state": "CONFIRMED", "base": a, "head": b})
                storage = [q for q in gh.requests if q["path"].startswith("/storage/")]
                self.assertEqual(len(storage), 2)
                self.assertTrue(all("Authorization" not in q["headers"] for q in storage))
            o2 = Path(t) / "out2"
            r = run([sys.executable, "-B", "-I", str(GATE / "run_watch.py"), "release-check"], cwd=repo,
                    RGP_TOKEN="tkn", GITHUB_API_URL="http://127.0.0.1:9", GITHUB_REPOSITORY=REPO, GITHUB_SHA=a,
                    GITHUB_OUTPUT=o2, RGP_VERIFY_RECORD_DIR=Path(t) / "v")
            self.assertEqual(outputs(o2)["state"], "MALFORMED")      # not a merge: never a pass


class WorkflowFile(unittest.TestCase):
    def test_the_watcher_workflow_watches_every_push_into_the_release_branch_and_alerts_only_on_failure(self):
        wf = workflow("run-watcher.yml")
        self.assertIn("types: [opened, synchronize, reopened, ready_for_review, closed]", wf)
        self.assertIn('branches: ["release/pages"]', wf)
        self.assertEqual(rw.RELEASE_BRANCHES, ("release/pages",))
        self.assertRegex(wf, r"\npermissions: \{\}\n")
        job = jobs(wf)["watch"]
        self.assertIn("    name: run-watcher\n", job)
        self.assertGreater(int(re.search(r"timeout-minutes: (\d+)", job).group(1)) * 60, 3600)
        s = steps(job)
        self.assertIn("python3 -B -I gate/run_watch.py watch", s[1])
        self.assertIn("if: always()", s[2])
        self.assertIn("if: failure()", s[3])
        self.assertIn("gate/run_watch.py alert", s[3])
        self.assertNotRegex(wf, r"\b600\b")      # the limit lives in gate/run_watch.json only

    def test_verify_reads_the_watcher_before_the_verdict_and_hands_it_only_its_state_and_parents(self):
        s = steps(jobs(workflow("deploy.yml"))["verify"])
        self.assertIn("run: python3 -B -I gate/run_watch.py release-check", s[2])
        self.assertNotIn("if:", s[2])
        self.assertNotIn("continue-on-error", s[2])
        env = re.findall(r"RGP_RUN_WATCH_(\w+): \$\{\{ steps\.runwatch\.outputs\.(\w+) \}\}", s[3])
        self.assertEqual(env, [("STATE", "state"), ("BASE", "base"), ("HEAD", "head")])


if __name__ == "__main__":
    unittest.main()
