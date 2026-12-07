# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""THE STATE RECORD: after a release, write the new running state into release-state.json, as an ordinary commit
that rides the next release. The next build refuses unless it descends from the commit recorded here
(gate/build_release.py), and the change flags compare it with GitHub's last successful deployment (a mismatch must be
declared). So a release cannot silently start from something other than what is running.

usage: record_state.py --receipt receipt.zip [--state release-state.json] [--git]

The receipt must be whole (SHA256SUMS), its STATUS DEPLOYED or NOTHING_TO_DEPLOY, its binding PASS. The new state:
running_commit = the released commit, running_label = its label, site_tree = its site tree, recorded_from_run = the
run. If a running commit was recorded before, the new one must descend from it (checked with git in the state file's
repository). --git commits the file there.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compare  # noqa: E402


def new_state(files: dict[str, bytes], old: dict) -> dict:
    status = files.get("STATUS.txt", b"").decode().strip()
    if status not in ("DEPLOYED", "NOTHING_TO_DEPLOY"):
        raise ValueError(f"the receipt's status is {status!r}")
    binding = json.loads(files["BINDING.json"])
    if binding.get("verdict") != "PASS":
        raise ValueError("the receipt's binding did not pass")
    m = json.loads(files["MANIFEST.json"])
    run = json.loads(files["APPROVAL.json"]).get("run_id") if "APPROVAL.json" in files else None
    if binding.get("manifest_sha256") is None or m.get("commit") != binding.get("commit"):
        raise ValueError("the manifest and the binding disagree")
    return {**({"about": old["about"]} if "about" in old else {}), "schema": "rgp-release-state/1",
            "running_commit": m["commit"], "running_label": binding["target_label"], "site_tree": m["site_tree"],
            "recorded_from_run": str(run) if run is not None else None}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="record_state.py")
    ap.add_argument("--receipt", required=True)
    ap.add_argument("--state", default="release-state.json")
    ap.add_argument("--git", action="store_true")
    a = ap.parse_args(argv)
    state_path = Path(a.state)
    try:
        files = compare.open_receipt(Path(a.receipt).read_bytes())
        old = json.loads(state_path.read_text())
        new = new_state(files, old)
        repo = state_path.resolve().parent
        if old.get("running_commit"):
            r = subprocess.run(["git", "merge-base", "--is-ancestor", old["running_commit"], new["running_commit"]],
                               cwd=repo, capture_output=True)
            if r.returncode != 0:
                raise ValueError("the released commit does not descend from the recorded running commit "
                                 "(fetch the release branch first if it is not in this clone)")
    except (ValueError, KeyError, OSError, json.JSONDecodeError) as e:
        print(f"STATE=REFUSED {e}")
        return 1
    state_path.write_text(json.dumps(new, indent=1) + "\n")
    print(f"STATE=RECORDED running_commit {new['running_commit']} label {new['running_label']}")
    if a.git:
        for args in (["add", "--", state_path.name],
                     ["commit", "-q", "-m", f"release state: {new['running_label']} {new['running_commit'][:8]}"]):
            r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
            if r.returncode != 0:
                print(f"STATE=WRITTEN_NOT_COMMITTED git {args[0]}: {r.stderr.strip()[:200]}")
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
