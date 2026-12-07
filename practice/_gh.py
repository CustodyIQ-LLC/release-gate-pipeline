# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""Shared helpers for the practice scripts: a small GitHub API client (a token only in the Authorization header,
never printed, never sent to a redirect target), time helpers and loaders for the gate scripts."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UA = "release-gate-pipeline-practice"
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")


class ReadError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Api:
    def __init__(self, repo: str, token: str | None = None, base: str | None = None, timeout: int = 30):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
            raise ReadError("repo must be owner/name")
        self.repo, self.timeout = repo, timeout
        self.base = (base or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
        token = token if token is not None else (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "")
        self._hdr = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": UA}
        if token:
            self._hdr["Authorization"] = "Bearer " + token

    def url(self, path: str, query: dict | None = None) -> str:
        return f"{self.base}/repos/{self.repo}/{path.lstrip('/')}" + ("?" + urllib.parse.urlencode(query) if query else "")

    def _open(self, req):
        return urllib.request.build_opener(_NoRedirect).open(req, timeout=self.timeout)

    def get(self, path: str, query: dict | None = None):
        try:
            with self._open(urllib.request.Request(self.url(path, query), headers=self._hdr)) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            raise ReadError(f"GET {path}: {type(e).__name__} {getattr(e, 'code', '')}".strip()) from None

    def put(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(self.url(path), data=json.dumps(body).encode(), method="PUT",
                                     headers={**self._hdr, "Content-Type": "application/json"})
        try:
            with self._open(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, {}
        except Exception as e:  # noqa: BLE001
            raise ReadError(f"PUT {path}: {type(e).__name__}") from None

    def raw(self, path: str) -> bytes:
        """A download that may redirect to storage: the redirect is followed WITHOUT the Authorization header."""
        try:
            with self._open(urllib.request.Request(self.url(path), headers=self._hdr)) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
            if not loc:
                raise ReadError(f"GET {path}: HTTP {e.code}") from None
        except Exception as e:  # noqa: BLE001
            raise ReadError(f"GET {path}: {type(e).__name__}") from None
        try:
            with self._open(urllib.request.Request(loc, headers={"User-Agent": UA})) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            raise ReadError(f"GET storage for {path}: {type(e).__name__}") from None

    def log_lines(self, job_id: int) -> list[str]:
        text = self.raw(f"actions/jobs/{int(job_id)}/logs").decode("utf-8", "replace")
        return [STAMP.sub("", line.rstrip("\r"), count=1) for line in text.split("\n")]


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(s: str) -> float:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def load_gate(name: str):
    """Import gate/<name>.py by path (the gate scripts are standalone so CI can run them with python3 -I)."""
    path = ROOT / "gate" / f"{name}.py"
    key = f"rgp_gate_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


def wait_until(at: str, sleep=time.sleep, now=time.time) -> None:
    """ONE sleep until the set time (no polling)."""
    left = parse_utc(at) - now()
    if left > 0:
        sleep(left)
