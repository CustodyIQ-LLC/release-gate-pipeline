# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""Verify a release against its declared intent, before any environment job and any approval request.

usage: verify_release.py          (deploy.yml's verify job; reads the environment below)

THE INTENT. The release commit's own message carries ONE block, read only from the commit object at GITHUB_SHA (no
input, variable, file or artifact can supply or change it; changing it takes a new merge commit, which is a new push,
a new run, a new verification and a new approval request):

    RELEASE <operation> <target_label> @<head8>          (first line: the title GitHub shows for the run)

    RGP-RELEASE-INTENT BEGIN
    schema: rgp-release-intent/1
    environment: github-pages
    branch: release/pages
    operation: pages-deploy
    base_commit: <the release branch before the merge: first parent>
    head_commit: <what was merged: second parent>
    running_label: <the running release's label, or none>
    target_label: <this release's label>
    baseline: <the commit of the last successful deployment, or none>
    exceptions: <none, or the sorted, comma-separated signals the release declares>
    RGP-RELEASE-INTENT END

THE CHECKS (any difference is a refusal: exit 1, verdict=FAIL, no other output, so no environment job runs and no
approval is requested):
  - the ref is the configured release branch;
  - the downloaded build: its MANIFEST.json digest equals the build job's output and MANIFEST.sha256; its commit is
    GITHUB_SHA and its tree that commit's tree; every listed file is present with its digest and nothing else is;
  - the intent: exactly one block, in canonical form, under the canonical title; every field against the manifest,
    the configuration, the merge commit's two parents and the change flags;
  - the change flags (baseline none, mismatch, not an ancestor, workflows changed, gate changed, a previous failed
    deployment) and the run watcher's state (NOT_STARTED is a signal; anything else but CONFIRMED is a refusal) give the
    OBSERVED signals, which must equal the DECLARED exceptions exactly.
On PASS it writes verdict, environment, operation, target_label, manifest_sha256, intent_sha256 and approval_name to
$GITHUB_OUTPUT. THE APPROVAL NAME is built from verified values only, opening words first, because a phone in portrait
shows only the start of a job name:  "<OPERATION> <label> PASS | <operation> <label> @<head8> | <risk> | manifest <8>"
followed by " | declared: <signals>" when any are declared.

Environment: GITHUB_SHA, GITHUB_REF, RGP_RELEASE_DIR, RGP_VERIFY_RECORD_DIR, RGP_BUILD_MANIFEST_SHA256,
RGP_BUILD_OPERATION, RGP_FLAGS_{BASELINE,MISMATCH,NOT_ANCESTOR,WORKFLOWS_CHANGED,PIPELINE_CHANGED,PREVIOUS_FAILED},
RGP_RUN_WATCH_{STATE,BASE,HEAD}; optional RGP_REPO (default .). Holds no credential. Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SCHEMA = "rgp-release-intent/1"
BEGIN, END, MARK = "RGP-RELEASE-INTENT BEGIN", "RGP-RELEASE-INTENT END", "RGP-RELEASE-INTENT"
KEYS = ("schema", "environment", "branch", "operation", "base_commit", "head_commit", "running_label", "target_label",
        "baseline", "exceptions")
OPERATIONS = {   # the closed vocabulary: operation -> (opening words of the approval name, what an approval allows)
    "noop-probe": ("NOOP PROBE", "DEPLOYS NOTHING"),
    "pages-deploy": ("PAGES DEPLOY", "PUBLIC SITE CHANGES, ROLLS BACK IF THE LIVE CHECK FAILS"),
}
EXCEPTIONS = ("baseline-mismatch", "baseline-none", "baseline-not-ancestor", "pipeline-changed", "previous-failed",
              "run-not-started", "workflows-changed")
FLAGS = {"MISMATCH": "baseline-mismatch", "NOT_ANCESTOR": "baseline-not-ancestor",
         "WORKFLOWS_CHANGED": "workflows-changed", "PIPELINE_CHANGED": "pipeline-changed",
         "PREVIOUS_FAILED": "previous-failed"}
_SHA = r"[0-9a-f]{40}"
_LABEL = r"[a-z0-9][a-z0-9._-]{0,31}"
_ONE = "|".join(map(re.escape, EXCEPTIONS))
PATTERN = {"schema": re.escape(SCHEMA), "environment": r"[a-z0-9][a-z0-9-]{0,63}", "branch": r"release/[a-z0-9._-]+",
           "operation": "|".join(map(re.escape, OPERATIONS)), "base_commit": _SHA, "head_commit": _SHA,
           "running_label": f"none|{_LABEL}", "target_label": _LABEL, "baseline": f"none|{_SHA}",
           "exceptions": f"none|(?:{_ONE})(?:,(?:{_ONE}))*"}
CONFIG_SCHEMA = "rgp-release-config/1"
RECORD_SCHEMA = "rgp-verify/1"


class Refuse(Exception):
    pass


def what(i: dict) -> str:
    return f"{i['operation']} {i['target_label']} @{i['head_commit'][:8]}"


def render(i: dict) -> tuple[str, str]:
    """The canonical title line and intent block: the only text the parser accepts for these fields."""
    return "RELEASE " + what(i), "\n".join([BEGIN] + [f"{k}: {i[k]}" for k in KEYS] + [END])


def message(i: dict) -> str:
    """The whole merge commit message for an intent (title, blank line, block)."""
    title, block = render(i)
    return f"{title}\n\n{block}\n"


def intent_block(msg: str) -> str | None:
    """Exactly one BEGIN and one END line, and no other line naming the marker; else None (= missing)."""
    lines = msg.split("\n")
    marks = [n for n, line in enumerate(lines) if MARK in line]
    if len(marks) != 2 or lines[marks[0]] != BEGIN or lines[marks[1]] != END:
        return None
    return "\n".join(lines[marks[0]:marks[1] + 1])


def parse(msg: str) -> dict:
    block = intent_block(msg)
    if block is None:
        raise Refuse("intent: missing, duplicated or malformed markers (exactly one BEGIN and one END line required)")
    fields = {}
    for line in block.split("\n")[1:-1]:
        m = re.fullmatch(r"([a-z_]+): (\S+)", line)
        if not m or m.group(1) not in KEYS or m.group(1) in fields:
            raise Refuse(f"intent: unparseable, unknown or duplicated line {line[:80]!r}")
        fields[m.group(1)] = m.group(2)
    if set(fields) != set(KEYS):
        raise Refuse(f"intent: missing fields {sorted(set(KEYS) - set(fields))}")
    for k, p in PATTERN.items():
        if not re.fullmatch(p, fields[k]):
            raise Refuse(f"intent: {k}={fields[k][:80]!r} is not allowed")
    if fields["exceptions"] != "none":
        parts = fields["exceptions"].split(",")
        if parts != sorted(set(parts)):
            raise Refuse("intent: exceptions must be sorted and unique")
    title, canonical = render(fields)
    if block != canonical:
        raise Refuse("intent: the block is not in canonical form (field order, spacing)")
    if msg.split("\n", 1)[0] != title:
        raise Refuse(f"intent: the first line is not the canonical title {title!r}")
    return fields


def intent_sha256(i: dict) -> str:
    return hashlib.sha256(render(i)[1].encode()).hexdigest()


def approval_name(i: dict, digest: str, declared) -> str:
    """The environment job's name, built only after every check passed."""
    exc = "" if not declared else " | declared: " + ", ".join(sorted(declared))
    phone, risk = OPERATIONS[i["operation"]]
    name = f"{phone} {i['target_label']} PASS | {what(i)} | {risk} | manifest {digest[:8]}{exc}"
    if "{" in name or "}" in name or "\n" in name:
        raise Refuse("approval name: a brace or a line break")
    return name


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise Refuse(f"git {args[0]}: failed")
    return r.stdout


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def verify(env: dict) -> tuple[dict, dict]:
    """(outputs, record). Raises nothing: a refusal is outputs {"verdict": "FAIL"} and the reasons in the record."""
    reasons: list[str] = []
    record: dict = {"schema": RECORD_SCHEMA, "commit": env.get("GITHUB_SHA", ""), "ref": env.get("GITHUB_REF", "")}

    def check(what_, want, got):
        if want != got:
            reasons.append(f"{what_}: expected {str(want)[:120]!r}, got {str(got)[:120]!r}")

    try:
        repo = Path(env.get("RGP_REPO") or ".")
        sha = env.get("GITHUB_SHA", "")
        if not re.fullmatch(_SHA, sha):
            raise Refuse("GITHUB_SHA is not a full sha")
        cfg = json.loads(git(repo, "show", f"{sha}:gate/release_config.json"))
        if not isinstance(cfg, dict) or cfg.get("schema") != CONFIG_SCHEMA:
            raise Refuse(f"config: schema is not {CONFIG_SCHEMA}")
        check("ref is the release branch", f"refs/heads/{cfg['release_branch']}", env.get("GITHUB_REF"))
        # 1. the build, against its seal
        rel = Path(env.get("RGP_RELEASE_DIR") or "")
        mpath = rel / "MANIFEST.json"
        if not mpath.is_file():
            raise Refuse("the release has no MANIFEST.json")
        digest = sha256_file(mpath)
        record["manifest_sha256"] = digest
        check("manifest digest = the build job's output", env.get("RGP_BUILD_MANIFEST_SHA256"), digest)
        seal = (rel / "MANIFEST.sha256").read_text() if (rel / "MANIFEST.sha256").is_file() else ""
        check("manifest digest = MANIFEST.sha256", f"{digest}  MANIFEST.json\n", seal)
        m = json.loads(mpath.read_text())
        check("manifest schema", "rgp-release-manifest/1", m.get("schema"))
        check("manifest commit = GITHUB_SHA", sha, m.get("commit"))
        check("manifest tree = the commit's tree", git(repo, "rev-parse", f"{sha}^{{tree}}").strip(), m.get("tree"))
        check("manifest operation = the build job's output", env.get("RGP_BUILD_OPERATION"), m.get("operation"))
        listed = {f["path"]: f["sha256"] for f in m.get("files") or []}
        site = rel / "site"
        present = {str(p.relative_to(site)): sha256_file(p) for p in site.rglob("*") if p.is_file()} if site.is_dir() else {}
        check("release files = the manifest's files, digest by digest", listed, present)
        others = sorted(str(p.relative_to(rel)) for p in rel.rglob("*")
                        if p.is_file() and p.name not in ("MANIFEST.json", "MANIFEST.sha256") and site not in p.parents)
        check("nothing else in the release", [], others)
        # 2. the intent, from the commit object only
        msg = git(repo, "show", "-s", "--format=%B", sha)
        intent = parse(msg)
        isha = intent_sha256(intent)
        record["intent"], record["intent_sha256"] = intent, isha
        parents = git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        check("the release commit is a merge of exactly two parents", 2, len(parents))
        check("intent environment = the configured environment", cfg.get("environment"), intent["environment"])
        check("intent branch = the configured release branch", cfg.get("release_branch"), intent["branch"])
        check("intent operation = the build's operation", m.get("operation"), intent["operation"])
        check("intent base_commit = the first parent", parents[:1], [intent["base_commit"]])
        check("intent head_commit = the second parent", parents[1:2], [intent["head_commit"]])
        check("intent running_label = the state record's", m.get("running_label"), intent["running_label"])
        if intent["target_label"] == intent["running_label"]:
            reasons.append("intent: target_label must differ from running_label")
        # 3. the change flags and the run watcher: observed signals
        observed = set()
        baseline = env.get("RGP_FLAGS_BASELINE", "")
        if not re.fullmatch(f"none|{_SHA}", baseline):
            reasons.append(f"change-flags baseline is not none or a sha: {baseline[:60]!r}")
        check("intent baseline = the change flags' baseline", baseline, intent["baseline"])
        if baseline == "none":
            observed.add("baseline-none")
        flags = {}
        for k, tag in FLAGS.items():
            v = env.get(f"RGP_FLAGS_{k}", "")
            flags[k.lower()] = v
            if v not in ("yes", "no"):
                reasons.append(f"change-flags {k.lower()} is not yes or no: {v[:20]!r}")
            elif v == "yes":
                observed.add(tag)
        record["flags"] = {"baseline": baseline, **flags}
        rw = {k: env.get(f"RGP_RUN_WATCH_{k.upper()}", "") for k in ("state", "base", "head")}
        record["run_watch"] = rw
        check("run watcher read this release's parents", parents[:2], [rw["base"], rw["head"]])
        if rw["state"] == "NOT_STARTED":
            observed.add("run-not-started")
        else:
            check("run watcher: the parents' runs started in time (CONFIRMED)", "CONFIRMED", rw["state"])
        declared = set() if intent["exceptions"] == "none" else set(intent["exceptions"].split(","))
        check("declared exceptions = observed signals", sorted(observed), sorted(declared))
        if not reasons:
            name = approval_name(intent, digest, declared)
            outputs = {"verdict": "PASS", "environment": intent["environment"], "operation": intent["operation"],
                       "target_label": intent["target_label"], "manifest_sha256": digest, "intent_sha256": isha,
                       "approval_name": name}
            record.update(verdict="PASS", approval_name=name, reasons=[])
            return outputs, record
    except (Refuse, KeyError, TypeError, ValueError, OSError) as e:
        reasons.append(f"{type(e).__name__}: {e}")
    record.update(verdict="FAIL", reasons=reasons)
    return {"verdict": "FAIL"}, record


def main(env=None) -> int:
    env = dict(os.environ) if env is None else env
    outputs, record = verify(env)
    d = Path(env.get("RGP_VERIFY_RECORD_DIR") or ".")
    d.mkdir(parents=True, exist_ok=True)
    (d / "VERIFY.json").write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a") as fh:
            fh.writelines(f"{k}={v}\n" for k, v in outputs.items())
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(f"### Verify: {record['verdict']}\n\n")
            for r in record.get("reasons") or []:
                fh.write(f"- {r}\n")
            if outputs.get("approval_name"):
                fh.write(f"- approval: `{outputs['approval_name']}`\n")
    print(f"VERIFY={record['verdict']} " + (outputs.get("approval_name", "") or "; ".join(record["reasons"])))
    return 0 if record["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
