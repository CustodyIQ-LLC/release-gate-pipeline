# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""RECEIPT COMPARE: unpack a run's receipt, check its SHA256SUMS, and compare its values with the filed prediction.

usage: compare.py --prediction FILE (--receipt receipt.zip | --repo OWNER/NAME --run-id N [--attempt 1])

The prediction's expect.receipt maps "FILE" to the file's whole text (stripped) or "FILE:dotted.key" to a value inside
a JSON file. Every file of the receipt must be listed in SHA256SUMS with its digest, and every listed file present.
Prints the receipt archive's sha256 for filing. Exit 0 all equal, 1 any difference, 2 a read failed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh  # noqa: E402


def open_receipt(blob: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        files = {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
    if "SHA256SUMS" not in files:
        raise ValueError("the receipt has no SHA256SUMS")
    listed = {}
    for line in files["SHA256SUMS"].decode().splitlines():
        digest, name = line.split("  ", 1)
        listed[name] = digest
    actual = {n: hashlib.sha256(b).hexdigest() for n, b in files.items() if n != "SHA256SUMS"}
    if listed != actual:
        raise ValueError(f"SHA256SUMS does not match the receipt's files "
                         f"(listed only: {sorted(set(listed) - set(actual))}, unlisted: {sorted(set(actual) - set(listed))}, "
                         f"different: {sorted(n for n in listed if n in actual and listed[n] != actual[n])})")
    return files


def value(files: dict[str, bytes], key: str):
    name, _, path = key.partition(":")
    if name not in files:
        return f"<no {name}>"
    if not path:
        return files[name].decode().strip()
    v = json.loads(files[name])
    for part in path.split("."):
        v = v.get(part) if isinstance(v, dict) else None
    return v


def main(argv=None, api=None) -> int:
    ap = argparse.ArgumentParser(prog="compare.py")
    ap.add_argument("--prediction", required=True)
    ap.add_argument("--receipt")
    ap.add_argument("--repo")
    ap.add_argument("--run-id", type=int)
    ap.add_argument("--attempt", type=int, default=1)
    a = ap.parse_args(argv)
    p = json.loads(Path(a.prediction).read_text())
    try:
        if a.receipt:
            blob = Path(a.receipt).read_bytes()
        else:
            api = api or _gh.Api(a.repo)
            name = f"receipt-{a.run_id}-{a.attempt}"
            arts = api.get(f"actions/runs/{a.run_id}/artifacts", {"name": name}).get("artifacts") or []
            if len(arts) != 1:
                raise _gh.ReadError(f"{len(arts)} artifacts named {name}")
            blob = api.raw(f"actions/artifacts/{int(arts[0]['id'])}/zip")
        print(f"RECEIPT_ZIP_SHA256 {hashlib.sha256(blob).hexdigest()}")
        files = open_receipt(blob)
    except (_gh.ReadError, OSError, ValueError, zipfile.BadZipFile) as e:
        print(f"RECEIPT=UNREADABLE {e}")
        return 2
    diffs = 0
    for key, want in (p.get("expect", {}).get("receipt") or {}).items():
        got = value(files, key)
        ok = got == want
        diffs += not ok
        print(f"{'OK  ' if ok else 'DIFF'} {key}: predicted {want!r} | receipt {got!r}")
    print("RECEIPT=MATCH" if not diffs else f"RECEIPT=DIFF {diffs} difference(s). Stop.")
    return 0 if not diffs else 1


if __name__ == "__main__":
    sys.exit(main())
