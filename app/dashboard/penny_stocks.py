import re
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from typing import Optional
from loguru import logger

from app.collectors.yfinance import YFinanceCollector
from app.config.settings import settings
from app.dashboard.company import _get_company_news
from app.dashboard.utils import format_price, format_stock_label, style_price_columns, _to_display_tz, render_last_fetch_caption
from app.models.base import utcnow_naive
from app.models.news import NewsArticle
from app.models.portfolio import PortfolioHolding
from app.models.stock import Stock
from app.models.watchlist import WatchlistItem
# The scan itself is Streamlit-free (the updater's near-52w-low alerts run it
# too); this page caches it and renders the results.
from app.services.penny_scan import (
    DORMANT_ZERO_DAYS,
    JSE_PENNY_CANDIDATES,
    LIQUIDITY_WINDOW,
    MIN_HISTORY_ROWS,
    STALE_SESSIONS,
    VOLUME_FALL_RATIO,
    VOLUME_RISE_RATIO,
    extra_scan_symbols,
    held_jse_symbols,
    is_dormant,
    is_stale,
    load_scan_snapshot,
    save_scan_snapshot,
    scan_penny_stocks,
    scannable_db_stocks,
)

TOP_N = 20
SCAN_TTL_SECONDS = 1800
# Snapshot freshness: the updater scans once a day after close, so a weekend
# read still serves Friday's scan (markets were shut anyway) instead of
# paying a ~20s Yahoo download for identical data.
SCAN_SNAPSHOT_MAX_AGE = timedelta(hours=48)
PROJECTION_DAYS = 30
FUNDAMENTALS_TTL_SECONDS = 6 * 3600
# Failures cache briefly so a Yahoo outage isn't re-charged on every rerun;
# successes still ride the 6h cache above.
FUNDAMENTALS_FAILURE_TTL_SECONDS = 600
# Daily % move that alerts for stocks added to the watchlist from this page.
# Penny stocks routinely move 5% a day; 10% keeps the alerts meaningful.
WATCHLIST_MOVE_THRESHOLD = 10.0

# --- Top-picks composite -------------------------------------------------
# Scan score + setup + stored-news sentiment + profitability + a live SENS
# check. A suspension/delisting headline hard-excludes a candidate - you
# can't trade out of a suspended share.
PICK_COUNT = 3
PICK_FINALISTS = 8
_NEWS_LOOKBACK_DAYS = 90


def _kw_pattern(terms: tuple) -> re.Pattern:
    """Word-start-boundary matcher - 'approv' must not match 'disapproved'."""
    return re.compile(r"\b(?:" + "|".join(terms) + r")", re.IGNORECASE)


_BLOCK_RE = _kw_pattern((
    "suspension", "business rescue", "liquidation",
    "winding-up", "winding up", "delisting", "sequestrat",
))
# A blocking word in a RESOLVING headline is good news, not a disqualifier:
# "suspension lifted", "exits business rescue", "liquidation order withdrawn".
_BLOCK_EXEMPT_RE = re.compile(
    r"\b(?:lift(?:ed|ing)?|resum\w+|withdraw\w*|terminat\w+|exits?)\b", re.IGNORECASE
)
_NEG_RE = _kw_pattern((
    "impairment", "write-down", "writedown", "default",
    "retrench", "profit warning", "going concern",
))
_POS_RE = _kw_pattern((
    "contract", "acquisi", "offtake", "approv",
    # bare "record" counts "record loss/fine" as good news - require what it was.
    r"record\s+(?:sales|output|production|profit|earnings|results|revenue)",
    "dividend", "expansion", "resumption", "award",
    "joint venture", "partner", "order book",
))


def _headline_blocked(text: str) -> bool:
    """Suspension-type headline that isn't announcing the block being lifted."""
    return bool(_BLOCK_RE.search(text)) and not _BLOCK_EXEMPT_RE.search(text)


_SETUP_BONUS = {
    "Recovery · long": 10,
    "Bounce · short": 6,
    "Trend · mid": 6,
    "Watch": 0,
    "Weak": -10,
    "Extended": -15,
}

# (row key, descending) - missing values sort last either way.
_SORT_OPTIONS = {
    "Potential": ("score", True),
    "Day %": ("day_change", True),
    "Above Low %": ("off_low", True),
    "Traded R/day": ("traded_value", True),
    "3m %": ("mom_3m", True),
    "RSI (oversold first)": ("rsi", False),
    "Price (cheapest first)": ("price", False),
}
_SHOW_OPTIONS = {f"Top {TOP_N}": TOP_N, "Top 50": 50, "All": None}


def _sort_rows(rows: list, sort_label: str) -> list:
    """Order the grid rows; None-valued metrics always sink to the bottom."""
    key, desc = _SORT_OPTIONS[sort_label]
    missing_last = float("-inf") if desc else float("inf")
    return sorted(
        rows,
        key=lambda r: r[key] if r.get(key) is not None else missing_last,
        reverse=desc,
    )


def _penny_scan(db: Session, extra_symbols: tuple, force_live: bool = False) -> tuple:
    """Serve the updater's stored scan snapshot when fresh; live-scan otherwise.

    A successful live scan replaces the snapshot, so the next page load (and
    other sessions) skip the download too. Symbols added since the snapshot
    just aren't in it until the next scan - same as missing for one cycle.
    """
    if not force_live:
        snap = load_scan_snapshot(db)
        if snap is not None:
            results, scanned_at, missing = snap
            if scanned_at is not None and datetime.now(timezone.utc) - scanned_at <= SCAN_SNAPSHOT_MAX_AGE:
                return results, scanned_at, None, missing
    with st.spinner("Scanning JSE penny stocks via Yahoo Finance..."):
        results, scanned_at, scan_error, missing = _scan_penny_stocks(extra_symbols)
    if scan_error is None:
        save_scan_snapshot(db, results, scanned_at, missing)
    return results, scanned_at, scan_error, missing


def show_penny_stocks(db: Session):
    """Display the JSE penny stock screener page."""
    st.header("🪙 Penny Stocks")
    st.markdown(
        f"JSE shares trading below **R {settings.penny_price_limit:.2f}**, ranked by a "
        "heuristic potential score (momentum, trend, RSI, volume), penalised for thin trading. "
        "Select a row to see details above the grid."
    )
    st.caption("⚠️ Screening is heuristic and speculative — not financial advice.")
    render_last_fetch_caption(db)

    if not settings.yfinance_enabled:
        # Same gate as run_near_low_alerts - the scan is Yahoo-only.
        st.info("Yahoo Finance is disabled (YFINANCE_ENABLED=false) - the penny scan depends on it, so there is nothing to screen.")
        return

    # Feedback from the post-add rerun (Add to Watchlist below): messages
    # rendered in the same run as st.rerun() are discarded.
    flash = st.session_state.pop("penny_flash", None)
    if flash:
        level, message = flash
        getattr(st, level)(message)

    # Symbols actually held get a ★ in the Stock column and are never hidden
    # by the dormant filter. One holdings query feeds both stock sets.
    holdings = db.query(PortfolioHolding.symbol, PortfolioHolding.account_type).all()
    held_symbols = held_jse_symbols(db, holdings)
    db_stocks = scannable_db_stocks(db, holdings)
    extra_symbols = extra_scan_symbols(db_stocks)

    toggle_col, sort_col, show_col, rescan_col = st.columns([2, 2, 1, 1])
    with toggle_col:
        hide_dormant = st.toggle(
            "Hide dormant stocks", value=True, key="penny_hide_dormant",
            help=(
                f"Hide shares with no trades on {DORMANT_ZERO_DAYS}+ of the last "
                f"{LIQUIDITY_WINDOW} sessions - you couldn't get in or out. "
                "Shares you hold are always shown."
            ),
        )
    with sort_col:
        sort_label = st.selectbox(
            "Sort by", list(_SORT_OPTIONS), key="penny_sort",
            help="Default Potential ranks by the composite scan score.",
        )
    with show_col:
        show_label = st.selectbox("Rows", list(_SHOW_OPTIONS), key="penny_rows")
    with rescan_col:
        rescan = st.button(
            "🔄 Rescan", key="penny_rescan",
            help="Re-download live prices from Yahoo Finance now "
                 "(the page normally serves the updater's daily scan).",
        )
    if rescan:
        _scan_penny_stocks.clear()

    results, scanned_at, scan_error, missing = _penny_scan(db, extra_symbols, force_live=rescan)

    for row in results:
        row["name"] = db_stocks.get(row["symbol"]) or JSE_PENNY_CANDIDATES.get(row["symbol"]) or row["symbol"]

    st.caption(
        f"Scanned at {_to_display_tz(scanned_at).strftime('%d %b %Y %H:%M')} SAST"
        + ("" if scan_error else _coverage_text(len(JSE_PENNY_CANDIDATES) + len(extra_symbols), missing))
    )

    if scan_error:
        st.warning(f"The penny-stock scan failed ({scan_error}) - try Rescan later.")
        return

    if not results:
        if missing:
            st.info(
                f"No shares qualified this scan, and {len(missing)} symbols returned "
                "no usable data - that usually means a feed outage, not a quiet "
                "market. Try **Rescan**, or wait for the next scheduled scan."
            )
        else:
            st.info("No JSE shares currently trading below the threshold were found.")
        return

    visible = results
    if hide_dormant:
        visible = [r for r in results if r["symbol"] in held_symbols or not is_dormant(r)]
    hidden = len(results) - len(visible)
    if not visible:
        st.info("Every share under the threshold is dormant - switch off **Hide dormant stocks** to see them.")
        return
    if hidden:
        st.caption(
            f"{hidden} dormant stock{'s' if hidden != 1 else ''} hidden "
            f"(no trades on {DORMANT_ZERO_DAYS}+ of the last {LIQUIDITY_WINDOW} sessions)."
        )

    _render_top_picks(db, results, held_symbols)

    visible = _sort_rows(visible, sort_label)
    limit = _SHOW_OPTIONS[show_label]
    top = visible[:limit] if limit is not None else visible

    # Detail panel renders into this slot, which sits ABOVE the grid - the
    # rerun after a row click lands the user at the top of the page, so the
    # detail must be reachable without scrolling past 20+ rows.
    detail_slot = st.container()
    grid_df = pd.DataFrame([{
        "Stock": ("★ " if r["symbol"] in held_symbols else "")
        + ("⏸ " if is_stale(r) else "")
        + format_stock_label(r["symbol"], r["name"]),
        "Setup": r.get("setup"),
        "Price": r["price"],
        "Day %": r["day_change"],
        "52w Low": r["low_52w"],
        "52w High": r["high_52w"],
        "Above Low %": r["off_low"],
        "RSI": r["rsi"],
        "3m %": r["mom_3m"],
        "Traded/day": r.get("traded_value"),
        "Potential": r["score"],
    } for r in top])

    styled_grid = style_price_columns(
        grid_df.style, grid_df, "Price", price_cols=("Price", "52w Low", "52w High"),
    )
    event = st.dataframe(
        styled_grid,
        width="stretch",
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        # Row index into `top`; a key per filter state plus the symbol-bound
        # resolution below keeps a stale index from pointing at another stock.
        key=f"penny_stock_grid_{'active' if hide_dormant else 'all'}",
        column_config={
            "Stock": st.column_config.TextColumn(
                "Stock",
                help=(
                    "Ticker and company name of the scanned share (★ = held in your portfolio, "
                    f"⏸ = no trade in the last {STALE_SESSIONS}+ sessions - Price is an old close)"
                ),
            ),
            "Setup": st.column_config.TextColumn(
                "Setup",
                help=(
                    "Trade setup and its natural holding horizon. "
                    "Recovery · long = near the 52w low with momentum stabilising; "
                    "Bounce · short = oversold (RSI<30) snap-back; "
                    "Trend · mid = above SMA-20/50 with positive momentum; "
                    "Extended = overbought (RSI>70) - wait for a pullback; "
                    "Weak = still falling - no entry; Watch = no clear setup."
                ),
            ),
            "Price": st.column_config.NumberColumn(
                "Price",
                help="Last traded price in Rand (close from Yahoo Finance) - may be days old for ⏸ rows",
            ),
            "Day %": st.column_config.NumberColumn(
                "Day %", format="%+.2f%%",
                help="Price change vs the previous trading day's close. Blank = no trade on the latest session",
            ),
            "52w Low": st.column_config.NumberColumn(
                "52w Low",
                help="Lowest price over the past 52 weeks",
            ),
            "52w High": st.column_config.NumberColumn(
                "52w High",
                help="Highest price over the past 52 weeks",
            ),
            "Above Low %": st.column_config.NumberColumn(
                "Above Low", format="%+.1f%%",
                help="How far the current price sits above its 52-week low",
            ),
            "RSI": st.column_config.NumberColumn(
                "RSI", format="%.0f",
                help="Relative Strength Index (14-day): below 30 = oversold, above 70 = overbought",
            ),
            "3m %": st.column_config.NumberColumn(
                "3m %", format="%+.1f%%",
                help="3-month price momentum (change vs ~63 trading days ago). "
                     "Blank = under ~3 months of history",
            ),
            "Traded/day": st.column_config.NumberColumn(
                "Traded R/day", format="compact",
                help=(
                    f"Median Rand value traded per day over the last {LIQUIDITY_WINDOW} sessions "
                    "(no-trade days count as R0). Low = hard to buy or sell without moving the price."
                ),
            ),
            "Potential": st.column_config.ProgressColumn(
                "Potential", min_value=0, max_value=100, format="%d",
                help=(
                    "Heuristic 0-100 upside score: MACD, RSI, price vs SMA-20/50, 3-month momentum, "
                    "recent volume - minus up to 30 points for thin trading"
                ),
            ),
        },
    )

    if any(is_stale(r) for r in top):
        st.caption(
            f"⏸ = no trade in the last {STALE_SESSIONS}+ sessions - the price shown is "
            "the last close, not a live quote."
        )

    # Bind the selection to a SYMBOL, not a row index: st.dataframe reports
    # row positions, so after a re-sort or rescan a stored index would point
    # at a different stock. `prev_order` is the order the user saw when they
    # clicked; resolve through it, then save this run's order for next time.
    prev_order = st.session_state.get("penny_grid_order") or []
    st.session_state["penny_grid_order"] = [r["symbol"] for r in top]
    selected_rows = event.selection.rows if event else []
    selected = None
    if selected_rows:
        idx = selected_rows[0]
        symbol = (prev_order[idx] if idx < len(prev_order)
                  else top[idx]["symbol"] if idx < len(top) else None)
        selected = next((r for r in results if r["symbol"] == symbol), None)
    if selected is not None:
        with detail_slot:
            _render_penny_detail(db, selected)
    else:
        st.caption("Click a row to view projections, influences and news.")




def _coverage_text(requested: int, missing: list, shown: int = 8) -> str:
    """ · 118 of 121 symbols returned data (no data: X, Y, Z)."""
    text = f" · {requested - len(missing)} of {requested} symbols returned data"
    if missing:
        names = ", ".join(missing[:shown])
        more = f" +{len(missing) - shown} more" if len(missing) > shown else ""
        text += f" (no data: {names}{more})"
    return text


# --- Top picks -----------------------------------------------------------


def _pick_news_map(db: Session, symbols: list) -> dict:
    """{symbol: (positive, negative, blocked)} from stored news headlines.

    One grouped query over the last _NEWS_LOOKBACK_DAYS of articles tagged
    with a candidate's symbol - keyword sentiment, deliberately blunt:
    a couple of points per positive headline, more per negative (risk words
    win when both appear), and a suspension-type headline excludes the
    stock outright unless it announces the block being lifted.
    """
    if not symbols:
        return {}
    cutoff = utcnow_naive() - timedelta(days=_NEWS_LOOKBACK_DAYS)
    rows = db.query(NewsArticle.stock_symbol, NewsArticle.title).filter(
        NewsArticle.stock_symbol.in_(symbols),
        NewsArticle.published_at >= cutoff,
    ).all()
    out = {}
    for symbol, title in rows:
        text = title or ""
        pos, neg, blocked = out.get(symbol, (0, 0, False))
        if _headline_blocked(text):
            blocked = True
        elif _NEG_RE.search(text):
            neg += 1
        elif _POS_RE.search(text):
            pos += 1
        out[symbol] = (pos, neg, blocked)
    return out


def _pick_base_score(row: dict, news) -> tuple:
    """(composite, blocked): scan score + setup bonus + news sentiment."""
    pos, neg, blocked = news.get(row["symbol"], (0, 0, False))
    adj = _SETUP_BONUS.get(row.get("setup"), 0)
    adj += min(pos * 2, 8) - min(neg * 5, 15)
    return max(0, min(120, row["score"] + adj)), blocked


@st.cache_data(ttl=600, show_spinner=False)
def _pick_sources(symbol: str) -> tuple[Optional[dict], dict]:
    """(fundamentals, SENS) for one finalist - cached INCLUDING failures.

    A Moneyweb/Yahoo outage used to re-charge every widget rerun the full
    blocking cost (exceptions aren't st.cache_data-cached); 10 minutes is
    short enough to retry a real outage soon without pinning it.
    """
    try:
        fund = _fetch_yahoo_fundamentals(symbol)
    except Exception:
        fund = None
    try:
        sens = _pick_sens(symbol)
    except Exception:
        # Moneyweb down = no opinion, not a disqualifier.
        sens = {"blocked": False, "headline": None}
    return fund, sens


@st.cache_data(ttl=SCAN_TTL_SECONDS, show_spinner=False)
def _pick_sens(symbol: str) -> dict:
    """Latest SENS check for one candidate via Moneyweb's public company page.

    {"blocked": bool, "headline": str|None} - one request per symbol, only
    made for the top finalists. Exceptions aren't st.cache_data-cached, so
    an outage isn't pinned for the TTL.
    """
    from app.collectors.moneyweb import MoneywebCollector
    rows = MoneywebCollector().get_company_sens(symbol)
    if not rows:
        return {"blocked": False, "headline": None}
    for r in rows:
        head = (r.get("headline") or "").strip()
        if _headline_blocked(head):
            return {"blocked": True, "headline": head}
    return {"blocked": False, "headline": rows[0].get("headline")}


def _pick_reasons(row: dict, news, sens: dict, fund: Optional[dict]) -> list:
    """Short 'why this pick' bullets for the card."""
    pos, neg, _ = news or (0, 0, False)
    reasons = [f"Setup: {row.get('setup') or 'Watch'}"]
    if row.get("rsi") is not None:
        reasons.append(f"RSI {row['rsi']:.0f}")
    if row.get("mom_3m") is not None:
        reasons.append(f"3m momentum {row['mom_3m']:+.0f}%")
    if row.get("off_low") is not None:
        reasons.append(f"{row['off_low']:+.0f}% above the 52-week low")
    if row.get("traded_value"):
        reasons.append(f"R{row['traded_value']:,.0f} median/day - tradable")
    if row.get("div_yield"):
        reasons.append(f"~{row['div_yield']:.1f}% trailing dividend yield")
    if pos:
        reasons.append(f"{pos} positive stored headline(s), {_NEWS_LOOKBACK_DAYS}d")
    if neg:
        reasons.append(f"{neg} negative stored headline(s), {_NEWS_LOOKBACK_DAYS}d")
    if fund:
        eps = fund.get("trailingEps")
        if isinstance(eps, (int, float)) and not isinstance(eps, bool) and eps > 0:
            pe = fund.get("trailingPE")
            tail = f" (P/E ~{float(pe):.0f})" if _positive(pe) else ""
            reasons.append(f"Profitable{tail}")
        elif fund.get("marketCap"):
            cap = fund["marketCap"]
            reasons.append(f"Loss-making or no EPS · ~R{cap / 1e6:,.0f}m cap")
    if sens.get("headline"):
        reasons.append(f"Latest SENS: {sens['headline'][:90]}")
    return reasons


def _render_top_picks(db: Session, results: list, held_symbols) -> None:
    """'Top 3 picks' cards above the screener table.

    Eligibility = the scan's own tradability rules (never dormant, never
    stale - a pick you can't trade or that hasn't printed in days is no
    pick), minus anything with a suspension-type headline. Scoring =
    the scan's potential score plus setup, stored-news sentiment and a
    profitability bonus from Yahoo fundamentals; finalists get a live
    Moneyweb SENS check before they're crowned.
    """
    eligible = [r for r in results if not is_dormant(r) and not is_stale(r)]
    if not eligible:
        return
    news = _pick_news_map(db, [r["symbol"] for r in eligible])
    scored = []
    for r in eligible:
        composite, blocked = _pick_base_score(r, news)
        if not blocked:
            scored.append((composite, r))
    scored.sort(key=lambda t: t[0], reverse=True)
    scored = scored[:PICK_FINALISTS]
    if not scored:
        return

    finalists = []
    with st.spinner("Scoring top candidates (news, SENS, fundamentals)..."):
        # 8 finalists x 2 blocking calls was up to 16 SEQUENTIAL network
        # requests in render - fetch per-symbol (fundamentals + SENS) in
        # parallel; failures ride a 10-min cache so an outage isn't re-paid.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as pool:
            sources = list(pool.map(
                lambda t: _pick_sources(t[1]["symbol"]), scored
            ))
        for (composite, r), (fund, sens) in zip(scored, sources):
            eps = fund.get("trailingEps") if fund else None
            profitable = (
                isinstance(eps, (int, float)) and not isinstance(eps, bool)
                and eps > 0
            )
            finalists.append((composite + (8 if profitable else 0), r, fund, sens))
    finalists.sort(key=lambda t: t[0], reverse=True)
    picks = [(t, r, f, s) for t, r, f, s in finalists if not s["blocked"]][:PICK_COUNT]
    if not picks:
        return

    st.markdown("#### 🏆 Top picks")
    st.caption(
        "Composite of the scan's potential score, setup, stored-news "
        "sentiment, profitability and a live SENS check. Highly speculative "
        "- not financial advice."
    )
    medals = ["🥇", "🥈", "🥉"]
    for idx, (col, (total, r, fund, sens)) in enumerate(zip(st.columns(PICK_COUNT), picks)):
        with col.container(border=True):
            held_tag = " ★" if r["symbol"] in held_symbols else ""
            label = format_stock_label(r["symbol"], r.get("name"))
            st.markdown(f"**{medals[idx]} {label}**{held_tag}")
            st.metric(
                "Conviction",
                f"{min(total, 100):.0f}/100",
                f"scan {r['score']} + signals {total - r['score']:+.0f}",
            )
            st.markdown(
                f"**{r.get('setup')}** · {format_price(r['price'])} · "
                f"{r['off_low']:+.0f}% off 52w low"
            )
            for reason in _pick_reasons(r, news.get(r["symbol"]), sens, fund):
                st.markdown(f"- {reason}")
            st.link_button(
                "MoneyWeb",
                f"https://www.moneyweb.co.za/tools-and-data/click-a-company/{r['symbol']}/",
            )
    st.markdown("---")


@st.cache_data(ttl=SCAN_TTL_SECONDS, show_spinner=False)
def _scan_penny_stocks(extra_symbols: tuple) -> tuple:
    """Cached scan_penny_stocks - Rescan clears it."""
    return scan_penny_stocks(extra_symbols)


def _render_penny_detail(db: Session, row: dict):
    """Render detail panel for the selected penny stock."""
    symbol = row["symbol"]
    label = format_stock_label(symbol, row.get("name"))

    st.markdown("---")
    st.subheader(f"🔍 {label}")

    col1, col2, col3, col4, col5 = st.columns(5)
    if row.get("day_change") is not None:
        col1.metric("Current", format_price(row["price"]), f"{row['day_change']:+.2f}% today")
    else:
        last = row.get("last_trade")
        last_text = datetime.strptime(last, "%Y-%m-%d").strftime("%d %b") if last else "over a year ago"
        col1.metric("Last Traded", format_price(row["price"]), f"on {last_text}", delta_color="off")
    col2.metric("52w Low", format_price(row["low_52w"]))
    col3.metric("52w High", format_price(row["high_52w"]))
    col4.metric("3m Momentum", f"{row['mom_3m']:+.1f}%" if row["mom_3m"] is not None else "n/a")
    col5.metric("Potential Score", f"{row['score']}/100")

    _render_fundamentals(db, row)

    watched = db.query(WatchlistItem).filter(
        WatchlistItem.symbol == symbol, WatchlistItem.is_active == True
    ).first()
    if watched:
        st.caption("Already on your watchlist.")
    elif st.button("➕ Add to Watchlist", key=f"penny_watch_{symbol}"):
        from app.dashboard.watchlist import _add_to_watchlist
        # target/stop 0 = off, and notify_move defaults to False - without
        # these the stock was watched with no price alert of any kind.
        # None = nothing was added (already watched / lost an insert race);
        # claiming success anyway would stack phantom "watched" states.
        added = _add_to_watchlist(
            db, symbol, 0.0, 0.0, 0.0, "Added from Penny Stocks screen",
            notify_move=True, move_threshold=WATCHLIST_MOVE_THRESHOLD,
        )
        if added is None:
            st.session_state["penny_flash"] = (
                "warning", f"{symbol} could not be added - it may already be on the watchlist."
            )
        elif added == 0:
            st.session_state["penny_flash"] = (
                "warning", f"Added {symbol}, but no price history could be fetched - check the ticker."
            )
        else:
            st.session_state["penny_flash"] = (
                "success",
                f"Added {symbol} to watchlist - alerts on a ±{WATCHLIST_MOVE_THRESHOLD:.0f}% daily move "
                "(change it in Watchlist → Edit).",
            )
        st.rerun()

    tab_projection, tab_chart, tab_news = st.tabs(["Outlook & Influences", "Price Chart", "News"])

    with tab_projection:
        _render_outlook(row)

    with tab_chart:
        st.plotly_chart(_price_chart(row), width="stretch")

    with tab_news:
        _render_penny_news(db, symbol, row.get("name"))


CHART_DAYS = 90


def _price_chart(row: dict) -> go.Figure:
    """Last CHART_DAYS closes with SMA-20/50 and the 52-week low/high.

    SMAs are computed over the full year and then sliced, so the first
    visible points are real averages rather than a warm-up gap.
    """
    closes = pd.Series(row["closes"], index=pd.to_datetime(row["dates"]))
    window = closes.index[-CHART_DAYS:]
    fig = go.Figure()
    fig.add_scatter(x=window, y=closes.loc[window], mode="lines", name="Close",
                    line=dict(color="cornflowerblue", width=2))
    for days, colour in ((20, "orange"), (50, "mediumpurple")):
        sma = closes.rolling(days).mean().loc[window]
        if sma.notna().any():
            fig.add_scatter(x=window, y=sma, mode="lines", name=f"SMA-{days}",
                            line=dict(color=colour, width=1))
    for value, label, colour, position in (
        (row.get("low_52w"), "52w low", "seagreen", "bottom right"),
        (row.get("high_52w"), "52w high", "indianred", "top right"),
    ):
        if value:
            fig.add_hline(y=value, line_dash="dot", line_color=colour,
                          annotation_text=f"{label} {format_price(value)}",
                          annotation_position=position)
    fig.update_layout(
        height=380, yaxis_title="Price (ZAR)", margin=dict(t=30),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
    )
    return fig


def _render_outlook(row: dict):
    """Render the trend projection and influence bullets for a selected stock."""
    closes = np.array(row["closes"][-90:])
    col1, col2 = st.columns([1, 2])

    with col1:
        st.markdown("**📈 Projection**")
        projection = _trend_projection(closes)
        if projection:
            upside = (projection["projected"] - row["price"]) / row["price"] * 100
            st.metric(
                f"{PROJECTION_DAYS}-day trend projection",
                format_price(projection["projected"]),
                f"{upside:+.1f}% vs current",
            )
            st.caption(
                f"±1σ range: {format_price(projection['low'])} – "
                f"{format_price(projection['high'])}"
            )
            st.caption(
                f"Trend ≈ {projection['daily_pct']:+.2f}%/day over the last "
                f"{projection['n']} trading days."
            )
        else:
            st.info("Not enough history for a projection.")
        st.caption("Simple trend extrapolation — highly speculative for penny stocks.")
        st.link_button(
            "MoneyWeb watch",
            f"https://www.moneyweb.co.za/tools-and-data/click-a-company/{row['symbol']}/",
        )

    with col2:
        st.markdown("**⚖️ Key Influences**")
        for influence in _influences(row):
            st.markdown(f"- {influence}")


def _trend_projection(closes, days: int = PROJECTION_DAYS) -> Optional[dict]:
    """Log-linear trend extrapolation with a ±1σ band.

    Fitting log(price) instead of price means a falling stock decays towards
    zero rather than projecting a negative price, and the trend is a % rate,
    which suits penny stocks better than Rand/day. sigma is the std dev of
    the fit residuals, so the band is "typical deviation from the trend" -
    not a confidence interval for the forecast.
    """
    closes = np.asarray(closes, dtype=float)
    closes = closes[np.isfinite(closes) & (closes > 0)]
    if len(closes) < MIN_HISTORY_ROWS:
        return None

    x = np.arange(len(closes))
    log_closes = np.log(closes)
    slope, intercept = np.polyfit(x, log_closes, 1)
    sigma = float(np.std(log_closes - (intercept + slope * x), ddof=2))
    centre = intercept + slope * (len(closes) - 1 + days)
    return {
        "projected": float(np.exp(centre)),
        "low": float(np.exp(centre - sigma)),
        "high": float(np.exp(centre + sigma)),
        "daily_pct": float(np.expm1(slope) * 100),
        "n": len(closes),
    }


@st.cache_data(ttl=FUNDAMENTALS_TTL_SECONDS, show_spinner=False)
def _fetch_yahoo_fundamentals(symbol: str) -> dict:
    """Yahoo profile fields for one symbol (one request, on demand).

    Raises on failure - st.cache_data does not cache exceptions, so an outage
    isn't pinned for the full TTL.
    """
    info = YFinanceCollector().get_info(symbol)
    if not isinstance(info, dict) or not info:
        raise LookupError(f"No Yahoo profile for {symbol}")
    return {
        key: info.get(key)
        for key in ("marketCap", "trailingPE", "trailingEps", "priceToBook", "sector", "industry")
    }


@st.cache_data(ttl=FUNDAMENTALS_FAILURE_TTL_SECONDS, show_spinner=False)
def _fundamentals_or_empty(symbol: str) -> dict:
    """_fetch_yahoo_fundamentals with failures cached for 10 min.

    The inner 6h cache only stores successes (exceptions aren't cached), so
    without this wrapper every rerun during a Yahoo outage re-paid the full
    blocking call - the same policy _pick_sources uses for the finalists.
    """
    try:
        return _fetch_yahoo_fundamentals(symbol)
    except Exception as e:
        logger.warning(f"Penny stock fundamentals unavailable for {symbol}: {e}")
        return {}


def _positive(value) -> Optional[float]:
    """value as a float if it is a real positive number, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if np.isfinite(value) and value > 0 else None


def _build_fundamentals(yahoo: dict, stock: Optional[Stock], price: float, div_yield: Optional[float]) -> dict:
    """Merge Yahoo's profile with the stored Stock row; missing values stay None.

    Market cap prefers Yahoo's live figure, then stored shares x current price
    (fresh without a request), then the stored cap (a one-time snapshot).
    P/E is None for loss-makers - `loss_making` says so explicitly, since a
    blank P/E would hide the most important fact about a value trap.
    """
    eps = yahoo.get("trailingEps")
    eps = float(eps) if isinstance(eps, (int, float)) and not isinstance(eps, bool) else None

    market_cap = _positive(yahoo.get("marketCap"))
    if market_cap is None and stock is not None:
        shares = _positive(stock.shares_outstanding)
        market_cap = shares * price if shares and price else _positive(stock.market_cap)

    sector = yahoo.get("sector") or (stock.sector if stock is not None else None)
    industry = yahoo.get("industry") or (stock.industry if stock is not None else None)

    return {
        "market_cap": market_cap,
        "pe": _positive(yahoo.get("trailingPE")),
        "loss_making": eps is not None and eps < 0,
        "pb": _positive(yahoo.get("priceToBook")),
        "div_yield": div_yield,
        "sector": sector if isinstance(sector, str) else None,
        "industry": industry if isinstance(industry, str) else None,
    }


def _format_rand_compact(value: Optional[float]) -> str:
    """R 438.7m / R 3.35bn style for market caps."""
    if value is None:
        return "n/a"
    if value >= 1e9:
        return f"R {value / 1e9:,.2f}bn"
    if value >= 1e6:
        return f"R {value / 1e6:,.1f}m"
    return f"R {value:,.0f}"


def _render_fundamentals(db: Session, row: dict):
    """Market cap / P/E / P/B / dividend yield for the selected stock."""
    symbol = row["symbol"]
    with st.spinner("Loading fundamentals..."):
        yahoo = _fundamentals_or_empty(symbol)
    failed = not yahoo
    stock = db.query(Stock).filter(Stock.symbol == symbol).first()
    f = _build_fundamentals(yahoo, stock, row["price"], row.get("div_yield"))

    if f["pe"] is not None:
        pe_text = f"{f['pe']:.1f}"
    elif f["loss_making"]:
        pe_text = "Loss-making"
    else:
        pe_text = "n/a"

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Market Cap", _format_rand_compact(f["market_cap"]),
                help="Company size. Very small caps are thinly traded and more volatile.")
    col2.metric("P/E", pe_text,
                help="Price / trailing 12-month earnings per share. Loss-making = negative earnings.")
    col3.metric("P/B", f"{f['pb']:.2f}" if f["pb"] is not None else "n/a",
                help="Price / book value per share. Below 1 = priced under its net assets.")
    col4.metric("Div Yield (12m)",
                f"{f['div_yield']:.1f}%" if f["div_yield"] is not None else "n/a",
                help="Dividends paid over the last 12 months as a % of the current price.")

    details = " · ".join(x for x in (f["sector"], f["industry"]) if x)
    if failed:
        st.caption("Yahoo profile unavailable right now - showing stored values only.")
    elif details:
        st.caption(details)


def _influences(row: dict) -> list:
    """Build human-readable signal bullets from the scanned stats."""
    influences = []
    if row.get("setup"):
        influences.append(f"Setup: {row['setup']}")
    rsi, macd, macd_sig = row["rsi"], row["macd"], row["macd_signal"]

    if rsi is not None:
        if rsi < 30:
            influences.append(f"RSI {rsi:.0f} — oversold, potential bounce setup")
        elif rsi > 70:
            influences.append(f"RSI {rsi:.0f} — overbought, pullback risk")
        else:
            influences.append(f"RSI {rsi:.0f} — neutral momentum")

    if macd is not None and macd_sig is not None:
        if macd > macd_sig:
            influences.append("MACD above signal — momentum turning positive")
        else:
            influences.append("MACD below signal — momentum still negative")

    if row["sma_20"] is not None and row["price"] > row["sma_20"]:
        influences.append(f"Price above SMA-20 ({format_price(row['sma_20'])}) — short-term uptrend")
    elif row["sma_20"] is not None:
        influences.append(f"Price below SMA-20 ({format_price(row['sma_20'])}) — short-term downtrend")

    if row["sma_50"] is not None and row["price"] > row["sma_50"]:
        influences.append(f"Price above SMA-50 ({format_price(row['sma_50'])}) — medium-term uptrend")

    influences.append(
        f"Trading {abs(row['off_high']):.0f}% below its 52-week high and "
        f"{row['off_low']:.0f}% above its 52-week low"
    )

    if row["mom_3m"] is not None:
        if row["mom_3m"] > 0:
            influences.append(f"Positive 3-month momentum ({row['mom_3m']:+.1f}%)")
        else:
            influences.append(f"Negative 3-month momentum ({row['mom_3m']:+.1f}%)")

    sessions = row.get("sessions_since_trade", 0)
    if sessions is None:
        influences.append("No trade in the past year — the price is a stale close")
    elif sessions > 0:
        last = datetime.strptime(row["last_trade"], "%Y-%m-%d").strftime("%d %b %Y")
        influences.append(
            f"Last traded {last} ({sessions} session{'s' if sessions != 1 else ''} ago) — "
            "price is not a live quote"
        )

    traded_value = row.get("traded_value")
    if traded_value is not None:
        zero_days = row.get("zero_volume_days", 0)
        no_trades = f", no trades on {zero_days} of the last {LIQUIDITY_WINDOW} days" if zero_days else ""
        penalty = row.get("liquidity_penalty", 0)
        if penalty:
            influences.append(
                f"Thinly traded — typical day R {traded_value:,.0f}{no_trades}; "
                f"hard to exit (−{penalty} score)"
            )
        else:
            influences.append(f"Liquid — typical day R {traded_value:,.0f} traded{no_trades}")

    if row["vol_base"] > 0 and row["vol_recent"] > row["vol_base"] * VOLUME_RISE_RATIO:
        influences.append("Recent volume rising vs 60-day average — growing interest")
    elif row["vol_base"] > 0 and row["vol_recent"] < row["vol_base"] * VOLUME_FALL_RATIO:
        influences.append("Recent volume declining vs 60-day average — fading interest")

    return influences


def _render_penny_news(db: Session, symbol: str, name: Optional[str]):
    """Render up to 3 latest news articles for the selected stock."""
    with st.spinner("Loading company news..."):
        news = _get_company_news(db, symbol, name)[:3]

    if not news:
        archived = db.query(NewsArticle).filter(
            NewsArticle.stock_symbol == symbol
        ).order_by(NewsArticle.published_at.desc()).limit(3).all()

        if archived:
            st.caption("No live news found — showing archived articles from the database.")
            news = [
                {
                    "title": a.title,
                    "summary": a.summary or "",
                    "url": a.url,
                    "source": a.source,
                    "published_at": a.published_at,
                }
                for a in archived
            ]
        else:
            st.info(f"No recent news available for {symbol}.")
            return

    for article in news:
        published = article.get("published_at")
        published_str = _to_display_tz(published).strftime("%Y-%m-%d %H:%M") if published else "Unknown"
        with st.expander(f"**{article['title']}** - {article['source']}"):
            st.markdown(f"*Published: {published_str}*")
            st.markdown(article.get("summary", ""))
            st.markdown(f"[Read more]({article['url']})")
