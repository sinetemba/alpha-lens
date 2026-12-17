"""Detect a long-running process executing code older than what's on disk.

The updater daemon and the dashboard import the app once and run for days.
On 2026-12-17 the daemon kept running the retired EasyEquities password
login for hours after the cookie-login change landed - each attempt risked
extending the account lock - and nothing said it needed a restart.

`code_fingerprint()` hashes (path, mtime, size) of every tracked source file
- cheap enough for a 60s loop. `STARTED_FINGERPRINT` is taken at import, i.e.
roughly when the process loaded its code.
"""
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def code_fingerprint() -> str:
    digest = hashlib.sha256()
    files = sorted((ROOT / "app").rglob("*.py"))
    for extra in ("main.py", "scripts/run_updater.py"):
        path = ROOT / extra
        if path.exists():
            files.append(path)
    for path in files:
        try:
            stat = path.stat()
        except OSError:
            continue
        digest.update(f"{path.relative_to(ROOT)}:{stat.st_mtime_ns}:{stat.st_size}".encode())
    return digest.hexdigest()[:16]


STARTED_FINGERPRINT = code_fingerprint()


def code_changed_since_start() -> bool:
    return code_fingerprint() != STARTED_FINGERPRINT
