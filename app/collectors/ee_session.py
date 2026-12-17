"""How long the EasyEquities sign-in actually lasts.

The harvested session (scripts/ee_manual_login.py) is renewed silently from
the EasyID session (`EasyEquitiesCollector._silent_renew`), but EasyID's own
lifetime is unknown. This keeps a small record in data/ee_session_meta.json
- when you signed in, when the session last worked / was renewed, when it
expired - plus the lifetimes of past sign-ins, so Settings can show it and
the re-sign-in reminder can say how long the last one lasted.

All timestamps are ISO-8601 UTC strings. Every function is best effort: a
bookkeeping failure must never fail a sync.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from loguru import logger

SESSION_META_FILE = Path(__file__).resolve().parents[2] / "data" / "ee_session_meta.json"
MAX_LIFETIMES = 10


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def read_session_meta() -> dict:
    try:
        return json.loads(SESSION_META_FILE.read_text())
    except Exception:
        return {}


def _write(meta: dict) -> None:
    try:
        SESSION_META_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SESSION_META_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, indent=2))
        tmp.replace(SESSION_META_FILE)
    except Exception as e:
        logger.warning(f"Could not write {SESSION_META_FILE.name}: {e.__class__.__name__}")


def record_signed_in(now: Optional[datetime] = None) -> None:
    """A fresh manual sign-in: restart the clock, keep past lifetimes."""
    meta = read_session_meta()
    _write({
        "signed_in_at": (now or _now()).isoformat(),
        "lifetimes_hours": meta.get("lifetimes_hours", [])[-MAX_LIFETIMES:],
    })


def record_ok(renewed: bool, now: Optional[datetime] = None) -> None:
    """The session worked (renewed=True: after a silent renewal)."""
    meta = read_session_meta()
    stamp = (now or _now()).isoformat()
    meta["last_ok_at"] = stamp
    # A sign-in made before tracking existed (or by an older script) has no
    # start time - count from the first time it was seen working instead,
    # so lifetimes are a lower bound rather than missing.
    meta.setdefault("signed_in_at", stamp)
    if renewed:
        meta["last_renewed_at"] = stamp
    meta.pop("expired_at", None)
    _write(meta)


def record_expired(now: Optional[datetime] = None) -> Optional[timedelta]:
    """EasyID itself signed us out. Returns how long the sign-in lasted.

    Only the first detection per sign-in is recorded (syncs keep failing
    until the script is re-run). The lifetime is measured up to the last
    time the session worked - the expiry happened somewhere after that.
    """
    meta = read_session_meta()
    if meta.get("expired_at"):
        return None
    now = now or _now()
    meta["expired_at"] = now.isoformat()
    signed_in, last_ok = _parse(meta.get("signed_in_at")), _parse(meta.get("last_ok_at"))
    lifetime = None
    if signed_in and last_ok and last_ok >= signed_in:
        lifetime = last_ok - signed_in
        meta["lifetimes_hours"] = (
            meta.get("lifetimes_hours", []) + [round(lifetime.total_seconds() / 3600, 1)]
        )[-MAX_LIFETIMES:]
        logger.warning(
            f"EasyEquities: the EasyID sign-in from {signed_in:%Y-%m-%d %H:%M} UTC lasted at "
            f"least {format_duration(lifetime)} (last worked {last_ok:%Y-%m-%d %H:%M} UTC)"
        )
    _write(meta)
    return lifetime


def format_duration(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    if hours < 1:
        return f"{max(1, round(hours * 60))} min"
    if hours < 48:
        return f"{hours:.1f} h"
    return f"{hours / 24:.1f} days"


def lifetime_summary(meta: Optional[dict] = None) -> Optional[str]:
    """'lasted 2.0 days, 1.5 days' for past sign-ins (newest first), or None."""
    meta = read_session_meta() if meta is None else meta
    lifetimes = meta.get("lifetimes_hours") or []
    if not lifetimes:
        return None
    return ", ".join(format_duration(timedelta(hours=h)) for h in reversed(lifetimes[-3:]))
