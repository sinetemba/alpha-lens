import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from app.services.data_service import DataService
from app.models.stock import Stock, StockPrice


def test_save_price_from_quote_deduplicates(db_session):
    stock = Stock(symbol="NPN", name="Naspers")
    db_session.add(stock)
    db_session.commit()

    data_service = DataService(db_session)
    quote = {
        "timestamp": "2024-01-15 10:00:00",
        "open": "100.00",
        "high": "105.00",
        "low": "99.00",
        "close": "102.50",
        "volume": "1000",
    }

    data_service._save_price_from_quote("NPN", quote)
    data_service._save_price_from_quote("NPN", quote)

    prices = db_session.query(StockPrice).filter_by(symbol="NPN").all()
    assert len(prices) == 1
    assert prices[0].close_price == pytest.approx(102.50)


def test_save_historical_data_backfills_and_deduplicates(db_session):
    stock = Stock(symbol="CFR", name="Richemont")
    db_session.add(stock)
    db_session.commit()

    data_service = DataService(db_session)
    points = [
        {
            "datetime": "2024-01-10",
            "open": "100.0",
            "high": "105.0",
            "low": "99.0",
            "close": "102.0",
            "volume": "1000",
        },
        {
            "datetime": "2024-01-11",
            "open": "102.0",
            "high": "107.0",
            "low": "101.0",
            "close": "106.0",
            "volume": "1500",
        },
        {
            "datetime": "2024-01-12",
            "open": "106.0",
            "high": "108.0",
            "low": "104.0",
            "close": "107.0",
            "volume": "1200",
        },
    ]

    saved = data_service._save_historical_data("CFR", points)
    assert saved == 3

    saved_again = data_service._save_historical_data("CFR", points)
    assert saved_again == 0

    prices = db_session.query(StockPrice).filter_by(symbol="CFR").order_by(StockPrice.timestamp).all()
    assert len(prices) == 3
    assert prices[0].close_price == pytest.approx(102.0)
    assert prices[-1].close_price == pytest.approx(107.0)


def test_td_history_is_rescaled_onto_adjusted_close_basis(db_session):
    """TD serves raw closes; the stored convention is Yahoo's
    dividend-adjusted close. Bars before an ex-date are multiplied by
    (1 - dividend / pre-ex close) so no phantom drop enters the series."""
    from app.models.dividend import Dividend

    stock = Stock(symbol="CFR", name="Richemont")
    db_session.add(stock)
    db_session.flush()
    db_session.add(Dividend(
        stock_id=stock.id, symbol="CFR", amount=2.0, currency="ZAR",
        ex_dividend_date=datetime(2024, 1, 12),
    ))
    db_session.commit()

    data_service = DataService(db_session)
    points = [
        {"datetime": "2024-01-10", "close": "100.0", "volume": "1000"},
        {"datetime": "2024-01-11", "close": "100.0", "volume": "1000"},
        {"datetime": "2024-01-12", "close": "98.0", "volume": "1000"},
        {"datetime": "2024-01-15", "close": "99.0", "volume": "1000"},
    ]
    assert data_service._save_historical_data("CFR", points) == 4

    prices = (db_session.query(StockPrice).filter_by(symbol="CFR")
              .order_by(StockPrice.timestamp).all())
    # factor = 1 - 2/100 = 0.98 on pre-ex bars only; the series is smooth
    # (no phantom -2.0 drop at the ex-date).
    assert [p.close_price for p in prices] == pytest.approx([98.0, 98.0, 98.0, 99.0])


def test_td_history_without_dividends_is_saved_raw(db_session):
    stock = Stock(symbol="CFR", name="Richemont")
    db_session.add(stock)
    db_session.commit()

    data_service = DataService(db_session)
    points = [{"datetime": "2024-01-10", "close": "100.0", "volume": "1000"}]
    assert data_service._save_historical_data("CFR", points) == 1
    assert db_session.query(StockPrice).one().close_price == pytest.approx(100.0)


def test_save_price_from_quote_refreshes_same_bar(db_session):
    """A re-fetch of the same bar must update OHLCV, not freeze at first fetch."""
    stock = Stock(symbol="NPN", name="Naspers")
    db_session.add(stock)
    db_session.commit()

    data_service = DataService(db_session)
    morning = {
        "timestamp": "2024-01-15 10:00:00",
        "open": "100.00", "high": "105.00", "low": "99.00",
        "close": "102.50", "volume": "1000",
    }
    afternoon = dict(morning, close="108.00", volume="2500")

    assert data_service._save_price_from_quote("NPN", morning)
    assert data_service._save_price_from_quote("NPN", afternoon)

    prices = db_session.query(StockPrice).filter_by(symbol="NPN").all()
    assert len(prices) == 1
    assert prices[0].close_price == pytest.approx(108.00)
    assert prices[0].volume == 2500


def test_save_price_from_quote_rejects_invalid_close(db_session):
    stock = Stock(symbol="NPN", name="Naspers")
    db_session.add(stock)
    db_session.commit()

    data_service = DataService(db_session)
    bad = {"timestamp": "2024-01-15 10:00:00", "close": "0"}

    assert data_service._save_price_from_quote("NPN", bad) is False
    assert db_session.query(StockPrice).filter_by(symbol="NPN").count() == 0


def test_save_historical_data_refreshes_existing_bars(db_session):
    stock = Stock(symbol="CFR", name="Richemont")
    db_session.add(stock)
    db_session.commit()

    data_service = DataService(db_session)
    points = [{"datetime": "2024-01-10", "close": "102.0", "volume": "1000"}]
    assert data_service._save_historical_data("CFR", points) == 1

    revised = [{"datetime": "2024-01-10", "close": "105.0", "volume": "2000"}]
    assert data_service._save_historical_data("CFR", revised) == 0

    prices = db_session.query(StockPrice).filter_by(symbol="CFR").all()
    assert len(prices) == 1
    assert prices[0].close_price == pytest.approx(105.0)
    assert prices[0].volume == 2000


def test_update_stock_prices_uses_batch_endpoints(db_session, monkeypatch):
    """update_stock_prices should batch Twelve Data quotes and batch the Yahoo fallback."""
    data_service = DataService(db_session)
    data_service.twelve_data = MagicMock(enabled=True)
    data_service.twelve_data.max_batch_size.return_value = 8
    data_service.yfinance = MagicMock()

    quote = {"timestamp": "2024-01-15 10:00:00", "close": "102.5", "mic_code": "XJSE"}
    data_service.twelve_data.get_multiple_quotes.return_value = {"NPN": quote}
    data_service.yfinance.get_latest_bars.return_value = {}

    symbols = [f"S{i}" for i in range(25)] + ["NPN"]
    updated = data_service.update_stock_prices(symbols)

    # 26 symbols -> 4 batches capped at the per-minute credit limit (8/8/8/2).
    assert data_service.twelve_data.get_multiple_quotes.call_count == 4
    # Yahoo batch fallback called once with the unresolved symbols.
    data_service.yfinance.get_latest_bars.assert_called_once()
    assert updated == 1
    assert set(data_service.last_failed_symbols) == {f"S{i}" for i in range(25)}


def test_update_historical_data_calls_twelve_data(db_session, monkeypatch):
    stock = Stock(symbol="AGL", name="Anglo American")
    db_session.add(stock)
    db_session.commit()

    data_service = DataService(db_session)
    data_service.twelve_data = MagicMock()
    data_service.yfinance = MagicMock()

    points = [
        {
            "datetime": "2024-01-10",
            "open": "100.0",
            "high": "105.0",
            "low": "99.0",
            "close": "102.0",
            "volume": "1000",
        },
        {
            "datetime": "2024-01-11",
            "open": "102.0",
            "high": "107.0",
            "low": "101.0",
            "close": "106.0",
            "volume": "1500",
        },
    ]
    data_service.twelve_data.get_historical_data.return_value = points

    saved = data_service.update_historical_data("AGL")

    assert saved == 2
    data_service.twelve_data.get_historical_data.assert_called_once()
    data_service.yfinance.get_history_date_range.assert_not_called()


def test_update_technical_indicators_populates_columns(db_session):
    stock = Stock(symbol="SOL", name="Sasol")
    db_session.add(stock)
    db_session.flush()

    base = datetime(2023, 1, 1, tzinfo=timezone.utc)
    for i in range(250):
        price = StockPrice(
            stock_id=stock.id,
            symbol="SOL",
            timestamp=base + timedelta(days=i),
            open_price=100.0 + i,
            high_price=101.0 + i,
            low_price=99.0 + i,
            close_price=100.0 + i,
            volume=1000,
        )
        db_session.add(price)
    db_session.commit()

    data_service = DataService(db_session)
    data_service._update_technical_indicators("SOL")

    latest = db_session.query(StockPrice).filter_by(symbol="SOL").order_by(StockPrice.timestamp.desc()).first()
    assert latest.sma_20 is not None
    assert latest.rsi is not None


def test_bulk_save_ignores_zero_prices_and_heals_adjusted_close(db_session):
    """Yahoo history (auto_adjust=True) has no "Adj Close"; a 0 placeholder
    must never be stored, and legacy 0.0 rows heal to close on refresh."""
    stock = Stock(symbol="AXX", name="Araxi")
    db_session.add(stock)
    db_session.commit()
    legacy = StockPrice(
        stock_id=stock.id, symbol="AXX", timestamp=datetime(2024, 1, 10),
        open_price=1.5, close_price=1.59, adjusted_close=0.0,
    )
    db_session.add(legacy)
    db_session.commit()

    data_service = DataService(db_session)
    records = [
        {"timestamp": datetime(2024, 1, 10), "open": 0, "close": 1.6, "adjusted_close": 0},
        {"timestamp": datetime(2024, 1, 11), "open": 1.6, "close": 1.62, "adjusted_close": None},
    ]
    assert data_service._bulk_save_stock_prices("AXX", records) == 1

    rows = {p.timestamp.day: p for p in db_session.query(StockPrice).filter_by(symbol="AXX")}
    assert rows[10].open_price == pytest.approx(1.5)  # 0 placeholder didn't overwrite
    assert rows[10].close_price == pytest.approx(1.6)
    assert rows[10].adjusted_close == pytest.approx(1.6)
    assert rows[11].adjusted_close == pytest.approx(1.62)


def test_update_stock_prices_falls_back_to_yahoo_when_quote_rejected(db_session, monkeypatch):
    """A Twelve Data quote rejected at save time (implausible close) must
    still get the Yahoo fallback - it used to land in last_failed_symbols
    with Yahoo never tried."""
    import pandas as pd

    data_service = DataService(db_session)
    data_service.twelve_data = MagicMock(enabled=True)
    data_service.twelve_data.max_batch_size.return_value = 8
    data_service.twelve_data.get_multiple_quotes.return_value = {
        "NPN": {"timestamp": "2024-01-15 10:00:00", "close": "102.5", "mic_code": "XJSE"},
        "SOL": {"timestamp": "2024-01-15 10:00:00", "close": "999.0", "mic_code": "XJSE"},
    }
    data_service.yfinance = MagicMock()
    data_service.yfinance.get_latest_bars.return_value = {
        "SOL": pd.DataFrame({"Close": [100.0]})
    }
    monkeypatch.setattr(
        data_service, "_save_price_from_quote", lambda s, q: s == "NPN")
    monkeypatch.setattr(data_service, "_save_recent_bars", lambda s, h: True)
    monkeypatch.setattr(
        data_service, "_update_technical_indicators", lambda *a, **k: None)

    updated = data_service.update_stock_prices(["NPN", "SOL"])

    assert updated == 2
    data_service.yfinance.get_latest_bars.assert_called_once_with(["SOL"])
    assert data_service.last_failed_symbols == []


def test_update_stock_prices_rejected_and_yahoo_empty_is_failed(db_session, monkeypatch):
    """Quote rejected AND Yahoo returns nothing -> last_failed_symbols."""
    data_service = DataService(db_session)
    data_service.twelve_data = MagicMock(enabled=True)
    data_service.twelve_data.max_batch_size.return_value = 8
    data_service.twelve_data.get_multiple_quotes.return_value = {
        "SOL": {"timestamp": "2024-01-15 10:00:00", "close": "999.0", "mic_code": "XJSE"},
    }
    data_service.yfinance = MagicMock()
    data_service.yfinance.get_latest_bars.return_value = {}
    monkeypatch.setattr(data_service, "_save_price_from_quote", lambda s, q: False)

    updated = data_service.update_stock_prices(["SOL"])

    assert updated == 0
    assert data_service.last_failed_symbols == ["SOL"]


def test_update_stock_prices_skips_disabled_twelve_data(db_session):
    data_service = DataService(db_session)
    data_service.twelve_data = MagicMock(enabled=False)
    data_service.twelve_data.max_batch_size.return_value = 8
    data_service.yfinance = MagicMock()
    data_service.yfinance.get_latest_bars.return_value = {}

    data_service.update_stock_prices(["NPN", "SOL"])

    data_service.twelve_data.get_multiple_quotes.assert_not_called()
    data_service.yfinance.get_latest_bars.assert_called_once_with(["NPN", "SOL"])
