"""Home page movers: honest failure text and the tracked-shares fallback."""
import pytest
from datetime import datetime

from app.dashboard.home import _movers_failure_text, _tracked_movers
from app.models.stock import Stock, StockPrice
from app.models.watchlist import WatchlistItem


def test_server_errors_are_not_blamed_on_the_users_connection():
    text = _movers_failure_text("502 Server Error: Bad Gateway for url: https://cache.moneyweb.co.za/mny-mover-tables.php")
    assert "HTTP 502" in text and "their side" in text and "connection" not in text


def test_network_failures_point_at_the_connection():
    assert "internet connection" in _movers_failure_text("ConnectionError: Max retries exceeded")
    assert "HTTP 403" in _movers_failure_text("403 Client Error: Forbidden")


def _stock(db, symbol, closes):
    stock = Stock(symbol=symbol, name=f"{symbol} Ltd")
    db.add(stock)
    db.flush()
    db.add(WatchlistItem(symbol=symbol, stock_id=stock.id, is_active=True))
    for day, close in zip((19, 20), closes):
        db.add(StockPrice(stock_id=stock.id, symbol=symbol, timestamp=datetime(2026, 11, day), close_price=close))
    db.commit()


def test_fallback_ranks_tracked_shares_by_last_session_move(db_session):
    _stock(db_session, "UPP", (10.0, 11.0))     # +10%
    _stock(db_session, "DWN", (10.0, 9.0))      # -10%
    _stock(db_session, "FLT", (5.0, 5.0))       # unchanged - left out
    _stock(db_session, "SML", (10.0, 10.2))     # +2%
    winners, losers = _tracked_movers(db_session)
    assert [w["Symbol"] for w in winners] == ["UPP - UPP Ltd", "SML - SML Ltd"]
    assert [l["Symbol"] for l in losers] == ["DWN - DWN Ltd"]
    assert round(losers[0]["Change"], 2) == -10.0


# --- _get_daily_gain ------------------------------------------------------

from types import SimpleNamespace
from datetime import timedelta
from app.dashboard.home import _get_daily_gain
from app.models.base import utcnow_naive


def _bar(db, symbol, ts, close):
    db.add(StockPrice(stock_id=0, symbol=symbol, timestamp=ts, close_price=close))


def test_daily_gain_skips_holdings_that_did_not_trade_last_session(db_session):
    """A suspended stock's months-old last move used to be summed in as
    "today's" gain."""
    today = utcnow_naive().date()
    _bar(db_session, "SOL", datetime.combine(today - timedelta(days=1), datetime.min.time()), 100.0)
    _bar(db_session, "SOL", datetime.combine(today, datetime.min.time()), 102.0)
    old = today - timedelta(days=60)
    _bar(db_session, "KBO", datetime.combine(old - timedelta(days=1), datetime.min.time()), 50.0)
    _bar(db_session, "KBO", datetime.combine(old, datetime.min.time()), 60.0)
    db_session.commit()

    holdings = [SimpleNamespace(symbol="SOL", quantity=10),
                SimpleNamespace(symbol="KBO", quantity=10)]

    assert _get_daily_gain(db_session, holdings) == pytest.approx(20.0)


def test_daily_gain_is_zero_when_every_series_is_stale(db_session):
    old = utcnow_naive().date() - timedelta(days=60)
    _bar(db_session, "KBO", datetime.combine(old - timedelta(days=1), datetime.min.time()), 50.0)
    _bar(db_session, "KBO", datetime.combine(old, datetime.min.time()), 60.0)
    db_session.commit()

    assert _get_daily_gain(db_session, [SimpleNamespace(symbol="KBO", quantity=10)]) == 0.0


# --- market_days ----------------------------------------------------------

def test_trading_sessions_skips_weekends_and_holidays():
    from app.utils.market_days import trading_sessions_between
    from datetime import date
    # 25 Dec 2026 (Fri) is a JSE holiday; 26-27 is the weekend.
    assert trading_sessions_between(date(2026, 12, 24), date(2026, 12, 28)) == 1
    assert trading_sessions_between(date(2026, 12, 28), date(2026, 12, 28)) == 0
