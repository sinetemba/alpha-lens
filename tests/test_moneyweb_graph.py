"""Moneyweb's public graph feed (mny-graphs.php) prices JSE shares and funds -
the temporary valuation path when the EasyEquities sync is down."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.collectors.moneyweb import MoneywebCollector


def _session(payload):
    return SimpleNamespace(post=MagicMock(return_value=SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: payload)))


def _collector(monkeypatch, session):
    collector = MoneywebCollector()
    login = MagicMock(return_value=False)
    monkeypatch.setattr(collector, "_login", login)
    monkeypatch.setattr(collector, "_get_session", lambda: session)
    return collector, login


def test_price_series_parses_sorted_points(monkeypatch):
    payload = {"SOL": [
        {"dt": "2026-11-28T00:00:00+02:00", "i": "205.00"},
        {"dt": "2026-11-27T00:00:00+02:00", "i": "204.10"},
    ]}
    collector, login = _collector(monkeypatch, _session(payload))

    series = collector.get_price_series("SOL", "share")

    login.assert_not_called()
    assert series == [(date(2026, 11, 27), 204.10), (date(2026, 11, 28), 205.00)]


def test_latest_price_falls_back_to_other_type(monkeypatch):
    """ETF tickers return an empty 'share' series - the 'fund' retry must hit."""
    calls = []
    def post(url, data=None, headers=None, timeout=None):
        calls.append(data["graphType"])
        payload = {"STX40": [{"dt": "2026-11-27T00:00:00+02:00", "i": "101.39"}]}
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: payload if data["graphType"] == "fund" else {},
        )
    collector = MoneywebCollector()
    monkeypatch.setattr(collector, "_login", MagicMock(return_value=False))
    monkeypatch.setattr(collector, "_get_session", lambda: SimpleNamespace(post=post))

    assert collector.get_latest_price("STX40", "share") == (date(2026, 11, 27), 101.39)
    assert calls == ["share", "fund"]


def test_latest_price_none_when_no_series(monkeypatch):
    collector, _ = _collector(monkeypatch, _session({}))
    assert collector.get_latest_price("NOPE", "share") is None
