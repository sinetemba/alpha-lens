import json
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

    def __init__(self, check_username_payload, overview_status=200):
        self._check_payload = check_username_payload
        self._overview_status = overview_status
        self.cookies = MagicMock()

    def get(self, url, **kwargs):
        if "AccountOverview" in url:
            return _FakeResponse(self._overview_status, url=url)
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


@pytest.fixture(autouse=True)
def isolated_ee_cookies(monkeypatch, tmp_path):
    """Point the harvested-cookie file at a temp path that never exists, so a
    real data/ee_cookies.json can't change test behaviour."""
    monkeypatch.setattr(
        "app.collectors.easyequities.EE_COOKIES_FILE", tmp_path / "ee_cookies.json"
    )
    return tmp_path / "ee_cookies.json"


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

    collector = EasyEquitiesCollector()
    collector.enabled = True
    monkeypatch.setattr(collector, "_get_client", lambda: client)
    monkeypatch.setattr(collector, "_login", lambda c: True)
    # Accounts/holdings come from the collector's own parsers of the
    # redesigned pages (the library's scrapers broke on 2026-12-18).
    monkeypatch.setattr(collector, "_accounts", lambda c: [account])
    monkeypatch.setattr(collector, "_account_holdings", lambda c, acct_id, account_name=None: [raw_holding])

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


def test_login_without_saved_session_requires_manual_login():
    """Password login is disabled: with no harvested cookies _login fails
    fast with manual_login_required and never touches the network."""
    collector = EasyEquitiesCollector()
    collector.enabled = True
    session = _FakeSession({"hasPasskey": False})
    posted = []
    session.post = lambda url, **kw: posted.append(url)

    assert collector._login(_fake_client(session)) is False
    assert collector.manual_login_required is True
    assert "ee_manual_login.py" in collector.last_error
    assert posted == []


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


def test_saved_session_cookies_skip_password_login(isolated_ee_cookies):
    """Valid harvested cookies authenticate without any password POST - the
    whole point of the manual-login workaround."""
    isolated_ee_cookies.write_text(
        json.dumps([{"name": "sess", "value": "x", "domain": ".easyequities.io", "path": "/"}])
    )
    collector = EasyEquitiesCollector()
    collector.enabled = True
    session = _FakeSession(None)  # AccountOverview probes 200
    client = _fake_client(session)

    called = []
    collector._platform_login = lambda c: called.append(c)

    assert collector._login(client) is True
    assert called == []
    assert collector.saved_session_expired is False


def test_expired_saved_session_requires_manual_login(isolated_ee_cookies):
    """Expired cookies don't fall back to the password flow (it's disabled)
    - they flag manual login and name the expired session in last_error."""
    isolated_ee_cookies.write_text(
        json.dumps([{"name": "sess", "value": "x", "domain": ".easyequities.io", "path": "/"}])
    )
    collector = EasyEquitiesCollector()
    collector.enabled = True
    session = _FakeSession({"hasPasskey": False}, overview_status=302)
    posted = []
    session.post = lambda url, **kw: posted.append(url)

    assert collector._login(_fake_client(session)) is False
    assert collector.saved_session_expired is True
    assert collector.manual_login_required is True
    assert "expired" in collector.last_error
    assert posted == []


def test_login_success_clears_manual_login_required(isolated_ee_cookies):
    """A stale manual_login_required flag must not survive a good login -
    the cached collector would keep showing the sign-in prompt."""
    isolated_ee_cookies.write_text(
        json.dumps([{"name": "s", "value": "x", "domain": ".easyequities.io"}])
    )
    collector = EasyEquitiesCollector()
    collector.manual_login_required = True
    session = _FakeSession({"hasPasskey": False})
    assert collector._login(_fake_client(session)) is True
    assert collector.manual_login_required is False


def test_login_success_clears_account_locked(isolated_ee_cookies):
    isolated_ee_cookies.write_text(
        json.dumps([{"name": "s", "value": "x", "domain": ".easyequities.io"}])
    )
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
    collector.manual_login_required = False
    collector.account_locked = True
    collector.last_error = "EasyEquities login rejected: account is locked"

    synced, raw = sync_portfolio_from_easyequities(db_session, portfolio.id, collector)

    assert synced is None and raw == []
    note = db_session.query(Notification).filter_by(
        title="EasyEquities account locked"
    ).first()
    assert note is not None
    assert "unlock" in note.message.lower()


def test_sync_creates_notification_when_manual_login_required(db_session):
    portfolio = Portfolio(name="Test Portfolio")
    db_session.add(portfolio)
    db_session.commit()

    collector = MagicMock()
    collector.get_all_holdings.return_value = None
    collector.manual_login_required = True
    collector.account_locked = False
    collector.last_error = "EasyEquities manual sign-in required"

    synced, raw = sync_portfolio_from_easyequities(db_session, portfolio.id, collector)

    assert synced is None and raw == []
    note = db_session.query(Notification).filter_by(
        title="EasyEquities sign-in required"
    ).first()
    assert note is not None
    assert "ee_manual_login.py" in note.message


def test_sync_no_notification_on_plain_failure(db_session):
    portfolio = Portfolio(name="Test Portfolio")
    db_session.add(portfolio)
    db_session.commit()

    collector = MagicMock()
    collector.get_all_holdings.return_value = None
    collector.manual_login_required = False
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
