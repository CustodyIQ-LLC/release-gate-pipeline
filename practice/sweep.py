# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""SWEEP: before a push or a merge, confirm that no Actions run is queued, in progress, waiting, pending or requested,
and read the branch tips the next step depends on.

usage: sweep.py --repo OWNER/NAME [--branch BRANCH ...]
Exit 0 SWEEP=CLEAR, 1 SWEEP=BUSY (the busy runs are listed), 2 a read failed (never treated as clear).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh  # noqa: E402

BUSY = ("queued", "in_progress", "waiting", "pending", "requested")


def sweep(api, branches: list[str]) -> tuple[list[dict], dict]:
    busy = []
    for status in BUSY:
        runs = api.get("actions/runs", {"status": status, "per_page": 100}).get("workflow_runs")
        if not isinstance(runs, list):
            raise _gh.ReadError(f"no run list for status {status}")
        busy += [{"id": r.get("id"), "status": status, "path": r.get("path"), "head_sha": r.get("head_sha")} for r in runs]
    tips = {}
    for b in branches:
        tips[b] = (api.get(f"branches/{b}").get("commit") or {}).get("sha")
    return busy, tips


def main(argv=None, api=None) -> int:
    ap = argparse.ArgumentParser(prog="sweep.py")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--branch", action="append", default=[])
    a = ap.parse_args(argv)
    try:
        busy, tips = sweep(api or _gh.Api(a.repo), a.branch)
    except (_gh.ReadError, AttributeError) as e:
        print(f"SWEEP=UNREADABLE {e}")
        return 2
    for b, sha in tips.items():
        print(f"TIP {b} {sha}")
    for r in busy:
        print(f"BUSY run {r['id']} {r['status']} {r['path']} {str(r['head_sha'])[:8]}")
    print("SWEEP=CLEAR" if not busy else f"SWEEP=BUSY {len(busy)} run(s)")
    return 0 if not busy else 1


if __name__ == "__main__":
    sys.exit(main())
