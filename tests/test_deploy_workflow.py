# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""deploy.yml: the job graph and its conditions, the pins, and the four inline steps (gate, change flags, approval
check, approved-name check) run as the workflow runs them, against a loopback fake of the GitHub API."""

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from release_fixture import CONFIG, STATE0
from support import ROOT, WORKFLOWS, FakeGitHub, commit, git, inline, jobs, load, new_repo, outputs, steps, workflow
from support import env as mkenv

DEPLOY = workflow("deploy.yml")
J = jobs(DEPLOY)
REPO = "octo/site"
rw = load(ROOT / "gate" / "run_watch.py")


def _stdin(code, cwd, env):
    """Run an inline step's Python as the workflow does: python3 -I - with the step's environment."""
    return subprocess.run([sys.executable, "-I", "-"], input=code, cwd=cwd, capture_output=True, text=True,
                          env=mkenv(**env), timeout=60)


class Structure(unittest.TestCase):
    def test_trigger_queue_and_default_permissions(self):
        self.assertIn('  push:\n    branches: ["release/pages"]\n', DEPLOY)
        self.assertIn("\npermissions: {}\n", DEPLOY)
        self.assertIn("  group: release\n  cancel-in-progress: false\n", DEPLOY)

    def test_every_action_in_every_workflow_is_pinned_to_a_full_commit(self):
        for wf in WORKFLOWS.glob("*.yml"):
            for ref in re.findall(r"uses: (\S+)", wf.read_text()):
                if ref.startswith("./"):
                    continue
                self.assertRegex(ref, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$", f"{wf.name}: {ref}")

    def test_the_job_graph(self):
        needs = {k: re.search(r"needs: \[(.*?)\]", v).group(1) if "needs:" in v else "" for k, v in J.items()}
        self.assertEqual(needs, {"gate": "", "test": "", "change-flags": "gate", "build": "gate",
                                 "verify": "gate, test, change-flags, build", "deploy": "gate, build, verify"})
        self.assertIn("uses: ./.github/workflows/ci.yml", J["test"])

    def test_the_environment_job_runs_only_on_a_deployable_verified_run_of_the_release_actor(self):
        d = J["deploy"]
        for cond in ("needs.gate.outputs.deployable == 'true'", "github.event_name == 'push'",
                     "github.ref == 'refs/heads/release/pages'", "github.actor == needs.gate.outputs.release_actor",
                     "github.triggering_actor == needs.gate.outputs.release_actor", "needs.verify.result == 'success'",
                     "needs.verify.outputs.verdict == 'PASS'", "needs.verify.outputs.environment == 'github-pages'"):
            self.assertIn(cond, d)
        self.assertIn('    name: "${{ needs.verify.outputs.approval_name }}"\n', d)
        self.assertIn("    environment:\n      name: github-pages\n", d)

    def test_literals_agree_with_the_configuration(self):
        cfg = json.loads((ROOT / "gate" / "release_config.json").read_text())
        self.assertEqual((cfg["environment"], cfg["release_branch"]), ("github-pages", "release/pages"))
        self.assertEqual(rw.RELEASE_BRANCHES, (cfg["release_branch"],))
        minutes = int(re.search(r"timeout-minutes: (\d+)", J["deploy"]).group(1))
        self.assertEqual(minutes * 60, cfg["job_limit_s"])
        self.assertLess(cfg["reserve_s"] + cfg["confirm_wait_s"], cfg["job_limit_s"])

    def test_the_approval_checks_run_first_and_before_checkout_and_the_binding_before_any_credential(self):
        s = steps(J["deploy"])
        self.assertTrue(s[0].startswith("name: Approval check"))
        self.assertTrue(s[1].startswith("name: Approved name check"))
        self.assertTrue(s[2].startswith("uses: actions/checkout@"))
        first = [n for n, x in enumerate(s) if "deploy-pages@" in x][0]
        bind = [n for n, x in enumerate(s) if "gate/operator.py bind" in x][0]
        self.assertLess(bind, first)
        self.assertIn("if: always()", s[-1])
        self.assertIn("if: always()", s[-2])
        self.assertIn("gate/operator.py finish", s[-2])

    def test_verify_holds_no_signing_credential_and_only_the_runwatch_step_gets_the_token(self):
        v = J["verify"]
        self.assertNotIn("id-token", v)
        self.assertNotRegex(v, r"(?m)^    environment:")       # no job-level environment (the output key is fine)
        s = steps(v)
        self.assertEqual([n for n, x in enumerate(s) if "github.token" in x], [2])
        self.assertIn("id: runwatch", s[2])

    def test_the_change_flags_and_approval_steps_are_inline_and_run_isolated(self):
        for marker in ("RGP_GATE_PY", "RGP_FLAGS_PY", "RGP_APPROVAL_PY", "RGP_NAME_PY"):
            self.assertIn(f"python3 -I - <<'{marker}'", DEPLOY)


class Gate(unittest.TestCase):
    def go(self, cfg=None, **env):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "gate").mkdir()
            (Path(t) / "gate" / "release_config.json").write_text(json.dumps(cfg or CONFIG))
            o, s = Path(t) / "o", Path(t) / "s"
            base = dict(GITHUB_ACTOR="release-bot[bot]", GITHUB_TRIGGERING_ACTOR="release-bot[bot]",
                        GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/release/pages", GITHUB_OUTPUT=o,
                        GITHUB_STEP_SUMMARY=s)
            r = _stdin(inline(DEPLOY, "RGP_GATE_PY"), Path(t), {**base, **env})
            self.assertEqual(r.returncode, 0, r.stderr)
            return outputs(o)

    def test_the_release_actor_pushing_the_release_branch_is_deployable(self):
        self.assertEqual(self.go(), {"deployable": "true", "release_actor": "release-bot[bot]", "approver": "site-owner",
                                     "environment": "github-pages"})

    def test_anything_else_tests_and_builds_but_is_not_deployable(self):
        for env in ({"GITHUB_ACTOR": "someone"}, {"GITHUB_TRIGGERING_ACTOR": "someone"},
                    {"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_REF": "refs/heads/main"}):
            with self.subTest(env=env):
                self.assertEqual(self.go(**env)["deployable"], "false")
        shipped = json.loads((ROOT / "gate" / "release_config.json").read_text())
        self.assertEqual(self.go(cfg=shipped)["deployable"], "false")        # placeholders: never deployable
        self.assertEqual(self.go(cfg={**CONFIG, "approver": "release-bot[bot]"})["deployable"], "false")


class ChangeFlags(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.repo = new_repo(Path(self.t.name) / "r")
        self.a = commit(self.repo, "a", {"release-state.json": json.dumps(STATE0), "site/index.html": "1",
                                         "gate/x.py": "1", ".github/workflows/w.yml": "1"})

    def tearDown(self):
        self.t.cleanup()

    def go(self, deployments, statuses, head=None, fail=False):
        routes = {f"GET /repos/{REPO}/deployments?environment=github-pages&per_page=100":
                  (500, {}) if fail else (200, deployments)}
        for did, sts in statuses.items():
            routes[f"GET /repos/{REPO}/deployments/{did}/statuses?per_page=100"] = (200, [{"state": s} for s in sts])
        with FakeGitHub(routes) as gh:
            o = Path(self.t.name) / "o"
            if o.exists():
                o.unlink()
            r = _stdin(inline(DEPLOY, "RGP_FLAGS_PY"), self.repo, dict(
                GITHUB_API_URL=gh.url, GITHUB_REPOSITORY=REPO, GITHUB_SHA=head or git(self.repo, "rev-parse", "HEAD"),
                RGP_TOKEN="tkn", RGP_ENVIRONMENT="github-pages", GITHUB_OUTPUT=o))
        return r, outputs(o)

    def dep(self, did, sha, created):
        return {"id": did, "sha": sha, "created_at": created}

    def test_no_deployment_yet_means_baseline_none_and_everything_new(self):
        r, o = self.go([], {})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(o, {"baseline": "none", "mismatch": "no", "not_ancestor": "no", "pipeline_changed": "yes",
                             "previous_failed": "no", "workflows_changed": "yes"})

    def test_against_a_successful_baseline_each_change_raises_its_own_flag(self):
        commit(self.repo, "state", {"release-state.json": json.dumps({**STATE0, "running_commit": self.a,
                                                                       "running_label": "r1", "site_tree": "e" * 40})})
        r, o = self.go([self.dep(1, self.a, "2026-01-01T00:00:00Z")], {1: ["inactive", "success"]})
        self.assertEqual(o, {"baseline": self.a, "mismatch": "no", "not_ancestor": "no", "pipeline_changed": "no",
                             "previous_failed": "no", "workflows_changed": "no"})
        commit(self.repo, "gate", {"gate/x.py": "2"})
        self.assertEqual(self.go([self.dep(1, self.a, "2026-01-01T00:00:00Z")], {1: ["success"]})[1]["pipeline_changed"], "yes")
        commit(self.repo, "wf", {".github/workflows/w.yml": "2"})
        self.assertEqual(self.go([self.dep(1, self.a, "2026-01-01T00:00:00Z")], {1: ["success"]})[1]["workflows_changed"], "yes")

    def test_a_newer_unsuccessful_deployment_a_stale_state_record_and_a_foreign_baseline_are_flagged(self):
        b = commit(self.repo, "b", {"site/index.html": "2"})
        r, o = self.go([self.dep(2, b, "2026-01-02T00:00:00Z"), self.dep(1, self.a, "2026-01-01T00:00:00Z")],
                       {2: ["failure"], 1: ["success"]})
        self.assertEqual((o["previous_failed"], o["mismatch"]), ("yes", "yes"))      # state names no running commit
        git(self.repo, "checkout", "-q", "-b", "side", self.a)
        side = commit(self.repo, "side", {"other": "x"})
        git(self.repo, "checkout", "-q", "main")
        r, o = self.go([self.dep(3, side, "2026-01-03T00:00:00Z")], {3: ["success"]}, head=b)
        self.assertEqual(o["not_ancestor"], "yes")

    def test_an_unreadable_deployment_list_fails_the_job(self):
        r, o = self.go([], {}, fail=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("CHANGE_FLAGS=ERROR", r.stdout)
        self.assertEqual(o, {})


class ApprovalCheck(unittest.TestCase):
    def go(self, history, status=200, **env):
        with tempfile.TemporaryDirectory() as t, FakeGitHub(
                {f"GET /repos/{REPO}/actions/runs/42/approvals": (status, history)}) as gh:
            rec, genv = Path(t) / "receipt" / "APPROVAL.json", Path(t) / "env"
            base = dict(GITHUB_API_URL=gh.url, GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1",
                        GITHUB_SHA="c" * 40, GITHUB_TRIGGERING_ACTOR="release-bot[bot]", GITHUB_ACTOR="release-bot[bot]",
                        RGP_TOKEN="tkn", RGP_ENVIRONMENT="github-pages", RGP_APPROVER="site-owner",
                        RGP_APPROVAL_RECORD=rec, GITHUB_ENV=genv)
            r = _stdin(inline(DEPLOY, "RGP_APPROVAL_PY"), Path(t), {**base, **env})
            return r, json.loads(rec.read_text()), genv.read_text()

    def h(self, state="approved", user="site-owner", envs=("github-pages",)):
        return {"state": state, "user": {"login": user}, "environments": [{"name": e} for e in envs], "comment": ""}

    def test_the_approver_approving_this_environment_passes_and_starts_the_time_budget(self):
        r, rec, genv = self.go([self.h()])
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(rec["verdict"], "PASS")
        self.assertRegex(genv, r"^RGP_JOB_START=\d{10}\n$")

    def test_every_other_review_history_stops(self):
        cases = [([self.h(state="rejected"), self.h()], "was rejected"),
                 ([self.h(user="someone-else")], "no approval of environment"),
                 ([self.h(envs=("other",))], "no approval of environment"),
                 ([], "no approval of environment")]
        for history, why in cases:
            with self.subTest(why=why):
                r, rec, _ = self.go(history)
                self.assertEqual(r.returncode, 1)
                self.assertIn(why, rec["verdict"])
        r, rec, _ = self.go([self.h()], GITHUB_TRIGGERING_ACTOR="site-owner")
        self.assertIn("triggered this run", rec["verdict"])
        r, rec, _ = self.go([], status=500)
        self.assertIn("could not be read", rec["verdict"])
        r, rec, _ = self.go([self.h(user="")], RGP_APPROVER="")
        self.assertIn("no approver configured", rec["verdict"])


class ApprovedName(unittest.TestCase):
    NAME = "PAGES DEPLOY r1 PASS | pages-deploy r1 @bbbbbbbb | PUBLIC SITE CHANGES | manifest cccccccc"

    def go(self, names, want=NAME):
        jobs_ = [{"name": n, "status": s} for n, s in names]
        with tempfile.TemporaryDirectory() as t, FakeGitHub(
                {f"GET /repos/{REPO}/actions/runs/42/attempts/1/jobs?per_page=100": (200, {"jobs": jobs_})}) as gh:
            rec = Path(t) / "APPROVED_NAME.json"
            r = _stdin(inline(DEPLOY, "RGP_NAME_PY"), Path(t), dict(
                GITHUB_API_URL=gh.url, GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1",
                RGP_TOKEN="tkn", RGP_EXPECTED_NAME=want, RGP_NAME_RECORD=rec))
            return r.returncode, json.loads(rec.read_text())["verdict"]

    def test_the_running_job_must_carry_verify_s_name_whole_and_once(self):
        self.assertEqual(self.go([("verify", "completed"), (self.NAME, "in_progress")]), (0, "PASS"))
        self.assertEqual(self.go([(self.NAME[:60], "in_progress")]), (1, "STOP"))
        self.assertEqual(self.go([(self.NAME, "in_progress"), (self.NAME, "in_progress")]), (1, "STOP"))
        self.assertEqual(self.go([("x", "in_progress")], want="x"), (1, "STOP"))


if __name__ == "__main__":
    unittest.main()
