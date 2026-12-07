# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""READ ONCE AT A SET TIME: read a run once, at the time chosen in advance, and compare it row by row with its filed
prediction. Any difference stops the release; there is no second look that might turn a difference into a pass.

usage: read_once.py --prediction FILE --repo OWNER/NAME (--run-id N | --find) [--at YYYY-MM-DDTHH:MM:SSZ]

--at sleeps ONCE until that time (no polling). --find locates the run from the prediction (workflow, event, branch,
head_sha if given, created after the prediction was filed) and needs exactly one. Rows: the prediction was filed
before the run was created; workflow, event, branch and commit; status completed and the conclusion; every predicted
job's conclusion; each predicted log line pattern matching exactly one line of its job's log; the approval name, if
predicted, carried by exactly one job. Exit 0 all OK, 1 any DIFF, 2 a read failed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh  # noqa: E402


def find_run(api, p: dict) -> int:
    runs = api.get("actions/runs", {"branch": p["head_branch"], "event": p["event"], "per_page": 50}).get("workflow_runs") or []
    filed = _gh.parse_utc(p["filed_at"])
    hits = [r for r in runs if r.get("path") == p["workflow"] and _gh.parse_utc(r["created_at"]) >= filed
            and (p.get("head_sha") is None or r.get("head_sha") == p["head_sha"])]
    if len(hits) != 1:
        raise _gh.ReadError(f"found {len(hits)} runs for the prediction, not 1")
    return int(hits[0]["id"])


def compare(api, p: dict, run_id: int) -> list[tuple[bool, str, str, str]]:
    rows = []

    def row(what, want, got):
        rows.append((want == got, what, str(want), str(got)))

    run = api.get(f"actions/runs/{run_id}")
    row("prediction filed before the run was created", True, _gh.parse_utc(p["filed_at"]) < _gh.parse_utc(run["created_at"]))
    row("workflow", p["workflow"], run.get("path"))
    row("event", p["event"], run.get("event"))
    row("branch", p["head_branch"], run.get("head_branch"))
    if p.get("head_sha"):
        row("commit", p["head_sha"], run.get("head_sha"))
    e = p["expect"]
    row("status", "completed", run.get("status"))
    row("conclusion", e["conclusion"], run.get("conclusion"))
    jobs = api.get(f"actions/runs/{run_id}/jobs", {"filter": "latest", "per_page": 100}).get("jobs") or []
    by_name: dict[str, list[dict]] = {}
    for j in jobs:
        by_name.setdefault(j.get("name"), []).append(j)
    for name, want in e["jobs"].items():
        got = by_name.get(name) or []
        row(f"job {name!r}", want, got[0].get("conclusion") if len(got) == 1 else f"{len(got)} job(s)")
    for name, pats in (e.get("job_log_lines") or {}).items():
        got = by_name.get(name) or []
        lines = api.log_lines(got[0]["id"]) if len(got) == 1 else []
        for pat in pats:
            row(f"log of {name!r} matches {pat}", 1, sum(1 for ln in lines if re.search(pat, ln)))
    if e.get("approval_name"):
        row("a job named exactly the predicted approval name", 1, [j.get("name") for j in jobs].count(e["approval_name"]))
    return rows


def main(argv=None, api=None, sleep=None) -> int:
    ap = argparse.ArgumentParser(prog="read_once.py")
    ap.add_argument("--prediction", required=True)
    ap.add_argument("--repo", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run-id", type=int)
    g.add_argument("--find", action="store_true")
    ap.add_argument("--at")
    a = ap.parse_args(argv)
    p = json.loads(Path(a.prediction).read_text())
    if "filed_at" not in p:
        print("READ=REFUSED the prediction was never filed (predict.py file)")
        return 1
    if a.at:
        _gh.wait_until(a.at, **({"sleep": sleep} if sleep else {}))
    print(f"READ_AT {_gh.utc_now()}")
    try:
        api = api or _gh.Api(a.repo)
        rid = a.run_id if a.run_id else find_run(api, p)
        rows = compare(api, p, rid)
    except (_gh.ReadError, KeyError, ValueError, TypeError) as e:
        print(f"READ=UNREADABLE {e}")
        return 2
    for ok, what, want, got in rows:
        print(f"{'OK  ' if ok else 'DIFF'} {what}: predicted {want} | read {got}")
    diffs = sum(1 for r in rows if not r[0])
    print(f"READ=MATCH run {rid}" if not diffs else f"READ=DIFF run {rid}: {diffs} difference(s). Stop.")
    return 0 if not diffs else 1


if __name__ == "__main__":
    sys.exit(main())
