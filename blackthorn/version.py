"""Which code is actually running? Commit + an integrity manifest of the files that matter.

``MANIFEST.json`` is written at commit time (``python -m blackthorn.version --write``) and verified by the test
suite. At runtime ``/api/version`` re-hashes the shipped files, so any out-of-band modification of the deployed tree
(for example an overlay extracted over the checkout) shows up immediately as ``drift``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List

from . import __version__

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = Path(__file__).resolve().parent / "MANIFEST.json"
STARTED_AT = time.time()

TRACKED = ("blackthorn_start.py",)
TRACKED_DIRS = ("blackthorn",)
SKIP_PARTS = {"__pycache__", "ui", "node_modules", "tests"}
SKIP_FILES = {"MANIFEST.json"}
# Written by a running app, never shipped: a local database listed here is reported as missing live.
SKIP_SUFFIXES = {".pyc", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".sqlite3-journal"}


def _iter_files(root: Path):
    for rel in TRACKED:
        if (root / rel).is_file():
            yield rel
    for d in TRACKED_DIRS:
        for path in sorted((root / d).rglob("*")):
            if not path.is_file() or path.name in SKIP_FILES or path.suffix in SKIP_SUFFIXES:
                continue
            parts = path.relative_to(root / d).parts
            if any(part in SKIP_PARTS for part in parts[:-1]) or parts[0] in SKIP_PARTS:
                continue
            yield path.relative_to(root).as_posix()


def file_hashes(root: Path = ROOT) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for rel in _iter_files(root):
        out[rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()
    return out


def write_manifest(root: Path = ROOT) -> Dict[str, str]:
    hashes = file_hashes(root)
    MANIFEST_PATH.write_text(json.dumps({"version": __version__, "files": hashes}, indent=1, sort_keys=True) + "\n")
    return hashes


def check_manifest(root: Path = ROOT) -> Dict[str, object]:
    try:
        recorded = json.loads(MANIFEST_PATH.read_text())["files"]
    except (OSError, ValueError, KeyError):
        return {"checked": 0, "drift": [], "missing_manifest": True}
    actual = file_hashes(root)
    drift: List[str] = sorted(rel for rel in recorded if actual.get(rel) != recorded[rel])
    extra = sorted(rel for rel in actual if rel not in recorded)
    return {"checked": len(recorded), "drift": drift, "extra": extra}


def _git_commit() -> str:
    for key in ("RENDER_GIT_COMMIT", "GIT_COMMIT", "SOURCE_VERSION"):
        if os.environ.get(key):
            return os.environ[key]
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def overlay_status(root: Path = ROOT) -> Dict[str, object]:
    """Was anything extracted over the checkout at build time? (the old pipeline did this from Cloudflare D1)

    The build command writes ``.blackthorn_overlay_stamp``. The neutral archive that replaced the legacy overlay carries
    ``.blackthorn_overlay_disabled``. A stamp *without* that marker means a real overlay was applied: the running code
    may then differ from Git, and the UI says so.
    """
    stamp = root / ".blackthorn_overlay_stamp"
    disabled = (root / ".blackthorn_overlay_disabled").exists()
    present = stamp.exists()
    return {"stamp": stamp.read_text().strip()[:12] if present else None, "disabled": disabled, "active": present and not disabled}


def build_info(static_dir: Path) -> Dict[str, object]:
    ui: Dict[str, object] = {}
    try:
        ui = json.loads((static_dir / "build.json").read_text())
    except (OSError, ValueError):
        pass
    integrity = check_manifest()
    return {
        "app": "blackthorn", "version": __version__, "commit": _git_commit(),
        "branch": os.environ.get("RENDER_GIT_BRANCH", ""), "ui": ui,
        "started_at": STARTED_AT, "uptime_seconds": int(time.time() - STARTED_AT),
        "python": sys.version.split()[0], "integrity": integrity,
        "overlay": overlay_status(),
    }


if __name__ == "__main__":
    if "--write" in sys.argv:
        hashes = write_manifest()
        print(f"manifest written: {len(hashes)} files")
    else:
        print(json.dumps(check_manifest(), indent=1))
