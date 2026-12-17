"""Stock-split application to holdings (services/corporate_actions.py)."""
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from app.models.notification import Notification
from app.models.portfolio import Portfolio, PortfolioHolding
from app.models.stock import Stock
from app.models.transaction import PortfolioTransaction
from app.services import corporate_actions
from app.services.corporate_actions import apply_recent_splits
from app.services.transactions import SPLIT


def _splits(*entries):
    """A Series shaped like YFinanceCollector.get_splits (date index -> ratio)."""
    return pd.Series(
        [ratio for _, ratio in entries],
        index=pd.to_datetime([d for d, _ in entries]),
    )


def _stub_collector(monkeypatch, splits):
    monkeypatch.setattr(
        corporate_actions, "YFinanceCollector",
        lambda: SimpleNamespace(get_splits=lambda _symbol: splits),
    )


def _holding(db_session, symbol="NPN", quantity=100.0, price=10.0, current=12.0,
             account_type="Manual"):
    portfolio = Portfolio(name="P")
    stock = Stock(symbol=symbol, name=symbol)
    db_session.add_all([portfolio, stock])
    db_session.flush()
    holding = PortfolioHolding(
        portfolio_id=portfolio.id, stock_id=stock.id, symbol=symbol,
        account_type=account_type, quantity=quantity, purchase_price=price,
        purchase_date=datetime(2026, 1, 1),
        current_price=current, current_value=quantity * current,
    )
    db_session.add(holding)
    db_session.commit()
    return holding


def test_split_rescales_quantity_and_cost(db_session, monkeypatch):
    holding = _holding(db_session)
    _stub_collector(monkeypatch, _splits(("2026-12-10", 2.0)))

    applied = apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1))

    assert applied == ["NPN"]
    db_session.refresh(holding)
    assert holding.quantity == pytest.approx(200.0)
    assert holding.purchase_price == pytest.approx(5.0)
    assert holding.current_price == pytest.approx(6.0)
    assert holding.current_value == pytest.approx(1200.0)
    # The logged split transaction carries the share delta, not the new count.
    tx = db_session.query(PortfolioTransaction).filter_by(
        symbol="NPN", transaction_type=SPLIT).one()
    assert tx.quantity == pytest.approx(100.0)
    # And the user is told it happened.
    assert db_session.query(Notification).filter(
        Notification.title.like("Stock split applied:%")).count() == 1


def test_split_is_idempotent_via_logged_transaction(db_session, monkeypatch):
    holding = _holding(db_session)
    _stub_collector(monkeypatch, _splits(("2026-12-10", 2.0)))

    apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1))
    again = apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1))

    assert again == []
    db_session.refresh(holding)
    assert holding.quantity == pytest.approx(200.0)  # not 400


def test_split_on_the_window_boundary_is_applied(db_session, monkeypatch):
    """ex-date == `since` used to be skipped - a missed weekly run then
    stranded that split past the window for good."""
    holding = _holding(db_session)
    _stub_collector(monkeypatch, _splits(("2026-12-01", 2.0)))

    assert apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1)) == ["NPN"]
    db_session.refresh(holding)
    assert holding.quantity == pytest.approx(200.0)


def test_applied_symbols_are_listed_once(db_session, monkeypatch):
    """A symbol with two split dates in the window must not appear twice in
    the returned list (or the notification title)."""
    _holding(db_session)
    _stub_collector(
        monkeypatch, _splits(("2026-12-05", 2.0), ("2026-12-10", 2.0)))

    assert apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1)) == ["NPN"]


def test_consolidation_reduces_quantity(db_session, monkeypatch):
    """A 1:5 consolidation (factor 0.2) shrinks the holding; the transaction
    quantity is the negative share delta."""
    holding = _holding(db_session)
    _stub_collector(monkeypatch, _splits(("2026-12-10", 0.2)))

    apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1))

    db_session.refresh(holding)
    assert holding.quantity == pytest.approx(20.0)
    assert holding.purchase_price == pytest.approx(50.0)
    tx = db_session.query(PortfolioTransaction).filter_by(
        transaction_type=SPLIT).one()
    assert tx.quantity == pytest.approx(-80.0)


def test_future_dated_split_is_not_applied_early(db_session, monkeypatch):
    """An announced-but-not-yet-ex split must not rescale now - the logged
    transaction would also dedup the real ex-date."""
    holding = _holding(db_session)
    _stub_collector(monkeypatch, _splits(("2030-01-15", 2.0)))

    assert apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1)) == []
    db_session.refresh(holding)
    assert holding.quantity == pytest.approx(100.0)
    assert db_session.query(PortfolioTransaction).count() == 0


def test_ee_synced_holding_is_not_rescaled(db_session, monkeypatch):
    """EE accounts report the post-split count themselves and reconcile on
    the next sync - rescaling them here would double-apply and make that
    sync log a fabricated sale + realized gain."""
    holding = _holding(db_session, account_type="ZAR")  # an EE account type
    _stub_collector(monkeypatch, _splits(("2026-12-10", 2.0)))

    assert apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1)) == []
    db_session.refresh(holding)
    assert holding.quantity == pytest.approx(100.0)
    assert db_session.query(PortfolioTransaction).count() == 0


def test_mixed_accounts_rescale_manual_only(db_session, monkeypatch):
    """Same symbol in a Manual row and an EE row: only Manual is rescaled."""
    manual = _holding(db_session, account_type="Manual")
    ee = PortfolioHolding(
        portfolio_id=manual.portfolio_id, stock_id=manual.stock_id,
        symbol="NPN", account_type="TFSA", quantity=100.0,
        purchase_price=10.0, purchase_date=datetime(2026, 1, 1),
    )
    db_session.add(ee)
    db_session.commit()
    _stub_collector(monkeypatch, _splits(("2026-12-10", 2.0)))

    assert apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1)) == ["NPN"]
    db_session.refresh(manual)
    db_session.refresh(ee)
    assert manual.quantity == pytest.approx(200.0)
    assert ee.quantity == pytest.approx(100.0)


def test_symbol_without_holdings_is_skipped(db_session, monkeypatch):
    _stub_collector(monkeypatch, _splits(("2026-12-10", 2.0)))

    assert apply_recent_splits(db_session, ["NPN"], since=date(2026, 12, 1)) == []
    assert db_session.query(PortfolioTransaction).count() == 0
