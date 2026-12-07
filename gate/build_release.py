# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""Build a release from one commit, refuse unless it descends from the running release, and seal a manifest.

usage: build_release.py --out DIR [--commit SHA] [--repo DIR]

Everything is read from Git objects of the commit (never from the working tree), after checking that the checkout is
that commit with no tracked change:
  - gate/release_config.json and release-state.json (the state record: which commit runs now, under which label, with
    which site tree);
  - THE DESCENT CHECK: unless the state record names no running commit (the very first release), the commit must
    descend from the running commit (git merge-base --is-ancestor). A release that does not is refused: it would drop
    whatever the running release carries. The state record is written after each release (practice/record_state.py) and
    rides the next release as an ordinary commit;
  - the operation, derived from the content: ``noop-probe`` when the site tree equals the running one, else
    ``pages-deploy``. The release intent must declare the same operation (verify);
  - the site's files, copied to DIR/site, and DIR/MANIFEST.json listing each with its sha256 and size, plus the commit,
    its tree, the site tree and the running release. THE SEAL: DIR/MANIFEST.sha256 holds the manifest's digest; verify,
    the binding and the approval name all use that digest.
Writes operation, manifest_sha256, site_tree and commit to $GITHUB_OUTPUT. Prints BUILD=OK ... or BUILD=REFUSED ...
(exit 1). Standard library only; run with python3 -B -I.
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

CONFIG_SCHEMA = "rgp-release-config/1"
STATE_SCHEMA = "rgp-release-state/1"
MANIFEST_SCHEMA = "rgp-release-manifest/1"
SHA = re.compile(r"[0-9a-f]{40}")
LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")


class Refuse(Exception):
    pass


def git(repo: Path, *args: str, binary: bool = False):
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, timeout=120)
    if r.returncode != 0:
        raise Refuse(f"git {args[0]} {' '.join(a for a in args[1:] if not a.startswith('-'))[:80]}: failed")
    return r.stdout if binary else r.stdout.decode().strip()


def load_config(text: str) -> dict:
    c = json.loads(text)
    if not isinstance(c, dict) or c.get("schema") != CONFIG_SCHEMA:
        raise Refuse(f"config: schema is not {CONFIG_SCHEMA}")
    for k in ("release_branch", "environment", "release_actor", "approver", "site_dir"):
        if not isinstance(c.get(k), str) or not c[k]:
            raise Refuse(f"config: {k} missing")
    for k in ("job_limit_s", "reserve_s", "confirm_wait_s"):
        if not isinstance(c.get(k), int) or isinstance(c.get(k), bool) or c[k] <= 0:
            raise Refuse(f"config: {k} is not a positive integer")
    if c["reserve_s"] >= c["job_limit_s"]:
        raise Refuse("config: reserve_s must be below job_limit_s")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*", c["site_dir"]) or ".." in c["site_dir"]:
        raise Refuse("config: site_dir is not a plain relative directory")
    return c


def load_state(text: str) -> dict:
    s = json.loads(text)
    if not isinstance(s, dict) or s.get("schema") != STATE_SCHEMA:
        raise Refuse(f"state: schema is not {STATE_SCHEMA}")
    rc, label, tree = s.get("running_commit"), s.get("running_label"), s.get("site_tree")
    if rc is None:
        if label != "none" or tree is not None:
            raise Refuse("state: no running commit, so running_label must be none and site_tree null")
    elif not (isinstance(rc, str) and SHA.fullmatch(rc) and isinstance(label, str) and LABEL.fullmatch(label)
              and isinstance(tree, str) and SHA.fullmatch(tree)):
        raise Refuse("state: running_commit, running_label or site_tree malformed")
    return s


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def site_files(repo: Path, commit: str, site_dir: str) -> list[tuple[str, bytes]]:
    out = []
    listing = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", site_dir, binary=True)
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, kind, obj = meta.decode().split()
        rel = path.decode()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise Refuse(f"site: {rel} is not a plain file")
        out.append((rel[len(site_dir) + 1:], git(repo, "cat-file", "blob", obj, binary=True)))
    if not any(rel == "index.html" for rel, _ in out):
        raise Refuse(f"site: {site_dir}/index.html missing")
    return sorted(out)


def build(repo: Path, commit: str, out: Path) -> dict:
    if not SHA.fullmatch(commit):
        raise Refuse("commit is not a full sha")
    if git(repo, "rev-parse", "HEAD") != commit:
        raise Refuse("the checkout is not the commit to build")
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise Refuse("the checkout differs from its commit")
    cfg = load_config(git(repo, "show", f"{commit}:gate/release_config.json"))
    state = load_state(git(repo, "show", f"{commit}:release-state.json"))
    running = state["running_commit"]
    if running is not None:
        r = subprocess.run(["git", "merge-base", "--is-ancestor", running, commit], cwd=repo, capture_output=True,
                           timeout=60)
        if r.returncode != 0:
            raise Refuse(f"descent: {commit[:8]} does not descend from the running commit {running[:8]}")
    site_tree = git(repo, "rev-parse", f"{commit}:{cfg['site_dir']}")
    files = site_files(repo, commit, cfg["site_dir"])
    operation = "noop-probe" if site_tree == state["site_tree"] else "pages-deploy"
    if out.exists() and any(out.iterdir()):
        raise Refuse("output directory is not empty")
    for rel, data in files:
        p = out / "site" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    manifest = {"schema": MANIFEST_SCHEMA, "commit": commit, "tree": git(repo, "rev-parse", f"{commit}^{{tree}}"),
                "site_dir": cfg["site_dir"], "site_tree": site_tree, "operation": operation,
                "running_commit": running, "running_label": state["running_label"],
                "files": [{"path": rel, "sha256": sha256(data), "size": len(data)} for rel, data in files]}
    text = (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode()
    (out / "MANIFEST.json").write_bytes(text)
    digest = sha256(text)
    (out / "MANIFEST.sha256").write_text(f"{digest}  MANIFEST.json\n")
    return {"operation": operation, "manifest_sha256": digest, "site_tree": site_tree, "commit": commit}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="build_release.py")
    ap.add_argument("--out", required=True)
    ap.add_argument("--commit", default=os.environ.get("GITHUB_SHA", ""))
    ap.add_argument("--repo", default=".")
    a = ap.parse_args(argv)
    repo = Path(a.repo)
    try:
        commit = a.commit or git(repo, "rev-parse", "HEAD")
        res = build(repo, commit, Path(a.out))
    except (Refuse, ValueError, json.JSONDecodeError) as e:
        print(f"BUILD=REFUSED {e}")
        return 1
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.writelines(f"{k}={v}\n" for k, v in res.items())
    print(f"BUILD=OK operation={res['operation']} manifest={res['manifest_sha256']} commit={res['commit']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
