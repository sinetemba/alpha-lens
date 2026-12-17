"""Metals.dev spot snapshots - stored as one day-midnight bar per metal.

Streamlit-free so the updater can refresh them daily: before 2026-12-17
only the Commodities page fetched Metals.dev, so the AV_*/MD_* series froze
whenever the page went unopened (stale from 2026-11-26 to 2026-12-17).
"""
from datetime import datetime, timezone
from typing import Optional

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.collectors.metals_dev import MetalsDevCollector
from app.models.stock import Stock, StockPrice
from app.services.source_health import record_source

# Commodity symbols tracked on the Commodities page: name, the pseudo-symbol
# their stored bars are keyed under, and the unit their stored close_price is
# quoted in ("g" = ZAR/gram, "mt" = ZAR/metric tonne). Metals.dev applies
# the requested unit to every metal, so under unit=g the base-metal spots
# arrive per gram; they're stored per tonne instead (the market's quote
# unit - R0.05/g reads as nothing, R 49,000/t is an LME price).
COMMODITY_SYMBOLS = {
    "gold": ("Gold", "AV_GOLD", "g"),
    "silver": ("Silver", "AV_SILVER", "g"),
    "platinum": ("Platinum", "AV_PLAT", "g"),
    "palladium": ("Palladium", "AV_PALL", "g"),
    "copper": ("Copper", "AV_COPPER", "g"),
    "aluminum": ("Aluminum", "MD_ALUM", "mt"),
    "nickel": ("Nickel", "MD_NICKEL", "mt"),
    "zinc": ("Zinc", "MD_ZINC", "mt"),
    "lead": ("Lead", "MD_LEAD", "mt"),
}
GRAMS_PER_TONNE = 1_000_000


def save_latest_rates(db: Session, latest_rates: dict) -> None:
    """Persist Metals.dev's latest snapshot so day-over-day change can be computed.

    Metals.dev only returns a live spot rate with no history, so without
    storing each fetch there is nothing to diff against for a daily change.
    """
    if not latest_rates:
        return

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    for api_symbol, rate in latest_rates.items():
        meta = COMMODITY_SYMBOLS.get(api_symbol)
        if not meta:
            continue
        name, db_symbol, unit = meta
        close = rate * GRAMS_PER_TONNE if unit == "mt" else rate

        stock = db.query(Stock).filter(Stock.symbol == db_symbol).first()
        if not stock:
            stock = Stock(symbol=db_symbol, name=name)
            db.add(stock)
            db.flush()

        existing_today = db.query(StockPrice).filter(
            StockPrice.symbol == db_symbol,
            StockPrice.timestamp >= today_start,
        ).order_by(StockPrice.timestamp.desc()).first()

        if existing_today:
            existing_today.close_price = close
            # Keep the bar keyed to day-midnight like every other write path;
            # fetched_at carries the actual refresh instant.
            existing_today.timestamp = today_start
            existing_today.fetched_at = now
        else:
            # fetched_at must be set here too: without it the staleness check
            # reads the day-midnight timestamp as ancient and pays for a
            # refetch on the very next render.
            db.add(StockPrice(stock_id=stock.id, symbol=db_symbol, timestamp=today_start,
                              close_price=close, fetched_at=now))

    try:
        db.commit()
    except IntegrityError:
        # A concurrent render wrote today's bar first - keep theirs.
        db.rollback()


def refresh_metals_dev(db: Session) -> Optional[int]:
    """Fetch + store the latest Metals.dev rates.

    Returns the number of rates stored, 0 when the API key isn't configured
    (nothing to do), or None on a failed fetch. One request - the free tier
    is ~100/month, so the daemon calls this once a day.
    """
    collector = MetalsDevCollector()
    if not collector.enabled:
        return 0
    try:
        latest_rates = collector.get_latest_rates()
        save_latest_rates(db, latest_rates)
        record_source(db, "metals_dev", bool(latest_rates), None if latest_rates else "no rates returned (see log)")
        return len(latest_rates) if latest_rates else None
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to fetch latest commodity rates: {e}")
        record_source(db, "metals_dev", False, e.__class__.__name__)
        return None
