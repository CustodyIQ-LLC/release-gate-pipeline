# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""CI's skip proof: may this run skip the full test suite?

Skip the full suite only on code that is byte-identical to code that already passed it. Identity is proven by the tree
hash against a recorded successful full-suite run on that same tree. If the proof cannot be established for any
reason, the full suite runs (fail closed). A code change always runs the full suite, because it changes the tree.

usage: skip_proof.py            (inside ci.yml's test job; reads the environment below; always exits 0)

It prints ONE line and writes ``decision``, ``reason``, ``proof_run``, ``proof_tree`` and ``subset`` to $GITHUB_OUTPUT:

* ``SKIP`` only when ALL of these are proven from GitHub's own Actions records for THIS repository and from this
  checkout's Git objects:
  1. this run is attempt 1, and the checkout is GITHUB_SHA with no tracked change;
  2. a commit in this checkout's history (``git log --all``), committed within MAX_AGE_S, has the SAME TREE as HEAD;
  3. GitHub records a run of that commit, of this repository (head repository too), event ``push``, workflow file
     ci.yml or deploy.yml, attempt 1, started within MAX_AGE_S, whose test job (``test suite`` or
     ``test / test suite``, attempt 1, same commit) completed ``success`` with its ``Full test suite`` step ``success``
     (a run that itself skipped never proves anything);
  4. that job's log carries exactly one record line (``RGP_SUITE_RECORD``) naming the same commit and tree, exactly one
     commit-guard line with the system git wrapper LIVE and nothing unmarked, unattributed or a problem, and exactly one
     full-suite summary line with tests passed and no failure and no error.
* ``FULL`` otherwise: no token, an API or network error, a timeout, a malformed answer, no candidate, a tree mismatch,
  an unknown workflow, a rerun, a missing or ambiguous log line, anything unexpected. The workflow runs the full suite
  unless the decision is exactly ``SKIP``, so a crash of this script is a full suite too.

The SUBSET that runs on every skip is the commit-dependent tests (tests/run.py --subset; the commit guard makes every
test that reads Git metadata, the ref or the commit carry that mark).

Environment: GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_SHA, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, RGP_TOKEN (the job's
token; ``actions: read``), GITHUB_OUTPUT and GITHUB_STEP_SUMMARY (optional). Standard library only; never prints a token.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_AGE_S = 7 * 24 * 3600          # a record older than a week proves nothing (runner image drift)
DEADLINE_S = 150                   # the whole proof; past it, the full suite
HTTP_T = 20                        # one request
MAX_CANDIDATES = 20                # same-tree commits looked up, newest first
WORKFLOWS = (".github/workflows/ci.yml", ".github/workflows/deploy.yml")
TEST_JOBS = ("test suite", "test / test suite")     # ci.yml's job alone; ci.yml called by deploy.yml as "test"
FULL_STEP = "Full test suite"
SUBSET = "commit_dependent"
UA = "release-gate-pipeline-skip-proof"
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")     # the timestamp GitHub puts before each log line
RECORD = re.compile(r"^RGP_SUITE_RECORD commit=([0-9a-f]{40}) tree=([0-9a-f]{40})$")
GUARD = re.compile(r"^RGP_COMMIT_GUARD system_wrapper=LIVE unmarked=0 unattributed=0 problems=0$")
SUMMARY = re.compile(r"^RGP_TESTS full ran=(\d+) passed=(\d+) failed=(\d+) errors=(\d+) skipped=(\d+)$")


class NoProof(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):    # a job log answers 302 to signed storage: never send the token there
        return None


class Api:
    def __init__(self, base: str, repo: str, token: str, deadline: float):
        self.base, self.repo, self.deadline = base.rstrip("/"), repo, deadline
        self._hdr = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": UA}

    def _timeout(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise NoProof("deadline reached")
        return min(HTTP_T, left)

    def _open(self, url: str, headers: dict):
        return urllib.request.build_opener(_NoRedirect).open(urllib.request.Request(url, headers=headers),
                                                             timeout=self._timeout())

    def get(self, path: str, query: dict | None = None):
        url = f"{self.base}/repos/{self.repo}{path}" + (("?" + urllib.parse.urlencode(query)) if query else "")
        try:
            with self._open(url, self._hdr) as r:
                return json.load(r)
        except NoProof:
            raise
        except Exception as e:  # noqa: BLE001 -- any failure is no proof
            raise NoProof(f"GET {path}: {type(e).__name__} {getattr(e, 'code', '')}") from None

    def log(self, job_id: int) -> str:
        url = f"{self.base}/repos/{self.repo}/actions/jobs/{int(job_id)}/logs"
        try:
            with self._open(url, self._hdr) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
            if not loc:
                raise NoProof(f"job {job_id} log: HTTP {e.code}") from None
        except NoProof:
            raise
        except Exception as e:  # noqa: BLE001
            raise NoProof(f"job {job_id} log: {type(e).__name__}") from None
        try:
            with self._open(loc, {"User-Agent": UA}) as r:      # storage: no Authorization header
                return r.read().decode("utf-8", "replace")
        except NoProof:
            raise
        except Exception as e:  # noqa: BLE001
            raise NoProof(f"job {job_id} log storage: {type(e).__name__}") from None


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise NoProof(f"git {args[0]} failed")
    return r.stdout


def tree_of(commit: str) -> str:
    return git("rev-parse", f"{commit}^{{tree}}").strip()


def candidates(head: str, tree: str, now: float) -> list[str]:
    """Commits in this checkout with HEAD's tree, committed within MAX_AGE_S, newest first (HEAD itself included)."""
    out = []
    for line in git("log", "--all", "--format=%H %T %ct").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] == tree and now - int(parts[2]) <= MAX_AGE_S and parts[0] not in out:
            out.append(parts[0])
    return out[:MAX_CANDIDATES]


def _ts(value) -> float:
    try:
        return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))
    except Exception:
        raise NoProof(f"unreadable time {value!r}") from None


def log_lines(text: str) -> list[str]:
    return [STAMP.sub("", line.rstrip("\r"), count=1) for line in text.split("\n")]


def prove_run(api: Api, run: dict, commit: str, tree: str, this_run: str, now: float) -> str:
    """The run id if this run record proves a full suite on ``tree``; NoProof otherwise."""
    rid = run.get("id")
    if not isinstance(rid, int) or str(rid) == this_run:
        raise NoProof("not another run")
    if run.get("head_sha") != commit:
        raise NoProof(f"run {rid}: another commit")
    if run.get("path") not in WORKFLOWS:
        raise NoProof(f"run {rid}: unknown workflow {run.get('path')!r}")
    if run.get("event") != "push":
        raise NoProof(f"run {rid}: event {run.get('event')!r}")
    if run.get("run_attempt") != 1:
        raise NoProof(f"run {rid}: attempt {run.get('run_attempt')!r} (a rerun proves nothing)")
    for k in ("repository", "head_repository"):
        if (run.get(k) or {}).get("full_name") != api.repo:
            raise NoProof(f"run {rid}: {k} is not {api.repo}")
    if now - _ts(run.get("run_started_at") or run.get("created_at")) > MAX_AGE_S:
        raise NoProof(f"run {rid}: older than {MAX_AGE_S} s")
    jobs = api.get(f"/actions/runs/{rid}/jobs", {"filter": "all", "per_page": 100}).get("jobs")
    if not isinstance(jobs, list):
        raise NoProof(f"run {rid}: no job list")
    tests = [j for j in jobs if isinstance(j, dict) and j.get("name") in TEST_JOBS]
    if len(tests) != 1:
        raise NoProof(f"run {rid}: {len(tests)} test jobs")
    job = tests[0]
    if (job.get("status"), job.get("conclusion"), job.get("run_attempt"), job.get("head_sha")) != ("completed", "success", 1, commit):
        raise NoProof(f"run {rid}: test job not a completed success of attempt 1 at {commit[:8]}")
    steps = [s for s in job.get("steps") or [] if isinstance(s, dict) and s.get("name") == FULL_STEP]
    if len(steps) != 1 or (steps[0].get("status"), steps[0].get("conclusion")) != ("completed", "success"):
        raise NoProof(f"run {rid}: its '{FULL_STEP}' step did not run and succeed (a skip never proves a skip)")
    lines = log_lines(api.log(job["id"]))
    records = [m for m in (RECORD.match(line) for line in lines) if m]
    if len(records) != 1:
        raise NoProof(f"run {rid}: {len(records)} suite record lines")
    if records[0].groups() != (commit, tree):
        raise NoProof(f"run {rid}: its record names another commit or tree")
    if sum(1 for line in lines if GUARD.match(line)) != 1:
        raise NoProof(f"run {rid}: no single commit-guard line with the system wrapper live and nothing unmarked")
    sums = [m.groups() for m in (SUMMARY.match(line) for line in lines) if m]
    if len(sums) != 1:
        raise NoProof(f"run {rid}: {len(sums)} full-suite summary lines")
    ran, passed, failed, errors, _skipped = (int(x) for x in sums[0])
    if not (passed > 0 and failed == 0 and errors == 0 and passed <= ran):
        raise NoProof(f"run {rid}: summary ran={ran} passed={passed} failed={failed} errors={errors}")
    return str(rid)


def decide(env: dict, api: Api | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    out = {"decision": "FULL", "reason": "", "proof_run": "", "proof_tree": "", "subset": ""}
    try:
        if env.get("GITHUB_RUN_ATTEMPT") != "1":
            raise NoProof(f"this run is attempt {env.get('GITHUB_RUN_ATTEMPT')!r}: a rerun runs the full suite")
        head = env.get("GITHUB_SHA") or ""
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise NoProof("no GITHUB_SHA")
        if git("rev-parse", "HEAD").strip() != head:
            raise NoProof("the checkout is not GITHUB_SHA")
        tree = tree_of(head)
        if git("status", "--porcelain", "--untracked-files=no").strip():
            raise NoProof("the checkout differs from its commit")
        if api is None:
            token = env.get("RGP_TOKEN") or ""
            if not token or not env.get("GITHUB_API_URL") or not env.get("GITHUB_REPOSITORY"):
                raise NoProof("no token, API URL or repository")
            api = Api(env["GITHUB_API_URL"], env["GITHUB_REPOSITORY"], token, time.monotonic() + DEADLINE_S)
        found = candidates(head, tree, now)
        if not found:
            raise NoProof(f"no commit with tree {tree[:12]} in this checkout's history")
        why = []
        for commit in found:
            if tree_of(commit) != tree:
                raise NoProof(f"candidate {commit[:8]}: tree changed under the proof")
            runs = api.get("/actions/runs", {"head_sha": commit, "per_page": 100}).get("workflow_runs")
            if not isinstance(runs, list):
                raise NoProof("no run list")
            for run in runs:
                try:
                    rid = prove_run(api, run if isinstance(run, dict) else {}, commit, tree, env.get("GITHUB_RUN_ID", ""), now)
                except NoProof as e:
                    if "deadline" in str(e):
                        raise
                    why.append(str(e))
                    continue
                out.update(decision="SKIP", proof_run=rid, proof_tree=tree, subset=SUBSET,
                           reason=f"run {rid} passed the full suite on commit {commit} with tree {tree}")
                return out
        raise NoProof("no proving run: " + ("; ".join(why[:6]) or "none recorded"))
    except NoProof as e:
        out.update(decision="FULL", reason=str(e), proof_run="", proof_tree="", subset="")
    except Exception as e:                      # anything unexpected is a full suite, never a skip
        out.update(decision="FULL", reason=f"proof error {type(e).__name__}: {e}", proof_run="", proof_tree="", subset="")
    return out


def main() -> int:
    env = dict(os.environ)
    try:
        out = decide(env)
    except BaseException as e:                   # never a skip on a crash
        out = {"decision": "FULL", "reason": f"proof crashed: {type(e).__name__}", "proof_run": "", "proof_tree": "",
               "subset": ""}
    if out["decision"] == "SKIP":
        line = (f"SKIPPED_FULL_SUITE proven by run {out['proof_run']} (tree {out['proof_tree']}); "
                f"subset {out['subset']}")
    else:
        line = f"FULL_SUITE ({out['reason']})"
    flat = {k: re.sub(r"[\r\n]+", " ", str(v))[:900] for k, v in out.items()}
    print("RGP_SKIP_PROOF " + re.sub(r"[\r\n]+", " ", line)[:1200])
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a") as fh:
            fh.writelines(f"{k}={v}\n" for k, v in flat.items())
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(f"### Test suite: {'SKIPPED_FULL_SUITE' if out['decision'] == 'SKIP' else 'FULL_SUITE'}\n\n- {line}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
