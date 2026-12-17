"""Settings & status page: what is configured, and whether the background jobs are healthy.

Read-only by design - every setting lives in `.env`, which this page never
writes (secrets typed into a browser form would end up in a plaintext file
anyway). It shows which values are set, never the values themselves.
"""

from pathlib import Path

import pandas as pd
import streamlit as st
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.dashboard.utils import _to_display_tz, format_twelve_data_quota
from app.models.base import utcnow_naive
from app.models.updater_run import UpdaterRun
from app.notifications.notification_service import NotificationService
from app.services import backup
from app.services.source_health import FAILING_ALERT_AFTER, source_statuses

# Heartbeat job names written by the updater -> what the user sees.
_JOB_LABELS = {
    "price_news_update": "Prices + news (3x daily)",
    "daily_historical": "History + dividends (daily)",
    "weekly_cleanup": "Old news cleanup (weekly)",
    "database_backup": "Database backup (weekly)",
}


def show_settings(db: Session):
    st.header("⚙️ Settings & Status")
    st.caption(
        "Settings are read from the `.env` file in the app folder. Edit it, then restart the "
        "dashboard and the updater (`schtasks /end /tn AlphaLensUpdater` then "
        "`schtasks /run /tn AlphaLensUpdater`) for changes to apply."
    )

    _render_notifications(db)
    st.markdown("---")
    _render_updater_status(db)
    st.markdown("---")
    _render_backups(db)
    st.markdown("---")
    _render_source_health(db)
    st.markdown("---")
    _render_ee_session()
    st.markdown("---")
    _render_data_sources()


def _render_source_health(db: Session):
    st.subheader("🩺 Data source health")
    statuses = source_statuses(db)
    if not statuses:
        st.info("No source fetches recorded yet - they appear after the next updater run.")
        return
    now = utcnow_naive()
    fmt = lambda ts: _to_display_tz(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"  # noqa: E731
    rows = []
    for s in statuses:
        failing = s.failing_for(now)
        if s.ok:
            status = "✅ OK"
        elif failing is not None and failing >= FAILING_ALERT_AFTER:
            status = f"❌ Failing {failing.days}d {failing.seconds // 3600}h"
        else:
            status = "⚠️ Last attempt failed"
        rows.append({
            "Source": s.label,
            "Status": status,
            "Last success": fmt(s.last_success),
            "Last failure": fmt(s.last_failure),
            "Last error": "" if s.ok else (s.last_detail or ""),
        })
    failing_long = sum(r["Status"].startswith("❌") for r in rows)
    if failing_long:
        st.error(f"{failing_long} source(s) have failed every attempt for 2+ days - a system notification was raised.")
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption(
        "One heartbeat per fetch (updater runs and dashboard refreshes), kept 30 days. Times "
        "are SAST. A source that simply wasn't fetched is not a failure - Metals.dev, for "
        "example, is fetched once a day by the 18:00 job and when the Commodities page refreshes."
    )


def _render_ee_session():
    """How long the EasyEquities sign-in has lasted (app/collectors/ee_session)."""
    from datetime import datetime, timezone
    from app.collectors import ee_session

    st.subheader("🔑 EasyEquities sign-in")
    if not settings.easyequities_username:
        st.caption("EasyEquities sync isn't configured.")
        return
    meta = ee_session.read_session_meta()
    signed_in = ee_session._parse(meta.get("signed_in_at"))
    if signed_in is None:
        st.info(
            "No sign-in recorded yet. Run `python scripts\\ee_manual_login.py`, sign in in the "
            "window it opens and keep it open until it prints \"Signed in\"."
        )
        return
    fmt = lambda ts: _to_display_tz(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"  # noqa: E731
    last_ok = ee_session._parse(meta.get("last_ok_at"))
    renewed = ee_session._parse(meta.get("last_renewed_at"))
    expired = ee_session._parse(meta.get("expired_at"))
    age = ee_session.format_duration(datetime.now(timezone.utc) - signed_in)
    if expired:
        st.error(
            f"Signed out by EasyEquities (noticed {fmt(expired)}) - holdings can't sync. "
            "Run `python scripts\\ee_manual_login.py` to sign in again."
        )
    else:
        st.success(f"Signed in {fmt(signed_in)} ({age} ago) - the session is renewed automatically.")
    cols = st.columns(3)
    cols[0].metric("Last worked", fmt(last_ok))
    cols[1].metric("Last renewed", fmt(renewed))
    cols[2].metric("Past sign-ins lasted", ee_session.lifetime_summary(meta) or "-")
    st.caption(
        "The platform session lapses after ~30 min idle and is renewed from your EasyID sign-in "
        "without a password. Only when EasyID itself signs you out do you need the script "
        "again; each sign-in's lifetime (up to its last successful use) is recorded here. "
        "Times are SAST."
    )


def _yes_no(value: bool) -> str:
    return "✅ Set" if value else "— Not set"


def _render_notifications(db: Session):
    st.subheader("🔔 Alert delivery")
    channels = NotificationService.channel_status()
    configured = [name for name, ok in channels.items() if ok]

    if not settings.notification_enabled:
        st.info(
            "External delivery is **off** (`NOTIFICATION_ENABLED=false`). Alerts are still "
            "recorded on the Notifications page."
        )
    elif not configured:
        st.warning(
            "Delivery is **on** but no channel is configured, so every alert send fails "
            "(you'll see 'Failed to send notification' in the updater log). Fill in one "
            "channel below in `.env`, or set `NOTIFICATION_ENABLED=false`. Alerts are still "
            "recorded on the Notifications page either way."
        )

    st.dataframe(
        pd.DataFrame([
            {"Channel": "Email", "Status": _yes_no(channels["email"]),
             "Needs": "NOTIFICATION_EMAIL_FROM, NOTIFICATION_EMAIL_PASSWORD (+ SMTP host/port)"},
            {"Channel": "ntfy", "Status": _yes_no(channels["ntfy"]), "Needs": "NOTIFICATION_NTFY_TOPIC"},
            {"Channel": "Discord", "Status": _yes_no(channels["discord"]),
             "Needs": "NOTIFICATION_DISCORD_WEBHOOK_URL"},
            {"Channel": "Telegram", "Status": _yes_no(channels["telegram"]),
             "Needs": "NOTIFICATION_TELEGRAM_BOT_TOKEN, NOTIFICATION_TELEGRAM_CHAT_ID"},
        ]),
        hide_index=True,
        width="stretch",
    )
    st.caption(
        "Per-stock alert rules (target, stop loss, daily-move threshold) are set on the "
        "Watchlist page when adding or editing a stock."
    )

    flash = st.session_state.pop("settings_test_flash", None)
    if flash:
        level, message = flash
        getattr(st, level)(message)

    can_test = settings.notification_enabled and bool(configured)
    col1, col2 = st.columns([2, 1])
    with col1:
        target = st.selectbox(
            "Send a test to", ["All configured channels"] + configured,
            disabled=not can_test, key="settings_test_channel",
        )
    with col2:
        st.write("")
        if st.button("Send test notification", disabled=not can_test, key="settings_test_send"):
            with st.spinner("Sending..."):
                ok, message = NotificationService(db).send_test(
                    None if target == "All configured channels" else target
                )
            st.session_state["settings_test_flash"] = ("success" if ok else "error", message)
            st.rerun()


def _render_updater_status(db: Session):
    st.subheader("🔄 Background updater")
    latest = dict(
        db.query(UpdaterRun.job_name, func.max(UpdaterRun.finished_at))
        .group_by(UpdaterRun.job_name).all()
    )
    rows = []
    for job, label in _JOB_LABELS.items():
        finished = latest.get(job)
        run = None
        if finished is not None:
            run = db.query(UpdaterRun).filter(
                UpdaterRun.job_name == job, UpdaterRun.finished_at == finished
            ).first()
        last_ok = db.query(func.max(UpdaterRun.finished_at)).filter(
            UpdaterRun.job_name == job, UpdaterRun.success == True
        ).scalar()
        rows.append({
            "Job": label,
            "Last run": _to_display_tz(finished).strftime("%Y-%m-%d %H:%M") if finished else "Never (last 30 days)",
            "Result": ("✅ OK" if run.success else "❌ Failed") if run else "-",
            "Last success": _to_display_tz(last_ok).strftime("%Y-%m-%d %H:%M") if last_ok else "-",
            "Detail": (run.detail or "") if run else "",
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption(
        "Times are SAST. Missed runs (e.g. while the PC slept) are made up automatically "
        "once it wakes. If nothing has run recently, check the scheduled task with "
        "`schtasks /query /tn AlphaLensUpdater`."
    )


def _render_backups(db: Session):
    st.subheader("💾 Database backups")

    flash = st.session_state.pop("settings_backup_flash", None)
    if flash:
        level, message = flash
        getattr(st, level)(message)

    if st.button("💾 Back up now", key="settings_backup_now"):
        with st.spinner("Backing up the database..."):
            try:
                path = backup.backup_database()
                unverified = (
                    " (unverified - pg_restore not found)"
                    if backup.last_backup_verified is False else ""
                )
                # Heartbeat row so the status table above reflects the manual
                # backup too, not just the daemon's weekly run.
                db.add(UpdaterRun(
                    job_name="database_backup", success=True,
                    detail=f"manual: {path.name}{unverified}",
                ))
                db.commit()
                st.session_state["settings_backup_flash"] = (
                    "warning" if unverified else "success",
                    f"Backup written to {path.name}.{unverified}",
                )
            except Exception as e:
                db.rollback()
                st.session_state["settings_backup_flash"] = (
                    "error", f"Backup failed: {e}"
                )
        st.rerun()

    backups = backup.list_backups()
    if backups:
        newest = backups[0]
        newest_at = backup.latest_backup_time()
        col1, col2, col3 = st.columns(3)
        col1.metric("Latest backup", newest_at.strftime("%Y-%m-%d %H:%M"))
        col2.metric("Copies kept", f"{len(backups)} / {settings.backup_keep}")
        col3.metric("Latest size", f"{newest.stat().st_size / 1024 / 1024:.1f} MB")
        if backup.backup_due():
            st.warning(
                f"The latest backup is more than {settings.backup_interval_days} days old - "
                "the updater should take one shortly. Check it is running."
            )
    else:
        st.warning("No backups yet. The updater takes one automatically; to take one now run "
                   "`python scripts\\run_updater.py --backup`.")
    st.caption(
        f"Stored in `{Path(settings.backup_dir).resolve()}` - one every "
        f"{settings.backup_interval_days} days. Restore steps are in the README (Backups)."
    )


def _render_data_sources():
    st.subheader("🌐 Data sources")
    quota = format_twelve_data_quota()
    rows = [
        {"Source": "Yahoo Finance", "Used for": "JSE prices, history, dividends, company search",
         "Status": "✅ On" if settings.yfinance_enabled else "— Off (YFINANCE_ENABLED)"},
        {"Source": "Twelve Data", "Used for": "Prices/history (free plan has no JSE coverage)",
         "Status": (f"✅ On - {quota}" if quota else "✅ On") if settings.twelve_data_enabled
         else "— Off (TWELVE_DATA_ENABLED)"},
        {"Source": "EasyEquities", "Used for": "Portfolio sync",
         "Status": _yes_no(bool(settings.easyequities_username and settings.easyequities_password))},
        {"Source": "Luno", "Used for": "Crypto holdings sync + ZAR prices",
         "Status": _yes_no(bool(settings.luno_api_key_id and settings.luno_api_secret))},
        {"Source": "Moneyweb", "Used for": "Top movers, dividend watch",
         "Status": _yes_no(bool(settings.moneyweb_username and settings.moneyweb_password))},
        {"Source": "Metals.dev", "Used for": "Commodity spot prices",
         "Status": _yes_no(bool(settings.metals_dev_api_key))},
        {"Source": "Alpha Vantage", "Used for": "Commodity price history (AV_* series)",
         "Status": _yes_no(bool(settings.alpha_vantage_api_key))},
        {"Source": "GoldAPI", "Used for": "Bullion spot + year-end prices",
         "Status": _yes_no(bool(settings.gold_api_key))},
        {"Source": "CoinGecko", "Used for": "Crypto prices + search",
         "Status": "✅ On (no key needed)"},
        {"Source": "NewsData.io", "Used for": "Company news",
         "Status": _yes_no(bool(settings.newsdata_api_key))},
    ]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
