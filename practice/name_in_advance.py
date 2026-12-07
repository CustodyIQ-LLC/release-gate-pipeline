# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""APPROVAL NAME IN ADVANCE: after the release merge exists and before the approval request, build the release
locally at the merge commit, derive the exact approval name verify will build, and file it; then compare it, byte for
byte, with the name of the job that waits for approval. An approver who sees a different name does not approve.

usage:
  name_in_advance.py predict --commit SHA [--repo-dir .] [--out NAME_PREDICTED.txt]
                     (the checkout must be SHA with no tracked change: the same build the pipeline runs)
  name_in_advance.py compare --name-file NAME_PREDICTED.txt --repo OWNER/NAME --run-id N
                     (exit 0 when exactly one job of the run carries exactly that name)
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh  # noqa: E402


def predict_name(repo: Path, commit: str) -> str:
    br, vr = _gh.load_gate("build_release"), _gh.load_gate("verify_release")
    with tempfile.TemporaryDirectory() as t:
        res = br.build(repo, commit, Path(t) / "release")
    msg = subprocess.run(["git", "show", "-s", "--format=%B", commit], cwd=repo, capture_output=True, text=True,
                         check=True).stdout
    intent = vr.parse(msg)
    if intent["operation"] != res["operation"]:
        raise vr.Refuse(f"the intent says {intent['operation']} but the build gives {res['operation']}")
    declared = set() if intent["exceptions"] == "none" else set(intent["exceptions"].split(","))
    return vr.approval_name(intent, res["manifest_sha256"], declared)


def main(argv=None, api=None) -> int:
    ap = argparse.ArgumentParser(prog="name_in_advance.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("predict")
    p.add_argument("--commit", required=True)
    p.add_argument("--repo-dir", default=".")
    p.add_argument("--out", default="NAME_PREDICTED.txt")
    c = sub.add_parser("compare")
    c.add_argument("--name-file", required=True)
    c.add_argument("--repo", required=True)
    c.add_argument("--run-id", type=int, required=True)
    a = ap.parse_args(argv)
    if a.cmd == "predict":
        try:
            name = predict_name(Path(a.repo_dir), a.commit)
        except Exception as e:  # noqa: BLE001
            print(f"NAME=REFUSED {type(e).__name__}: {e}")
            return 1
        Path(a.out).write_text(name + "\n")
        print(f"NAME_PREDICTED {name}")
        return 0
    want = Path(a.name_file).read_text().rstrip("\n")
    try:
        jobs = (api or _gh.Api(a.repo)).get(f"actions/runs/{a.run_id}/jobs", {"filter": "latest", "per_page": 100}).get("jobs") or []
    except _gh.ReadError as e:
        print(f"NAME=UNREADABLE {e}")
        return 2
    names = [j.get("name") for j in jobs]
    if names.count(want) == 1:
        print(f"NAME=MATCH {want}")
        return 0
    print(f"NAME=DIFF predicted {want!r}; the run's jobs: {names!r}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
