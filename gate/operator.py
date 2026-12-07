# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The operator: binds the environment job to the verified release, runs only the verified operation's steps in order,
within a time budget, stops and rolls back, escalates when a rollback fails, and always writes a hashed receipt.

usage (deploy.yml's deploy job, after the approval checks):
  operator.py bind            THE BINDING, before any credential is used: the downloaded release must be the verified
                              one (manifest digest, seal, files, commit, operation), the intent in the commit object
                              must have the verified digest and label, the run must be the release actor's, and the
                              job must be inside its time budget. Writes BINDING.json, BUDGET.json, STEPS.json.
  operator.py step <name>     runs ONE step, only if it is the next step of the verified operation (or of its rollback
                              path, after a failure, when no irreversible step has run). Writes rollback=yes|no to
                              $GITHUB_OUTPUT when a step fails.
  operator.py finish          always (if: always()): decides the final status from what ran, writes STATUS.txt and
                              SHA256SUMS over the whole receipt, exits 0 only for DEPLOYED or NOTHING_TO_DEPLOY.

Operations (the same closed vocabulary as verify):
  noop-probe     bind, probe                     the whole gate chain runs and approves; nothing is deployed
  pages-deploy   bind, stage, confirm            stage the verified site; deploy.yml publishes it with
                                                 actions/deploy-pages; confirm reads the live page and compares it with
                                                 the manifest. Rollback path: rollback-stage (the running release's site,
                                                 from its commit), deploy-pages again, rollback-confirm.
Final status: DEPLOYED, NOTHING_TO_DEPLOY, STOPPED_BEFORE_BIND, STOPPED_NO_CHANGE (nothing was published),
ROLLED_BACK (published, the check failed, the previous site is live again: the job still fails), ESCALATED (published
and not confirmed, and not rolled back: a person must look now). A step that is marked irreversible would forbid any
rollback after it: the stop then is ESCALATED with nothing undone (no Pages step is irreversible; the rule is kept for
operations you add).

THE TIME BUDGET: the deadline is the job's start (RGP_JOB_START, written by the first step) + job_limit_s - reserve_s
(gate/release_config.json; job_limit_s equals the job's timeout-minutes). Every timed call is cut to the time left; a
step that starts past the deadline fails. The reserve is for the stop path and the receipt.
Signals (INT, TERM, HUP) during a step are recorded; finish then decides as above.
Standard library only; run with python3 -B -I. Holds no credential.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PLANS = {"noop-probe": ("bind", "probe"), "pages-deploy": ("bind", "stage", "confirm")}
ROLLBACK = {"noop-probe": (), "pages-deploy": ("rollback-stage", "rollback-confirm")}
IRREVERSIBLE: dict[str, tuple[str, ...]] = {"noop-probe": (), "pages-deploy": ()}
BEGIN, END = "RGP-RELEASE-INTENT BEGIN", "RGP-RELEASE-INTENT END"
SHA = re.compile(r"[0-9a-f]{40}")
UA = "release-gate-pipeline-operator"
RETRY_S = 10
HTTP_T = 20


class Stop(Exception):
    pass


def now() -> float:
    return time.time()


def iso(t: float | None = None) -> str:
    return datetime.fromtimestamp(int(now() if t is None else t), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def jload(p: Path):
    return json.loads(p.read_text())


def jsave(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, sort_keys=True) + "\n")


def git(repo: Path, *args: str, binary: bool = False):
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, timeout=60)
    if r.returncode != 0:
        raise Stop(f"git {args[0]}: failed")
    return r.stdout if binary else r.stdout.decode().strip()


class Receipt:
    def __init__(self, env):
        self.env = env
        self.dir = Path(env["RGP_RECEIPT_DIR"])
        self.dir.mkdir(parents=True, exist_ok=True)

    def log(self, line: str) -> None:
        with open(self.dir / "RUN_LOG.txt", "a") as fh:
            fh.write(f"{iso()} {line}\n")
        print(line)

    def output(self, **kv) -> None:
        if self.env.get("GITHUB_OUTPUT"):
            with open(self.env["GITHUB_OUTPUT"], "a") as fh:
                fh.writelines(f"{k}={v}\n" for k, v in kv.items())

    def steps(self) -> dict | None:
        p = self.dir / "STEPS.json"
        return jload(p) if p.is_file() else None

    def save_steps(self, st: dict) -> None:
        jsave(self.dir / "STEPS.json", st)


# ---- the rules -------------------------------------------------------------------------------------------------------
def rollback_allowed(operation: str, done: list[str]) -> bool:
    return bool(ROLLBACK[operation]) and not any(s in IRREVERSIBLE[operation] for s in done)


def next_step(st: dict) -> str | None:
    op = st["operation"]
    if st.get("failed") is None:
        plan = PLANS[op]
        return plan[len(st["done"])] if len(st["done"]) < len(plan) else None
    if not st.get("published") or not rollback_allowed(op, st["done"]) or st.get("rollback_failed"):
        return None
    rb = ROLLBACK[op]
    return rb[len(st["rollback_done"])] if len(st["rollback_done"]) < len(rb) else None


def final_status(st: dict | None, published: bool) -> str:
    if st is None:
        return "STOPPED_BEFORE_BIND"
    op = st["operation"]
    published = published or bool(st.get("published"))
    complete = st.get("failed") is None and st.get("signal") is None and tuple(st["done"]) == PLANS[op]
    if complete:
        return "NOTHING_TO_DEPLOY" if op == "noop-probe" else "DEPLOYED"
    if not published:
        return "STOPPED_NO_CHANGE"
    if tuple(st.get("rollback_done") or ()) == ROLLBACK[op] and ROLLBACK[op] and not st.get("rollback_failed"):
        return "ROLLED_BACK"
    return "ESCALATED"


# ---- bind --------------------------------------------------------------------------------------------------------
def intent_block(msg: str) -> str | None:
    lines = msg.split("\n")
    marks = [n for n, line in enumerate(lines) if "RGP-RELEASE-INTENT" in line]
    if len(marks) != 2 or lines[marks[0]] != BEGIN or lines[marks[1]] != END:
        return None
    return "\n".join(lines[marks[0]:marks[1] + 1])


def bind(env, rc: Receipt) -> int:
    reasons: list[str] = []
    values: dict = {}

    def check(what, want, got):
        if want != got:
            reasons.append(f"{what}: expected {str(want)[:100]!r}, got {str(got)[:100]!r}")

    try:
        repo = Path(env.get("RGP_REPO") or ".")
        cfg = jload(repo / (env.get("RGP_CONFIG") or "gate/release_config.json"))
        sha = env.get("GITHUB_SHA", "")
        actor = cfg.get("release_actor", "")
        if not actor or actor.startswith("REPLACE-WITH-"):
            reasons.append("config: release_actor is not set")
        check("actor = the release actor", actor, env.get("GITHUB_ACTOR"))
        check("triggering actor = the release actor", actor, env.get("GITHUB_TRIGGERING_ACTOR"))
        check("release actor passed by the job = the config's", actor, env.get("RGP_RELEASE_ACTOR"))
        check("the checkout = GITHUB_SHA", sha, git(repo, "rev-parse", "HEAD"))
        check("the checkout has no tracked change", "", git(repo, "status", "--porcelain", "--untracked-files=no"))
        rel = Path(env["RGP_RELEASE_DIR"])
        mtext = (rel / "MANIFEST.json").read_bytes()
        digest = sha256(mtext)
        values["manifest_sha256"] = digest
        check("manifest digest = verify's", env.get("RGP_VERIFIED_MANIFEST_SHA256"), digest)
        check("manifest seal", f"{digest}  MANIFEST.json\n",
              (rel / "MANIFEST.sha256").read_text() if (rel / "MANIFEST.sha256").is_file() else "")
        m = json.loads(mtext)
        check("manifest commit = GITHUB_SHA", sha, m.get("commit"))
        op = m.get("operation")
        check("manifest operation = verify's", env.get("RGP_VERIFIED_OPERATION"), op)
        if op not in PLANS:
            reasons.append(f"operation {op!r} is not in the vocabulary")
        site = rel / "site"
        present = {str(p.relative_to(site)): sha256(p.read_bytes()) for p in site.rglob("*") if p.is_file()} if site.is_dir() else {}
        check("release files = the manifest's", {f["path"]: f["sha256"] for f in m.get("files") or []}, present)
        block = intent_block(git(repo, "show", "-s", "--format=%B", sha))
        isha = sha256(block.encode()) if block is not None else ""
        values["intent_sha256"] = isha
        check("intent digest = verify's", env.get("RGP_VERIFIED_INTENT_SHA256"), isha)
        label = next((ln.split(": ", 1)[1] for ln in (block or "").split("\n") if ln.startswith("target_label: ")), None)
        check("intent target_label = verify's", env.get("RGP_VERIFIED_TARGET_LABEL"), label)
        start = env.get("RGP_JOB_START", "")
        t = now()
        if not start.isdigit() or int(start) > t + 5:
            raise Stop("RGP_JOB_START is not the job's start time")
        deadline = int(start) + int(cfg["job_limit_s"]) - int(cfg["reserve_s"])
        jsave(rc.dir / "BUDGET.json", {"job_start": iso(int(start)), "job_limit_s": cfg["job_limit_s"],
                                       "reserve_s": cfg["reserve_s"], "deadline": iso(deadline), "deadline_epoch": deadline,
                                       "confirm_wait_s": cfg["confirm_wait_s"]})
        if t >= deadline:
            reasons.append("time budget: the deadline has passed before the first step")
        values.update(operation=op, target_label=label, commit=sha)
    except (Stop, KeyError, TypeError, ValueError, OSError) as e:
        reasons.append(f"{type(e).__name__}: {e}")
    verdict = "PASS" if not reasons else "STOP"
    jsave(rc.dir / "BINDING.json", {"schema": "rgp-binding/1", "verdict": verdict, "reasons": reasons, **values})
    if verdict != "PASS":
        rc.log("BINDING=STOP " + "; ".join(reasons))
        return 1
    shutil.copyfile(Path(env["RGP_RELEASE_DIR"]) / "MANIFEST.json", rc.dir / "MANIFEST.json")
    rc.save_steps({"schema": "rgp-steps/1", "operation": values["operation"], "plan": list(PLANS[values["operation"]]),
                   "done": ["bind"], "failed": None, "signal": None, "published": False, "rollback_done": [],
                   "rollback_failed": None})
    rc.log(f"BINDING=PASS {values['operation']} {values['target_label']} manifest {values['manifest_sha256'][:8]}")
    return 0


# ---- the steps -------------------------------------------------------------------------------------------------------
def remaining(rc: Receipt) -> float:
    return jload(rc.dir / "BUDGET.json")["deadline_epoch"] - now()


def fetch_digest(url: str, rc: Receipt, n: int) -> str:
    left = remaining(rc)
    if left <= 0:
        raise Stop("time budget exhausted")
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(f"{url}{sep}rgp-check={rc.env.get('GITHUB_RUN_ID', '0')}-{n}",
                                 headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=max(1, min(HTTP_T, left))) as r:
        return sha256(r.read())


def live_check(rc: Receipt, want: str, record: str) -> None:
    env = rc.env
    if env.get("RGP_PAGES_OUTCOME") != "success":
        raise Stop(f"the publish step's outcome is {env.get('RGP_PAGES_OUTCOME')!r}, not success")
    url = env.get("RGP_PAGE_URL", "")
    if not re.match(r"https://|http://(127\.0\.0\.1|localhost)[:/]", url):
        raise Stop("no page URL from the publish step")
    wait = jload(rc.dir / "BUDGET.json")["confirm_wait_s"]
    until = min(now() + wait, jload(rc.dir / "BUDGET.json")["deadline_epoch"])
    attempts, got = [], ""
    while True:
        n = len(attempts) + 1
        try:
            got = fetch_digest(url, rc, n)
            attempts.append({"at": iso(), "sha256": got})
        except Stop:
            raise
        except Exception as e:  # noqa: BLE001 -- a failed read is a retry, then a failed check
            attempts.append({"at": iso(), "error": type(e).__name__})
        if got == want or now() + RETRY_S >= until:
            break
        time.sleep(RETRY_S)
    jsave(rc.dir / record, {"url": url, "want_sha256": want, "attempts": attempts,
                            "result": "MATCH" if got == want else "NO_MATCH"})
    if got != want:
        raise Stop(f"the live page does not match ({len(attempts)} reads)")


def manifest_index(rc: Receipt) -> str:
    m = jload(rc.dir / "MANIFEST.json")
    return next(f["sha256"] for f in m["files"] if f["path"] == "index.html")


def step_probe(rc: Receipt) -> None:
    jsave(rc.dir / "PROBE.json", {"result": "NOTHING_TO_DEPLOY"})


def step_stage(rc: Receipt) -> None:
    src, dst = Path(rc.env["RGP_RELEASE_DIR"]) / "site", Path(rc.env["RGP_PAGES_DIR"])
    if dst.exists():
        raise Stop("the pages directory already exists")
    shutil.copytree(src, dst)
    m = jload(rc.dir / "MANIFEST.json")
    staged = {str(p.relative_to(dst)): sha256(p.read_bytes()) for p in dst.rglob("*") if p.is_file()}
    if staged != {f["path"]: f["sha256"] for f in m["files"]}:
        raise Stop("the staged site differs from the manifest")


def step_confirm(rc: Receipt) -> None:
    live_check(rc, manifest_index(rc), "CONFIRM.json")


def step_rollback_stage(rc: Receipt) -> None:
    m = jload(rc.dir / "MANIFEST.json")
    prev = m.get("running_commit")
    if not (isinstance(prev, str) and SHA.fullmatch(prev)):
        raise Stop("no running release to roll back to")
    repo, site_dir = Path(rc.env.get("RGP_REPO") or "."), m["site_dir"]
    dst = Path(rc.env["RGP_PAGES_PREVIOUS_DIR"])
    if dst.exists():
        raise Stop("the rollback directory already exists")
    index = None
    for entry in git(repo, "ls-tree", "-r", "-z", "--full-tree", prev, "--", site_dir, binary=True).split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        rel = path.decode()[len(site_dir) + 1:]
        data = git(repo, "cat-file", "blob", meta.decode().split()[2], binary=True)
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        (dst / rel).write_bytes(data)
        if rel == "index.html":
            index = sha256(data)
    if index is None:
        raise Stop("the running release has no index.html")
    jsave(rc.dir / "ROLLBACK.json", {"to_commit": prev, "index_sha256": index})


def step_rollback_confirm(rc: Receipt) -> None:
    live_check(rc, jload(rc.dir / "ROLLBACK.json")["index_sha256"], "ROLLBACK_CONFIRM.json")


STEPS = {"probe": step_probe, "stage": step_stage, "confirm": step_confirm, "rollback-stage": step_rollback_stage,
         "rollback-confirm": step_rollback_confirm}


def step(env, rc: Receipt, name: str) -> int:
    st = rc.steps()
    binding = rc.dir / "BINDING.json"
    if st is None or not binding.is_file() or jload(binding).get("verdict") != "PASS":
        rc.log(f"STEP {name}=REFUSED no passing binding")
        return 1
    want = next_step(st)
    if name != want:
        rc.log(f"STEP {name}=REFUSED not the next step of the verified operation (next: {want})")
        return 1
    rolling = st.get("failed") is not None
    if name == "confirm" and env.get("RGP_PAGES_OUTCOME") == "success":
        st["published"] = True                 # the publish step ran and succeeded: the live site may have changed
        rc.save_steps(st)

    def on_signal(signum, _frame):
        st["signal"] = f"{signal.Signals(signum).name} during {name}"
        rc.save_steps(st)
        rc.log(f"STEP {name}=SIGNALLED {signal.Signals(signum).name}")
        raise SystemExit(128 + signum)

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, on_signal)
    try:
        if remaining(rc) <= 0:
            raise Stop("time budget exhausted before the step")
        STEPS[name](rc)
    except (Stop, OSError, KeyError, ValueError, StopIteration, subprocess.TimeoutExpired) as e:
        why = f"{type(e).__name__}: {e}" if not isinstance(e, Stop) else str(e)
        if rolling:
            st["rollback_failed"] = f"{name}: {why}"
            rc.save_steps(st)
            rc.log(f"STEP {name}=FAILED {why} (rollback failed: escalate)")
            rc.output(rollback="no")
            return 1
        st["failed"] = f"{name}: {why}"
        rc.save_steps(st)
        rb = "yes" if st.get("published") and rollback_allowed(st["operation"], st["done"]) else "no"
        rc.log(f"STEP {name}=FAILED {why} (rollback={rb})")
        rc.output(rollback=rb)
        return 1
    (st["rollback_done"] if rolling else st["done"]).append(name)
    rc.save_steps(st)
    rc.log(f"STEP {name}=OK")
    rc.output(rollback="no")
    return 0


def finish(env, rc: Receipt) -> int:
    st = rc.steps()
    status = final_status(st, env.get("RGP_PAGES_OUTCOME") == "success")
    (rc.dir / "STATUS.txt").write_text(status + "\n")
    rc.log(f"FINAL_STATUS={status}")
    files = sorted(p for p in rc.dir.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
    (rc.dir / "SHA256SUMS").write_text("".join(f"{sha256(p.read_bytes())}  {p.relative_to(rc.dir)}\n" for p in files))
    if status == "ESCALATED":
        print("::error::ESCALATED: the site may have changed and was neither confirmed nor rolled back. Look now.")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(f"### Release: {status}\n")
    return 0 if status in ("DEPLOYED", "NOTHING_TO_DEPLOY") else 1


def main(argv: list[str] | None = None, env=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    env = dict(os.environ) if env is None else env
    if not argv or argv[0] not in ("bind", "step", "finish") or (argv[0] == "step" and len(argv) != 2):
        print("usage: operator.py bind | step <name> | finish", file=sys.stderr)
        return 2
    rc = Receipt(env)
    if argv[0] == "bind":
        return bind(env, rc)
    if argv[0] == "step":
        if argv[1] not in STEPS:
            rc.log(f"STEP {argv[1]}=REFUSED unknown step")
            return 1
        return step(env, rc, argv[1])
    return finish(env, rc)


if __name__ == "__main__":
    sys.exit(main())
