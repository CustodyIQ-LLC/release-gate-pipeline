# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""A scratch release: a repository whose release/pages branch gets a merge of main carrying a release intent, the
build of that merge, and the inputs verify and the operator receive in the workflow."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from support import GATE, ROOT, commit, git, load, new_repo, outputs, run

vr = load(GATE / "verify_release.py")
CONFIG = {**json.loads((ROOT / "gate" / "release_config.json").read_text()),
          "release_actor": "release-bot[bot]", "approver": "site-owner", "confirm_wait_s": 1}
STATE0 = {"schema": "rgp-release-state/1", "running_commit": None, "running_label": "none", "site_tree": None,
          "recorded_from_run": None}
V1, V2 = "<html><body>v1</body></html>\n", "<html><body>v2</body></html>\n"


class Release:
    def __init__(self, tmp: Path, *, first_state: dict | None = None, head_files: dict | None = None,
                 intent: dict | None = None, message: str | None = None, config: dict | None = None):
        self.tmp = tmp
        self.repo = repo = new_repo(tmp / "repo", "release/pages")
        self.config = config or CONFIG
        self.base = commit(repo, "initial", {"gate/release_config.json": json.dumps(self.config),
                                             "release-state.json": json.dumps(first_state or STATE0),
                                             "site/index.html": V1, "site/style.css": "body {}\n"})
        git(repo, "checkout", "-q", "-b", "main")
        self.head = commit(repo, "work", head_files if head_files is not None else {"site/index.html": V2})
        git(repo, "checkout", "-q", "release/pages")
        self.intent = {"schema": vr.SCHEMA, "environment": "github-pages", "branch": "release/pages",
                       "operation": "pages-deploy", "base_commit": self.base, "head_commit": self.head,
                       "running_label": (first_state or STATE0)["running_label"], "target_label": "r1",
                       "baseline": self.base, "exceptions": "none", **(intent or {})}
        for k, v in self.intent.items():        # "<base>" / "<head>" stand for this repository's commits
            self.intent[k] = {"<base>": self.base, "<head>": self.head}.get(v, v)
        msgfile = tmp / "MERGE_MSG"
        msgfile.write_text(message if message is not None else vr.message(self.intent))
        git(repo, "merge", "-q", "--no-ff", "-F", str(msgfile), "main")
        self.merge = git(repo, "rev-parse", "HEAD")
        self.rel = tmp / "release"

    def build(self):
        o = self.tmp / "build.out"
        r = run([sys.executable, "-B", "-I", str(GATE / "build_release.py"), "--out", str(self.rel)], cwd=self.repo,
                GITHUB_SHA=self.merge, GITHUB_OUTPUT=o)
        self.built = outputs(o)
        return r

    def verify_env(self, **over) -> dict:
        env = {"GITHUB_SHA": self.merge, "GITHUB_REF": "refs/heads/release/pages", "RGP_RELEASE_DIR": self.rel,
               "RGP_VERIFY_RECORD_DIR": self.tmp / "verify", "GITHUB_OUTPUT": self.tmp / "verify.out",
               "RGP_BUILD_MANIFEST_SHA256": self.built.get("manifest_sha256", ""),
               "RGP_BUILD_OPERATION": self.built.get("operation", ""),
               "RGP_FLAGS_BASELINE": self.base, "RGP_FLAGS_MISMATCH": "no", "RGP_FLAGS_NOT_ANCESTOR": "no",
               "RGP_FLAGS_WORKFLOWS_CHANGED": "no", "RGP_FLAGS_PIPELINE_CHANGED": "no", "RGP_FLAGS_PREVIOUS_FAILED": "no",
               "RGP_RUN_WATCH_STATE": "CONFIRMED", "RGP_RUN_WATCH_BASE": self.base, "RGP_RUN_WATCH_HEAD": self.head}
        env.update(over)
        return env

    def verify(self, **over):
        env = self.verify_env(**over)
        out = Path(env["GITHUB_OUTPUT"])
        if out.exists():
            out.unlink()
        r = run([sys.executable, "-B", "-I", str(GATE / "verify_release.py")], cwd=self.repo, **env)
        rec_path = Path(env["RGP_VERIFY_RECORD_DIR"]) / "VERIFY.json"
        rec = json.loads(rec_path.read_text()) if rec_path.exists() else {}
        return r, outputs(out), rec


def scratch() -> tuple[tempfile.TemporaryDirectory, Path]:
    t = tempfile.TemporaryDirectory()
    return t, Path(t.name)
