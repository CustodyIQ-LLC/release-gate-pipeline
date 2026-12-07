# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""PREDICTION FILING: before a push, write down what its run must show, and file it so it cannot quietly change.

usage:
  predict.py template                      print a prediction to fill in
  predict.py file PREDICTION.json [--dir predictions] [--git]

``file`` validates the prediction, stamps ``filed_at`` (UTC, now), writes it to <dir>/<filed_at>_<name>.json read-only,
appends "<filed_at> <sha256> <file>" to <dir>/INDEX.txt, and refuses a name that is already filed. With --git it
commits the two files in the repository that holds <dir>. read_once.py later refuses a prediction filed after the run
it is compared with was created: a prediction written after the fact proves nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh  # noqa: E402

SCHEMA = "rgp-prediction/1"
TEMPLATE = {
    "schema": SCHEMA, "name": "release-r2-deploy-run", "repo": "OWNER/NAME", "workflow": ".github/workflows/deploy.yml",
    "event": "push", "head_branch": "release/pages", "head_sha": None,
    "expect": {"conclusion": "success",
               "jobs": {"gate": "success", "test / test suite": "success", "change-flags": "success",
                        "build": "success", "verify": "success"},
               "job_log_lines": {"test / test suite": [r"^RGP_TESTS (full|subset) ran=\d+ passed=\d+ failed=0 errors=0 skipped=0$"]},
               "approval_name": None,
               "receipt": {"STATUS.txt": "DEPLOYED", "BINDING.json:verdict": "PASS"}},
}


def validate(p: dict) -> None:
    if not isinstance(p, dict) or p.get("schema") != SCHEMA:
        raise ValueError(f"schema is not {SCHEMA}")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", str(p.get("name", ""))):
        raise ValueError("name must be lower-case letters, digits, dot, dash or underscore")
    for k in ("repo", "workflow", "event", "head_branch"):
        if not isinstance(p.get(k), str) or not p[k]:
            raise ValueError(f"{k} missing")
    if p.get("head_sha") is not None and not re.fullmatch(r"[0-9a-f]{40}", str(p["head_sha"])):
        raise ValueError("head_sha must be null or a full sha")
    e = p.get("expect")
    if not isinstance(e, dict) or not isinstance(e.get("jobs"), dict) or not e.get("conclusion"):
        raise ValueError("expect.conclusion and expect.jobs are required")
    for job, pats in (e.get("job_log_lines") or {}).items():
        for pat in pats:
            re.compile(pat)
    if "filed_at" in p:
        raise ValueError("filed_at is stamped by this script, not written by hand")


def file(src: Path, d: Path, use_git: bool, now=_gh.utc_now) -> Path:
    p = json.loads(src.read_text())
    validate(p)
    d.mkdir(parents=True, exist_ok=True)
    if list(d.glob(f"*_{p['name']}.json")):
        raise ValueError(f"a prediction named {p['name']} is already filed")
    p["filed_at"] = now()
    text = (json.dumps(p, indent=1, sort_keys=True) + "\n").encode()
    out = d / f"{p['filed_at'].replace(':', '').replace('-', '')}_{p['name']}.json"
    out.write_bytes(text)
    os.chmod(out, 0o444)
    digest = hashlib.sha256(text).hexdigest()
    with open(d / "INDEX.txt", "a") as fh:
        fh.write(f"{p['filed_at']} {digest} {out.name}\n")
    if use_git:
        for args in (["add", "--", out.name, "INDEX.txt"], ["commit", "-q", "-m", f"prediction {p['name']} {digest[:8]}"]):
            r = subprocess.run(["git", *args], cwd=d, capture_output=True, text=True)
            if r.returncode != 0:
                raise ValueError(f"git {args[0]} failed: {r.stderr.strip()[:200]}")
    print(f"PREDICTION_FILED {out} sha256 {digest}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="predict.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("template")
    f = sub.add_parser("file")
    f.add_argument("prediction")
    f.add_argument("--dir", default="predictions")
    f.add_argument("--git", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "template":
        print(json.dumps(TEMPLATE, indent=1))
        return 0
    try:
        file(Path(a.prediction), Path(a.dir), a.git)
    except (ValueError, OSError, json.JSONDecodeError) as e:
        print(f"PREDICTION_REFUSED {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
