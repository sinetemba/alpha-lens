"""Parsers for EasyEquities' redesigned pages (2026-12-18) - synthetic
copies of the new markup, no real account data."""
from app.collectors.easyequities import EasyEquitiesCollector
from app.collectors.easyequities_pages import parse_accounts, parse_holding_shares, parse_holdings

_OVERVIEW = """
<h2>My investments</h2>
<button class="ep-account-tile" data-id="111" data-tradingcurrencyid="2">
  <span class="ep-account-tile__head"><span class="ep-account-tile__name">EasyEquities ZAR</span></span>
  <span class="ep-account-tile__funds"><span>Funds to invest</span><span>R10.00</span></span>
</button>
<button class="ep-account-tile" data-id="222" data-tradingcurrencyid="3">
  <span class="ep-account-tile__name">TFSA</span>
</button>
<button class="ep-account-tile" data-id="111" data-tradingcurrencyid="2">
  <span class="ep-account-tile__name">EasyEquities ZAR</span>
</button>
"""

_HOLDINGS = """
<table><tbody class="ep-ao-hold__item">
 <tr class="ep-ao-hold__row">
  <th class="ep-ao-hold__name"><img src="https://resources.easyequities.co.za/logos/EQU.ZA.ABC.png"/>
   <span class="ep-ao-hold__title">Abc Limited (ABC)</span><span class="ep-ao-hold__meta">ABC · Share</span></th>
  <td class="ep-ao-hold__value"><span>R1 000.00</span></td>
  <td class="ep-ao-hold__value"><span>R1 250.50</span></td>
  <td class="ep-ao-hold__value"><span>R12.51</span></td>
  <td><a href="/Sell/Confirm?ContractCode=EQU.ZA.ABC">Sell</a></td>
 </tr>
 <tr class="ep-ao-hold__detail"><td><div data-ep-ao-detail-url="/AccountOverview/GetInstrumentDetailAction/?IsinCode=ZAE000000001"></div></td></tr>
</tbody>
<tbody class="ep-ao-hold__item">
 <tr class="ep-ao-hold__row">
  <th><img src="https://resources.easyequities.co.za/logos/EQU.ZA.SUSP.png"/><span class="ep-ao-hold__title">Suspended Co (SUSP)</span></th>
  <td class="ep-ao-hold__value">R50.00</td><td class="ep-ao-hold__value">R0.00</td><td class="ep-ao-hold__value">R0.00</td>
 </tr>
</tbody></table>
"""

_DETAIL = """
<dl class="ep-ao-stats">
 <div><dt>Shares</dt><dd class="ep-num">1 121</dd></div>
 <div><dt>Fractional share rights (FSRs)</dt><dd class="ep-num">0.2551</dd></div>
 <div><dt>Average purchase price</dt><dd><span>R42.88</span></dd></div>
</dl>
"""


def test_parse_accounts_new_tiles_dedups():
    accounts = parse_accounts(_OVERVIEW)
    assert [(a.id, a.name, a.trading_currency_id) for a in accounts] == [
        ("111", "EasyEquities ZAR", "2"), ("222", "TFSA", "3"),
    ]


def test_parse_holdings_new_rows():
    rows = parse_holdings(_HOLDINGS)
    assert len(rows) == 2
    first = rows[0]
    assert first["contract_code"] == "EQU.ZA.ABC"
    assert first["purchase_value"] == "R1 000.00"
    assert first["current_value"] == "R1 250.50"
    assert first["current_price"] == "R12.51"
    assert first["isin"] == "ZAE000000001"
    # No Sell link (suspended) -> contract code from the logo file name.
    assert rows[1]["contract_code"] == "EQU.ZA.SUSP"
    assert rows[1]["view_url"] == ""


def test_parse_holding_shares_adds_fsrs():
    assert parse_holding_shares(_DETAIL) == "1121.2551"
    assert parse_holding_shares("<dl></dl>") is None


def test_parsed_rows_feed_parse_holding():
    row = dict(parse_holdings(_HOLDINGS)[0], shares="1121.2551")
    parsed = EasyEquitiesCollector._parse_holding(row)
    assert parsed["symbol"] == "ABC"
    assert parsed["shares"] == 1121.2551
    assert parsed["current_value"] == 1250.50
    assert parsed["currency"] == "ZAR"


def test_funds_to_invest_ignores_interest_on_free_cash():
    """The valuations payload lists 'Total Interest on Free Cash' before the
    real 'Your Funds to Invest' line - first-match returned the interest."""
    data = {
        "NetInterestOnCashItems": [{"Label": "Total Interest on Free Cash", "Value": "R74.02"}],
        "FundSummaryItems": [
            {"Label": "Your Funds to Invest", "Value": "R671.82"},
            {"Label": "Withdrawable Funds", "Value": "R671.82"},
        ],
    }
    assert EasyEquitiesCollector._extract_funds_to_invest(data) == 671.82
