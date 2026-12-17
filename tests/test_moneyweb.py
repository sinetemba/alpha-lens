"""Regression tests for Moneyweb login / SENS parsing."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import requests

from app.collectors.moneyweb import MoneywebCollector


def _session_with_login_cookie():
    """Session whose wp-login POST returns a 302 + logged-in cookie."""
    session = requests.Session()
    session.cookies.set("wordpress_logged_in_abc", "user|123")
    session.post = MagicMock(return_value=SimpleNamespace(
        status_code=302, text="", headers={}))
    session.get = MagicMock(return_value=SimpleNamespace(
        status_code=200, text=""))
    return session


def test_login_accepts_wordpress_cookie(monkeypatch):
    """The auth-cookie check must read Cookie.name, not iterate the jar."""
    session = _session_with_login_cookie()
    collector = MoneywebCollector()
    monkeypatch.setattr(collector, "_get_session", lambda: session)
    monkeypatch.setattr(collector, "enabled", True)

    assert collector._login() is True
    assert collector._authenticated is True


_SENS_PAGE = """
<div class="sens-row"><div class="sens-row-date"><time datetime="2026-09-30T15:10:00+02:00">30.09.26</time></div>
<div class="sens-row-content"><a href="https://www.moneyweb.co.za/mny_sens/npn-update/">
<strong>NASPERS LIMITED</strong> – Trading update</a></div></div>
"""


def _session_get(html):
    session = requests.Session()
    session.get = MagicMock(return_value=SimpleNamespace(
        status_code=200, text=html, raise_for_status=lambda: None))
    return session


def test_company_sens_empty_page_is_a_failure(monkeypatch):
    """A 200 page with zero sens-rows means the markup changed - it must
    surface as a failure, not 'healthy, no announcements' forever."""
    collector = MoneywebCollector(max_retries=1)
    monkeypatch.setattr(collector, "_get_session",
                        lambda: _session_get("<html><body>redesign</body></html>"))

    assert collector.get_company_sens("NPN") is None


def test_company_sens_parses_rows(monkeypatch):
    collector = MoneywebCollector(max_retries=1)
    monkeypatch.setattr(collector, "_get_session",
                        lambda: _session_get(_SENS_PAGE))

    rows = collector.get_company_sens("NPN")
    assert [r["symbol"] for r in rows] == ["NPN"]
    assert rows[0]["headline"] == "Trading update"


def test_login_rejects_missing_cookie(monkeypatch):
    """A 302 without the logged-in cookie is a failed login, not success."""
    session = requests.Session()
    session.cookies.set("wordpress_test_cookie", "WP+Cookie+check")
    session.post = MagicMock(return_value=SimpleNamespace(
        status_code=302, text="", headers={}))
    session.get = MagicMock(return_value=SimpleNamespace(
        status_code=200, text=""))
    collector = MoneywebCollector()
    monkeypatch.setattr(collector, "_get_session", lambda: session)
    monkeypatch.setattr(collector, "enabled", True)

    assert collector._login() is False
    assert "no auth cookie" in collector.last_error
