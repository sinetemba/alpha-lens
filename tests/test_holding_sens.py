"""SENS announcements for held shares: parsing, storing, alerting, status."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.collectors.moneyweb import parse_sens_rows
from app.models.base import utcnow_naive
from app.models.notification import Notification
from app.models.sens_announcement import SensAnnouncement
from app.services import holding_sens
from app.services.holding_sens import holding_statuses, is_corporate_action, refresh_holding_announcements

# Trimmed copy of Moneyweb's company page for SGP (2026-11-22).
_COMPANY_PAGE = """
<div class="sens-row"><div class="sens-row-date"><time datetime="2026-09-30T15:10:00+02:00">30.09.26</time></div>
<div class="sens-row-content"><a href="https://www.moneyweb.co.za/mny_sens/sail-quarterly-suspension-update-8/">
<strong>SAIL MINING GROUP LIMITED</strong> – Quarterly suspension update</a></div></div>
<div class="sens-row"><div class="sens-row-date"><time datetime="2025-12-12T15:00:00+02:00">12.12.25</time></div>
<div class="sens-row-content"><a href="https://www.moneyweb.co.za/mny_sens/sail-proposed-repurchase-offer-and-delisting/">
<strong>SAIL MINING GROUP LIMITED</strong> – Proposed Repurchase Offer and Delisting of Sail</a></div></div>
"""


def _row(url, headline, days_ago, symbol="SGP"):
    return {"source_url": url, "headline": headline, "name": "SAIL MINING GROUP LIMITED",
            "symbol": symbol, "published_at": datetime.now(timezone.utc) - timedelta(days=days_ago)}


def _collector(pages):
    calls = []
    def get_company_sens(symbol):
        calls.append(symbol)
        return pages.get(symbol)
    return SimpleNamespace(get_company_sens=get_company_sens, calls=calls)


def test_company_page_rows_get_the_page_symbol():
    rows = parse_sens_rows(_COMPANY_PAGE, default_symbol="SGP")
    assert [r["symbol"] for r in rows] == ["SGP", "SGP"]
    assert rows[0]["headline"] == "Quarterly suspension update"
    assert rows[1]["published_at"] == datetime(2025, 12, 12, 15, tzinfo=timezone(timedelta(hours=2)))


def test_corporate_action_phrases():
    assert is_corporate_action("Proposed Repurchase Offer and Delisting of Sail")
    assert is_corporate_action("Distribution of circular and notice of general meeting")
    assert not is_corporate_action("Notice of general meeting")  # routine on its own
    assert not is_corporate_action("Quarterly suspension update")
    assert not is_corporate_action("Dealings in securities by a director")


def test_first_fetch_backfills_history_but_alerts_only_recent(db_session):
    pages = {"SGP": [
        _row("u/old-offer", "Proposed Repurchase Offer and Delisting of Sail", 340),
        _row("u/new", "Quarterly suspension update", 1),
    ]}
    assert refresh_holding_announcements(db_session, _collector(pages), symbols=["SGP"], spacing=0) == 2
    assert db_session.query(SensAnnouncement).count() == 2
    notes = db_session.query(Notification).order_by(Notification.id).all()
    # The 340-day-old update isn't alerted as new - but the offer is still
    # open (<365d), so it is caught up once, flagged as such.
    assert [n.title for n in notes] == [
        "SENS SGP: Quarterly suspension update",
        "Action may be needed - SGP: Proposed Repurchase Offer and Delisting of Sail",
    ]
    assert notes[1].message.startswith("Still open")
    assert all(n.type == "sens" for n in notes)
    # ...and only once.
    refresh_holding_announcements(db_session, _collector(pages), symbols=["SGP"], spacing=0)
    assert db_session.query(Notification).count() == 2


def test_later_runs_alert_every_new_announcement_and_flag_actions(db_session):
    first = {"SGP": [_row("u/a", "Quarterly suspension update", 60)]}
    refresh_holding_announcements(db_session, _collector(first), symbols=["SGP"], spacing=0)
    later = {"SGP": [_row("u/a", "Quarterly suspension update", 60),
                     _row("u/b", "Revised timetable for the repurchase offer and delisting", 10)]}
    assert refresh_holding_announcements(db_session, _collector(later), symbols=["SGP"], spacing=0) == 1
    note = db_session.query(Notification).one()
    assert note.title.startswith("Action may be needed - SGP:")
    assert "u/b" in note.message


def test_all_fetches_failing_is_none_and_recorded(db_session):
    from app.services.source_health import source_statuses
    assert refresh_holding_announcements(db_session, _collector({}), symbols=["SGP", "ISO"], spacing=0) is None
    status = next(s for s in source_statuses(db_session) if s.key == "moneyweb_company_sens")
    assert not status.ok and "2/2" in status.last_detail


def _store(db, symbol, headline, days_ago, url):
    db.add(SensAnnouncement(symbol=symbol, headline=headline, source_url=url,
                            published_at=utcnow_naive() - timedelta(days=days_ago)))
    db.commit()


def test_status_suspended_with_pending_corporate_action(db_session):
    _store(db_session, "SGP", "Proposed Repurchase Offer and Delisting of Sail", 345, "u/1")
    _store(db_session, "SGP", "Quarterly suspension update", 53, "u/2")
    _store(db_session, "SGP", "Changes to the board of directors", 61, "u/3")
    status = holding_statuses(db_session, ["SGP"])["SGP"]
    assert status.suspended
    assert status.suspension.headline == "Quarterly suspension update"
    assert status.corporate_action.headline.startswith("Proposed Repurchase Offer")
    assert status.latest.headline == "Quarterly suspension update"


def test_mine_operations_and_suspensive_conditions_are_not_trading_suspensions(db_session):
    _store(db_session, "WEZ", "Operational update: temporary suspension of operations at Bakubung Platinum Mine", 5, "u/w")
    _store(db_session, "ENX", "Fulfillment of the suspensive conditions and revised salient dates", 5, "u/e")
    statuses = holding_statuses(db_session, ["WEZ", "ENX"])
    assert not statuses["WEZ"].suspended and not statuses["ENX"].suspended


def test_routine_agms_are_not_corporate_actions():
    assert not is_corporate_action("Results of Annual General Meeting and Salient Dividend Dates")
    assert not is_corporate_action("Notice of Annual General Meeting 2026")
    assert is_corporate_action("Distribution of circular and notice of general meeting")


def test_a_later_results_announcement_concludes_the_action(db_session):
    """RMH: 'Odd-lot Offer Price' (27 Oct) is closed by 'Results of the Odd-lot Offer' (16 Nov)."""
    _store(db_session, "RMH", "Odd-lot Offer Price and Dividends Tax", 26, "u/r1")
    _store(db_session, "RMH", "Results of the Odd-lot Offer", 6, "u/r2")
    _store(db_session, "APF", "Distribution of circular and notice of general meeting", 9, "u/p1")
    statuses = holding_statuses(db_session, ["RMH", "APF"])
    assert statuses["RMH"].corporate_action is None
    assert statuses["APF"].corporate_action.headline.startswith("Distribution of circular")


def test_a_lifted_suspension_ends_and_an_unpriced_old_one_persists(db_session):
    _store(db_session, "AAA", "Quarterly suspension update", 90, "u/a1")
    _store(db_session, "AAA", "Lifting of suspension of trading", 10, "u/a2")
    _store(db_session, "BBB", "Quarterly suspension update", 400, "u/b1")
    statuses = holding_statuses(db_session, ["AAA", "BBB", "CCC"])
    assert not statuses["AAA"].suspended
    # A 400d-old suspension with NO price since is still in force (the KBO
    # case) - see test_an_old_suspension_followed_by_prices_has_ended for
    # the resumed variant.
    assert statuses["BBB"].suspended
    assert "CCC" not in statuses


def test_held_symbols_skip_pseudo_symbols(db_session, monkeypatch):
    monkeypatch.setattr("app.services.penny_scan.held_jse_symbols", lambda db: {"SGP", "^J203.JO", "AV_GOLD", "ISO"})
    assert holding_sens.held_sens_symbols(db_session) == ["ISO", "SGP"]


# --- headline repair, key facts, multiple open actions --------------------

def test_truncated_bond_notice_title_is_rebuilt_from_the_url():
    html = """<div class="sens-row"><time datetime="2026-11-20T14:00:00+02:00"></time>
    <a href="https://www.moneyweb.co.za/mny_sens/interest-payment-notification-727/">
    <strong>Interest payment notificatio</strong> – st payment notification</a></div>"""
    row = parse_sens_rows(html, default_symbol="APF")[0]
    assert row["headline"] == "Interest payment notification" and row["name"] is None


# Salient-dates table as it appears in APF's 13 Nov 2026 circular announcement.
_APF_CIRCULAR = """JSE Share code: APF
DISTRIBUTION OF CIRCULAR AND NOTICE OF GENERAL MEETING
notice is hereby given that the General Meeting will be held in person at 10:00 on Monday, 14 December 2026
Record date to determine which Shareholders are entitled                    Friday, 6 November
to receive the Circular
Last day to trade Shares in order to be eligible to vote at                Tuesday, 1 December
the General Meeting
Record date to be eligible to attend, participate and vote                   Friday, 4 December
at the General Meeting
For administrative purposes only, Forms of Proxy (grey)                     Friday, 11 December
General Meeting of Shareholders to be held in person at                     Monday, 14 December
Results of the General Meeting to be published on SENS                      Monday, 14 December
"""


def test_salient_dates_are_extracted_and_the_circular_record_date_skipped():
    from app.services.sens_facts import extract_facts
    facts = extract_facts(_APF_CIRCULAR)
    assert facts[:3] == ["General meeting Mon 14 Dec 2026 10:00", "Last day to trade Tue 1 Dec",
                         "Record date Fri 4 Dec"]     # not Fri 6 Nov (to receive the circular)


def test_prices_and_undertakings_are_extracted():
    from app.services.sens_facts import extract_facts
    assert "Consideration R630m" in extract_facts(
        "for an aggregate purchase consideration of R 630 000 000 (exclusive of VAT)")
    assert "Offer price 7.2c per share" in extract_facts(
        "Cash consideration of 7.2 South African cents per Offer Share, representing a premium")
    assert "Irrevocable support 50.7%" in extract_facts(
        "has received an irrevocable undertaking to vote in favour of the Shareholders Resolution "
        "from a Shareholder holding 1,036,747,462 Accelerate shares, representing 50.7% of the shares")


def test_two_circulars_on_one_day_are_both_open(db_session):
    """APF: Fourways Mall vote (14 Dec) and Cedar Square sale (15 Dec)."""
    from app.services.holding_sens import pending_actions
    _store(db_session, "APF", "Distribution of circular and notice of general meeting", 9, "u/c1")
    _store(db_session, "APF", "Posting of circular regarding Cedar Square disposal", 9, "u/c2")
    status = holding_statuses(db_session, ["APF"])["APF"]
    assert {a.source_url for a in pending_actions(status, utcnow_naive())} == {"u/c1", "u/c2"}


def test_a_figureless_update_borrows_only_prices_from_the_launch(db_session):
    """SGP's Jan update has no figures; the Dec launch's 7.2c is borrowed but
    its withdrawn timetable is not."""
    from app.services.holding_sens import ensure_facts
    _store(db_session, "SGP", "Proposed Repurchase Offer and Delisting of Sail", 345, "u/launch")
    _store(db_session, "SGP", "Update regarding the proposed repurchase offer and delisting of Sail", 296, "u/update")
    status = holding_statuses(db_session, ["SGP"])["SGP"]
    texts = {"u/update": "As certain regulatory approvals remain outstanding, the timetable will have to be revised.",
             "u/launch": "7.2 South African cents per Offer Share. Last day to trade Tuesday, 17 February"}
    collector = SimpleNamespace(get_announcement_text=lambda url: texts[url])
    facts = ensure_facts(db_session, collector, status.corporate_action, status)
    assert facts.startswith("Offer price 7.2c per share (per ")
    assert "Last day to trade" not in facts


# --- a suspension stays in force until prices resume -----------------------

def _bar(db, symbol, days_ago):
    from app.models.stock import Stock, StockPrice
    stock = db.query(Stock).filter_by(symbol=symbol).first()
    if stock is None:
        stock = Stock(symbol=symbol, name=symbol)
        db.add(stock)
        db.flush()
    db.add(StockPrice(stock_id=stock.id, symbol=symbol, close_price=1.0,
                      timestamp=utcnow_naive() - timedelta(days=days_ago)))
    db.commit()


def test_an_old_suspension_with_no_price_since_is_still_in_force(db_session):
    """KBO: 'Suspension of listing' 2025-08-13, last price 2025-08-08 - it
    aged past SUSPENSION_FRESH and showed 'Sell - no prices'."""
    _bar(db_session, "KBO", 470)
    _store(db_session, "KBO", "General – Suspension of listing", 465, "u/k1")
    _store(db_session, "KBO", "Shareholder Update and Resignation of Director", 10, "u/k2")
    assert holding_statuses(db_session, ["KBO"])["KBO"].suspended


def test_an_old_suspension_followed_by_prices_has_ended(db_session):
    """Trading resumed (prices after the notice) - no longer suspended,
    even without a 'lifting of suspension' announcement."""
    _store(db_session, "OLD", "Suspension of trading", 400, "u/o1")
    _store(db_session, "OLD", "Trading statement", 30, "u/o2")
    _bar(db_session, "OLD", 3)
    assert not holding_statuses(db_session, ["OLD"])["OLD"].suspended


def test_undated_legacy_rows_are_filled_in_and_dont_block_new_ones(db_session):
    """183 rows stored undated by an early parser (2026-11-21/22) fell outside
    the dated dedup prefetch, were re-inserted every run, hit the unique
    index and rolled back the whole batch - no SENS was stored for 3.5
    weeks. Now they're filled in silently and new rows still land."""
    db_session.add(SensAnnouncement(
        symbol="WEZ", name=None, headline="(SENS)", published_at=None,
        source_url="u/dealing-4",
    ))
    db_session.add(SensAnnouncement(  # history so the new row isn't a backfill
        symbol="WEZ", name="WESIZWE", headline="Older", source_url="u/older",
        published_at=utcnow_naive() - timedelta(days=60),
    ))
    db_session.commit()
    pages = {"WEZ": [
        _row("u/dealing-4", "Dealing in securities by an associate of a director", 30, "WEZ"),
        _row("u/new", "Trading statement", 1, "WEZ"),
    ]}
    assert refresh_holding_announcements(db_session, _collector(pages), symbols=["WEZ"], spacing=0) == 1
    legacy = db_session.query(SensAnnouncement).filter_by(source_url="u/dealing-4").one()
    assert legacy.published_at is not None
    assert legacy.headline == "Dealing in securities by an associate of a director"
    titles = [n.title for n in db_session.query(Notification).all()]
    assert titles == ["SENS WEZ: Trading statement"]  # the filled-in row isn't alerted


def test_url_stored_under_another_symbol_is_not_reinserted(db_session):
    """source_url is globally unique - a row stored for a share no longer
    held must not make the batch fail."""
    db_session.add(SensAnnouncement(
        symbol="OLD", headline="Joint announcement", source_url="u/joint",
        published_at=utcnow_naive() - timedelta(days=5),
    ))
    db_session.commit()
    pages = {"SGP": [_row("u/joint", "Joint announcement", 5), _row("u/own", "Quarterly suspension update", 1)]}
    assert refresh_holding_announcements(db_session, _collector(pages), symbols=["SGP"], spacing=0) == 1
    assert db_session.query(SensAnnouncement).filter_by(source_url="u/own").count() == 1
