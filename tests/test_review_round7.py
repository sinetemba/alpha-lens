"""Review round 7 (2026-12-18): EE column/value guards, sign-in lifetime
tracking, SENS announcement-page meta for the undated-row repair."""
from datetime import datetime, timedelta, timezone

import pytest

from app.collectors import ee_session
from app.collectors.easyequities import EasyEquitiesCollector
from app.collectors.easyequities_pages import HoldingsLayoutError, parse_holdings
from app.collectors.moneyweb import parse_announcement_meta


# ------------------------------------------------- column guard (#4)

def _table(headers, cells):
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = "".join(f'<td class="ep-ao-hold__value">{c}</td>' for c in cells)
    return f"""<table><thead><tr>{head}</tr></thead><tbody class="ep-ao-hold__item">
    <tr class="ep-ao-hold__row"><th><span class="ep-ao-hold__title">Abc (ABC)</span></th>{body}
    <td><a href="/Sell/Confirm?ContractCode=EQU.ZA.ABC">Sell</a></td></tr></tbody></table>"""


_HEADERS = ["Holding", "Purchase value", "Current value", "Current price", "Profit and loss", "Actions"]


def test_columns_are_read_by_header_not_position():
    reordered = ["Holding", "Current value", "Purchase value", "Current price", "Profit and loss", "Actions"]
    row = parse_holdings(_table(reordered, ["R1 250.00", "R1 000.00", "R12.50"]))[0]
    assert row["purchase_value"] == "R1 000.00"
    assert row["current_value"] == "R1 250.00"


def test_renamed_column_fails_loudly():
    renamed = ["Holding", "Cost", "Current value", "Current price", "Profit and loss", "Actions"]
    with pytest.raises(HoldingsLayoutError):
        parse_holdings(_table(renamed, ["R1 000.00", "R1 250.00", "R12.50"]))


def test_normal_header_order_parses():
    row = parse_holdings(_table(_HEADERS, ["R1 000.00", "R1 250.00", "R12.50"]))[0]
    assert (row["purchase_value"], row["current_value"], row["current_price"]) == (
        "R1 000.00", "R1 250.00", "R12.50")


# ------------------------------------------------- value guard (#4)

def _h(shares, value, price):
    return {"contract_code": "EQU.ZA.ABC", "shares": shares, "current_value": value, "current_price": price}


def test_value_matching_shares_times_price_passes():
    c = EasyEquitiesCollector()
    c._check_holding_consistent(_h("121.2551", "R5 190.93", "R42.81"))
    c._check_holding_consistent(_h("1221.996", "R24.44", "R0.02"))   # penny rounding
    c._check_holding_consistent(_h("10", "R0.00", "R0.00"))          # suspended


def test_swapped_value_column_is_refused():
    """Purchase value read as current value (ORN: cost R3,367.86, worth
    R1,827.22 = 462.587 x R3.95)."""
    with pytest.raises(RuntimeError, match="misread"):
        EasyEquitiesCollector()._check_holding_consistent(_h("462.587", "R3 367.86", "R3.95"))
    EasyEquitiesCollector()._check_holding_consistent(_h("462.587", "R1 827.22", "R3.95"))
    with pytest.raises(RuntimeError, match="zero price"):
        EasyEquitiesCollector()._check_holding_consistent(_h("10", "R50.00", "R0.00"))


# ------------------------------------------------- sign-in lifetime (#5)

@pytest.fixture
def meta_file(tmp_path, monkeypatch):
    path = tmp_path / "ee_session_meta.json"
    monkeypatch.setattr(ee_session, "SESSION_META_FILE", path)
    return path


def test_lifetime_is_recorded_once_per_sign_in(meta_file):
    t0 = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
    ee_session.record_signed_in(now=t0)
    ee_session.record_ok(renewed=True, now=t0 + timedelta(hours=30))
    lifetime = ee_session.record_expired(now=t0 + timedelta(hours=31))
    assert lifetime == timedelta(hours=30)
    assert ee_session.record_expired(now=t0 + timedelta(hours=40)) is None  # already noted
    assert ee_session.lifetime_summary() == "30.0 h"
    meta = ee_session.read_session_meta()
    assert meta["last_renewed_at"] == (t0 + timedelta(hours=30)).isoformat()

    # A new sign-in restarts the clock but keeps the history.
    ee_session.record_signed_in(now=t0 + timedelta(days=2))
    meta = ee_session.read_session_meta()
    assert "expired_at" not in meta and meta["lifetimes_hours"] == [30.0]


def test_unreadable_meta_is_empty_not_an_error(meta_file):
    meta_file.write_text("{not json")
    assert ee_session.read_session_meta() == {}
    assert ee_session.lifetime_summary() is None


def test_format_duration():
    assert ee_session.format_duration(timedelta(minutes=20)) == "20 min"
    assert ee_session.format_duration(timedelta(hours=5)) == "5.0 h"
    assert ee_session.format_duration(timedelta(days=3)) == "3.0 days"


# ------------------------------------------------- SENS page meta (#6)

def test_announcement_meta_from_page():
    html = """<head>
    <meta property="og:title" content="WESIZWE PLATINUM LIMITED – Dealing in securities by an associate of a director - Sens"/>
    <meta property="article:published_time" content="2023-11-17T16:45:00+02:00"/></head>"""
    meta = parse_announcement_meta(html)
    assert meta["published_at"] == datetime(2023, 11, 17, 16, 45, tzinfo=timezone(timedelta(hours=2)))
    assert meta["name"] == "WESIZWE PLATINUM LIMITED"
    assert meta["headline"] == "Dealing in securities by an associate of a director"


def test_announcement_meta_without_date_is_none():
    assert parse_announcement_meta('<meta property="og:title" content="X - Sens"/>') is None


def test_sign_in_predating_tracking_starts_at_first_success(meta_file):
    t0 = datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc)
    ee_session.record_ok(renewed=True, now=t0)
    ee_session.record_ok(renewed=False, now=t0 + timedelta(hours=2))
    assert ee_session.read_session_meta()["signed_in_at"] == t0.isoformat()
