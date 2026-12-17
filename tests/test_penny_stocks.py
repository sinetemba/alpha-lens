"""Tests for the penny stock scan (services/penny_scan) and page helpers."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.dashboard.penny_stocks import (
    _build_fundamentals,
    _format_rand_compact,
    _influences,
    _trend_projection,
)
from app.services.penny_scan import (
    _apply_staleness,
    _drop_unit_glitches,
    _last_trade_date,
    _liquidity_penalty,
    _sane_high_low,
    _setup_tag,
    _summarise_symbol,
    _trailing_dividend_yield,
    is_stale as _is_stale,
)


# --- projection ------------------------------------------------------------

def test_projection_of_falling_stock_never_goes_negative():
    """A linear fit of 2.00 -> 0.50 over 90 days projected below zero."""
    closes = np.linspace(2.0, 0.5, 90)
    p = _trend_projection(closes)
    assert p is not None
    assert 0 < p["low"] < p["projected"] < p["high"]
    assert p["projected"] < 0.5
    assert p["daily_pct"] < 0


def test_projection_band_widens_with_noise():
    rng = np.random.default_rng(0)
    trend = np.linspace(1.0, 1.2, 90)
    calm = _trend_projection(trend * (1 + rng.normal(0, 0.005, 90)))
    noisy = _trend_projection(trend * (1 + rng.normal(0, 0.08, 90)))
    assert (noisy["high"] / noisy["low"]) > (calm["high"] / calm["low"])


def test_projection_ignores_bad_ticks_and_needs_history():
    closes = list(np.linspace(1.0, 1.1, 40)) + [0.0, float("nan")]
    p = _trend_projection(closes)
    assert p is not None and p["n"] == 40
    assert _trend_projection([1.0] * 10) is None


# --- unit glitches ---------------------------------------------------------

def test_drop_unit_glitches_removes_rand_ticks_among_cents():
    """PMV: zero-volume days served as 3.10 among ~300c closes."""
    closes = [300.0] * 40
    closes[10], closes[25] = 3.1, 2.9
    df = pd.DataFrame({"Close": closes}, index=pd.date_range("2026-01-01", periods=40))
    cleaned = _drop_unit_glitches(df)
    assert len(cleaned) == 38 and cleaned["Close"].min() == 300.0


def test_drop_unit_glitches_keeps_a_permanent_rerating():
    closes = [10.0] * 20 + [250.0] * 20
    df = pd.DataFrame({"Close": closes}, index=pd.date_range("2026-01-01", periods=40))
    assert len(_drop_unit_glitches(df)) == 40


def test_sane_high_low_replaces_impossible_intraday_values():
    df = pd.DataFrame({
        "Close": [300.0, 300.0, 300.0, 300.0, 300.0],
        "High":  [310.0, 31000.0, 290.0, float("nan"), 320.0],
        "Low":   [290.0, 3.0, 305.0, 295.0, float("nan")],
    })
    high, low = _sane_high_low(df)
    assert list(high) == [310.0, 300.0, 300.0, 300.0, 320.0]
    assert list(low) == [290.0, 300.0, 300.0, 295.0, 300.0]


def test_52w_low_ignores_intraday_glitch_but_keeps_real_lows():
    """HUG: a genuine 85c close stays the 52w low; a 3c intraday tick doesn't."""
    n = 60
    closes = [150.0] * n
    closes[20] = 85.0
    lows = [c - 5 for c in closes]
    lows[40] = 3.0  # Rand-unit tick on a bar with a normal close
    idx = pd.date_range("2026-01-01", periods=n)
    df = pd.DataFrame({
        "Open": closes, "High": [c + 5 for c in closes], "Low": lows,
        "Close": closes, "Volume": [1000] * n,
    }, index=idx)
    stats = _summarise_symbol(df, "HUG.JO", "HUG")
    assert stats["low_52w"] == pytest.approx(0.80)  # 85c bar's 80c intraday low
    assert stats["high_52w"] == pytest.approx(1.55)


# --- liquidity -------------------------------------------------------------

@pytest.mark.parametrize("traded, penalty", [
    (0.0, 30), (9_999, 30), (10_000, 15), (99_999, 15), (100_000, 0), (5e6, 0),
])
def test_liquidity_penalty_tiers(traded, penalty):
    assert _liquidity_penalty(traded) == penalty


def _bars(volumes, close_cents=200.0):
    n = len(volumes)
    closes = [close_cents] * n
    return pd.DataFrame({
        "Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": volumes,
    }, index=pd.bdate_range("2026-01-01", periods=n))


def test_dormant_stock_is_penalised_and_block_trade_does_not_rescue_it():
    """ISA-like: one big block trade, otherwise mostly no trades."""
    volumes = [100_000] * 40 + [0] * 12 + [10] * 7 + [5_000_000]
    liquid = _summarise_symbol(_bars([100_000] * 60), "X.JO", "X")
    dormant = _summarise_symbol(_bars(volumes), "Y.JO", "Y")

    assert liquid["traded_value"] == pytest.approx(200_000)  # 100k shares x R2
    assert liquid["liquidity_penalty"] == 0
    assert dormant["traded_value"] == 0  # median of 20 sessions, 12 of them R0
    assert dormant["zero_volume_days"] == 12
    assert dormant["liquidity_penalty"] == 30
    assert dormant["score"] <= max(0, liquid["score"] - 30) + 10  # only volume rule differs


def test_influences_flag_thin_trading():
    row = _summarise_symbol(_bars([0] * 15 + [1_000] * 45), "Y.JO", "Y")
    row["zero_volume_days"] = 14
    text = " ".join(_influences(row))
    assert "Thinly traded" in text and "no trades on 14 of the last 20 days" in text


# --- stale prices ----------------------------------------------------------

def test_last_trade_date_skips_forward_filled_zero_volume_bars():
    vol = pd.Series([500, 0, 0], index=pd.to_datetime(["2026-11-13", "2026-11-16", "2026-11-17"]))
    assert _last_trade_date(vol) == "2026-11-13"
    assert _last_trade_date(vol * 0) is None


def _scan_row(last_bar, last_trade, day_change=1.5):
    return {"dates": ["2026-11-01", last_bar], "last_trade": last_trade, "day_change": day_change}


def test_apply_staleness_against_the_market_session():
    fresh = _scan_row("2026-11-19", "2026-11-19")            # traded today
    ffill = _scan_row("2026-11-19", "2026-11-10", 0.0)       # zero-volume bars since
    no_bars = _scan_row("2026-11-17", "2026-11-17", 2.0)      # Yahoo stopped serving bars
    dead = _scan_row("2026-11-19", None, 0.0)
    _apply_staleness([fresh, ffill, no_bars, dead], market_day=date(2026, 11, 19))

    assert fresh["sessions_since_trade"] == 0 and fresh["day_change"] == 1.5
    assert ffill["sessions_since_trade"] == 7 and ffill["day_change"] is None
    assert no_bars["sessions_since_trade"] == 2 and no_bars["day_change"] is None
    assert dead["sessions_since_trade"] is None

    assert not _is_stale(fresh) and not _is_stale(no_bars)
    assert _is_stale(ffill) and _is_stale(dead)
    assert not _is_stale({"symbol": "OLD"})  # cached pre-staleness row


def test_apply_staleness_counts_weekdays_over_a_weekend():
    friday = _scan_row("2026-11-16", "2026-11-13")  # Fri trade, Mon session
    _apply_staleness([friday], market_day=date(2026, 11, 16))
    assert friday["sessions_since_trade"] == 1


def test_influences_name_the_last_trade():
    row = _summarise_symbol(_bars([1_000] * 55 + [0] * 5), "Y.JO", "Y")
    _apply_staleness([row], market_day=date.fromisoformat(row["dates"][-1]))
    text = " ".join(_influences(row))
    assert "Last traded" in text and "5 sessions ago" in text


# --- setup tag ---------------------------------------------------------------

def _tag(**kw):
    """_setup_tag with sane neutral defaults; override what the case needs."""
    args = dict(rsi=50, macd_hist=None, off_low=60.0, close=1.0,
                sma_20=1.0, sma_50=1.0, mom_3m=0.0)
    args.update(kw)
    return _setup_tag(**args)


def test_setup_overbought_is_extended_even_near_the_low():
    assert _tag(rsi=72, off_low=5.0, macd_hist=0.01) == "Extended"


def test_setup_near_low_with_a_turn_is_recovery():
    # MACD histogram turning positive counts as stabilising on its own.
    assert _tag(off_low=8.0, rsi=35, macd_hist=0.01) == "Recovery · long"
    # So does a recovered RSI, even with a still-negative histogram.
    assert _tag(off_low=14.9, rsi=55, macd_hist=-0.01) == "Recovery · long"


def test_setup_near_low_still_falling_is_not_recovery():
    """A stock at its low with momentum still falling is a knife, not a bargain."""
    # No turn signal -> not Recovery; it falls through to the trend verdicts.
    assert _tag(off_low=2.0, rsi=40, macd_hist=-0.05) == "Watch"
    assert _tag(off_low=2.0, rsi=40, macd_hist=-0.05, mom_3m=-12.0, sma_20=1.5) == "Weak"


def test_setup_oversold_is_bounce():
    assert _tag(rsi=25, off_low=40.0) == "Bounce · short"


def test_setup_trend_needs_both_smas_and_momentum():
    assert _tag(close=1.5, sma_20=1.2, sma_50=1.1, mom_3m=8.0) == "Trend · mid"
    assert _tag(close=1.5, sma_20=1.2, sma_50=1.1, mom_3m=-2.0) == "Watch"


def test_setup_weak_and_watch_fallbacks():
    assert _tag(close=0.8, sma_20=1.0, mom_3m=-5.0) == "Weak"
    assert _tag() == "Watch"
    # Missing indicators degrade gracefully rather than forcing a tag.
    assert _tag(rsi=None, sma_20=None, sma_50=None, off_low=None) == "Watch"


def test_scanned_row_carries_a_setup():
    row = _summarise_symbol(_bars([1_000] * 60), "X.JO", "X")
    assert row["setup"] in {
        "Extended", "Recovery · long", "Bounce · short", "Trend · mid", "Weak", "Watch",
    }


def test_mom_3m_is_none_without_63_bars():
    """A fresh listing's shorter-window move must not masquerade as 3m momentum."""
    short = _summarise_symbol(_bars([1_000] * 50), "X.JO", "X")
    full = _summarise_symbol(_bars([1_000] * 80), "X.JO", "X")
    assert short["mom_3m"] is None
    assert full["mom_3m"] == pytest.approx(0.0)
    # And the score/setup treat None as neutral, not a crash.
    assert "3-month momentum" not in " ".join(_influences(short))


# --- dividend yield --------------------------------------------------------

def _frame(dividends):
    # Closes arrive in Rand: _summarise_symbol converts with frame_to_rand first.
    idx = pd.date_range("2025-11-20", periods=len(dividends), freq="D")
    return pd.DataFrame({"Close": [1.34] * len(dividends), "Dividends": dividends}, index=idx)


def test_trailing_yield_uses_cents_scale():
    """MRF: 8c + 16c over 12 months at R1.34 = 17.9%."""
    divs = [0.0] * 365
    divs[100], divs[250] = 8.0, 16.0
    assert _trailing_dividend_yield(_frame(divs), 1.34) == pytest.approx(17.91, abs=0.01)


def test_trailing_yield_handles_rand_denominated_dividends():
    """Yahoo mixes units per ticker: the same payout served in Rand must
    give the same yield as cents - a blanket /100 understates it 100x."""
    divs = [0.0] * 365
    divs[100], divs[250] = 0.08, 0.16  # R0.08 + R0.16 on a R1.34 share
    assert _trailing_dividend_yield(_frame(divs), 1.34) == pytest.approx(17.91, abs=0.01)


def test_trailing_yield_only_counts_the_last_365_days():
    divs = [0.0] * 400
    divs[0], divs[300] = 40.0, 8.0  # the 40c payment is >365 days back
    assert _trailing_dividend_yield(_frame(divs), 1.34) == pytest.approx(5.97, abs=0.01)


def test_trailing_yield_zero_unknown_and_implausible():
    assert _trailing_dividend_yield(_frame([0.0] * 30), 1.34) == 0.0
    assert _trailing_dividend_yield(pd.DataFrame({"Close": [1.0]}, index=[pd.Timestamp("2026-01-01")]), 1.0) is None
    divs = [0.0] * 30
    divs[5] = 100.0  # R1.00 on a R1.34 share - a unit glitch
    assert _trailing_dividend_yield(_frame(divs), 1.34) is None


# --- fundamentals ----------------------------------------------------------

def _stock(**kw):
    base = dict(shares_outstanding=None, market_cap=None, sector=None, industry=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_fundamentals_prefer_yahoo():
    f = _build_fundamentals(
        {"marketCap": 438728512, "trailingPE": 4.63, "trailingEps": 0.41,
         "priceToBook": 0.31, "sector": "Basic Materials", "industry": "Building Materials"},
        _stock(market_cap=1.0, sector="Old"), 1.90, 0.0,
    )
    assert f["market_cap"] == 438728512
    assert f["pe"] == 4.63 and not f["loss_making"]
    assert f["sector"] == "Basic Materials"


def test_fundamentals_fall_back_to_stored_shares_times_price():
    f = _build_fundamentals({}, _stock(shares_outstanding=1_000_000, market_cap=5.0, sector="Tech"), 2.0, None)
    assert f["market_cap"] == 2_000_000
    assert f["sector"] == "Tech"
    assert f["pe"] is None and f["pb"] is None and f["div_yield"] is None


def test_fundamentals_flag_loss_makers_and_reject_junk():
    f = _build_fundamentals(
        {"trailingPE": None, "trailingEps": -0.05, "priceToBook": float("nan"), "marketCap": True},
        None, 1.0, None,
    )
    assert f["loss_making"] and f["pe"] is None
    assert f["pb"] is None and f["market_cap"] is None


@pytest.mark.parametrize("value, expected", [
    (None, "n/a"),
    (438_728_512, "R 438.7m"),
    (3_348_829_952, "R 3.35bn"),
    (52_000, "R 52,000"),
])
def test_format_rand_compact(value, expected):
    assert _format_rand_compact(value) == expected


# --- scan coverage ---------------------------------------------------------

def test_scan_reports_symbols_without_usable_history(monkeypatch):
    """yf.download silently drops failures; the scan must name them."""
    from app.services import penny_scan

    n = 60
    idx = pd.bdate_range("2026-01-01", periods=n)

    def frame(rows, close=200.0):
        values = [close] * rows + [float("nan")] * (n - rows)
        return pd.DataFrame({"Open": values, "High": values, "Low": values, "Close": values,
                             "Volume": [100_000] * n, "Dividends": [0.0] * n}, index=idx)

    data = pd.concat(
        {"AAA.JO": frame(n), "BBB.JO": frame(10), "DDD.JO": frame(n, close=900.0)}, axis=1
    )  # CCC absent entirely; BBB too short; DDD fine but above R5
    monkeypatch.setattr(penny_scan, "JSE_PENNY_CANDIDATES", {"AAA": "A", "BBB": "B"})
    monkeypatch.setattr(penny_scan.yf, "download", lambda *a, **k: data)

    results, _, error, missing = penny_scan.scan_penny_stocks(("CCC", "DDD"))
    assert error is None
    assert [r["symbol"] for r in results] == ["AAA"]
    assert missing == ["BBB", "CCC"]  # DDD returned data, it's just not a penny stock


def test_scan_failure_returns_empty_missing(monkeypatch):
    from app.services import penny_scan

    def boom(*a, **k):
        raise ConnectionError("offline")
    monkeypatch.setattr(penny_scan.yf, "download", boom)
    results, _, error, missing = penny_scan.scan_penny_stocks(())
    assert results == [] and missing == [] and "offline" in error


def test_wholesale_missing_is_a_scan_error(monkeypatch):
    """Every requested symbol unusable is a feed/code failure, not 'no shares
    below the threshold' - it must report an error and must NOT persist as a
    snapshot (2026-11-26: a stale updater skipped all 111 on AttributeError
    and the empty result read as a real empty market for 48h)."""
    from app.services import penny_scan

    n = 60
    idx = pd.bdate_range("2026-01-01", periods=n)
    empty_frame = pd.DataFrame(
        {"Open": [float("nan")] * n, "High": [float("nan")] * n,
         "Low": [float("nan")] * n, "Close": [float("nan")] * n,
         "Volume": [0] * n}, index=idx,
    )
    data = pd.concat({"AAA.JO": empty_frame, "BBB.JO": empty_frame}, axis=1)
    monkeypatch.setattr(penny_scan, "JSE_PENNY_CANDIDATES", {"AAA": "A", "BBB": "B"})
    monkeypatch.setattr(penny_scan.yf, "download", lambda *a, **k: data)

    results, _, error, missing = penny_scan.scan_penny_stocks(())
    assert results == []
    assert error is not None and "feed-wide" in error
    assert sorted(missing) == ["AAA", "BBB"]


def test_scan_survives_a_symbol_error(monkeypatch):
    """One malformed frame must not take down the whole scan."""
    from app.services import penny_scan

    n = 60
    idx = pd.bdate_range("2026-01-01", periods=n)
    frame = pd.DataFrame({
        "Open": [200.0] * n, "High": [200.0] * n, "Low": [200.0] * n,
        "Close": [200.0] * n, "Volume": [100_000] * n,
    }, index=idx)
    data = pd.concat({"AAA.JO": frame, "BBB.JO": frame}, axis=1)
    monkeypatch.setattr(penny_scan, "JSE_PENNY_CANDIDATES", {"AAA": "A", "BBB": "B"})
    monkeypatch.setattr(penny_scan.yf, "download", lambda *a, **k: data)

    real = penny_scan._summarise_symbol
    def flaky(d, yf_symbol, symbol):
        if symbol == "BBB":
            raise ValueError("malformed frame")
        return real(d, yf_symbol, symbol)
    monkeypatch.setattr(penny_scan, "_summarise_symbol", flaky)

    results, _, error, missing = penny_scan.scan_penny_stocks(())
    assert error is None
    assert [r["symbol"] for r in results] == ["AAA"]
    assert missing == ["BBB"]


def test_coverage_text():
    from app.dashboard.penny_stocks import _coverage_text
    assert _coverage_text(82, []) == " · 82 of 82 symbols returned data"
    assert _coverage_text(5, ["X", "Y"]) == " · 3 of 5 symbols returned data (no data: X, Y)"
    many = [f"S{i}" for i in range(10)]
    assert _coverage_text(90, many).endswith("(no data: S0, S1, S2, S3, S4, S5, S6, S7 +2 more)")


# --- dormant filter, volume rule, chart ------------------------------------

def test_is_dormant_threshold():
    from app.services.penny_scan import DORMANT_ZERO_DAYS, is_dormant
    assert is_dormant({"zero_volume_days": DORMANT_ZERO_DAYS})
    assert not is_dormant({"zero_volume_days": DORMANT_ZERO_DAYS - 1})
    assert not is_dormant({})  # cached pre-liquidity row


@pytest.mark.parametrize("recent, points", [(110.0, 0), (125.0, 10)])
def test_volume_rule_needs_a_real_rise(recent, points):
    """Score and Key Influences both use VOLUME_RISE_RATIO (1.2x)."""
    from app.services.penny_scan import _potential_score
    base = dict(rsi=None, macd=None, macd_signal=None, macd_hist=None,
                close=1.0, sma_20=None, sma_50=None, mom_3m=0.0, vol_base=100.0)
    assert _potential_score(vol_recent=recent, **base) == points


def test_influences_and_score_agree_on_volume():
    row = _summarise_symbol(_bars([100_000] * 50 + [110_000] * 10), "Y.JO", "Y")
    assert row["vol_recent"] < row["vol_base"] * 1.2
    assert not any("rising" in i for i in _influences(row))


def test_price_chart_overlays():
    from app.dashboard.penny_stocks import CHART_DAYS, _price_chart
    row = _summarise_symbol(_bars([1_000] * 150), "Y.JO", "Y")  # a real scan has ~250
    fig = _price_chart(row)
    names = [t.name for t in fig.data]
    assert names == ["Close", "SMA-20", "SMA-50"]
    assert len(fig.data[0].x) == CHART_DAYS
    assert fig.data[2].y[0] == pytest.approx(2.0)  # warmed up: real average from bar 1
    labels = [a.text for a in fig.layout.annotations]
    assert labels == ["52w low R 2.00", "52w high R 2.00"]


def test_price_chart_short_history_skips_unwarmed_sma():
    from app.dashboard.penny_stocks import _price_chart
    row = _summarise_symbol(_bars([1_000] * 40), "Y.JO", "Y")
    assert [t.name for t in _price_chart(row).data] == ["Close", "SMA-20"]


# --- grid sorting & snapshot serving ----------------------------------------

def test_sort_rows_desc_and_asc_with_nones_last():
    from app.dashboard.penny_stocks import _sort_rows
    rows = [
        {"symbol": "A", "score": 10, "rsi": None},
        {"symbol": "B", "score": 90, "rsi": 25},
        {"symbol": "C", "score": None, "rsi": 70},
    ]
    assert [r["symbol"] for r in _sort_rows(rows, "Potential")] == ["B", "A", "C"]
    assert [r["symbol"] for r in _sort_rows(rows, "RSI (oversold first)")] == ["B", "C", "A"]


def _snap_row(symbol="AAA", price=1.0):
    return {"symbol": symbol, "price": price, "score": 50}


def test_penny_scan_serves_a_fresh_snapshot(db_session, monkeypatch):
    from app.dashboard import penny_stocks
    from app.services import penny_scan
    penny_scan.save_scan_snapshot(
        db_session, [_snap_row()], datetime.now(timezone.utc), ["X"])
    monkeypatch.setattr(
        penny_stocks, "_scan_penny_stocks",
        lambda extra: pytest.fail("fresh snapshot must skip the live scan"),
    )
    results, scanned_at, error, missing = penny_stocks._penny_scan(db_session, ())
    assert results == [_snap_row()] and error is None and missing == ["X"]
    assert scanned_at is not None


def test_penny_scan_stale_snapshot_falls_back_to_live(db_session, monkeypatch):
    from app.dashboard import penny_stocks
    from app.services import penny_scan
    old = datetime.now(timezone.utc) - penny_stocks.SCAN_SNAPSHOT_MAX_AGE - timedelta(hours=1)
    penny_scan.save_scan_snapshot(db_session, [_snap_row()], old, [])
    live = ([_snap_row("ZZZ", 2.0)], datetime.now(timezone.utc), None, [])
    monkeypatch.setattr(penny_stocks, "_scan_penny_stocks", lambda extra: live)
    results, _, error, _ = penny_stocks._penny_scan(db_session, ())
    assert [r["symbol"] for r in results] == ["ZZZ"] and error is None
    # And the fresh live scan replaced the snapshot for the next visitor.
    snap_results, _, _ = penny_scan.load_scan_snapshot(db_session)
    assert [r["symbol"] for r in snap_results] == ["ZZZ"]


def test_penny_scan_rescan_forces_live(db_session, monkeypatch):
    from app.dashboard import penny_stocks
    from app.services import penny_scan
    penny_scan.save_scan_snapshot(
        db_session, [_snap_row()], datetime.now(timezone.utc), [])
    live = ([_snap_row("ZZZ", 2.0)], datetime.now(timezone.utc), None, [])
    monkeypatch.setattr(penny_stocks, "_scan_penny_stocks", lambda extra: live)
    results, _, _, _ = penny_stocks._penny_scan(db_session, (), force_live=True)
    assert [r["symbol"] for r in results] == ["ZZZ"]


def test_penny_scan_live_error_is_not_persisted(db_session, monkeypatch):
    from app.dashboard import penny_stocks
    from app.services import penny_scan
    monkeypatch.setattr(
        penny_stocks, "_scan_penny_stocks",
        lambda extra: ([], datetime.now(timezone.utc), "Yahoo down", []),
    )
    results, _, error, _ = penny_stocks._penny_scan(db_session, ())
    assert results == [] and error == "Yahoo down"
    assert penny_scan.load_scan_snapshot(db_session) is None


# --- SA public holidays in staleness ---------------------------------------

from datetime import date, datetime, timedelta, timezone


@pytest.mark.parametrize("year, easter", [
    (2022, date(2022, 4, 17)), (2025, date(2025, 4, 20)),
    (2026, date(2026, 4, 5)), (2027, date(2027, 3, 28)),
])
def test_easter(year, easter):
    from app.services.penny_scan import _easter_sunday
    assert _easter_sunday(year) == easter


def test_sa_holidays_2026():
    from app.services.penny_scan import sa_public_holidays
    assert sorted(sa_public_holidays(2026)) == [
        date(2026, 1, 1), date(2026, 4, 3), date(2026, 4, 6), date(2026, 4, 27),
        date(2026, 5, 1), date(2026, 6, 16),
        date(2026, 8, 10),  # Women's Day 9 Aug is a Sunday -> Monday
        date(2026, 9, 24), date(2026, 12, 16), date(2026, 12, 25),
    ]  # 21 Mar and 26 Dec fall on Saturdays: no substitute day


def test_sunday_christmas_does_not_cascade():
    from app.services.penny_scan import sa_public_holidays
    dec = sorted(d for d in sa_public_holidays(2022) if d.month == 12)
    assert dec == [date(2022, 12, 16), date(2022, 12, 26)]


def test_staleness_skips_public_holidays():
    # Last trade Tue 15 Dec 2026; 16 Dec (Reconciliation) is closed, so by
    # Thu 17 Dec only one session (the 16th doesn't count) has passed.
    row = _scan_row("2026-12-17", "2026-12-15")
    _apply_staleness([row], market_day=date(2026, 12, 17))
    assert row["sessions_since_trade"] == 1
    # Across Christmas: Thu 24 Dec -> Mon 28 Dec counts only the 24th itself
    xmas = _scan_row("2026-12-28", "2026-12-24")
    _apply_staleness([xmas], market_day=date(2026, 12, 28))
    assert xmas["sessions_since_trade"] == 1  # 25 Dec holiday, 26-27 weekend


def test_staleness_spans_new_year():
    row = _scan_row("2027-01-04", "2026-12-31")  # 1 Jan holiday, then weekend
    _apply_staleness([row], market_day=date(2027, 1, 4))
    assert row["sessions_since_trade"] == 1


def test_previous_trading_session_skips_weekends_and_holidays():
    from app.services.penny_scan import _previous_trading_session
    assert _previous_trading_session(date(2026, 11, 30)) == date(2026, 11, 27)  # Mon -> Fri
    assert _previous_trading_session(date(2026, 12, 16)) == date(2026, 12, 15)  # Reconciliation Day
    assert _previous_trading_session(date(2026, 11, 25)) == date(2026, 11, 24)  # ordinary week


def test_apply_staleness_floors_market_day_at_the_previous_session(monkeypatch):
    """A wholesale-stale .JO feed: data-max alone would count staleness from a
    date that is itself days behind - the calendar floor must catch it."""
    from app.services import penny_scan
    monkeypatch.setattr(penny_scan, "_previous_trading_session", lambda day: date(2026, 11, 25))
    rows = [_scan_row("2026-11-18", "2026-11-18", 1.0)]
    _apply_staleness(rows)  # data max says 11-18; the calendar says 11-25
    assert rows[0]["sessions_since_trade"] == 5
    assert rows[0]["day_change"] is None


def test_apply_staleness_keeps_newer_data_market_day(monkeypatch):
    """Fresh intraday bars beat the calendar floor: last session is today."""
    from app.services import penny_scan
    monkeypatch.setattr(penny_scan, "_previous_trading_session", lambda day: date(2026, 11, 25))
    rows = [_scan_row("2026-11-26", "2026-11-26", 1.0)]
    _apply_staleness(rows)
    assert rows[0]["sessions_since_trade"] == 0
    assert rows[0]["day_change"] == 1.0


# --- top picks -------------------------------------------------------------

def _pick_row(**overrides):
    row = {
        "symbol": "CLH", "name": "City Lodge", "price": 4.0, "score": 50,
        "setup": "Watch", "rsi": 50.0, "mom_3m": 0.0, "off_low": 10.0,
        "traded_value": 50_000.0, "div_yield": 0.0,
    }
    row.update(overrides)
    return row


def test_pick_base_score_setup_bonus():
    from app.dashboard.penny_stocks import _pick_base_score
    base, blocked = _pick_base_score(_pick_row(setup="Recovery · long"), {})
    assert base == 60 and not blocked
    extended, _ = _pick_base_score(_pick_row(setup="Extended"), {})
    assert extended == 35  # 50 - 15 overbought penalty


def test_pick_base_score_news_sentiment_and_block():
    from app.dashboard.penny_stocks import _pick_base_score
    news = {"CLH": (3, 0, False)}
    score, blocked = _pick_base_score(_pick_row(), news)
    assert score == 56 and not blocked  # +2/headline, capped at +8
    news = {"CLH": (0, 4, False)}
    score, _ = _pick_base_score(_pick_row(), news)
    assert score == 35  # -5/headline, capped at -15
    _, blocked = _pick_base_score(_pick_row(), {"CLH": (0, 0, True)})
    assert blocked


def test_pick_news_map_counts_and_blocks(db_session):
    from app.dashboard.penny_stocks import _pick_news_map
    from app.models.base import utcnow_naive
    from app.models.news import NewsArticle

    def _article(sym, title, days_ago=5):
        db_session.add(NewsArticle(
            title=title, url=f"u/{sym}/{abs(hash(title)) % 10**8}",
            source="moneyweb", stock_symbol=sym,
            published_at=utcnow_naive() - timedelta(days=days_ago),
        ))

    _article("AAA", "AAA wins new mining contract")
    _article("AAA", "AAA reports impairment charge")
    _article("BBB", "BBB placed under business rescue")
    _article("CCC", "CCC headline", days_ago=120)  # outside the window
    db_session.commit()

    news = _pick_news_map(db_session, ["AAA", "BBB", "CCC"])
    assert news["AAA"] == (1, 1, False)
    assert news["BBB"] == (0, 0, True)
    assert "CCC" not in news


def _add_headline(db_session, sym, title, days_ago=5):
    from app.models.base import utcnow_naive
    from app.models.news import NewsArticle
    db_session.add(NewsArticle(
        title=title, url=f"u/{sym}/{abs(hash(title)) % 10**8}",
        source="moneyweb", stock_symbol=sym,
        published_at=utcnow_naive() - timedelta(days=days_ago),
    ))


def test_headline_keywords_use_word_boundaries(db_session):
    from app.dashboard.penny_stocks import _pick_news_map
    _add_headline(db_session, "AAA", "Shareholders disapproved the deal")  # not "approv"
    _add_headline(db_session, "AAA", "AAA reports record loss for the year")  # not "record sales"
    db_session.commit()
    news = _pick_news_map(db_session, ["AAA"])
    assert news["AAA"] == (0, 0, False)


def test_block_keyword_exempted_by_a_resolving_headline(db_session):
    """'Suspension lifted' is good news, not a disqualifier."""
    from app.dashboard.penny_stocks import _pick_news_map
    _add_headline(db_session, "AAA", "Suspension of AAA shares lifted by the JSE")
    _add_headline(db_session, "BBB", "BBB placed under business rescue")
    _add_headline(db_session, "BBB", "BBB exits business rescue")
    db_session.commit()
    news = _pick_news_map(db_session, ["AAA", "BBB"])
    assert news["AAA"] == (0, 0, False)
    # The rescue filing still blocks even though a later headline resolved it -
    # blocking is conservative (any unresolved block headline disqualifies).
    assert news["BBB"][2] is True


def test_neg_keyword_beats_pos_in_one_headline(db_session):
    """'profit warning' must win over 'record sales' - risk words take priority."""
    from app.dashboard.penny_stocks import _pick_news_map
    _add_headline(db_session, "AAA", "AAA issues profit warning despite record sales")
    db_session.commit()
    assert _pick_news_map(db_session, ["AAA"])["AAA"] == (0, 1, False)


def test_pick_reasons_mentions_setup_and_profitability():
    from app.dashboard.penny_stocks import _pick_reasons
    reasons = _pick_reasons(
        _pick_row(setup="Recovery · long", rsi=44.0, mom_3m=5.0,
                  off_low=12.0, div_yield=4.2),
        (2, 0, False),
        {"blocked": False, "headline": "Interim results up 15%"},
        {"trailingEps": 0.3, "trailingPE": 8.0},
    )
    text = " | ".join(reasons)
    assert "Recovery · long" in text
    assert "RSI 44" in text and "+12% above the 52-week low" in text
    assert "Profitable (P/E ~8)" in text
    assert "Interim results up 15%" in text
