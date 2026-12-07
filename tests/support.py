# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""Shared test helpers: the commit_dependent mark, a local fake GitHub API, Git scratch repositories, and loaders for
the gate scripts and the inline steps of the workflows. Standard library only."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "gate"
PRACTICE = ROOT / "practice"
WORKFLOWS = ROOT / ".github" / "workflows"
CREDIT = "Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License."
GIT_ENV = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test",
           "GIT_COMMITTER_EMAIL": "test@example.invalid", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def commit_dependent(obj):
    """Mark a test (or a TestCase class) as reading this repository's Git metadata, the ref or the run's commit."""
    obj.commit_dependent = True
    return obj


def load(path: Path, name: str | None = None):
    """Import a script by path (the gate scripts run with python3 -I in CI, so they are not a package)."""
    spec = importlib.util.spec_from_file_location(name or "rgp_" + path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def workflow(name: str) -> str:
    return (WORKFLOWS / name).read_text()


def inline(workflow_text: str, marker: str) -> str:
    """The body of a ``python3 -I - <<'MARKER'`` heredoc in a workflow, dedented."""
    m = re.search(r"<<'%s'\n(.*?)\n\s*%s\n" % (re.escape(marker), re.escape(marker)), workflow_text, re.S)
    if not m:
        raise AssertionError(f"no heredoc {marker}")
    lines = m.group(1).split("\n")
    pad = min(len(line) - len(line.lstrip(" ")) for line in lines if line.strip())
    return "\n".join(line[pad:] for line in lines) + "\n"


def jobs(workflow_text: str) -> dict[str, str]:
    """Each job's text by id (two-space indented keys under ``jobs:``)."""
    body = workflow_text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z][a-z0-9-]*):\n", body, flags=re.M)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}


def steps(job_text: str) -> list[str]:
    """Each step's text (``      - `` items)."""
    s = job_text.split("\n    steps:\n", 1)[1]
    return [p for p in re.split(r"^      - ", s, flags=re.M) if p.strip()]


# ---- Git scratch repositories --------------------------------------------------------------------------------------
def env(**extra) -> dict:
    e = dict(os.environ)
    e.update(GIT_ENV)
    e.update({k: str(v) for k, v in extra.items()})
    return e


def git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=env())
    if check and r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


def new_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", branch)
    git(path, "config", "user.name", "Test")                  # for scripts that commit without the test's env
    git(path, "config", "user.email", "test@example.invalid")
    return path


def write(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def commit(repo: Path, message: str, files: dict[str, str] | None = None) -> str:
    if files:
        write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def run(args: list[str], cwd: Path, **extra) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=env(**extra), timeout=120)


def outputs(path: Path) -> dict:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
    return out


def zip_bytes(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


# ---- a local fake GitHub API ---------------------------------------------------------------------------------------
class FakeGitHub:
    """A loopback HTTP server. ``routes`` maps "METHOD /path?query" (or "METHOD /path", matched when no exact key) to
    (status, body, headers). Bodies that are not bytes are sent as JSON. Every request is kept in ``requests``."""

    def __init__(self, routes: dict | None = None):
        self.routes = dict(routes or {})
        self.requests: list[dict] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                fake.requests.append({"method": method, "path": self.path, "headers": dict(self.headers),
                                      "body": body.decode() if body else ""})
                key = f"{method} {self.path}"
                route = fake.routes.get(key)
                if route is None:
                    route = fake.routes.get(f"{method} {self.path.split('?')[0]}")
                if route is None:
                    route = (404, {"message": "Not Found"}, {})
                if callable(route):
                    route = route(self.path, body)
                status, payload = route[0], route[1]
                headers = route[2] if len(route) > 2 else {}
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v.replace("{base}", fake.url))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._serve("GET")

            def do_POST(self):
                self._serve("POST")

            def do_PUT(self):
                self._serve("PUT")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()
