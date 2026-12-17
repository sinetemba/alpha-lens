import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock

from app.collectors.easyequities import AccountLockedError, EasyEquitiesCollector
from app.dashboard.portfolio import _sync_portfolio_from_easyequities, EXCLUDED_PORTFOLIO_SYMBOLS
from app.models.notification import Notification
from app.models.portfolio import Portfolio, PortfolioHolding
from app.services.easyequities_sync import sync_portfolio_from_easyequities


LOGIN_FORM_HTML = (
    '<form id="loginForm" method="post">'
    '<input name="Username" type="text">'
    '<input name="Password" type="password">'
    '<input name="IsUsernameProvided" type="hidden" value="False">'
    '<input name="__RequestVerificationToken" type="hidden" value="tok">'
    "</form>"
)


class _FakeResponse:
    def __init__(self, status_code=200, text="", url="", json_payload=None, headers=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = text
        self.url = url
        self._json = json_payload
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")

    def json(self):
        return self._json


class _FakeSession:
    """Enough of requests.Session for _platform_login."""

    def __init__(self, check_username_payload):
        self._check_payload = check_username_payload

    def get(self, url, **kwargs):
        if "AccountOverview" in url:
            return _FakeResponse(200, url=url)
        if "callback" in url:
            return _FakeResponse(200, "<html></html>", url)
        return _FakeResponse(200, LOGIN_FORM_HTML, url)

    def post(self, url, data=None, json=None, **kwargs):
        if "CheckUsername" in url:
            return _FakeResponse(200, url=url, json_payload=self._check_payload)
        return _FakeResponse(
            302, url=url, headers={"Location": "/connect/authorize/callback?x=1"}
        )


def _fake_client(session):
    client = MagicMock()
    client.session = session
    client._url = lambda path: "https://platform.easyequities.io" + path
    return client


def _mock_amount_parser(value):
    """Simple parser replacement that strips a leading 'R ' and converts to float."""
    if not value or not str(value).strip():
        raise ValueError("empty amount")
    cleaned = str(value).replace("R ", "").replace(",", "")
    return ("ZAR", value, float(cleaned))


@pytest.fixture(autouse=True)
def patch_amount_parser(monkeypatch):
    """Replace the EasyEquities amount parser so tests don't depend on its regex."""
    monkeypatch.setattr(
        "easy_equities_client.accounts.parsers.get_amount_and_currency_from_string",
        _mock_amount_parser,
    )


def test_parse_holding_extracts_symbol_and_values():
    raw = {
        "contract_code": "EQU.ZA.NPN",
        "name": "Naspers Ltd",
        "isin": "ZAE000296111",
        "shares": "100",
        "purchase_value": "12345.67",
        "current_price": "150.00",
        "current_value": "15000.00",
    }
    parsed = EasyEquitiesCollector._parse_holding(raw)
    assert parsed["symbol"] == "NPN"
    assert parsed["name"] == "Naspers Ltd"
    assert parsed["shares"] == 100.0
    assert parsed["purchase_price"] == pytest.approx(123.4567)
    assert parsed["current_price"] == pytest.approx(150.0)
    assert parsed["current_value"] == pytest.approx(15000.0)


def test_parse_holding_handles_zero_shares():
    raw = {
        "contract_code": "EQU.ZA.CFR",
        "name": "Richemont",
        "shares": "0",
        "purchase_value": "1000.00",
        "current_price": "50.00",
        "current_value": "0.00",
    }
    parsed = EasyEquitiesCollector._parse_holding(raw)
    assert parsed["shares"] == 0.0
    assert parsed["purchase_price"] == 0.0
    assert parsed["current_value"] == 0.0


def test_parse_holding_missing_contract_code():
    raw = {
        "shares": "10",
        "purchase_value": "1000.00",
        "current_price": "120.00",
        "current_value": "1200.00",
    }
    parsed = EasyEquitiesCollector._parse_holding(raw)
    assert parsed["symbol"] == ""


def test_collector_disabled_without_credentials():
    collector = EasyEquitiesCollector()
    collector.enabled = False
    assert collector.list_accounts() is None
    assert collector.get_all_holdings() is None


def test_get_all_holdings_aggregates_accounts(monkeypatch):
    raw_holding = {
        "contract_code": "EQU.ZA.NPN",
        "name": "Naspers Ltd",
        "shares": "10",
        "purchase_value": "1234.50",
        "current_price": "150.00",
        "current_value": "1500.00",
    }
    account = MagicMock()
    account.id = "zar-1"
    account.name = "ZAR"
    account.trading_currency_id = "ZAR"
    client = MagicMock()
    client.accounts.list.return_value = [account]
    client.accounts.holdings.return_value = [raw_holding]

    collector = EasyEquitiesCollector()
    collector.enabled = True
    monkeypatch.setattr(collector, "_get_client", lambda: client)
    monkeypatch.setattr(collector, "_platform_login", lambda client: None)

    result = collector.get_all_holdings()
    assert len(result) == 1
    assert result[0]["symbol"] == "NPN"
    assert result[0]["account_name"] == "ZAR"


def test_platform_login_flags_locked_account():
    collector = EasyEquitiesCollector()
    session = _FakeSession({
        "hasPasskey": False,
        "accountLocked": True,
        "message": "Unable to authenticate. Please check your email or try again later",
    })
    with pytest.raises(AccountLockedError):
        collector._platform_login(_fake_client(session))
    assert collector.account_locked is True


def test_login_locked_account_fails_without_password_post():
    collector = EasyEquitiesCollector()
    collector.enabled = True
    session = _FakeSession({
        "hasPasskey": False,
        "accountLocked": True,
        "message": "Unable to authenticate. Please check your email or try again later",
    })
    password_posted = []
    real_post = session.post

    def tracking_post(url, **kwargs):
        if "CheckUsername" not in url:
            password_posted.append(url)
        return real_post(url, **kwargs)

    session.post = tracking_post
    assert collector._login(_fake_client(session)) is False
    assert collector.account_locked is True
    assert "check your email" in collector.last_error
    assert password_posted == []


def test_platform_login_flags_locked_post_response():
    """Once a passkey is registered, CheckUsername serves WebAuthn options
    (no accountLocked) but the password POST still returns the lock text -
    it must classify as locked, not bad creds. Seen live 2026-12-17."""
    collector = EasyEquitiesCollector()

    class LockedPostSession(_FakeSession):
        def post(self, url, **kwargs):
            if "CheckUsername" in url:
                return _FakeResponse(
                    200, url=url, json_payload={"hasPasskey": True, "options": {}}
                )
            return _FakeResponse(
                200, url=url,
                text=(
                    '<div class="validation-summary-errors"><ul>'
                    "<li>Unable to authenticate. Please check your email or "
                    "try again later</li></ul></div>"
                ),
            )

    session = LockedPostSession(None)
    with pytest.raises(AccountLockedError):
        collector._platform_login(_fake_client(session))
    assert collector.account_locked is True


def test_login_success_clears_account_locked():
    collector = EasyEquitiesCollector()
    collector.account_locked = True
    session = _FakeSession({"hasPasskey": False})
    assert collector._login(_fake_client(session)) is True
    assert collector.account_locked is False


def test_sync_creates_notification_when_account_locked(db_session):
    portfolio = Portfolio(name="Test Portfolio")
    db_session.add(portfolio)
    db_session.commit()

    collector = MagicMock()
    collector.get_all_holdings.return_value = None
    collector.account_locked = True
    collector.last_error = "EasyEquities login rejected: account is locked"

    synced, raw = sync_portfolio_from_easyequities(db_session, portfolio.id, collector)

    assert synced is None and raw == []
    note = db_session.query(Notification).filter_by(
        title="EasyEquities account locked"
    ).first()
    assert note is not None
    assert "unlock" in note.message.lower()


def test_sync_no_notification_on_plain_failure(db_session):
    portfolio = Portfolio(name="Test Portfolio")
    db_session.add(portfolio)
    db_session.commit()

    collector = MagicMock()
    collector.get_all_holdings.return_value = None
    collector.account_locked = False
    collector.last_error = "connection reset"

    synced, _raw = sync_portfolio_from_easyequities(db_session, portfolio.id, collector)

    assert synced is None
    assert db_session.query(Notification).filter_by(
        title="EasyEquities account locked"
    ).first() is None


def test_sync_portfolio_aggregates_and_excludes(db_session):
    portfolio = Portfolio(name="Test Portfolio")
    db_session.add(portfolio)
    db_session.commit()

    ee_holdings = [
        {
            "symbol": "NPN",
            "name": "Naspers",
            "shares": 10.0,
            "purchase_price": 100.0,
            "current_price": 110.0,
            "current_value": 1100.0,
            "purchase_value": 1000.0,
            "account_name": "ZAR",
        },
        {
            "symbol": "NPN",
            "name": "Naspers",
            "shares": 5.0,
            "purchase_price": 100.0,
            "current_price": 110.0,
            "current_value": 550.0,
            "purchase_value": 500.0,
            "account_name": "ZAR",
        },
        {
            "symbol": "SZK",
            "name": "Excluded",
            "shares": 100.0,
            "purchase_price": 1.0,
            "current_price": 1.0,
            "current_value": 100.0,
            "purchase_value": 100.0,
            "account_name": "ZAR",
        },
    ]
    collector = MagicMock()
    collector.get_all_holdings.return_value = ee_holdings

    synced = _sync_portfolio_from_easyequities(db_session, portfolio.id, collector)

    assert synced == 1
    assert "SZK" in EXCLUDED_PORTFOLIO_SYMBOLS

    holding = db_session.query(PortfolioHolding).filter_by(symbol="NPN").first()
    assert holding is not None
    assert holding.quantity == 15.0
    assert holding.purchase_price == pytest.approx(100.0)
    assert holding.current_price == pytest.approx(110.0)
    assert holding.current_value == pytest.approx(1650.0)
    assert holding.updated_at is not None
    updated_at = holding.updated_at.replace(tzinfo=None) if holding.updated_at.tzinfo else holding.updated_at
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    assert (now_utc - updated_at).total_seconds() < 5
