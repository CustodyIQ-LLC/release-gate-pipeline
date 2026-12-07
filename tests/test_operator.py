# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The operator: the binding before any credential, the verified operation's steps in order, the time budget, the
live check, rollback and escalation, signals, and the hashed receipt. The live site is a loopback HTTP server."""

import functools
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from release_fixture import CONFIG, STATE0, V1, V2, vr
from support import GATE, commit, env as mkenv, git, load, new_repo, outputs

op = load(GATE / "operator.py")
ACTOR = "release-bot[bot]"


class Site:
    """Serves a directory (the 'live' site) or hangs on every request."""

    def __init__(self, directory=None, hang=0.0):
        class H(SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if hang:
                    time.sleep(hang)
                return super().do_GET()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=str(directory or ".")))
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Op(unittest.TestCase):
    def setUp(self, state_running=True, site=V2):
        self.t = tempfile.TemporaryDirectory()
        d = Path(self.t.name)
        self.repo = new_repo(d / "repo")
        self.prev = commit(self.repo, "previous release", {"gate/release_config.json": json.dumps(CONFIG),
                                                           "release-state.json": json.dumps(STATE0),
                                                           "site/index.html": V1})
        state = {**STATE0, "running_commit": self.prev, "running_label": "r1",
                 "site_tree": git(self.repo, "rev-parse", f"{self.prev}:site")} if state_running else STATE0
        self.intent = {"schema": vr.SCHEMA, "environment": "github-pages", "branch": "release/pages",
                       "operation": "pages-deploy", "base_commit": self.prev, "head_commit": self.prev,
                       "running_label": state["running_label"], "target_label": "r2", "baseline": "none",
                       "exceptions": "none"}
        (d / "msg").write_text(vr.message(self.intent))
        (self.repo / "site" / "index.html").write_text(site)
        (self.repo / "release-state.json").write_text(json.dumps(state))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-F", str(d / "msg"))
        self.sha = git(self.repo, "rev-parse", "HEAD")
        self.rel, self.rc, self.out = d / "release", d / "receipt", d / "o"
        b = subprocess.run([sys.executable, "-B", "-I", str(GATE / "build_release.py"), "--out", str(self.rel)],
                           cwd=self.repo, capture_output=True, text=True, env=mkenv(GITHUB_SHA=self.sha))
        assert b.returncode == 0, b.stdout
        self.digest = hashlib.sha256((self.rel / "MANIFEST.json").read_bytes()).hexdigest()
        self.operation = json.loads((self.rel / "MANIFEST.json").read_text())["operation"]
        self.sites = []

    def tearDown(self):
        for s in self.sites:
            s.close()
        self.t.cleanup()

    def site(self, directory=None, hang=0.0):
        s = Site(directory, hang)
        self.sites.append(s)
        return s.url

    def env(self, **over):
        e = {"RGP_RECEIPT_DIR": self.rc, "RGP_RELEASE_DIR": self.rel, "GITHUB_SHA": self.sha, "GITHUB_ACTOR": ACTOR,
             "GITHUB_TRIGGERING_ACTOR": ACTOR, "RGP_RELEASE_ACTOR": ACTOR, "RGP_VERIFIED_MANIFEST_SHA256": self.digest,
             "RGP_VERIFIED_OPERATION": self.operation, "RGP_VERIFIED_TARGET_LABEL": "r2",
             "RGP_VERIFIED_INTENT_SHA256": vr.intent_sha256(self.intent), "RGP_JOB_START": str(int(time.time())),
             "GITHUB_OUTPUT": self.out, "GITHUB_RUN_ID": "42", "RGP_PAGES_DIR": Path(self.t.name) / "pages",
             "RGP_PAGES_PREVIOUS_DIR": Path(self.t.name) / "pages-previous"}
        e.update(over)
        return e

    def op(self, *args, **over):
        if self.out.exists():
            self.out.unlink()
        return subprocess.run([sys.executable, "-B", "-I", str(GATE / "operator.py"), *args], cwd=self.repo,
                              capture_output=True, text=True, env=mkenv(**self.env(**over)), timeout=60)

    def status(self):
        return (self.rc / "STATUS.txt").read_text().strip()

    def steps_(self):
        return json.loads((self.rc / "STEPS.json").read_text())


class Binding(Op):
    def test_the_verified_release_binds(self):
        r = self.op("bind")
        self.assertEqual(r.returncode, 0, r.stdout)
        b = json.loads((self.rc / "BINDING.json").read_text())
        self.assertEqual((b["verdict"], b["manifest_sha256"], b["operation"], b["target_label"]),
                         ("PASS", self.digest, "pages-deploy", "r2"))
        self.assertEqual(self.steps_()["done"], ["bind"])

    def test_anything_not_verified_does_not_bind(self):
        cases = [({"RGP_VERIFIED_MANIFEST_SHA256": "0" * 64}, "manifest digest = verify's"),
                 ({"RGP_VERIFIED_OPERATION": "noop-probe"}, "manifest operation = verify's"),
                 ({"RGP_VERIFIED_INTENT_SHA256": "0" * 64}, "intent digest = verify's"),
                 ({"RGP_VERIFIED_TARGET_LABEL": "r9"}, "intent target_label = verify's"),
                 ({"GITHUB_ACTOR": "someone"}, "actor = the release actor"),
                 ({"GITHUB_TRIGGERING_ACTOR": "someone"}, "triggering actor = the release actor"),
                 ({"RGP_JOB_START": "soon"}, "RGP_JOB_START"),
                 ({"RGP_JOB_START": str(int(time.time()) - 1600)}, "the deadline has passed")]
        for over, why in cases:
            with self.subTest(why=why):
                r = self.op("bind", **over)
                self.assertEqual(r.returncode, 1, r.stdout)
                b = json.loads((self.rc / "BINDING.json").read_text())
                self.assertEqual(b["verdict"], "STOP")
                self.assertTrue(any(why in x for x in b["reasons"]), b["reasons"])
                self.assertFalse((self.rc / "STEPS.json").exists())

    def test_a_changed_release_file_does_not_bind(self):
        (self.rel / "site" / "index.html").write_text("other")
        r = self.op("bind")
        self.assertEqual(r.returncode, 1)
        self.assertIn("release files = the manifest's", r.stdout)

    def test_no_binding_means_no_step_and_finish_stops_before_bind(self):
        self.assertEqual(self.op("step", "stage").returncode, 1)
        r = self.op("finish")
        self.assertEqual((r.returncode, self.status()), (1, "STOPPED_BEFORE_BIND"))


class Steps(Op):
    def test_steps_run_only_in_the_verified_order(self):
        self.op("bind")
        r = self.op("step", "confirm")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not the next step of the verified operation (next: stage)", r.stdout)
        self.assertEqual(self.op("step", "probe").returncode, 1)
        self.assertEqual(self.op("step", "rollback-stage").returncode, 1)
        self.assertEqual(self.op("step", "nonsense").returncode, 1)
        self.assertEqual(self.op("step", "stage").returncode, 0)
        self.assertEqual(self.op("step", "stage").returncode, 1)

    def test_a_deploy_that_the_live_check_confirms_is_deployed_with_a_whole_receipt(self):
        self.op("bind")
        self.op("step", "stage")
        url = self.site(Path(self.t.name) / "pages")
        r = self.op("step", "confirm", RGP_PAGES_OUTCOME="success", RGP_PAGE_URL=url)
        self.assertEqual(r.returncode, 0, r.stdout)
        r = self.op("finish", RGP_PAGES_OUTCOME="success")
        self.assertEqual((r.returncode, self.status()), (0, "DEPLOYED"))
        sums = (self.rc / "SHA256SUMS").read_text().splitlines()
        listed = {line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in sums}
        actual = {str(p.relative_to(self.rc)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in self.rc.rglob("*") if p.is_file() and p.name != "SHA256SUMS"}
        self.assertEqual(listed, actual)
        self.assertIn("CONFIRM.json", listed)

    def test_a_failed_live_check_rolls_back_to_the_running_release(self):
        self.op("bind")
        self.op("step", "stage")
        wrong = Path(self.t.name) / "wrong"
        wrong.mkdir()
        (wrong / "index.html").write_text("stale")
        r = self.op("step", "confirm", RGP_PAGES_OUTCOME="success", RGP_PAGE_URL=self.site(wrong))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(outputs(self.out)["rollback"], "yes")
        self.assertEqual(self.op("step", "rollback-stage").returncode, 0)
        self.assertEqual((Path(self.t.name) / "pages-previous" / "index.html").read_text(), V1)
        r = self.op("step", "rollback-confirm", RGP_PAGES_OUTCOME="success",
                    RGP_PAGE_URL=self.site(Path(self.t.name) / "pages-previous"))
        self.assertEqual(r.returncode, 0, r.stdout)
        r = self.op("finish", RGP_PAGES_OUTCOME="success")
        self.assertEqual((r.returncode, self.status()), (1, "ROLLED_BACK"))

    def test_a_rollback_that_fails_escalates(self):
        self.op("bind")
        self.op("step", "stage")
        wrong = Path(self.t.name) / "wrong"
        wrong.mkdir()
        (wrong / "index.html").write_text("stale")
        self.op("step", "confirm", RGP_PAGES_OUTCOME="success", RGP_PAGE_URL=self.site(wrong))
        self.op("step", "rollback-stage")
        r = self.op("step", "rollback-confirm", RGP_PAGES_OUTCOME="failure", RGP_PAGE_URL=self.site(wrong))
        self.assertEqual(r.returncode, 1)
        r = self.op("finish", RGP_PAGES_OUTCOME="success")
        self.assertEqual((r.returncode, self.status()), (1, "ESCALATED"))
        self.assertIn("::error::ESCALATED", r.stdout)

    def test_a_failed_publish_changes_nothing_and_asks_for_no_rollback(self):
        self.op("bind")
        self.op("step", "stage")
        r = self.op("step", "confirm", RGP_PAGES_OUTCOME="failure", RGP_PAGE_URL="")
        self.assertEqual((r.returncode, outputs(self.out)["rollback"]), (1, "no"))
        self.assertEqual(self.op("step", "rollback-stage").returncode, 1)
        r = self.op("finish", RGP_PAGES_OUTCOME="failure")
        self.assertEqual((r.returncode, self.status()), (1, "STOPPED_NO_CHANGE"))

    def test_a_step_past_the_deadline_fails(self):
        self.op("bind")
        b = json.loads((self.rc / "BUDGET.json").read_text())
        b["deadline_epoch"] = int(time.time()) - 1
        (self.rc / "BUDGET.json").write_text(json.dumps(b))
        r = self.op("step", "stage")
        self.assertEqual(r.returncode, 1)
        self.assertIn("time budget exhausted", r.stdout)

    def test_a_signal_during_the_live_check_is_recorded_and_escalates(self):
        self.op("bind")
        self.op("step", "stage")
        url = self.site(hang=20)
        p = subprocess.Popen([sys.executable, "-B", "-I", str(GATE / "operator.py"), "step", "confirm"], cwd=self.repo,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=mkenv(**self.env(RGP_PAGES_OUTCOME="success", RGP_PAGE_URL=url)))
        time.sleep(1.5)
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM, out)
        self.assertEqual(self.steps_()["signal"], "SIGTERM during confirm")
        r = self.op("finish", RGP_PAGES_OUTCOME="success")
        self.assertEqual(self.status(), "ESCALATED")


class NoRunningRelease(Op):
    def setUp(self):
        super().setUp(state_running=False)

    def test_with_nothing_to_roll_back_to_a_failed_live_check_escalates(self):
        self.op("bind")
        self.op("step", "stage")
        wrong = Path(self.t.name) / "wrong"
        wrong.mkdir()
        (wrong / "index.html").write_text("stale")
        self.op("step", "confirm", RGP_PAGES_OUTCOME="success", RGP_PAGE_URL=self.site(wrong))
        r = self.op("step", "rollback-stage")
        self.assertIn("no running release to roll back to", r.stdout)
        self.op("finish", RGP_PAGES_OUTCOME="success")
        self.assertEqual(self.status(), "ESCALATED")


class Noop(Op):
    def setUp(self):
        super().setUp(site=V1)

    def test_a_noop_probe_runs_the_chain_and_deploys_nothing(self):
        self.assertEqual(self.operation, "noop-probe")
        self.assertEqual(self.op("bind").returncode, 0)
        self.assertEqual(self.op("step", "stage").returncode, 1)
        self.assertEqual(self.op("step", "probe").returncode, 0)
        r = self.op("finish")
        self.assertEqual((r.returncode, self.status()), (0, "NOTHING_TO_DEPLOY"))


class Rules(unittest.TestCase):
    def test_no_rollback_after_an_irreversible_step(self):
        st = {"operation": "pages-deploy", "done": ["bind", "stage"], "failed": "confirm: x", "published": True,
              "rollback_done": [], "rollback_failed": None, "signal": None}
        self.assertEqual(op.next_step(st), "rollback-stage")
        saved = dict(op.IRREVERSIBLE)
        try:
            op.IRREVERSIBLE["pages-deploy"] = ("stage",)
            self.assertIsNone(op.next_step(st))
            self.assertFalse(op.rollback_allowed("pages-deploy", st["done"]))
            self.assertEqual(op.final_status(st, True), "ESCALATED")
        finally:
            op.IRREVERSIBLE.clear()
            op.IRREVERSIBLE.update(saved)

    def test_the_final_status_table(self):
        base = {"operation": "pages-deploy", "done": ["bind", "stage", "confirm"], "failed": None, "published": True,
                "rollback_done": [], "rollback_failed": None, "signal": None}
        self.assertEqual(op.final_status(None, False), "STOPPED_BEFORE_BIND")
        self.assertEqual(op.final_status(base, True), "DEPLOYED")
        self.assertEqual(op.final_status({**base, "done": ["bind", "stage"], "published": False}, False), "STOPPED_NO_CHANGE")
        self.assertEqual(op.final_status({**base, "done": ["bind", "stage"], "published": False}, True), "ESCALATED")
        self.assertEqual(op.final_status({**base, "failed": "c", "rollback_done": ["rollback-stage", "rollback-confirm"]},
                                         True), "ROLLED_BACK")
        self.assertEqual(op.final_status({**base, "signal": "SIGTERM during confirm"}, True), "ESCALATED")
        self.assertEqual(op.final_status({**base, "operation": "noop-probe", "done": ["bind", "probe"],
                                          "published": False}, False), "NOTHING_TO_DEPLOY")


if __name__ == "__main__":
    unittest.main()
