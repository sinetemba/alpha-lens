"""Tests for dividend storage in DataService.update_dividends."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest

from app.models.dividend import Dividend
from app.models.stock import Stock, StockPrice
from app.services.data_service import DataService


def _yahoo_series(points):
    """Yahoo-style dividend Series: tz-aware exchange-local index -> amount."""
    index = pd.DatetimeIndex(
        [pd.Timestamp(d).tz_localize("Africa/Johannesburg") + pd.Timedelta(hours=9) for d, _ in points]
    )
    return pd.Series([a for _, a in points], index=index)


@pytest.fixture
def service(db_session):
    svc = DataService(db_session)
    svc.twelve_data = MagicMock()
    svc.twelve_data.get_dividends.return_value = None  # force the Yahoo path
    svc.yfinance = MagicMock()
    return svc


def _stock_with_close(db, symbol, close, on):
    stock = Stock(symbol=symbol, name=symbol)
    db.add(stock)
    db.flush()
    db.add(StockPrice(stock_id=stock.id, symbol=symbol, timestamp=on, close_price=close))
    db.commit()
    return stock


def _amounts(db, symbol):
    rows = db.query(Dividend).filter_by(symbol=symbol).order_by(Dividend.ex_dividend_date).all()
    return [(r.ex_dividend_date, r.amount) for r in rows]


@pytest.mark.parametrize("amount, expected", [
    (142.37, 1.4237),  # cents: > 50% of a R40 share price
    (1.42, 1.42),      # already Rand
])
def test_yahoo_amount_rescaled_only_when_implausible(service, db_session, amount, expected):
    _stock_with_close(db_session, "SBK", 40.0, datetime(2026, 3, 1))
    service.yfinance.get_dividends.return_value = _yahoo_series([("2026-03-10", amount)])

    assert service.update_dividends(["SBK"]) == 1

    [(ex_date, stored)] = _amounts(db_session, "SBK")
    assert ex_date == datetime(2026, 3, 10)  # naive midnight, not 09:00
    assert stored == pytest.approx(expected)


def test_old_dividend_not_judged_against_todays_price(service, db_session):
    """A dividend far from any stored close keeps its amount - no reference."""
    _stock_with_close(db_session, "SBK", 2.0, datetime(2026, 3, 1))
    old = datetime(2026, 3, 1) - timedelta(days=1000)
    service.yfinance.get_dividends.return_value = _yahoo_series([(old.date(), 5.0)])

    service.update_dividends(["SBK"])

    assert _amounts(db_session, "SBK")[0][1] == pytest.approx(5.0)


def test_dedup_is_per_calendar_day(service, db_session):
    stock = _stock_with_close(db_session, "SBK", 40.0, datetime(2026, 3, 1))
    # Legacy row stored at 09:00 for the same ex-date.
    db_session.add(Dividend(
        stock_id=stock.id, symbol="SBK", amount=1.42, currency="ZAR",
        ex_dividend_date=datetime(2026, 3, 10, 9, 0),
    ))
    db_session.commit()
    service.yfinance.get_dividends.return_value = _yahoo_series([("2026-03-10", 1.42)])

    assert service.update_dividends(["SBK"]) == 0
    assert len(_amounts(db_session, "SBK")) == 1


def test_twelve_data_fills_missing_dates_on_existing_row(service, db_session):
    stock = _stock_with_close(db_session, "SBK", 40.0, datetime(2026, 3, 1))
    db_session.add(Dividend(
        stock_id=stock.id, symbol="SBK", amount=1.42, currency="ZAR",
        ex_dividend_date=datetime(2026, 3, 10),
    ))
    db_session.commit()
    service.twelve_data.get_dividends.return_value = [
        {"ex_date": "2026-03-10", "amount": 1.42, "payment_date": "2026-03-17"},
    ]

    assert service.update_dividends(["SBK"]) == 0
    row = db_session.query(Dividend).filter_by(symbol="SBK").one()
    assert row.payment_date == datetime(2026, 3, 17)


def test_freshness_gate_skips_recently_fetched_symbols(service, db_session):
    """A symbol fetched within the window isn't re-fetched - the daily job
    used to spend one Yahoo call per tracked symbol every run."""
    from app.models.base import utcnow_naive

    stock = _stock_with_close(db_session, "SBK", 40.0, datetime(2026, 3, 1))
    stock.last_dividend_fetch = utcnow_naive()
    db_session.commit()

    assert service.update_dividends(["SBK"]) == 0
    service.yfinance.get_dividends.assert_not_called()

    # freshness_days=0 is the manual-fetch path - it must bypass the stamp.
    service.yfinance.get_dividends.return_value = _yahoo_series([("2026-03-10", 1.42)])
    assert service.update_dividends(["SBK"], freshness_days=0) == 1
    service.yfinance.get_dividends.assert_called_once_with("SBK")


def test_fetch_stamps_last_dividend_fetch(service, db_session):
    """Even a symbol that pays nothing gets stamped (a Stock row is created)
    so non-payers are not re-fetched every run. A non-payer is an EMPTY
    answer - None from a provider means the fetch itself failed."""
    from app.models.base import utcnow_naive

    service.yfinance.get_dividends.return_value = pd.Series(dtype=float)
    service.update_dividends(["NPN"])

    stock = db_session.query(Stock).filter_by(symbol="NPN").one()
    assert stock.last_dividend_fetch is not None
    assert utcnow_naive() - stock.last_dividend_fetch < timedelta(minutes=5)


def test_clean_provider_failure_does_not_stamp_freshness(service, db_session):
    """Both providers returning None (no exception) must NOT stamp
    last_dividend_fetch - otherwise a quiet outage freezes the freshness
    window and the symbol is never retried."""
    service.twelve_data.get_dividends.return_value = None
    service.yfinance.get_dividends.return_value = None

    assert service.update_dividends(["SBK"]) == 0
    assert service.last_failed_dividend_symbols == ["SBK"]

    stock = db_session.query(Stock).filter_by(symbol="SBK").first()
    assert stock is None or stock.last_dividend_fetch is None


def test_empty_yahoo_after_unusable_twelve_data_still_stamps(service, db_session):
    """TD rows with no parseable ex-date fall through to Yahoo; a clean
    empty Yahoo answer is still a successful fetch and stamps."""
    from app.models.base import utcnow_naive

    service.twelve_data.get_dividends.return_value = [{"ex_date": "not-a-date", "amount": 1.0}]
    service.yfinance.get_dividends.return_value = pd.Series(dtype=float)

    service.update_dividends(["NPN"])

    stock = db_session.query(Stock).filter_by(symbol="NPN").one()
    assert stock.last_dividend_fetch is not None
    assert utcnow_naive() - stock.last_dividend_fetch < timedelta(minutes=5)


def test_median_history_rescales_cents_and_keeps_specials(service, db_session):
    """A cent-quoted amount ~100x the stored median is rescaled; a genuine
    larger dividend (under 50x median) is kept."""
    _stock_with_close(db_session, "EXP", 2500.0, datetime(2026, 3, 1))
    stock = db_session.query(Stock).filter_by(symbol="EXP").one()
    # Established Rand-scale dividend history (~R12).
    for i in range(1, 6):
        db_session.add(Dividend(
            stock_id=stock.id, symbol="EXP", amount=12.0, currency="ZAR",
            ex_dividend_date=datetime(2025, i, 20),
        ))
    db_session.commit()
    service.yfinance.get_dividends.return_value = _yahoo_series([
        ("2026-03-10", 1200.0),  # cents: ~100x median -> R12
        ("2026-03-15", 300.0),   # 25x median special -> kept
    ])

    assert service.update_dividends(["EXP"]) == 2
    amounts = _amounts(db_session, "EXP")
    assert amounts[-2][1] == pytest.approx(12.0)
    assert amounts[-1][1] == pytest.approx(300.0)


def test_failure_on_one_symbol_keeps_earlier_symbols(service, db_session):
    _stock_with_close(db_session, "SBK", 40.0, datetime(2026, 3, 1))
    _stock_with_close(db_session, "NPN", 40.0, datetime(2026, 3, 1))

    def _dividends(symbol):
        if symbol == "NPN":
            raise RuntimeError("feed down")
        return _yahoo_series([("2026-03-10", 1.42)])

    service.yfinance.get_dividends.side_effect = _dividends

    service.update_dividends(["SBK", "NPN"])

    assert len(_amounts(db_session, "SBK")) == 1


# --- the twin mechanism (537 100x copies by 2026-11-23) --------------------

def test_refetching_a_raw_cents_value_does_not_reinsert_a_repaired_row(service, db_session):
    """Each refresh walks Yahoo's whole history. SUR's 2000 dividend is
    stored repaired as R0.085; Yahoo still serves it raw as 8.5, which the
    guard can't recognise (no price that far back). It used to be stored
    again as an "additional same-day dividend" - a 100x twin."""
    stock = _stock_with_close(db_session, "SUR", 40.0, datetime(2026, 3, 1))
    db_session.add(Dividend(stock_id=stock.id, symbol="SUR", amount=0.085, currency="ZAR",
                            ex_dividend_date=datetime(2000, 4, 17)))
    db_session.commit()
    service.yfinance.get_dividends.return_value = _yahoo_series([("2000-04-17", 8.5)])

    assert service.update_dividends(["SUR"], freshness_days=0) == 0
    assert _amounts(db_session, "SUR") == [(datetime(2000, 4, 17), pytest.approx(0.085))]


def test_a_genuine_second_payout_on_the_same_day_is_still_stored(service, db_session):
    """A special sharing an ex-date with an interim is a different amount -
    not 100x - and must still be kept."""
    stock = _stock_with_close(db_session, "SBK", 40.0, datetime(2026, 3, 1))
    db_session.add(Dividend(stock_id=stock.id, symbol="SBK", amount=1.20, currency="ZAR",
                            ex_dividend_date=datetime(2026, 3, 10)))
    db_session.commit()
    service.yfinance.get_dividends.return_value = _yahoo_series([("2026-03-10", 1.20), ("2026-03-10", 3.50)])

    service.update_dividends(["SBK"], freshness_days=0)
    assert sorted(a for _, a in _amounts(db_session, "SBK")) == [pytest.approx(1.20), pytest.approx(3.50)]


def test_the_guard_ignores_history_older_than_six_years():
    today = datetime.now().date()
    existing = {(today - timedelta(days=400), 0.6): None, (today - timedelta(days=365 * 20), 16.0): None}
    assert DataService._recent_dividend_amounts(existing) == [0.6]


def test_the_same_payout_under_another_providers_date_is_not_reinserted(service, db_session):
    """After the repair kept STX40's ex-dates, a forced refresh re-added 42
    rows Yahoo dates at quarter-end (2014-03-24 stored, Yahoo 2014-03-31) -
    plus raw cents values whose correct twin sits on that other date."""
    stock = _stock_with_close(db_session, "STX40", 45.0, datetime(2014, 3, 20))
    for day, amount in (("2014-03-24", 0.2084), ("2014-06-23", 0.2794)):
        db_session.add(Dividend(stock_id=stock.id, symbol="STX40", amount=amount, currency="ZAR",
                                ex_dividend_date=datetime.strptime(day, "%Y-%m-%d")))
    db_session.commit()
    service.yfinance.get_dividends.return_value = _yahoo_series([
        ("2014-03-31", 20.84),     # raw cents, correct twin 7 days earlier
        ("2014-06-30", 0.2794),    # same payout, Yahoo's date
        ("2014-09-30", 0.3868),    # genuinely new
    ])

    assert service.update_dividends(["STX40"], freshness_days=0) == 1
    assert [round(a, 4) for _, a in _amounts(db_session, "STX40")] == [0.2084, 0.2794, 0.3868]


def test_history_vindicates_a_real_capital_return(service, db_session):
    """A dividend >50% of the share price that fits the symbol's own
    dividend history is kept raw - capital returns and pre-delisting
    payouts are real (it used to be rescaled into a cent amount)."""
    stock = _stock_with_close(db_session, "RET", 10.0, datetime(2026, 3, 1))
    for i in range(1, 6):
        db_session.add(Dividend(
            stock_id=stock.id, symbol="RET", amount=8.0, currency="ZAR",
            ex_dividend_date=datetime(2025, i, 20),
        ))
    db_session.commit()
    service.yfinance.get_dividends.return_value = _yahoo_series([("2026-03-10", 8.0)])

    service.update_dividends(["RET"])

    assert _amounts(db_session, "RET")[-1][1] == pytest.approx(8.0)


def test_unexplained_large_amount_still_rescales(service, db_session):
    """The same 8.0 on a stock with no dividend history is still treated
    as the cents figure it almost certainly is."""
    _stock_with_close(db_session, "NEW", 10.0, datetime(2026, 3, 1))
    service.yfinance.get_dividends.return_value = _yahoo_series([("2026-03-10", 8.0)])

    service.update_dividends(["NEW"])

    assert _amounts(db_session, "NEW")[0][1] == pytest.approx(0.08)


def test_a_special_under_90x_median_is_kept(service, db_session):
    """Genuine specials at 50-90x the median used to be rescaled into cent
    values; only ~100x-and-up is unambiguously a cents quote."""
    stock = _stock_with_close(db_session, "SPC", 2000.0, datetime(2026, 3, 1))
    for i in range(1, 6):
        db_session.add(Dividend(
            stock_id=stock.id, symbol="SPC", amount=1.0, currency="ZAR",
            ex_dividend_date=datetime(2025, i, 20),
        ))
    db_session.commit()
    service.yfinance.get_dividends.return_value = _yahoo_series([("2026-03-10", 60.0)])

    service.update_dividends(["SPC"])

    assert _amounts(db_session, "SPC")[-1][1] == pytest.approx(60.0)
