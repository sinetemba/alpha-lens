"""Review round 6 (2026-12-18): EE share-count reuse + silent session
renewal, stale EasyEquities prices, net-worth chart carry-forward."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from app.collectors.easyequities import EasyEquitiesCollector
from app.dashboard.portfolio import _ee_sync_due, _net_worth_series
from app.services.portfolio_valuation import stale_ee_priced
from app.services.price_queries import PriceSnapshot


# ------------------------------------------------- share-count reuse (#1)

def _collector(known):
    c = EasyEquitiesCollector()
    c.known_positions = known
    return c


def _row(purchase, value, price, code="EQU.ZA.ABC"):
    return {"contract_code": code, "purchase_value": purchase,
            "current_value": value, "current_price": price}


def test_unchanged_position_reuses_stored_shares():
    c = _collector({("ZAR", "ABC"): (121.2551, 5200.00)})
    assert c._reusable_shares("EasyEquities ZAR", _row("R5 200.00", "R5 190.93", "R42.81")) == 121.2551


def test_any_trade_changes_purchase_value_and_forces_a_read():
    c = _collector({("ZAR", "ABC"): (121.2551, 5200.00)})
    assert c._reusable_shares("EasyEquities ZAR", _row("R5 300.00", "R5 290.93", "R42.81")) is None


def test_consolidation_keeps_cost_but_is_caught_by_implied_shares():
    """ORN 1:20: cost unchanged, shares /20 - must re-read, not reuse."""
    c = _collector({("ZAR", "ORN"): (9251.74, 3367.86)})
    row = _row("R3 367.86", "R1 827.22", "R3.95", "EQU.ZA.ORN")
    assert c._reusable_shares("EasyEquities ZAR", row) is None


def test_penny_price_rounding_tolerated_but_zero_price_is_read():
    c = _collector({("ZAR", "EEL"): (1221.996, 603.95)})
    # R0.02 rounds a real ~R0.0200; value/price = 1222 -> within tolerance.
    assert c._reusable_shares("EasyEquities ZAR", _row("R603.95", "R24.44", "R0.02", "EQU.ZA.EEL")) == 1221.996
    assert c._reusable_shares("EasyEquities ZAR", _row("R603.95", "R0.00", "R0.00", "EQU.ZA.EEL")) is None


def test_no_known_positions_or_unknown_account_reads():
    assert _collector({})._reusable_shares("EasyEquities ZAR", _row("R1.00", "R1.00", "R1.00")) is None
    c = _collector({("ZAR", "ABC"): (1.0, 1.0)})
    assert c._reusable_shares(None, _row("R1.00", "R1.00", "R1.00")) is None
    assert c._reusable_shares("TFSA", _row("R1.00", "R1.00", "R1.00")) is None


# ------------------------------------------------- silent renewal (#1b)

class _Resp:
    def __init__(self, url, text="", status=200):
        self.url, self.text, self.status_code = url, text, status


class _Session:
    def __init__(self, get_resp, post_resp=None):
        self.get_resp, self.post_resp, self.posts = get_resp, post_resp, []
        self.cookies = []

    def get(self, url, **kw):
        return self.get_resp

    def post(self, url, data=None, **kw):
        self.posts.append((url, data))
        return self.post_resp


def _client(session):
    return SimpleNamespace(session=session, _url=lambda path: "https://platform.easyequities.io" + path)


_FORM_POST = """<form method="post" action="https://platform.easyequities.io">
<input type="hidden" name="code" value="abc"/><input type="hidden" name="state" value="s"/></form>"""


def test_silent_renew_posts_the_oidc_form_back_to_the_platform(monkeypatch):
    monkeypatch.setattr(EasyEquitiesCollector, "_save_session_cookies", staticmethod(lambda c: None))
    session = _Session(
        _Resp("https://identity.openeasy.io/connect/authorize", _FORM_POST),
        _Resp("https://platform.easyequities.io/AccountOverview", "My investments"),
    )
    assert EasyEquitiesCollector()._silent_renew(_client(session)) is True
    assert session.posts == [("https://platform.easyequities.io", {"code": "abc", "state": "s"})]


def test_silent_renew_never_submits_a_login_form_or_foreign_action(monkeypatch):
    monkeypatch.setattr(EasyEquitiesCollector, "_save_session_cookies", staticmethod(lambda c: None))
    login = _Session(_Resp("https://identity.openeasy.io/Account/Login",
                           '<form id="loginForm" action="/Account/Login"><input name="Username"/></form>'))
    assert EasyEquitiesCollector()._silent_renew(_client(login)) is False
    assert login.posts == []
    foreign = _Session(_Resp("https://identity.openeasy.io/connect/authorize",
                             _FORM_POST.replace("https://platform.easyequities.io", "https://evil.example")))
    assert EasyEquitiesCollector()._silent_renew(_client(foreign)) is False
    assert foreign.posts == []


# ------------------------------------------------- stale EE prices (#2)

def _holding(symbol, price, account="ZAR"):
    return SimpleNamespace(symbol=symbol, current_price=price, account_type=account)


def _lookup(bars):
    return lambda db, symbols: {s: (bars[s], None) for s in symbols if s in bars}


def test_fresh_traded_close_beats_a_stale_ee_price():
    today = date(2026, 12, 18)
    bars = {
        "RNG": PriceSnapshot(close_price=2.11, timestamp=datetime(2026, 12, 17), volume=2400),
        "CTOP50": PriceSnapshot(close_price=42.81, timestamp=datetime(2026, 12, 17), volume=900),
        "EEL": PriceSnapshot(close_price=0.03, timestamp=datetime(2026, 12, 17), volume=0),  # no trade
        "OLD": PriceSnapshot(close_price=1.00, timestamp=datetime(2026, 12, 1), volume=50),   # not fresh
    }
    holdings = [_holding("RNG", 2.84), _holding("CTOP50", 42.81), _holding("EEL", 0.02),
                _holding("OLD", 2.00), _holding("AAPL", 100.0, account="USD")]
    stale = stale_ee_priced(None, holdings, price_lookup=_lookup(bars), today=today)
    assert [(h.symbol, ee, close) for h, ee, close in stale] == [("RNG", 2.84, 2.11)]


# ------------------------------------------------- chart + auto-sync (#3)

def _snap(total, crypto=None, bullion=None):
    return SimpleNamespace(total_value=total, crypto_value=crypto, bullion_value=bullion)


def test_net_worth_series_carries_forward_unmeasured_parts():
    rows = [_snap(100.0), _snap(110.0, 20.0, 5.0), _snap(120.0), _snap(130.0, 30.0, None)]
    assert _net_worth_series(rows) == [100.0, 135.0, 145.0, 165.0]


def test_page_auto_sync_only_when_last_sync_is_old():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    assert _ee_sync_due(None)
    assert not _ee_sync_due(now - timedelta(hours=1))
    assert _ee_sync_due(now - timedelta(hours=5))
