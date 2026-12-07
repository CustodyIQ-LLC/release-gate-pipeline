# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The commit guard (tests/run.py), the CI git call wrapper and ci.yml: a test that reads this repository's Git
metadata without the commit_dependent mark fails the run, and the lines the skip proof reads back are exactly the
lines the runner and ci.yml print."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from support import GATE, ROOT, commit, jobs, load, new_repo, run, steps, workflow

sp = load(GATE / "skip_proof.py")
RUNNER = ROOT / "tests" / "run.py"
REAL_GIT = "/usr/bin/git" if os.path.exists("/usr/bin/git") else None


class Guard(unittest.TestCase):
    """Each case runs the runner as a child process on a scratch project with one test module."""

    def project(self, body: str, mark: bool = False, module_level: str = "") -> tuple[Path, Path]:
        self.tmp = tempfile.TemporaryDirectory()
        proj = new_repo(Path(self.tmp.name) / "proj")
        commit(proj, "init", {"README": "x"})
        other = new_repo(Path(self.tmp.name) / "other")
        commit(other, "init", {"README": "y"})
        t = proj / "t"
        t.mkdir()
        (t / "test_x.py").write_text(textwrap.dedent(f"""\
            import os, subprocess, unittest
            PROJ, OTHER = {str(proj)!r}, {str(other)!r}
            {module_level}
            class T(unittest.TestCase):
                def test_it(self):
            {textwrap.indent(textwrap.dedent(body), " " * 8)}
            {"T.test_it.commit_dependent = True" if mark else ""}
            """))
        return proj, t

    def tearDown(self):
        if hasattr(self, "tmp"):
            self.tmp.cleanup()

    def runner(self, proj, t, *args, **env):
        # the nested run does not inherit this run's system-wrapper probe (on CI it is set); a case sets its own
        env = {"RGP_GIT_PROBE_SYSTEM_LOG": "", "RGP_GIT_PROBE_REQUIRED": "", **env}
        return run([sys.executable, "-B", str(RUNNER), "--root", str(proj), "--start-dir", str(t), *args],
                   cwd=Path(self.tmp.name), **env)

    def test_an_unmarked_test_that_runs_git_on_the_repository_fails_the_run(self):
        r = self.runner(*self.project('subprocess.run(["git", "rev-parse", "HEAD"], cwd=PROJ, capture_output=True)'))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("unmarked=1", r.stdout)
        self.assertIn("RGP_COMMIT_GUARD_UNMARKED", r.stdout)
        self.assertIn("RGP_TESTS full ran=1 passed=1 failed=0 errors=0 skipped=0", r.stdout)

    def test_the_same_test_marked_commit_dependent_passes(self):
        r = self.runner(*self.project('subprocess.run(["git", "rev-parse", "HEAD"], cwd=PROJ, capture_output=True)', mark=True))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("RGP_COMMIT_GUARD system_wrapper=ABSENT unmarked=0 unattributed=0 problems=0", r.stdout)

    def test_git_on_a_scratch_repository_elsewhere_does_not_count(self):
        r = self.runner(*self.project('subprocess.run(["git", "log", "-1"], cwd=OTHER, capture_output=True)'))
        self.assertEqual(r.returncode, 0, r.stdout)

    @unittest.skipUnless(REAL_GIT, "needs /usr/bin/git")
    def test_git_started_by_path_is_seen(self):
        r = self.runner(*self.project(f'subprocess.run([{REAL_GIT!r}, "status"], cwd=PROJ, capture_output=True)'))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("git by path", r.stdout)

    def test_reading_the_git_directory_directly_is_seen(self):
        r = self.runner(*self.project('open(os.path.join(PROJ, ".git", "HEAD")).read()'))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("unmarked=1", r.stdout)

    def test_a_git_call_outside_every_test_fails_the_run(self):
        r = self.runner(*self.project("pass", module_level='subprocess.run(["git", "status"], cwd=PROJ, capture_output=True)'))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertRegex(r.stdout, r"unattributed=[1-9]")

    def test_the_commit_and_ref_variables_reach_only_marked_tests(self):
        proj, t = self.project('assert "GITHUB_SHA" not in os.environ and "GITHUB_REF" not in os.environ')
        with open(t / "test_x.py", "a") as fh:
            fh.write(textwrap.dedent("""
                class M(unittest.TestCase):
                    def test_marked(self):
                        assert os.environ.get("GITHUB_SHA") == "f" * 40
                M.test_marked.commit_dependent = True
                """))
        r = self.runner(proj, t, GITHUB_SHA="f" * 40, GITHUB_REF="refs/heads/x")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("RGP_TESTS full ran=2 passed=2", r.stdout)

    def test_subset_runs_only_the_marked_tests_and_an_empty_run_fails(self):
        proj, t = self.project("pass")
        r = self.runner(proj, t, "--subset")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("RGP_TESTS subset ran=0", r.stdout)
        proj, t = self.project("pass", mark=True)
        r = self.runner(proj, t, "--subset")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("RGP_TESTS subset ran=1 passed=1", r.stdout)

    def test_a_required_system_wrapper_that_is_not_live_fails_the_run(self):
        proj, t = self.project("pass")
        r = self.runner(proj, t, RGP_GIT_PROBE_SYSTEM_LOG=str(Path(self.tmp.name) / "none.log"),
                        RGP_GIT_PROBE_REQUIRED="system")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("system_wrapper=DEAD", r.stdout)
        self.assertIn("problems=1", r.stdout)

    def test_a_failing_test_fails_the_run_and_the_summary_line_matches_what_the_skip_proof_reads(self):
        r = self.runner(*self.project("self.assertEqual(1, 2)"))
        self.assertEqual(r.returncode, 1)
        line = [ln for ln in r.stdout.splitlines() if ln.startswith("RGP_TESTS")][0]
        self.assertEqual(line, "RGP_TESTS full ran=1 passed=0 failed=1 errors=0 skipped=0")
        self.assertRegex(line, sp.SUMMARY)
        g = [ln for ln in r.stdout.splitlines() if ln.startswith("RGP_COMMIT_GUARD ")][0]
        self.assertRegex(g.replace("ABSENT", "LIVE"), sp.GUARD)


class Wrapper(unittest.TestCase):
    def test_the_wrapper_logs_one_line_per_call_then_runs_the_real_git(self):
        with tempfile.TemporaryDirectory() as t:
            log, w = Path(t) / "calls.log", Path(t) / "git"
            real = shutil.which("git")
            text = (GATE / "git_wrapper.sh").read_text()
            w.write_text(text.replace("/var/tmp/rgp-git-calls.log", str(log)).replace("/usr/bin/git.rgp-real", real))
            w.chmod(0o755)
            r = subprocess.run([str(w), "--version"], capture_output=True, text=True, cwd=t)
            self.assertEqual(r.returncode, 0)
            self.assertTrue(r.stdout.startswith("git version"))
            subprocess.run([str(w), "-c", "a.b=x\ty", "--version"], capture_output=True, cwd=t)
            lines = log.read_text().splitlines()
            self.assertEqual(len(lines), 2)
            parts = lines[1].split("\t")
            self.assertEqual(len(parts), 6)
            self.assertEqual(parts[2], os.path.realpath(t))
            self.assertEqual(parts[5], "-c\037a.b=x y\037--version\037")

    def test_ci_installs_this_wrapper_at_the_paths_it_uses(self):
        text = (GATE / "git_wrapper.sh").read_text()
        s = "\n".join(steps(jobs(workflow("ci.yml"))["test"]))
        self.assertIn("exec /usr/bin/git.rgp-real", text)
        self.assertIn(">> /var/tmp/rgp-git-calls.log", text)
        self.assertIn("sudo cp /usr/bin/git /usr/bin/git.rgp-real", s)
        self.assertIn("sudo install -m 0755 gate/git_wrapper.sh /usr/bin/git", s)
        self.assertIn("RGP_GIT_PROBE_SYSTEM_LOG: /var/tmp/rgp-git-calls.log", s)
        self.assertIn("RGP_GIT_PROBE_REQUIRED: system", s)


class CiWorkflow(unittest.TestCase):
    def setUp(self):
        self.wf = workflow("ci.yml")
        self.s = steps(jobs(self.wf)["test"])

    def test_it_runs_on_working_branches_and_when_called_with_read_only_permissions(self):
        self.assertIn('branches-ignore: ["release/pages"]', self.wf)
        self.assertIn("\n  workflow_call:\n", self.wf)
        perms = re.search(r"\npermissions:\n((?:  .*\n)+)", self.wf).group(1)
        self.assertEqual([ln.split("#")[0].strip() for ln in perms.splitlines()], ["contents: read", "actions: read"])
        self.assertIn("group: ci-${{ github.ref }}", self.wf)
        self.assertIn("cancel-in-progress: false", self.wf)

    def test_the_steps_are_checkout_proof_wrapper_full_suite_subset_with_their_conditions(self):
        names = [re.search(r"name: (.*)", s).group(1) if "name:" in s.split("\n")[0] else s.split("\n")[0] for s in self.s]
        self.assertEqual([n.split(" (")[0] for n in names],
                         ["Check out", "Skip proof", "Git call wrapper for the full suite", "Full test suite",
                          "Commit-dependent subset"])
        self.assertIn("if: steps.proof.outputs.decision != 'SKIP'", self.s[2])
        self.assertIn("if: steps.proof.outputs.decision != 'SKIP'", self.s[3])
        self.assertIn("if: steps.proof.outputs.decision == 'SKIP'", self.s[4])
        self.assertIn("python3 -B -I gate/skip_proof.py", self.s[1])
        self.assertIn('[ "${RGP_SUBSET}" = "commit_dependent" ]', self.s[4])
        self.assertEqual(sp.FULL_STEP, "Full test suite")

    def test_the_record_line_is_printed_through_printf_so_the_echoed_script_never_matches(self):
        line = re.search(r"printf '%s commit=%s tree=%s\\n' RGP_SUITE_RECORD .*", self.s[3]).group(0)
        self.assertNotRegex(line, sp.RECORD)
        printed = f"RGP_SUITE_RECORD commit={'a' * 40} tree={'b' * 40}"
        self.assertRegex(printed, sp.RECORD)
        self.assertIn("python3 -B tests/run.py --full", self.s[3])


if __name__ == "__main__":
    unittest.main()
