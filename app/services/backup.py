"""
Database backups.

Prices and news can always be re-fetched, but holdings, crypto/bullion
purchases and watchlist settings are typed in by hand and exist nowhere
else. The updater daemon calls `backup_if_due()` from its once-a-minute loop,
so a backup is taken whenever the newest one is older than
`backup_interval_days` - a fixed cron slot would be missed while the machine
sleeps. `scripts\\run_updater.py --backup` forces one.

- PostgreSQL: `pg_dump -Fc` (custom format). Restore with:
    pg_restore --clean --if-exists -h localhost -U <user> -d <db> <file>.dump
- SQLite: online copy via the sqlite3 backup API (safe while the app runs).
  Restore by stopping the app and copying the file over the database.

Only the newest `backup_keep` files are kept.
"""

import glob
import os
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from loguru import logger
from sqlalchemy.engine import make_url

from app.config.settings import settings

ROOT = Path(__file__).resolve().parents[2]

BACKUP_PREFIX = "alphalens_"
BACKUP_PATTERNS = (f"{BACKUP_PREFIX}*.dump", f"{BACKUP_PREFIX}*.db")


def _backup_dir() -> Path:
    path = Path(settings.backup_dir)
    if not path.is_absolute():
        path = ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_backups() -> list[Path]:
    """Existing backup files, newest first."""
    directory = _backup_dir()
    files = [Path(p) for pattern in BACKUP_PATTERNS for p in glob.glob(str(directory / pattern))]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def latest_backup_time() -> Optional[datetime]:
    """Local mtime of the newest backup, or None if there are none."""
    backups = list_backups()
    if not backups:
        return None
    return datetime.fromtimestamp(backups[0].stat().st_mtime)


def _find_pg_tool(name: str) -> Optional[str]:
    if name == "pg_dump" and settings.pg_dump_path:
        return settings.pg_dump_path
    on_path = shutil.which(name)
    if on_path:
        return on_path
    # Windows installs don't put the PostgreSQL bin dir on PATH; prefer the
    # newest version so the client is never older than the server.
    candidates = glob.glob(rf"C:\Program Files\PostgreSQL\*\bin\{name}.exe")

    def _version(path: str) -> float:
        try:
            return float(Path(path).parents[1].name)
        except ValueError:
            return 0.0

    return max(candidates, key=_version) if candidates else None


def _verify_sqlite(target: Path) -> None:
    """A truncated/corrupt SQLite copy must not pass as a valid backup."""
    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    if rows != [("ok",)]:
        raise RuntimeError(f"integrity_check failed: {rows[0][0] if rows else 'no result'}")


def _verify_postgres(target: Path) -> bool:
    """`pg_restore -l` parses the archive TOC - a truncated dump fails it.

    Returns False when pg_restore isn't installed and the dump could not be
    verified - it is still kept, but callers should flag it as unverified
    rather than letting it pass as a proven-restorable backup.
    """
    pg_restore = _find_pg_tool("pg_restore")
    if not pg_restore:
        logger.warning("pg_restore not found - skipping backup verification")
        return False
    result = subprocess.run(
        [pg_restore, "-l", str(target)], capture_output=True, text=True, timeout=120
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"pg_restore -l failed ({result.returncode}): {result.stderr.strip()[:300]}"
        )
    return True


def _backup_postgres(url, target: Path) -> None:
    pg_dump = _find_pg_tool("pg_dump")
    if not pg_dump:
        raise RuntimeError("pg_dump not found - set PG_DUMP_PATH in .env")
    cmd = [pg_dump, "-Fc", "--no-owner", "-f", str(target)]
    if url.host:
        cmd += ["-h", url.host]
    if url.port:
        cmd += ["-p", str(url.port)]
    if url.username:
        cmd += ["-U", url.username]
    cmd.append(url.database)
    env = os.environ.copy()
    if url.password:
        # Via the environment, never the command line (visible in process lists).
        env["PGPASSWORD"] = url.password
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise RuntimeError(f"pg_dump exited {result.returncode}: {result.stderr.strip()[:300]}")


def _backup_sqlite(url, target: Path) -> None:
    # url.database is relative to the repo root (e.g. ./data/stock_analyzer.db)
    # - resolve it there rather than trusting cwd, and open mode=rw so a
    # missing file fails instead of silently backing up a new empty DB.
    db_path = Path(url.database)
    if not db_path.is_absolute():
        db_path = (ROOT / db_path).resolve()
    source = sqlite3.connect(f"file:{db_path}?mode=rw", uri=True)
    try:
        dest = sqlite3.connect(str(target))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()


def _prune(keep: int) -> int:
    removed = 0
    for old in list_backups()[max(keep, 1):]:
        try:
            old.unlink()
            removed += 1
        except OSError as e:
            logger.warning(f"Could not remove old backup {old}: {e}")
    return removed


# Whether the most recent backup was verified restorable. False means the
# file was kept but never proven (pg_restore missing); the caller records
# it in the run detail so an unverified archive can't pass as a good one.
last_backup_verified: Optional[bool] = None


def _cleanup_stray_partials(directory: Path, older_than_hours: float = 24) -> None:
    """Remove .partial files left by a killed backup process.

    A process killed mid-dump never runs the exception cleanup, and the
    orphaned pg_dump child can keep writing after the parent exits - give
    strays a grace window before deleting.
    """
    cutoff = datetime.now().timestamp() - older_than_hours * 3600
    for stale in glob.glob(str(directory / f"{BACKUP_PREFIX}*.partial")):
        try:
            if Path(stale).stat().st_mtime < cutoff:
                Path(stale).unlink()
        except OSError:
            pass


def backup_database() -> Path:
    """Take a backup now and prune old ones. Returns the new file's path.

    The dump writes to a ``.partial`` name that never matches the backup
    listing and is renamed to the final name only after verification - so a
    backup killed mid-write can neither count as the newest backup (which
    would suppress real ones for a week) nor show as restorable.
    """
    global last_backup_verified
    last_backup_verified = None
    url = make_url(settings.database_url)
    # Second-resolution + PID: two concurrent backups (daemon catch-up vs a
    # manual --backup) used to target the same file and interleave output.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + f"_{os.getpid()}"
    if url.get_backend_name() == "postgresql":
        target = _backup_dir() / f"{BACKUP_PREFIX}{stamp}.dump"
        backup_fn = _backup_postgres
    elif url.get_backend_name() == "sqlite":
        target = _backup_dir() / f"{BACKUP_PREFIX}{stamp}.db"
        backup_fn = _backup_sqlite
    else:
        raise RuntimeError(f"Backups not supported for {url.get_backend_name()}")
    partial = Path(str(target) + ".partial")

    _cleanup_stray_partials(_backup_dir())
    try:
        backup_fn(url, partial)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    if not partial.exists() or partial.stat().st_size == 0:
        partial.unlink(missing_ok=True)
        raise RuntimeError("Backup produced an empty file")

    # A non-empty file is not enough - verify the archive actually parses
    # before counting it as a restorable backup.
    try:
        if url.get_backend_name() == "postgresql":
            last_backup_verified = _verify_postgres(partial)
        else:
            _verify_sqlite(partial)
            last_backup_verified = True
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    os.replace(partial, target)

    removed = _prune(settings.backup_keep)
    logger.info(
        f"Database backup written: {target} ({target.stat().st_size / 1024:.0f} KB)"
        + (f", pruned {removed} old backup(s)" if removed else "")
    )
    return target


def backup_due(now: Optional[datetime] = None) -> bool:
    """Whether the newest backup is older than the configured interval."""
    latest = latest_backup_time()
    if latest is None:
        return True
    now = now or datetime.now()
    return now - latest >= timedelta(days=settings.backup_interval_days)
