# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""GITHUB STATUS GATE: before a push, read GitHub's public status page. Go on only when the Actions component is
operational and no open incident names Actions or Webhooks. A push made during such an incident may start no run.

usage: status_gate.py [--every 300 --up-to 7200] [--url URL]
One read by default. With --up-to, it reads every --every seconds until GO or the limit.
Exit 0 GO, 1 HOLD, 2 the status page could not be read (never treated as GO).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request

URL = "https://www.githubstatus.com/api/v2/summary.json"
WATCHED = ("actions", "webhooks")


def read(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "release-gate-pipeline-status-gate"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def judge(summary: dict) -> tuple[bool, list[str]]:
    why = []
    comps = {str(c.get("name", "")).strip().lower(): c.get("status") for c in summary.get("components") or []}
    if comps.get("actions") != "operational":
        why.append(f"Actions is {comps.get('actions')!r}")
    for inc in summary.get("incidents") or []:
        names = [str(inc.get("name", ""))] + [str(c.get("name", "")) for c in inc.get("components") or []]
        if any(w in n.lower() for n in names for w in WATCHED):
            why.append(f"open incident: {inc.get('name')!r} ({inc.get('status')})")
    return not why, why


def main(argv=None, reader=read, sleep=time.sleep, now=time.time) -> int:
    ap = argparse.ArgumentParser(prog="status_gate.py")
    ap.add_argument("--url", default=URL)
    ap.add_argument("--every", type=int, default=300)
    ap.add_argument("--up-to", type=int, default=0)
    a = ap.parse_args(argv)
    end = now() + a.up_to
    while True:
        try:
            ok, why = judge(reader(a.url))
        except Exception as e:  # noqa: BLE001
            print(f"STATUS_GATE=UNREADABLE {type(e).__name__}")
            return 2
        print("STATUS_GATE=GO" if ok else "STATUS_GATE=HOLD " + "; ".join(why))
        if ok:
            return 0
        if now() + a.every > end:
            return 1
        sleep(a.every)


if __name__ == "__main__":
    sys.exit(main())
