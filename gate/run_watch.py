# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The run watcher: did the run a push must start actually start, within a set time?

A push normally starts its workflow run within seconds. When GitHub drops or delays the event, no run appears and,
without a watcher, nothing in a pipeline notices. This module makes "never started" a recorded state, separate from
"not yet", and makes a release that depends on an unconfirmed run stop at verify.

usage:
  run_watch.py watch          .github/workflows/run-watcher.yml (a pull_request event into a release branch);
                              exits 0 only for CONFIRMED (or NOTHING_PUSHED: closed without a merge)
  run_watch.py alert          the same job, when the watch did not confirm: ONE comment on the pull request
                              (GitHub's own notification; no outside service)
  run_watch.py release-check  deploy.yml's verify job, before the verify step; always exits 0 and writes
                              state/base/head to $GITHUB_OUTPUT: verify refuses unless state is CONFIRMED, or
                              NOT_STARTED with the release intent declaring run-not-started

watch. The ONE run the push behind the event must have started:
  - opened / synchronize / reopened / ready_for_review: the pull request's head was pushed to its head branch, so a run
    of ci.yml (or of deploy.yml when the head branch is itself a release branch: ci.yml ignores those), event push, on
    the head commit and the head branch;
  - closed with merged: the merge was pushed to the base branch, so a run of deploy.yml, event push, on the merge commit
    and the base branch.
  Anchor: the event's own time (merged_at; updated_at), or the watch's start if the event carries none. Deadline:
  anchor + limit_s (gate/run_watch.json; a change to it is a pipeline change, flagged in the next release).
  It reads the run lists every poll_s seconds: filtered by head_sha AND the newest unfiltered page (the filtered
  listing can lag behind the unfiltered one).
  States:
    CONFIRMED    such a run exists, created no later than the deadline;
    NOT_STARTED  a COMPLETE read after the deadline (both lists answered) shows none created by the deadline. Final: a
                 run that appears later is recorded as late and does not change the state;
    UNREADABLE   no complete read was possible after the deadline (READ_GRACE further attempts).
  Record: RUN_WATCH.json and SHA256SUMS in $RGP_RUN_WATCH_DIR, uploaded as artifact run-watch-<kind>-<sha>.

release-check. The release commit (GITHUB_SHA) is a merge: first parent = the release branch before it (pushed by the
previous merge into the branch), second parent = the head that was merged. Both pushes must have been watched:
run-watch-deploy-<first parent> and run-watch-ci-<second parent>, each an artifact of a run of run-watcher.yml (event
pull_request, this repository), each record naming exactly that workflow, that commit and that watcher run. Per parent:
any NOT_STARTED -> NOT_STARTED; else any read error -> UNREADABLE; else any CONFIRMED -> CONFIRMED; else (records that
are all UNREADABLE) UNREADABLE; no record -> MISSING. Overall: MISSING or UNREADABLE for either parent is that state;
else NOT_STARTED if either; else CONFIRMED. The watcher itself not running leaves no record: MISSING, a refusal.

Standard library only; run with python3 -B -I. Never prints a token.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "run_watch.json"
CONFIG_SCHEMA = "rgp-run-watch-config/1"
CONFIG_KEYS = {"about", "schema", "limit_s", "poll_s", "read_timeout_s", "alert_login"}
SCHEMA = "rgp-run-watch/1"
CHECK_SCHEMA = "rgp-run-watch-check/1"
RELEASE_BRANCHES = ("release/pages",)
CI = ".github/workflows/ci.yml"
DEPLOY = ".github/workflows/deploy.yml"
WATCHER = ".github/workflows/run-watcher.yml"
KIND = {CI: "ci", DEPLOY: "deploy"}
STATES = ("CONFIRMED", "NOT_STARTED", "UNREADABLE")
HEAD_ACTIONS = ("opened", "synchronize", "reopened", "ready_for_review")
READ_GRACE = 3                      # complete-read attempts after the deadline before UNREADABLE
SHA = re.compile(r"[0-9a-f]{40}")
UA = "release-gate-pipeline-run-watch"


# ---- configuration and time ---------------------------------------------------------------------------------------
def load_config(path: Path = CONFIG) -> dict:
    c = json.loads(Path(path).read_text())
    if not isinstance(c, dict) or c.get("schema") != CONFIG_SCHEMA:
        raise ValueError(f"run_watch config: schema is not {CONFIG_SCHEMA}")
    if set(c) - CONFIG_KEYS:
        raise ValueError(f"run_watch config: unknown keys {sorted(set(c) - CONFIG_KEYS)}")
    for k, lo, hi in (("limit_s", 60, 3600), ("poll_s", 5, 120), ("read_timeout_s", 5, 120)):
        v = c.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            raise ValueError(f"run_watch config: {k}={v!r} is not an integer in {lo}..{hi}")
    login = c.get("alert_login", "")
    if not isinstance(login, str) or (login and not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", login)):
        raise ValueError("run_watch config: alert_login is neither empty nor a GitHub login")
    return c


def parse_time(s) -> float | None:
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", s):
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def iso(t: float) -> str:
    return datetime.fromtimestamp(int(t), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---- the GitHub API (stdlib; a token only in the Authorization header; never printed) --------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):    # an artifact download answers 302 to a signed storage URL: never send the
        return None                          # token there; the caller follows it without the header


class ApiError(Exception):
    pass


class Api:
    def __init__(self, api_url: str, repo: str, token: str, timeout: int):
        self.base, self.repo, self.timeout = api_url.rstrip("/"), repo, timeout
        self._hdr = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": UA}

    def _url(self, path: str) -> str:
        return f"{self.base}/repos/{self.repo}/{path}"

    def get(self, path: str):
        try:
            with urllib.request.build_opener(_NoRedirect).open(
                    urllib.request.Request(self._url(path), headers=self._hdr), timeout=self.timeout) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001 -- every failure is a failed read, never an answer
            raise ApiError(f"GET {path.split('?')[0]}: {type(e).__name__}: {getattr(e, 'code', '')}") from None

    def post(self, path: str, body: dict) -> int:
        req = urllib.request.Request(self._url(path), data=json.dumps(body).encode(), method="POST",
                                     headers={**self._hdr, "Content-Type": "application/json"})
        try:
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=self.timeout) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except Exception as e:  # noqa: BLE001
            raise ApiError(f"POST {path}: {type(e).__name__}") from None

    def download(self, path: str) -> bytes:
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(urllib.request.Request(self._url(path), headers=self._hdr), timeout=self.timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
            if not loc:
                raise ApiError(f"GET {path}: HTTP {e.code}") from None
        except Exception as e:  # noqa: BLE001
            raise ApiError(f"GET {path}: {type(e).__name__}") from None
        try:
            with opener.open(urllib.request.Request(loc, headers={"User-Agent": UA}), timeout=self.timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            raise ApiError(f"GET artifact storage: {type(e).__name__}: {getattr(e, 'code', '')}") from None


# ---- watch ------------------------------------------------------------------------------------------------------------
def workflow_for(branch: str) -> str:
    return DEPLOY if branch in RELEASE_BRANCHES else CI


def expectation(event: dict, fetch_pr=None) -> dict | None:
    """The run the event's push must have started, or None (a pull request closed without a merge pushed nothing).
    Raises ValueError for anything malformed or not watched."""
    action = event.get("action")
    pr = event.get("pull_request") or {}
    number = pr.get("number", event.get("number"))
    if not isinstance(number, int) or isinstance(number, bool):
        raise ValueError("event: no pull request number")
    if action == "closed":
        if (pr.get("merged") is None or not pr.get("merge_commit_sha")) and fetch_pr is not None:
            pr = fetch_pr(number)            # the payload can lack these for a merged pull request: read it again
        if pr.get("merged") is not True:
            return None
        sha, branch, anchor, push = pr.get("merge_commit_sha"), (pr.get("base") or {}).get("ref"), pr.get("merged_at"), "merge"
    elif action in HEAD_ACTIONS:
        head = pr.get("head") or {}
        sha, branch, anchor, push = head.get("sha"), head.get("ref"), pr.get("updated_at"), "head"
    else:
        raise ValueError(f"event: action {action!r} is not watched")
    if not (isinstance(sha, str) and SHA.fullmatch(sha)) or not isinstance(branch, str) or not branch:
        raise ValueError("event: no commit or branch for the push")
    wf = workflow_for(branch)
    return {"pr": number, "action": action, "push": push, "workflow": wf, "kind": KIND[wf], "event": "push",
            "head_sha": sha, "head_branch": branch, "anchor": anchor if isinstance(anchor, str) else None}


def artifact_name(exp: dict) -> str:
    return f"run-watch-{exp['kind']}-{exp['head_sha']}"


def matches(run: dict, exp: dict, repo: str) -> bool:
    return (run.get("path") == exp["workflow"] and run.get("event") == "push" and run.get("head_sha") == exp["head_sha"]
            and run.get("head_branch") == exp["head_branch"]
            and (run.get("repository") or {}).get("full_name") == repo
            and (run.get("head_repository") or {}).get("full_name") == repo)


def read_runs(api, exp: dict) -> tuple[list[dict], bool, list[str]]:
    """(the matching runs found, whether BOTH lists answered, the errors)."""
    found, answered, errors = {}, 0, []
    for q in (f"actions/runs?head_sha={exp['head_sha']}&per_page=100", "actions/runs?per_page=100"):
        try:
            runs = api.get(q).get("workflow_runs")
            if not isinstance(runs, list):
                raise ApiError(f"GET {q.split('?')[0]}: no workflow_runs list")
            answered += 1
            for r in runs:
                if isinstance(r, dict) and matches(r, exp, api.repo):
                    found[r.get("id")] = r
        except (ApiError, AttributeError) as e:
            errors.append(str(e))
    return list(found.values()), answered == 2, errors


def _brief(r: dict) -> dict:
    return {k: r.get(k) for k in ("id", "name", "path", "event", "head_sha", "head_branch", "status", "conclusion",
                                  "created_at", "run_attempt")}


def watch(api, exp: dict, cfg: dict, now=time.time, sleep=time.sleep, log=print) -> dict:
    start = now()
    anchor_t, anchor_src = parse_time(exp.get("anchor")), "event"
    if anchor_t is None or anchor_t > start + 60:
        anchor_t, anchor_src = start, "watch start"
    deadline = anchor_t + cfg["limit_s"]
    log(f"RUN_WATCH expecting {exp['kind']} push run on {exp['head_sha'][:8]} ({exp['head_branch']}) "
        f"by {iso(deadline)} (anchor {iso(anchor_t)}, {anchor_src}; limit {cfg['limit_s']} s)")
    reads, errors, after = 0, [], 0
    state, run, late = None, None, []
    while state is None:
        t = now()
        runs, complete, errs = read_runs(api, exp)
        reads += 1
        errors += errs
        in_time = sorted((r for r in runs if (parse_time(r.get("created_at")) or float("inf")) <= deadline),
                         key=lambda r: r.get("created_at"))
        if in_time:
            state, run = "CONFIRMED", in_time[0]
        elif t >= deadline:
            after += 1
            if complete:
                state, late = "NOT_STARTED", [r for r in runs if r not in in_time]
            elif after >= READ_GRACE:
                state = "UNREADABLE"
        if state is None:
            sleep(max(1, min(cfg["poll_s"], deadline - now())) if now() < deadline else cfg["poll_s"])
    rec = {"schema": SCHEMA, "state": state, "expected": exp, "limit_s": cfg["limit_s"], "poll_s": cfg["poll_s"],
           "anchor": iso(anchor_t), "anchor_source": anchor_src, "deadline": iso(deadline), "watch_started": iso(start),
           "decided_at": iso(now()), "run": _brief(run) if run else None, "late_runs": [_brief(r) for r in late],
           "reads": reads, "read_errors": errors[-10:]}
    log(f"RUN_WATCH={state} " + (f"run {run.get('id')} created {run.get('created_at')}" if run else
                                 f"no {exp['kind']} push run on {exp['head_sha'][:8]} created by {iso(deadline)}"))
    return rec


def write_record(d: Path, rec: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    text = json.dumps(rec, indent=1, sort_keys=True) + "\n"
    (d / "RUN_WATCH.json").write_text(text)
    (d / "SHA256SUMS").write_text(f"{sha256(text.encode())}  RUN_WATCH.json\n")


# ---- alert ------------------------------------------------------------------------------------------------------------
def alert_body(rec: dict | None, login: str, run_url: str) -> str:
    if rec is None:
        what = "the watch ended without a record (it failed or was cancelled), so no run was confirmed"
        state = "NO RECORD"
    else:
        e, state = rec["expected"], rec["state"]
        push = (f"the merge `{e['head_sha'][:8]}` into `{e['head_branch']}`" if e["push"] == "merge"
                else f"the head `{e['head_sha'][:8]}` of `{e['head_branch']}`")
        if state == "NOT_STARTED":
            what = (f"GitHub started no `{e['kind']}` push run for {push} by {rec['deadline']} "
                    f"({rec['limit_s']} s after {rec['anchor']})")
            if rec.get("late_runs"):
                what += f"; a run appeared later ({rec['late_runs'][0].get('created_at')}), recorded as late"
        else:
            what = f"the run lists could not be read after {rec['deadline']}, so the `{e['kind']}` run for {push} is not confirmed"
    mention = f"@{login} " if login else ""
    body = (f"{mention}RUN WATCHER: **{state.replace('_', ' ')}**. {what}.\n\n"
            f"Record: {run_url}. A release built on this commit stops at verify (a recorded NOT STARTED passes only "
            f"when the release intent declares `run-not-started`).")
    if body.count("@") != (1 if login else 0):
        raise ValueError("alert body: at most one mention, the release owner's")
    return body


# ---- release-check ----------------------------------------------------------------------------------------------------
def read_record(blob: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        text = z.read("RUN_WATCH.json")
        sums = z.read("SHA256SUMS").decode()
    if sums.strip() != f"{sha256(text)}  RUN_WATCH.json":
        raise ValueError("record: SHA256SUMS does not match RUN_WATCH.json")
    return json.loads(text)


def parent_state(api, sha: str, workflow: str) -> dict:
    name = f"run-watch-{KIND[workflow]}-{sha}"
    out = {"commit": sha, "workflow": workflow, "artifact": name, "records": [], "errors": [], "ignored": []}
    try:
        arts = api.get(f"actions/artifacts?name={urllib.parse.quote(name)}&per_page=100").get("artifacts")
        if not isinstance(arts, list):
            raise ApiError("GET actions/artifacts: no artifacts list")
    except (ApiError, AttributeError) as e:
        out.update(errors=[str(e)], state="UNREADABLE")
        return out
    for a in arts:
        try:
            if not isinstance(a, dict) or a.get("name") != name:
                continue
            if a.get("expired"):
                out["ignored"].append({"artifact": a.get("id"), "why": "expired"})
                continue
            rid = int((a.get("workflow_run") or {}).get("id"))
            run = api.get(f"actions/runs/{rid}")
            if not (run.get("path") == WATCHER and run.get("event") == "pull_request"
                    and (run.get("repository") or {}).get("full_name") == api.repo
                    and (run.get("head_repository") or {}).get("full_name") == api.repo):
                out["ignored"].append({"artifact": a.get("id"), "run": rid, "why": "not a run-watcher pull_request run"})
                continue
            rec = read_record(api.download(f"actions/artifacts/{int(a['id'])}/zip"))
            e = rec.get("expected") or {}
            if not (rec.get("schema") == SCHEMA and rec.get("state") in STATES and e.get("workflow") == workflow
                    and e.get("head_sha") == sha and e.get("event") == "push"
                    and (rec.get("watcher") or {}).get("run_id") == rid):
                raise ValueError(f"record of run {rid}: not a watch of {KIND[workflow]} on {sha[:8]}")
            out["records"].append({"run": rid, "artifact": a.get("id"), "state": rec["state"],
                                   "run_watched": (rec.get("run") or {}).get("id"), "deadline": rec.get("deadline")})
        except (ApiError, ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile, json.JSONDecodeError) as e:
            out["errors"].append(f"artifact {a.get('id') if isinstance(a, dict) else '?'}: {type(e).__name__}: {e}")
    states = {r["state"] for r in out["records"]}
    out["state"] = ("NOT_STARTED" if "NOT_STARTED" in states else "UNREADABLE" if out["errors"]
                    else "CONFIRMED" if "CONFIRMED" in states else "UNREADABLE" if out["records"] else "MISSING")
    return out


def release_check(api, base: str, head: str) -> dict:
    parts = {"base": parent_state(api, base, DEPLOY), "head": parent_state(api, head, CI)}
    s = [p["state"] for p in parts.values()]
    state = next((x for x in ("MISSING", "UNREADABLE") if x in s), None) or ("NOT_STARTED" if "NOT_STARTED" in s
                                                                              else "CONFIRMED")
    return {"schema": CHECK_SCHEMA, "state": state, "base": base, "head": head, "parents": parts}


def parents_of(sha: str, cwd: str = ".") -> list[str]:
    r = subprocess.run(["git", "rev-list", "--parents", "-n", "1", sha], cwd=cwd, capture_output=True, text=True,
                       timeout=60)
    return r.stdout.split()[1:] if r.returncode == 0 else []


# ---- entry ------------------------------------------------------------------------------------------------------------
def _outputs(env, **kv) -> None:
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a") as fh:
            fh.writelines(f"{k}={v}\n" for k, v in kv.items())


def _api(env, cfg) -> Api:
    return Api(env.get("GITHUB_API_URL", "https://api.github.com"), env["GITHUB_REPOSITORY"], env["RGP_TOKEN"],
               cfg["read_timeout_s"])


def _config_path(env) -> Path:
    return Path(env.get("RGP_RUN_WATCH_CONFIG") or CONFIG)


def main(argv: list[str] | None = None, env=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    mode = argv[0] if argv else ""
    if mode == "watch":
        d = Path(env["RGP_RUN_WATCH_DIR"])
        rec = {"schema": SCHEMA, "state": "UNREADABLE", "expected": None, "error": "the watch did not finish"}
        name = f"run-watch-unrecorded-{env.get('GITHUB_RUN_ID', '0')}-{env.get('GITHUB_RUN_ATTEMPT', '0')}"
        try:
            cfg = load_config(_config_path(env))
            api = _api(env, cfg)
            event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
            exp = expectation(event, fetch_pr=lambda n: api.get(f"pulls/{n}"))
            if exp is None:                   # closed without a merge: nothing was pushed, nothing is expected
                rec = {"schema": SCHEMA, "state": "NOTHING_PUSHED", "expected": None}
                print("RUN_WATCH=NOTHING_PUSHED (closed without a merge)")
                return 0
            name = artifact_name(exp)
            _outputs(env, artifact=name)
            rec = watch(api, exp, cfg)
            rec["config_sha256"] = sha256(_config_path(env).read_bytes())
        except Exception as e:  # noqa: BLE001 -- a watch that cannot finish confirms nothing
            rec["error"] = f"{type(e).__name__}: {e}"
            print(f"RUN_WATCH=UNREADABLE {rec['error']}")
        finally:
            rec["watcher"] = {"run_id": int(env.get("GITHUB_RUN_ID") or 0), "run_attempt": int(env.get("GITHUB_RUN_ATTEMPT") or 0),
                              "repository": env.get("GITHUB_REPOSITORY")}
            write_record(d, rec)
            _outputs(env, artifact=name, state=rec["state"])
        return 0 if rec["state"] in ("CONFIRMED", "NOTHING_PUSHED") else 1
    if mode == "alert":
        cfg = load_config(_config_path(env))
        f = Path(env["RGP_RUN_WATCH_DIR"]) / "RUN_WATCH.json"
        rec = json.loads(f.read_text()) if f.is_file() else None
        if rec is not None and rec.get("state") in ("CONFIRMED", "NOTHING_PUSHED"):
            print(f"RUN_WATCH_ALERT=NONE ({rec.get('state')})")
            return 0
        if rec is not None and not rec.get("expected"):
            rec = None
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
        number = (event.get("pull_request") or {}).get("number", event.get("number"))
        run_url = f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{env['GITHUB_REPOSITORY']}/actions/runs/{env.get('GITHUB_RUN_ID')}"
        code = _api(env, cfg).post(f"issues/{int(number)}/comments", {"body": alert_body(rec, cfg["alert_login"], run_url)})
        print(f"RUN_WATCH_ALERT=POSTED http={code}" if code == 201 else f"RUN_WATCH_ALERT=FAILED http={code}")
        return 0 if code == 201 else 1
    if mode == "release-check":
        sha = env.get("GITHUB_SHA", "")
        out = {"schema": CHECK_SCHEMA, "state": "MALFORMED", "base": "", "head": "", "parents": {}}
        try:
            ps = parents_of(sha) if SHA.fullmatch(sha) else []
            if len(ps) == 2:
                cfg = load_config(_config_path(env))
                out = release_check(_api(env, cfg), ps[0], ps[1])
            else:
                out["error"] = f"the release commit has {len(ps)} parent(s), not 2"
        except Exception as e:  # noqa: BLE001 -- the verify step refuses anything but CONFIRMED / NOT_STARTED
            out.update(state="ERROR", error=f"{type(e).__name__}: {e}")
        d = Path(env.get("RGP_VERIFY_RECORD_DIR") or ".")
        d.mkdir(parents=True, exist_ok=True)
        (d / "RUN_WATCH_CHECK.json").write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
        _outputs(env, state=out["state"], base=out["base"], head=out["head"])
        print(f"RUN_WATCH_CHECK={out['state']} base={out['base'][:8]}:{(out['parents'].get('base') or {}).get('state')} "
              f"head={out['head'][:8]}:{(out['parents'].get('head') or {}).get('state')}")
        return 0
    print("usage: run_watch.py watch | alert | release-check", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
