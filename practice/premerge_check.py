# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""PRE-MERGE CHECK, then the release actor's merge: GET-only checks of the release pull request; only if every one
passes, and only with --merge, ONE merge with the head pinned and the release intent as the merge commit's message.

usage: premerge_check.py --repo OWNER/NAME --pr N --sha HEAD_SHA --message-file MESSAGE [--merge]
                         [--config gate/release_config.json]
MESSAGE is the whole merge message: render it with verify_release.message() (see README). Checks:
  1 the pull request is open             7  nothing is queued, running or waiting (the sweep)
  2 its head is exactly --sha            8  the message parses as a release intent
  3 its base is the release branch       9  the intent's head_commit is --sha
  4 its head is in this repository       10 the intent's base_commit is the release branch's tip now
  5 GitHub reports it mergeable          11 the intent's branch and environment are the configured ones
  6 on the head: a ci push run and a     12 the message is exactly the canonical message for that intent
    run-watcher run, every run there completed success
Exit 0 all passed (and merged, with --merge), 1 a check failed (nothing merged), 2 a read failed (nothing merged).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh  # noqa: E402
import sweep as sweep_mod  # noqa: E402

CI, WATCHER = ".github/workflows/ci.yml", ".github/workflows/run-watcher.yml"


def checks(api, pr_no: int, sha: str, msg: str, cfg: dict) -> tuple[list[tuple[str, bool, str]], dict | None]:
    vr = _gh.load_gate("verify_release")
    rows = []

    def row(what, ok, detail=""):
        rows.append((what, bool(ok), detail))

    pr = api.get(f"pulls/{int(pr_no)}")
    branch = cfg["release_branch"]
    row("pull request is open", pr.get("state") == "open", str(pr.get("state")))
    row("head is the pinned sha", (pr.get("head") or {}).get("sha") == sha, str((pr.get("head") or {}).get("sha")))
    row("base is the release branch", (pr.get("base") or {}).get("ref") == branch, str((pr.get("base") or {}).get("ref")))
    row("head is in this repository", ((pr.get("head") or {}).get("repo") or {}).get("full_name") == api.repo, "")
    row("GitHub reports it mergeable", pr.get("mergeable") is True, str(pr.get("mergeable")))
    runs = api.get("actions/runs", {"head_sha": sha, "per_page": 100}).get("workflow_runs") or []
    paths = {(r.get("path"), r.get("event")) for r in runs}
    bad = [f"{r.get('path')} {r.get('status')}/{r.get('conclusion')}" for r in runs
           if (r.get("status"), r.get("conclusion")) != ("completed", "success")]
    row("a ci push run and a run-watcher run on the head, all completed success",
        (CI, "push") in paths and (WATCHER, "pull_request") in paths and not bad, "; ".join(bad) or f"{len(runs)} run(s)")
    busy, tips = sweep_mod.sweep(api, [branch])
    row("nothing queued, running or waiting", not busy, f"{len(busy)} busy")
    intent = None
    try:
        intent = vr.parse(msg)
        row("the message parses as a release intent", True)
    except vr.Refuse as e:
        row("the message parses as a release intent", False, str(e))
    row("intent head_commit is the pinned sha", bool(intent) and intent["head_commit"] == sha, "")
    row("intent base_commit is the release branch tip now", bool(intent) and intent["base_commit"] == tips.get(branch),
        str(tips.get(branch)))
    row("intent branch and environment are the configured ones",
        bool(intent) and intent["branch"] == branch and intent["environment"] == cfg["environment"], "")
    row("the message is exactly the canonical message", bool(intent) and msg.rstrip("\n") == vr.message(intent).rstrip("\n"), "")
    return rows, intent


def main(argv=None, api=None) -> int:
    ap = argparse.ArgumentParser(prog="premerge_check.py")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--sha", required=True)
    ap.add_argument("--message-file", required=True)
    ap.add_argument("--config", default=str(_gh.ROOT / "gate" / "release_config.json"))
    ap.add_argument("--merge", action="store_true")
    a = ap.parse_args(argv)
    api = api or _gh.Api(a.repo)
    msg = Path(a.message_file).read_text()
    cfg = json.loads(Path(a.config).read_text())
    try:
        rows, intent = checks(api, a.pr, a.sha, msg, cfg)
    except (_gh.ReadError, AttributeError, KeyError, TypeError) as e:
        print(f"PREMERGE=UNREADABLE {e}")
        return 2
    for n, (what, ok, detail) in enumerate(rows, 1):
        print(f"CHECK {n:2d} {'OK  ' if ok else 'FAIL'} {what}" + (f" ({detail})" if detail and not ok else ""))
    if not all(ok for _, ok, _ in rows):
        print("PREMERGE=FAIL nothing merged")
        return 1
    if not a.merge:
        print("PREMERGE=PASS (no --merge: nothing merged)")
        return 0
    vr = _gh.load_gate("verify_release")
    title, block = vr.render(intent)
    code, body = api.put(f"pulls/{a.pr}/merge", {"sha": a.sha, "merge_method": "merge", "commit_title": title,
                                                 "commit_message": block})
    if code == 200 and body.get("merged") is True:
        print(f"MERGED {body.get('sha')}")
        return 0
    print(f"MERGE=FAILED http={code}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
