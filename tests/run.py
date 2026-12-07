# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""Run the test suite with one command, under the commit guard.

usage: python3 tests/run.py [--full | --subset] [-k TEXT] [--root DIR] [--start-dir DIR]

  --full     every test (the default); prints the summary line the skip proof reads back:
             RGP_TESTS full ran=<n> passed=<n> failed=<n> errors=<n> skipped=<n>
  --subset   only the tests marked commit_dependent (what CI runs when the skip proof proved the full suite on this
             exact tree); prints RGP_TESTS subset ...

THE COMMIT GUARD. The skip proof lets CI skip the full suite on a tree that already passed it. The same tree under
another commit or ref can change a test that reads Git metadata of this repository, the ref or the run's commit. Such
tests must run on every skip, so they carry the ``commit_dependent`` mark (tests/support.py). The guard makes the mark
fail closed: during every run it observes, per test, each Git invocation that touches this repository and each read of
its Git directory, and the run FAILS when a test that did so is not marked. What is observed:
  - every ``git`` started by name from this process or a child that keeps the session's PATH (a logging shim is put
    first on PATH);
  - in CI's full-suite step, every ``git`` at all: ci.yml replaces /usr/bin/git with gate/git_wrapper.sh, and with
    RGP_GIT_PROBE_REQUIRED=system the run fails unless that wrapper is proven live;
  - in this process (an audit hook): a ``git`` started by path, a child whose PATH does not begin with the shim (and
    whose working directory is in this repository), and any open/listdir/scandir inside this repository's Git directory
    (by an absolute path or a relative path with a separator; a bare name may be relative to a directory descriptor
    the audit event does not carry, so it is not resolved).
A call counts when it touches this repository: its working directory, GIT_DIR / GIT_WORK_TREE, or an argument resolved
as a path lies inside the work tree. Git on a scratch repository elsewhere does not count.
Attribution is by time window (tests run one at a time). A call outside every test's window fails the run.
The variables that name the run's commit, ref or event are removed from the environment for every unmarked test.

The guard prints: RGP_COMMIT_GUARD system_wrapper=<LIVE|DEAD|ABSENT> unmarked=<n> unattributed=<n> problems=<n>
The run passes only when every test passed, at least one test ran, and the guard found nothing.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

GUARDED_ENV = ("GITHUB_SHA", "GITHUB_REF", "GITHUB_REF_NAME", "GITHUB_REF_TYPE", "GITHUB_HEAD_REF", "GITHUB_BASE_REF",
               "GITHUB_EVENT_PATH", "GITHUB_EVENT_NAME", "GITHUB_WORKFLOW_SHA", "GITHUB_WORKFLOW_REF")
MARK = "commit_dependent"
SHIM = """#!/bin/sh
{{ printf '%s\\t%s\\t%s\\t%s\\t%s\\t' "$(date +%s%N)" "$$" "$(pwd -P 2>/dev/null || pwd)" "${{GIT_DIR:-}}" "${{GIT_WORK_TREE:-}}"
  for a in "$@"; do printf '%s\\037' "$a"; done | tr '\\n\\t' '  '; printf '\\n'; }} >> {log} 2>/dev/null
exec {real} "$@"
"""


def _q(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def is_marked(test) -> bool:
    method = getattr(test, getattr(test, "_testMethodName", ""), None)
    return bool(getattr(method, MARK, False) or getattr(type(test), MARK, False))


class Guard:
    def __init__(self, root: str, system_log: str | None, required: str | None):
        self.root = os.path.realpath(root)
        self.gitdirs = []
        dotgit = os.path.join(self.root, ".git")
        if os.path.isdir(dotgit):
            self.gitdirs.append(os.path.realpath(dotgit))
        elif os.path.isfile(dotgit):
            with open(dotgit) as fh:
                first = fh.readline().strip()
            if first.startswith("gitdir:"):
                self.gitdirs.append(os.path.realpath(os.path.join(self.root, first[7:].strip())))
        self.system_log, self.required = system_log or "", required or ""
        self.system_state = "ABSENT"
        self.real_git = shutil.which("git") or "/usr/bin/git"
        self.shim_dir = tempfile.mkdtemp(prefix="rgp-git-shim-")
        self.shim_log = os.path.join(self.shim_dir, "calls.log")
        self.current: tuple[str, bool] | None = None
        self.windows: list[tuple[int, int, str, bool]] = []
        self.direct: list[tuple[int, str, tuple[str, bool] | None]] = []
        self.problems: list[str] = []
        self.saved_env: dict[str, str] = {}
        self.start_ns = 0
        self._busy = False

    # ---- set up --------------------------------------------------------------------------------------------------
    def install(self) -> None:
        with open(os.path.join(self.shim_dir, "git"), "w") as fh:
            fh.write(SHIM.format(log=_q(self.shim_log), real=_q(self.real_git)))
        os.chmod(os.path.join(self.shim_dir, "git"), 0o755)
        open(self.shim_log, "a").close()
        if self.system_log:
            self.system_state = self._probe_system()
        if self.required == "system" and self.system_state != "LIVE":
            self.problems.append(f"the system git wrapper is required but {self.system_state}")
        os.environ["PATH"] = self.shim_dir + os.pathsep + os.environ.get("PATH", "")
        for k in GUARDED_ENV:
            if k in os.environ:
                self.saved_env[k] = os.environ.pop(k)
        self.start_ns = time.time_ns()
        sys.addaudithook(self._audit)

    def _probe_system(self) -> str:
        try:
            before = os.path.getsize(self.system_log) if os.path.exists(self.system_log) else 0
            subprocess.run(["/usr/bin/git", "--version"], capture_output=True, timeout=30,
                           env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")})
            with open(self.system_log, "rb") as fh:
                fh.seek(before)
                new = fh.read().decode("utf-8", "replace")
            return "LIVE" if any(line.split("\t")[-1].startswith("--version\037") for line in new.splitlines()) else "DEAD"
        except Exception:  # noqa: BLE001
            return "DEAD"

    # ---- what counts -----------------------------------------------------------------------------------------------
    def inside(self, path: str) -> bool:
        p = os.path.realpath(path)
        return p == self.root or p.startswith(self.root + os.sep)

    def in_git_dir(self, path: str) -> bool:
        p = os.path.realpath(path)
        return any(p == g or p.startswith(g + os.sep) for g in self.gitdirs)

    def touches(self, cwd: str, args: list[str], env) -> bool:
        cwd = cwd or os.getcwd()
        if self.inside(cwd):
            return True
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
            v = (env or {}).get(key) if hasattr(env, "get") else None
            if v and self.inside(os.path.join(cwd, os.fsdecode(v))):
                return True
        for a in args:
            for part in (a.split("=", 1)[1],) if a.startswith("-") and "=" in a else ((a,) if not a.startswith("-") else ()):
                if part and self.inside(os.path.join(cwd, part)):
                    return True
        return False

    def _record(self, desc: str) -> None:
        self.direct.append((time.time_ns(), desc, self.current))

    def _audit(self, event: str, args: tuple) -> None:
        if self._busy or event not in ("subprocess.Popen", "open", "os.listdir", "os.scandir"):
            return
        self._busy = True
        try:
            if event == "subprocess.Popen":
                executable, argv, cwd, env = args
                argv = [os.fsdecode(os.fspath(a)) for a in (argv if isinstance(argv, (list, tuple)) else [argv])]
                prog = os.fsdecode(os.fspath(executable)) if executable else (argv[0] if argv else "")
                name = os.path.basename(prog)
                cwd = os.fsdecode(os.fspath(cwd)) if cwd else os.getcwd()
                if (name == "git" or name.startswith("git.")) and os.sep in prog \
                        and os.path.dirname(os.path.realpath(prog)) != os.path.realpath(self.shim_dir):
                    if self.touches(cwd, argv[1:], env if env is not None else os.environ):
                        self._record(f"git by path {prog} {' '.join(argv[1:])[:160]} (cwd {cwd})")
                elif env is not None and not str(env.get("PATH", "") if hasattr(env, "get") else "").startswith(self.shim_dir) \
                        and self.system_state != "LIVE" and self.inside(cwd):
                    self._record(f"child without the shim on PATH: {prog} (cwd {cwd})")
            else:
                path = args[0] if args else None
                if event in ("os.listdir", "os.scandir") and path is None:
                    path = "."
                if isinstance(path, (str, bytes, os.PathLike)):
                    p = os.fsdecode(os.fspath(path))
                    # A bare relative name (no separator) may be relative to a directory descriptor (os.open with
                    # dir_fd, as shutil.rmtree does), which the audit event does not carry: it is not resolved against
                    # the working directory. ".git/HEAD" and absolute paths are.
                    if (os.path.isabs(p) or os.sep in p) and self.in_git_dir(p):
                        self._record(f"{event} {p}")
        except Exception:  # noqa: BLE001 -- the guard never breaks a test; a failure to observe is a problem
            self.problems.append(f"audit hook error on {event}")
        finally:
            self._busy = False

    # ---- windows ---------------------------------------------------------------------------------------------------
    def begin(self, test_id: str, marked: bool) -> None:
        if marked:
            os.environ.update(self.saved_env)
        else:
            for k in GUARDED_ENV:
                os.environ.pop(k, None)
        self.current = (test_id, marked)
        self._t0 = time.time_ns()

    def end(self) -> None:
        if self.current is not None:
            self.windows.append((self._t0, time.time_ns(), *self.current))
        self.current = None
        for k in GUARDED_ENV:
            os.environ.pop(k, None)

    # ---- findings --------------------------------------------------------------------------------------------------
    def _log_calls(self, path: str) -> list[tuple[int, str]]:
        out = []
        self._busy = True
        try:
            with open(path, "rb") as fh:
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            self.problems.append(f"git call log unreadable: {os.path.basename(path)}")
            return out
        finally:
            self._busy = False
        for line in text.splitlines():
            parts = line.split("\t", 5)
            if len(parts) != 6 or not parts[0].isdigit():
                continue
            ns, _pid, cwd, gdir, gwt, argv = parts
            if int(ns) < self.start_ns:
                continue
            args = [a for a in argv.split("\037") if a]
            if self.touches(cwd, args, {"GIT_DIR": gdir, "GIT_WORK_TREE": gwt}):
                out.append((int(ns), f"git {' '.join(args)[:160]} (cwd {cwd})"))
        return out

    def findings(self) -> dict:
        calls = self._log_calls(self.shim_log)
        if self.system_state == "LIVE":
            calls += self._log_calls(self.system_log)
        unmarked: dict[str, str] = {}
        unattributed = 0
        for ns, desc in calls:
            owner = next(((tid, m) for t0, t1, tid, m in self.windows if t0 <= ns <= t1), None)
            if owner is None:
                unattributed += 1
            elif not owner[1]:
                unmarked.setdefault(owner[0], desc)
        for _ns, desc, owner in self.direct:
            if owner is None:
                unattributed += 1
            elif not owner[1]:
                unmarked.setdefault(owner[0], desc)
        return {"unmarked": unmarked, "unattributed": unattributed, "problems": list(self.problems)}


class GuardedResult(unittest.TextTestResult):
    guard: Guard | None = None

    def startTest(self, test):
        if self.guard:
            self.guard.begin(test.id(), is_marked(test))
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        if self.guard:
            self.guard.end()


def flatten(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from flatten(t)
        else:
            yield t


def main(argv: list[str] | None = None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(prog="tests/run.py")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--full", action="store_true")
    g.add_argument("--subset", action="store_true")
    ap.add_argument("-k", dest="text", default="")
    ap.add_argument("--root", default=os.path.dirname(here))
    ap.add_argument("--start-dir", default=here)
    a = ap.parse_args(argv)
    mode = "subset" if a.subset else "full"
    start = os.path.abspath(a.start_dir)
    sys.path.insert(0, start)
    guard = Guard(a.root, os.environ.get("RGP_GIT_PROBE_SYSTEM_LOG"), os.environ.get("RGP_GIT_PROBE_REQUIRED"))
    guard.install()
    suite = unittest.TestLoader().discover(start, pattern="test_*.py", top_level_dir=start)
    tests = [t for t in flatten(suite) if (mode == "full" or is_marked(t)) and a.text in t.id()]
    GuardedResult.guard = guard
    runner = unittest.TextTestRunner(stream=sys.stdout, verbosity=1, resultclass=GuardedResult)
    result = runner.run(unittest.TestSuite(tests))
    f = guard.findings()
    for tid, desc in sorted(f["unmarked"].items()):
        print(f"RGP_COMMIT_GUARD_UNMARKED {tid}: {desc}")
    for p in f["problems"]:
        print(f"RGP_COMMIT_GUARD_PROBLEM {p}")
    print(f"RGP_COMMIT_GUARD system_wrapper={guard.system_state} unmarked={len(f['unmarked'])} "
          f"unattributed={f['unattributed']} problems={len(f['problems'])}")
    for t, why in result.skipped:
        print(f"RGP_SKIPPED {t.id()}: {why}")
    failed = len(result.failures) + len(result.unexpectedSuccesses)
    errors = len(result.errors)
    skipped = len(result.skipped) + len(result.expectedFailures)
    passed = result.testsRun - failed - errors - skipped
    print(f"RGP_TESTS {mode} ran={result.testsRun} passed={passed} failed={failed} errors={errors} skipped={skipped}")
    guard_ok = not f["unmarked"] and not f["unattributed"] and not f["problems"]
    return 0 if result.wasSuccessful() and guard_ok and result.testsRun > 0 and not result.unexpectedSuccesses else 1


if __name__ == "__main__":
    sys.exit(main())
