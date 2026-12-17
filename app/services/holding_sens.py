"""SENS announcements for the JSE shares you hold: store, alert, classify.

The daily historical job calls refresh_holding_announcements(): one request
per held JSE share to its Moneyweb company page (~10 most recent SENS
each), new ones stored in `sens_announcements` and raised as `type="sens"`
notifications. Announcements that may need a decision from a shareholder
(repurchase/takeover offers, delisting, business rescue...) are flagged in
the title. holding_statuses() feeds the Portfolio page: which holdings are
suspended, and any pending corporate action.

Why company pages rather than the all-company SENS page: that page spans
about one trading day, so a day the PC slept through would lose
announcements for good. Streamlit-free - the updater imports it.
"""
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.base import utcnow_naive
from app.models.sens_announcement import SensAnnouncement

# First fetch for a symbol backfills its history - only alert on what's recent.
BACKFILL_ALERT_WINDOW = timedelta(days=3)
REQUEST_SPACING_SECONDS = 0.5
# A suspension counts as current when its latest suspension announcement is
# this recent (JSE requires quarterly suspension updates) and nothing later
# says trading resumed.
SUSPENSION_FRESH = timedelta(days=200)
# Decision-type SENS older than this is no longer surfaced (unless the share
# is suspended - then the action stays open until trading resumes).
CORPORATE_ACTION_DAYS = 365

# Trading suspensions only - "temporary suspension of operations at <mine>"
# (WEZ) and "suspensive conditions" (ENX) are not.
SUSPENSION_PHRASES = ("suspension update", "suspension of trading", "suspension of listing",
                      "suspension in trading", "trading suspended", "suspended from trading",
                      "remain suspended")
RESUMPTION_PHRASES = ("lifting of suspension", "suspension lifted", "resumption of trading",
                      "lifting of the suspension", "trading resumes")
# Headlines that can require a shareholder decision or change what you hold.
# Routine AGMs are deliberately absent (every company has one a year - they
# flagged 28 of 42 holdings); a meeting that decides something comes with a
# circular, which is matched.
CORPORATE_ACTION_PHRASES = (
    "repurchase offer", "offer to shareholders", "mandatory offer", "firm intention",
    "scheme of arrangement", "delisting", "delist", "odd-lot", "odd lot", "rights offer",
    "unbundling", "business rescue", "liquidation", "takeover", "tender offer", "circular",
)
# Outcomes of something already decided - nothing left to act on.
CORPORATE_ACTION_EXCLUDE = ("results of", "report of proceedings", "report on proceedings",
                            "withdrawal of cautionary")


def _has(headline: str, phrases) -> bool:
    text = (headline or "").lower()
    return any(p in text for p in phrases)


def _phrases(headline: str) -> set:
    """Corporate-action phrases in a headline ('odd lot' normalised to 'odd-lot')."""
    text = (headline or "").lower().replace("odd lot", "odd-lot")
    return {p for p in CORPORATE_ACTION_PHRASES if p != "odd lot" and p in text}


def is_corporate_action(headline: str) -> bool:
    return _has(headline, CORPORATE_ACTION_PHRASES) and not _has(headline, CORPORATE_ACTION_EXCLUDE)


def _to_naive_utc(ts):
    if ts is None:
        return None
    if ts.tzinfo is not None:
        from datetime import timezone
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts


def held_sens_symbols(db: Session) -> list[str]:
    """Held JSE share codes (no indexes/ETF pseudo-symbols with . ^ _ =)."""
    from app.services.penny_scan import held_jse_symbols
    return sorted(s for s in held_jse_symbols(db) if s and not any(c in s for c in ".^_="))


def refresh_holding_announcements(db: Session, collector=None, symbols=None,
                                  spacing: float = REQUEST_SPACING_SECONDS) -> Optional[int]:
    """Fetch, store and alert new SENS for held shares. Returns the number of
    new announcements stored, or None when every fetch failed."""
    from app.collectors.moneyweb import MoneywebCollector
    from app.notifications.notification_service import NotificationService
    from app.services.source_health import record_source

    collector = collector or MoneywebCollector()
    symbols = held_sens_symbols(db) if symbols is None else symbols
    if not symbols:
        return 0

    has_history = {s for (s,) in db.query(SensAnnouncement.symbol).distinct().all()}
    now = utcnow_naive()
    notifier = NotificationService(db)
    stored, failed, alerts, new_rows = 0, [], [], []

    fetched = []  # (symbol, row, backfill)
    for i, symbol in enumerate(symbols):
        if i and spacing:
            time.sleep(spacing)
        rows = collector.get_company_sens(symbol)
        if rows is None:
            failed.append(symbol)
            continue
        backfill = symbol not in has_history
        fetched.extend((symbol, row, backfill) for row in rows)

    # Dedup on exactly the fetched URLs (source_url is globally unique). The
    # old prefetch was scoped to held symbols AND published_at within 2 years
    # - its `>=` filter dropped the 183 undated rows stored on 2026-11-21/22,
    # so every run re-inserted them, hit the unique index and rolled back the
    # WHOLE batch: no SENS was stored from 2026-11-23 to 2026-12-17.
    urls = list({row["source_url"][:1000] for _, row, _ in fetched if row.get("source_url")})
    existing = {}
    for start in range(0, len(urls), 500):
        for ann in db.query(SensAnnouncement).filter(
            SensAnnouncement.source_url.in_(urls[start:start + 500])
        ).all():
            existing[ann.source_url] = ann

    for symbol, row, backfill in fetched:
        url, headline = row.get("source_url"), row.get("headline")
        if not url or not headline:
            continue
        url = url[:1000]
        published = _to_naive_utc(row.get("published_at"))
        known = existing.get(url)
        if known is not None:
            # An early parser stored rows undated with a "(SENS)" headline -
            # fill them in silently (they're old news, never alert them).
            if known.published_at is None and published is not None:
                known.published_at = published
                known.headline = headline[:500]
                known.name = known.name or row.get("name")
            continue
        ann = SensAnnouncement(
            symbol=symbol, name=row.get("name"), headline=headline[:500],
            published_at=published, source_url=url,
        )
        db.add(ann)
        existing[url] = ann
        new_rows.append(ann)
        stored += 1
        if not backfill or (published and now - published <= BACKFILL_ALERT_WINDOW):
            alerts.append(ann)
    try:
        db.commit()
    except IntegrityError:
        # A truly concurrent refresh stored some of these first. Retry row by
        # row so one duplicate can't discard every other new announcement.
        rows = [
            dict(symbol=a.symbol, name=a.name, headline=a.headline,
                 published_at=a.published_at, source_url=a.source_url)
            for a in new_rows
        ]
        alert_urls = {a.source_url for a in alerts}
        db.rollback()
        logger.warning("SENS refresh hit a concurrent write; retrying row by row")
        alerts, stored = [], 0
        for values in rows:
            ann = SensAnnouncement(**values)
            try:
                with db.begin_nested():
                    db.add(ann)
            except IntegrityError:
                continue  # the other writer has it (and alerts it)
            stored += 1
            if ann.source_url in alert_urls:
                alerts.append(ann)
        db.commit()

    for ann in alerts:
        _notify(db, notifier, collector, ann)

    # Open corporate actions never alerted (a first-fetch backfill skips
    # anything older than BACKFILL_ALERT_WINDOW - APF's 13 Nov circular for
    # 14-15 Dec meetings, SGP's pending offer) are caught up once.
    caught_up = 0
    for status in holding_statuses(db, symbols, now=now).values():
        for ann in pending_actions(status, now):
            if ann.alerted_at is None:
                _notify(db, notifier, collector, ann, catch_up=True, status=status)
                caught_up += 1

    ok = len(failed) < len(symbols)
    record_source(db, "moneyweb_company_sens", ok,
                  f"failed for {len(failed)}/{len(symbols)}: {', '.join(failed[:10])}" if failed else None)
    logger.info(f"Holding SENS: {stored} new announcement(s), {len(alerts)} alerted, "
                f"{caught_up} open action(s) caught up, {len(failed)}/{len(symbols)} fetches failed")
    return stored if ok else None


def is_pending(status: "HoldingStatus", now, ann: Optional[SensAnnouncement] = None) -> bool:
    """A decision-type announcement still worth surfacing: from the last
    CORPORATE_ACTION_DAYS, or any age while the share is suspended (SGP's
    offer was announced 2025-12 and its timetable is still outstanding)."""
    ann = ann or status.corporate_action
    if ann is None:
        return False
    if status.suspended:
        return True
    return bool(ann.published_at and now - ann.published_at <= timedelta(days=CORPORATE_ACTION_DAYS))


def pending_actions(status: "HoldingStatus", now) -> list:
    return [a for a in status.corporate_actions if is_pending(status, now, a)]


def ensure_facts(db: Session, collector, ann: SensAnnouncement, status: "HoldingStatus" = None) -> str:
    """Fetch and store the key facts of a decision-type announcement (once).

    An update with no figures of its own ("revised timetable to follow")
    borrows the PRICE facts of the earlier announcement of the same action -
    never its dates, which that update may have withdrawn.
    """
    if ann.facts is None:
        from app.services.sens_facts import extract_facts, format_facts, price_facts
        text = collector.get_announcement_text(ann.source_url) if hasattr(collector, "get_announcement_text") else None
        facts = extract_facts(text)
        if not facts and status is not None:
            phrases = _phrases(ann.headline)
            earlier = next((a for a in status.recent
                            if a is not ann and _phrases(a.headline) & phrases
                            and (a.published_at or ann.published_at) <= (ann.published_at or a.published_at)), None)
            if earlier is not None:
                earlier_text = collector.get_announcement_text(earlier.source_url)
                borrowed = price_facts(extract_facts(earlier_text))
                if borrowed:
                    when = f"{earlier.published_at:%d %b %Y}" if earlier.published_at else "earlier"
                    facts = [f"{f} (per {when} announcement)" for f in borrowed]
        ann.facts = format_facts(facts)[:500] if text is not None else None   # None = retry next run
        try:
            db.commit()
        except Exception:
            db.rollback()
    return ann.facts or ""


def _notify(db: Session, notifier, collector, ann: SensAnnouncement,
            catch_up: bool = False, status: "HoldingStatus" = None) -> None:
    action = is_corporate_action(ann.headline)
    when = f"{ann.published_at:%d %b %Y %H:%M} UTC" if ann.published_at else "recently"
    facts = ensure_facts(db, collector, ann, status) if action else ""
    if action:
        title = f"Action may be needed - {ann.symbol}: {ann.headline}"
        lead = ("Still open - not alerted when first published. " if catch_up else "")
        body = (f"{lead}{ann.name or ann.symbol} published \"{ann.headline}\" on SENS ({when}). "
                + (f"Key facts: {facts}. " if facts else "")
                + "This kind of announcement can need a decision from shareholders "
                  "(e.g. accepting an offer or voting) - read it: ")
    else:
        title = f"SENS {ann.symbol}: {ann.headline}"
        body = f"{ann.name or ann.symbol} published \"{ann.headline}\" on SENS ({when}). Read it: "
    try:
        notifier.create_notification(
            notification_type="sens",
            title=title[:450],
            message=body + ann.source_url,
            stock_symbol=ann.symbol,
            metadata={"url": ann.source_url, "corporate_action": action, "facts": facts or None},
        )
        ann.alerted_at = utcnow_naive()
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Could not create SENS notification for {ann.symbol}: {e}")


@dataclass
class HoldingStatus:
    symbol: str
    suspended: bool = False
    suspension: Optional[SensAnnouncement] = None        # latest suspension notice
    corporate_action: Optional[SensAnnouncement] = None  # latest decision-type notice
    # Every distinct open action, newest first (APF had two circulars on one
    # day: Fourways Mall vote 14 Dec, Cedar Square sale 15 Dec).
    corporate_actions: list = field(default_factory=list)
    latest: Optional[SensAnnouncement] = None
    recent: list = field(default_factory=list)


def holding_statuses(db: Session, symbols, now=None) -> dict[str, HoldingStatus]:
    """{symbol: HoldingStatus} from stored announcements (newest first)."""
    now = now or utcnow_naive()
    symbols = list(symbols)
    if not symbols:
        return {}
    # Only the last CORPORATE_ACTION_DAYS matter for actions - EXCEPT
    # suspension / resumption notices, which matter at any age: a suspension
    # with no price since it is still in force (KBO, notice 2025-08-13).
    from sqlalchemy import or_
    phrase_match = [SensAnnouncement.headline.ilike(f"%{p}%")
                    for p in SUSPENSION_PHRASES + RESUMPTION_PHRASES]
    rows = db.query(SensAnnouncement).filter(
        SensAnnouncement.symbol.in_(symbols),
        or_(SensAnnouncement.published_at >= now - timedelta(days=CORPORATE_ACTION_DAYS), *phrase_match),
    ).order_by(SensAnnouncement.published_at.desc().nullslast()).all()
    out: dict[str, HoldingStatus] = {}
    concluded: dict[str, set] = {}   # symbol -> action phrases a later "results of ..." closed
    for ann in rows:
        st = out.setdefault(ann.symbol, HoldingStatus(ann.symbol))
        if st.latest is None:
            st.latest = ann
        st.recent.append(ann)
        phrases = _phrases(ann.headline)
        if _has(ann.headline, CORPORATE_ACTION_EXCLUDE):
            # Newest-first: an outcome ("Results of the Odd-lot Offer") closes
            # the earlier announcements of the same action (RMH's offer price).
            concluded.setdefault(ann.symbol, set()).update(phrases)
        elif phrases and not phrases & concluded.get(ann.symbol, set()):
            # Later notices of the same action supersede earlier ones (SGP's
            # Jan update over its Dec launch). "circular" alone says nothing
            # about WHICH action, so distinct circulars all stay.
            key = phrases - {"circular"}
            if not key or not any(key & (_phrases(a.headline) - {"circular"}) for a in st.corporate_actions):
                st.corporate_actions.append(ann)
                if st.corporate_action is None:
                    st.corporate_action = ann
        if st.suspension is None and not _has(ann.headline, RESUMPTION_PHRASES) \
                and _has(ann.headline, SUSPENSION_PHRASES):
            st.suspension = ann
    # A suspension with NO price since its notice is still in force, however
    # old the notice: KBO's "Suspension of listing" (2025-08-13, last price
    # 2025-08-08) aged out of SUSPENSION_FRESH and showed "Sell - no prices"
    # for a share that cannot be sold.
    from sqlalchemy import func
    from app.models.stock import StockPrice
    last_bar = dict(db.query(StockPrice.symbol, func.max(StockPrice.timestamp))
                    .filter(StockPrice.symbol.in_(list(out))).group_by(StockPrice.symbol).all())
    for st in out.values():
        resumed = next((a for a in st.recent if _has(a.headline, RESUMPTION_PHRASES)), None)
        s = st.suspension
        not_resumed = s is not None and (resumed is None or (resumed.published_at or now) < (s.published_at or now))
        fresh = bool(s and s.published_at and now - s.published_at <= SUSPENSION_FRESH)
        bar = last_bar.get(st.symbol)
        unpriced_since = bool(s and s.published_at and (bar is None or bar <= s.published_at + timedelta(days=7)))
        st.suspended = bool(not_resumed and (fresh or unpriced_since))
    return out
