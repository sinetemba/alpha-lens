import streamlit as st
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from datetime import datetime, timedelta, timezone
from app.models.stock import Stock, StockPrice
from app.dashboard.utils import get_latest_market_data_timestamp, is_market_data_stale, render_last_fetch_caption
from app.services.price_queries import get_latest_and_previous_prices
from app.collectors.alpha_vantage import AlphaVantageCollector
from app.collectors.metals_dev import MetalsDevCollector
from app.collectors.yfinance import YFinanceCollector
from app.services.commodity_futures import FUTURES, FUTURES_DB_SYMBOLS, refresh_futures
from app.services.source_health import record_source
from app.services.safex_prices import SAFEX_DB_SYMBOLS, SAFEX_GRAINS, cbot_rand_per_tonne, refresh_safex
from loguru import logger


# Commodity symbols tracked on this page: name, the pseudo-symbol their
# stored bars are keyed under, and the unit their stored close_price is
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
# Commodities with an Alpha Vantage history backfill - the rest build
# history from the daily Metals.dev snapshots saved on each fetch.
HISTORICAL_COMMODITIES = {"gold", "silver", "copper"}
_GRAMS_PER_TONNE = 1_000_000
_TROY_OZ_GRAMS = 31.1034768
# Grams per Alpha Vantage source unit: AV quotes gold/silver per troy oz
# and copper per metric tonne, both in USD. Stored closes are ZAR/gram, so
# the backfill converts with (USD value x USD/ZAR rate) / grams-per-unit.
_AV_GRAMS_PER_UNIT = {
    "gold": _TROY_OZ_GRAMS,
    "silver": _TROY_OZ_GRAMS,
    "copper": _GRAMS_PER_TONNE,
}

# Page sections, in display order. Metals come from Metals.dev/Alpha
# Vantage (COMMODITY_SYMBOLS); SA grains from SAFEX via Grain SA
# (SAFEX_GRAINS); the rest from Yahoo futures (FUTURES).
SA_GRAINS = "SA Grains (SAFEX)"
CATEGORY_ORDER = ["Precious Metals", "Industrial Metals", "Energy", "Agriculture", SA_GRAINS, "Livestock"]
CATEGORY_ICONS = {
    "Precious Metals": "🥇", "Industrial Metals": "🏗️", "Energy": "🛢️",
    "Agriculture": "🌾", SA_GRAINS: "🇿🇦", "Livestock": "🐄",
}
# Rand-per-tonne tables run to four-to-six figures - no cents.
_WHOLE_RAND_CATEGORIES = {"Industrial Metals", SA_GRAINS}
METAL_CATEGORIES = {
    "gold": "Precious Metals", "silver": "Precious Metals",
    "platinum": "Precious Metals", "palladium": "Precious Metals",
    "copper": "Industrial Metals", "aluminum": "Industrial Metals",
    "nickel": "Industrial Metals", "zinc": "Industrial Metals", "lead": "Industrial Metals",
}
# Copper is stored ZAR/gram (it shares the AV backfill's unit) but sits in
# the per-tonne Industrial Metals table - scaled at display time only.
_DISPLAY_PER_TONNE = {"copper"}
_UNIT_LABELS = {"g": "gram", "mt": "tonne"}


def commodity_catalog() -> dict[str, dict]:
    """Every commodity on the page: key -> name, db_symbol, category, unit, source."""
    catalog = {}
    for key, (name, db_symbol, unit) in COMMODITY_SYMBOLS.items():
        catalog[key] = {
            "name": name, "db_symbol": db_symbol, "category": METAL_CATEGORIES[key],
            "unit": "tonne" if key in _DISPLAY_PER_TONNE else _UNIT_LABELS[unit],
            "source": "Metals.dev",
        }
    for key, (name, db_symbol, _ticker, category, unit, _scale) in FUTURES.items():
        catalog[key] = {
            "name": name, "db_symbol": db_symbol, "category": category,
            "unit": unit, "source": "Yahoo futures",
        }
    for key, (name, db_symbol, _instrument, cbot_symbol, bushels_per_tonne) in SAFEX_GRAINS.items():
        catalog[key] = {
            "name": name, "db_symbol": db_symbol, "category": SA_GRAINS,
            "unit": "tonne", "source": "SAFEX",
            # The CBOT series this grain is compared against for the gap.
            "cbot": (cbot_symbol, bushels_per_tonne),
        }
    return catalog


def _all_db_symbols() -> list[str]:
    return (
        [db_sym for _, db_sym, _u in COMMODITY_SYMBOLS.values()]
        + FUTURES_DB_SYMBOLS + SAFEX_DB_SYMBOLS
    )


def show_commodities(db: Session):
    """Display the commodities tracking page."""
    st.header("🌍 Commodities")
    st.markdown(
        "Track commodity prices and recent performance, in Rand. Metals from Metals.dev; "
        "energy, agriculture and livestock from Yahoo Finance front-month futures; SA "
        "maize and wheat from SAFEX (front contract, via Grain SA)."
    )
    render_last_fetch_caption(db, _all_db_symbols())

    _ensure_commodity_stocks(db)

    api_collector = MetalsDevCollector()
    historical_collector = AlphaVantageCollector()
    if not api_collector.enabled:
        st.warning("Metals.dev API key is not configured. Set METALS_DEV_API_KEY in .env to enable live metal prices.")
    if not historical_collector.enabled:
        st.warning("Alpha Vantage API key is not configured. Set ALPHA_VANTAGE_API_KEY in .env to enable historical metal prices.")

    # Feedback from the post-refresh rerun: messages rendered in the same
    # run as st.rerun() are discarded before the user sees them.
    flash = st.session_state.pop("commodities_refresh_flash", None)
    if flash:
        level, message = flash
        getattr(st, level)(message)

    col1, col2 = st.columns([3, 1])
    with col2:
        if st.button("🔄 Refresh Prices"):
            with st.spinner("Fetching commodity data..."):
                saved, failures = _refresh_commodity_prices(db)
            # The rerun would otherwise serve cached 5-minute-old chart bars
            # under a "refreshed" message.
            _get_commodity_bars.clear()
            if saved and failures:
                # Say both: fresh data was stored AND some sources failed -
                # "N source(s) failed" alone read like a total failure.
                st.session_state["commodities_refresh_flash"] = (
                    "warning",
                    f"Refreshed {saved} new data points, but {failures} "
                    "source(s) failed - see logs for details.",
                )
            elif failures:
                st.session_state["commodities_refresh_flash"] = (
                    "warning", f"Refresh failed for {failures} source(s) - see logs for details."
                )
            elif saved:
                st.session_state["commodities_refresh_flash"] = (
                    "success", f"Prices refreshed ({saved} new data points saved)."
                )
            else:
                st.session_state["commodities_refresh_flash"] = ("info", "No new commodity data fetched.")
            st.rerun()

    st.markdown("---")

    with st.spinner("Loading commodity prices..."):
        _render_commodity_summary(db, api_collector)

    st.markdown("---")

    _render_commodity_charts(db)


def _save_latest_rates(db: Session, latest_rates: dict[str, float]) -> None:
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
        name, yf_symbol, unit = meta
        close = rate * _GRAMS_PER_TONNE if unit == "mt" else rate

        stock = db.query(Stock).filter(Stock.symbol == yf_symbol).first()
        if not stock:
            stock = Stock(symbol=yf_symbol, name=name)
            db.add(stock)
            db.flush()

        existing_today = db.query(StockPrice).filter(
            StockPrice.symbol == yf_symbol,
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
            db.add(StockPrice(stock_id=stock.id, symbol=yf_symbol, timestamp=today_start,
                            close_price=close, fetched_at=now))

    try:
        db.commit()
    except IntegrityError:
        # A concurrent render wrote today's bar first - keep theirs.
        db.rollback()


def _ensure_commodity_stocks(db: Session) -> None:
    """Ensure Yahoo Finance fallback symbols exist as Stock records."""
    existing = {
        row[0] for row in db.query(Stock.symbol).filter(
            Stock.symbol.in_([db_sym for _, db_sym, _u in COMMODITY_SYMBOLS.values()])
        ).all()
    }
    for api_symbol, (name, yf_symbol, _u) in COMMODITY_SYMBOLS.items():
        if yf_symbol not in existing:
            db.add(Stock(symbol=yf_symbol, name=name))
    try:
        db.commit()
    except IntegrityError:
        # A concurrent render inserted the same symbols - keep theirs.
        db.rollback()


def _refresh_commodity_prices(db: Session) -> tuple[int, int]:
    """Fetch Yahoo futures, SAFEX grains, latest Metals.dev rates and Alpha Vantage history.

    Returns (saved_points, failed_sources) so the UI can report honestly.
    """
    saved = 0
    failures = 0

    futures_written = refresh_futures(db)
    if futures_written is None:
        failures += 1
    else:
        saved += futures_written

    safex_written = refresh_safex(db)
    if safex_written is None:
        failures += 1
    else:
        saved += safex_written

    api_collector = MetalsDevCollector()
    if api_collector.enabled:
        try:
            latest_rates = api_collector.get_latest_rates()
            _save_latest_rates(db, latest_rates)
            record_source(db, "metals_dev", bool(latest_rates), None if latest_rates else "no rates returned (see log)")
            if latest_rates:
                saved += len(latest_rates)
            else:
                failures += 1
        except Exception as e:
            failures += 1
            logger.error(f"Failed to fetch latest commodity rates: {e}")
            record_source(db, "metals_dev", False, e.__class__.__name__)

    historical_collector = AlphaVantageCollector()
    if historical_collector.enabled:
        # AV returns USD values - convert each bar at that day's USD/ZAR: a
        # single current rate would embed the year's FX move (~10%+) into the
        # history. Today's rate is only the fallback when the FX series
        # itself can't be fetched.
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=365)
        yf_collector = YFinanceCollector()
        zar_by_day = yf_collector.get_usd_zar_daily(period="1y")
        fallback_rate = None if zar_by_day else yf_collector.get_usd_zar()
        if not zar_by_day and not fallback_rate:
            failures += 1
            logger.error("Alpha Vantage backfill skipped - USD/ZAR rate unavailable")
        else:
            for api_symbol in HISTORICAL_COMMODITIES:
                try:
                    historical_prices = historical_collector.get_commodity_history(api_symbol)
                    if historical_prices:
                        saved += _save_historical_prices(
                            db,
                            api_symbol,
                            [point for point in historical_prices if point["timestamp"] >= cutoff],
                            zar_by_day=zar_by_day,
                            fallback_rate=fallback_rate,
                        )
                except Exception as e:
                    failures += 1
                    logger.error(f"Failed to refresh historical prices for {api_symbol}: {e}")

    return saved, failures


def _save_historical_prices(
    db: Session,
    api_symbol: str,
    historical_prices: list[dict],
    zar_by_day: dict | None = None,
    fallback_rate: float | None = None,
) -> int:
    """Save AV history converted into the stored unit (ZAR/gram).

    AV's USD-per-oz / USD-per-tonne closes share this series with Metals.dev
    ZAR-per-gram snapshots; storing them raw mixed units ~57x apart. Each
    bar converts at that day's USD/ZAR rate from `zar_by_day` (with
    fill-forward semantics over FX gaps); `fallback_rate` covers the case
    where the FX series itself could not be fetched.
    """
    import bisect

    _, database_symbol, _unit = COMMODITY_SYMBOLS[api_symbol]
    stock = db.query(Stock).filter(Stock.symbol == database_symbol).first()
    if not stock:
        stock = Stock(symbol=database_symbol, name=COMMODITY_SYMBOLS[api_symbol][0])
        db.add(stock)
        db.flush()

    def _norm(ts):
        return ts.astimezone(timezone.utc).replace(tzinfo=None) if ts.tzinfo else ts

    # Date-keyed: the rate map's midnight-datetime keys can't be bisected
    # against a bare date.
    rates = {
        (k.date() if hasattr(k, "date") else k): v
        for k, v in (zar_by_day or {}).items()
    }
    rate_days = sorted(rates)

    def _rate_on(day):
        if not rate_days:
            return fallback_rate
        i = bisect.bisect_right(rate_days, day) - 1
        # Pre-window days take the earliest known rate (bfill) rather than
        # silently dropping the bar.
        return rates[rate_days[max(i, 0)]]

    # One set-membership check against the DB replaces a SELECT per data point.
    timestamps = [_norm(p["timestamp"]) for p in historical_prices if p.get("timestamp")]
    if not timestamps:
        return 0
    existing = {
        t[0] for t in db.query(StockPrice.timestamp).filter(
            StockPrice.symbol == database_symbol,
            StockPrice.timestamp.in_(timestamps),
        ).all()
    }

    saved = 0
    for point in historical_prices:
        timestamp = point.get("timestamp")
        if not timestamp:
            continue
        timestamp = _norm(timestamp)
        if timestamp in existing:
            continue
        close = point.get("close")
        rate = _rate_on(timestamp.date())
        if close is None or close <= 0 or not rate:
            continue
        db.add(StockPrice(
            stock_id=stock.id,
            symbol=database_symbol,
            timestamp=timestamp,
            close_price=close * rate / _AV_GRAMS_PER_UNIT[api_symbol],
        ))
        saved += 1

    db.commit()
    return saved


def _render_commodity_summary(db: Session, api_collector: MetalsDevCollector):
    """Render a summary table of current commodity prices."""
    st.subheader("Current Prices")

    yf_symbols = [db_sym for _, db_sym, _u in COMMODITY_SYMBOLS.values()]

    # Yahoo futures: free and keyless, so auto-refresh when stale - once per
    # session, same guard as the Metals.dev fetch below.
    if (
        is_market_data_stale(get_latest_market_data_timestamp(db, FUTURES_DB_SYMBOLS))
        and not st.session_state.get("commodities_futures_fetched")
    ):
        st.session_state["commodities_futures_fetched"] = True
        if refresh_futures(db) is None:
            st.warning("Could not fetch energy/agriculture prices from Yahoo Finance - showing stored prices.")
    # SAFEX publishes once a day after the 12:00 close; same once-per-session guard.
    if (
        is_market_data_stale(get_latest_market_data_timestamp(db, SAFEX_DB_SYMBOLS))
        and not st.session_state.get("commodities_safex_fetched")
    ):
        st.session_state["commodities_safex_fetched"] = True
        if refresh_safex(db) is None:
            st.warning("Could not fetch SAFEX grain prices from Grain SA - showing stored prices.")

    fetch_attempted = False
    latest_rates = {}
    if api_collector.enabled:
        latest_timestamp = get_latest_market_data_timestamp(db, yf_symbols)
        # Live-fetch at most once per session: every widget interaction
        # reruns this page, and a failing API would be hit on each rerun
        # (failures stay stale -> refetched forever).
        if is_market_data_stale(latest_timestamp) and not st.session_state.get("commodities_live_fetched"):
            st.session_state["commodities_live_fetched"] = True
            fetch_attempted = True
            latest_rates = api_collector.get_latest_rates() or {}
            record_source(db, "metals_dev", bool(latest_rates), None if latest_rates else "no rates returned (see log)")
            if latest_rates:
                _save_latest_rates(db, latest_rates)

    # Queried after any just-saved rates so `latest` reflects today's write.
    # One batched lookup replaces a latest-bar query plus a previous-day
    # query per commodity.
    snapshots = get_latest_and_previous_prices(db, yf_symbols + FUTURES_DB_SYMBOLS + SAFEX_DB_SYMBOLS)

    if api_collector.enabled and not fetch_attempted:
        # Reuse today's already-persisted snapshot instead of hitting the
        # live API again on every page visit/navigation. Only "g" metals:
        # their stored closes share the live rate's per-gram unit, while an
        # "mt" stored close is already per tonne - reusing it as a "live"
        # rate would make the per-tonne conversion below apply twice.
        for api_symbol, (_, yf_symbol, unit) in COMMODITY_SYMBOLS.items():
            if unit == "mt":
                continue
            latest, _ = snapshots.get(yf_symbol, (None, None))
            if latest:
                latest_rates[api_symbol] = latest.close_price

    rows_by_category = build_price_rows(latest_rates, snapshots)
    if not rows_by_category:
        st.info("No commodity price data available. Click Refresh Prices to fetch data.")
        return

    for category in CATEGORY_ORDER:
        rows = rows_by_category.get(category)
        st.markdown(f"#### {CATEGORY_ICONS[category]} {category}")
        if not rows:
            st.caption("No prices stored yet - click Refresh Prices.")
            continue
        price_format = "R %.0f" if category in _WHOLE_RAND_CATEGORIES else "R %.2f"
        st.dataframe(
            rows, width="stretch", hide_index=True,
            column_config={
                "Price (R)": st.column_config.NumberColumn(format=price_format),
                "Change %": st.column_config.NumberColumn(format="%+.2f%%"),
                "CBOT (R)": st.column_config.NumberColumn(
                    format=price_format,
                    help="The CBOT price from the Agriculture table, converted to Rand per tonne.",
                ),
                "vs CBOT": st.column_config.NumberColumn(
                    format="%+.1f%%",
                    help=(
                        "SA premium (+) or discount (-) to the world price. Near import "
                        "parity SA is short of grain; a discount means surplus/export pricing."
                    ),
                ),
            },
        )
        if category == SA_GRAINS:
            st.caption(
                "White maize has no CBOT contract - it is compared with CBOT (yellow) corn. "
                "Each grain is priced at its front SAFEX contract, so the series steps at contract rolls."
            )


def build_price_rows(latest_rates: dict[str, float], snapshots: dict) -> dict[str, list[dict]]:
    """Group the current-price rows by category.

    `latest_rates` are live Metals.dev per-gram rates (metals only);
    `snapshots` maps db_symbol -> (latest, previous) stored bars. Every
    price is in Rand per the row's Unit.
    """
    rows: dict[str, list[dict]] = {}
    for key, info in commodity_catalog().items():
        meta = COMMODITY_SYMBOLS.get(key)
        stored_unit = meta[2] if meta else None
        api_rate = latest_rates.get(key) if meta else None
        latest_snap, prev_snap = snapshots.get(info["db_symbol"], (None, None))

        price = api_rate if api_rate is not None else (latest_snap.close_price if latest_snap else None)
        if price is None:
            continue
        # Metals.dev serves every metal per gram under unit=g - convert the
        # LIVE "mt" rate to per tonne; a stored "mt" close is already per
        # tonne (converted at save time).
        if stored_unit == "mt" and api_rate is not None:
            price *= _GRAMS_PER_TONNE

        # Compare against the last prior calendar day's stored price, whether
        # today's price came from the live rate or the DB fallback.
        change_pct = None
        if prev_snap and prev_snap.close_price and prev_snap.close_price > 0:
            change_pct = ((price - prev_snap.close_price) / prev_snap.close_price) * 100

        if key in _DISPLAY_PER_TONNE:
            price *= _GRAMS_PER_TONNE

        if meta:
            source = "Metals.dev" if api_rate is not None else "Stored close"
        else:
            source = info["source"]
        row = {
            "Commodity": info["name"],
            # No High/Low columns: most stored bars for these pseudo-symbols
            # carry a close only.
            "Price (R)": price,
            "Unit": f"per {info['unit']}",
            "Change %": change_pct,
        }
        if "cbot" in info:
            cbot_symbol, bushels_per_tonne = info["cbot"]
            cbot_snap, _ = snapshots.get(cbot_symbol, (None, None))
            cbot = cbot_rand_per_tonne(cbot_snap.close_price if cbot_snap else None, bushels_per_tonne)
            row["CBOT (R)"] = cbot
            row["vs CBOT"] = (price / cbot - 1) * 100 if cbot else None
        row["Source"] = source
        rows.setdefault(info["category"], []).append(row)
    return rows


@st.cache_data(
    ttl=300, show_spinner=False,
    hash_funcs={Session: lambda db: id(db.bind), tuple: lambda t: hash(t)},
)
def _get_commodity_bars(db: Session, symbols: tuple, start_date: datetime) -> dict:
    """{db_symbol: [(timestamp, close), ...]} in one IN() query - the chart
    tabs used to run a separate SELECT per selected commodity."""
    rows = db.query(
        StockPrice.symbol, StockPrice.timestamp, StockPrice.close_price
    ).filter(
        StockPrice.symbol.in_(symbols),
        StockPrice.timestamp >= start_date,
    ).order_by(StockPrice.symbol, StockPrice.timestamp.asc()).all()
    grouped: dict[str, list] = {}
    for symbol, ts, close in rows:
        grouped.setdefault(symbol, []).append((ts, close))
    return grouped


def _render_commodity_charts(db: Session):
    """Render 90-day % change charts, one tab per category."""
    st.subheader("Price Charts")

    import plotly.graph_objects as go

    catalog = commodity_catalog()
    # StockPrice.timestamp is naive UTC - keep the filter naive to match.
    start_date = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=90)
    bars = _get_commodity_bars(
        db, tuple(m["db_symbol"] for m in catalog.values()), start_date
    )

    tabs = st.tabs([f"{CATEGORY_ICONS[c]} {c}" for c in CATEGORY_ORDER])
    for tab, category in zip(tabs, CATEGORY_ORDER):
        members = {k: v for k, v in catalog.items() if v["category"] == category}
        with tab:
            # Every member is chartable: AV/Yahoo-backed ones have backfilled
            # history, the rest chart the accumulating daily snapshots.
            selected = st.multiselect(
                "Commodities to compare",
                list(members),
                default=list(members),
                format_func=lambda k: catalog[k]["name"],
                key=f"commodities_chart_{category}",
            )
            if not selected:
                st.info("Select at least one commodity to view the chart.")
                continue

            fig = go.Figure()
            for key in selected:
                prices = bars.get(members[key]["db_symbol"], [])
                # Rebase each series to % change from its first visible point -
                # units differ (R/g, R/bbl, R/bushel) so raw closes on one
                # axis are not comparable.
                if prices and prices[0][1]:
                    base = prices[0][1]
                    fig.add_trace(go.Scatter(
                        x=[ts for ts, _c in prices],
                        y=[(close / base - 1) * 100 for _ts, close in prices],
                        name=members[key]["name"],
                        mode="lines",
                    ))

            if not fig.data:
                st.info("No price history stored yet - click Refresh Prices.")
                continue
            fig.update_layout(
                title=f"90-Day {category} Performance (% change, in Rand)",
                xaxis_title="Date",
                yaxis_title="Change since first day (%)",
                hovermode="x unified",
                height=450,
            )
            st.plotly_chart(fig, width="stretch", key=f"commodities_fig_{category}")
