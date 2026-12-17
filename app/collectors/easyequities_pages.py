"""Parsers for EasyEquities' redesigned platform pages (seen 2026-12-18).

`easy-equities-client` 0.x scrapes the old markup: AccountOverview's
`#trust-account-types` divs, the holdings view's `.holding-inner-container`
rows and a per-holding page with "#Shares"/"#FSR" text. EasyEquities
redesigned all three - the library's `accounts.list()` now fails an
`assert "My Investments"` (the page says "My investments") and, past that,
finds zero accounts and zero holdings. These parse the new markup and return
the library's shapes (`Account`, `Holding` dicts) so the rest of the
collector is unchanged:

- accounts: `button.ep-account-tile[data-id][data-tradingcurrencyid]`, name
  in `.ep-account-tile__name`
- holdings: `tbody.ep-ao-hold__item` > `tr.ep-ao-hold__row`; title
  `.ep-ao-hold__title`, then three `td.ep-ao-hold__value` cells (purchase
  value, current value, current price); contract code from the Sell/Buy
  link `?ContractCode=` (logo file name as fallback); share-detail URL from
  `[data-ep-ao-detail-url]`
- holding detail: `<dl class="ep-ao-stats">` rows - "Shares" (whole) +
  "Fractional share rights (FSRs)"
"""
import re
from typing import List, Optional

from bs4 import BeautifulSoup

from easy_equities_client.accounts.types import Account

_CONTRACT_RE = re.compile(r"ContractCode=([A-Za-z0-9._\-]+)")
_LOGO_RE = re.compile(r"/logos/([A-Za-z0-9._\-]+?)\.(?:png|jpe?g|webp|svg)", re.I)
_ISIN_RE = re.compile(r"IsinCode=([A-Za-z0-9]+)")


def _text(tag) -> str:
    return " ".join(tag.get_text(" ", strip=True).split()) if tag else ""


def parse_accounts(page: str) -> List[Account]:
    """Trust accounts from the redesigned AccountOverview page."""
    soup = BeautifulSoup(page, "html.parser")
    accounts, seen = [], set()
    for tile in soup.select("[data-id][data-tradingcurrencyid]"):
        account_id = (tile.get("data-id") or "").strip()
        currency_id = (tile.get("data-tradingcurrencyid") or "").strip()
        if not account_id or not currency_id or account_id in seen:
            continue
        name_tag = tile.select_one(".ep-account-tile__name")
        name = _text(name_tag) if name_tag else _text(tile)
        if not name:
            continue
        seen.add(account_id)
        accounts.append(Account(name=name, trading_currency_id=currency_id, id=account_id))
    return accounts


# Holdings-table columns we read, by header text. Positions alone would let
# a reordered/renamed column (say, purchase and current value swapped)
# silently store wrong amounts - the 2026-12-18 redesign was only caught
# because it broke everything at once.
_HOLDING_COLUMNS = {
    "purchase_value": "purchase value",
    "current_value": "current value",
    "current_price": "current price",
}


class HoldingsLayoutError(ValueError):
    """The holdings table no longer has the columns we read."""


def _column_indexes(soup) -> Optional[dict]:
    """{field: cell index} from the table header, or None without a header.

    Raises HoldingsLayoutError when a header exists but lacks a column.
    """
    thead = soup.find("thead")
    if thead is None:
        return None
    headers = [_text(th).lower() for th in thead.find_all(["th", "td"])]
    indexes = {}
    for field, label in _HOLDING_COLUMNS.items():
        matches = [i for i, h in enumerate(headers) if h == label]
        if len(matches) != 1:
            raise HoldingsLayoutError(
                f"EasyEquities holdings table: expected one '{label}' column, "
                f"got headers {headers} - layout changed?"
            )
        indexes[field] = matches[0]
    return indexes


def parse_holdings(page: str) -> List[dict]:
    """Holdings rows from the redesigned GetHoldingsView page.

    Returns library-shaped `Holding` dicts with string amounts; `shares` is
    filled in later from the detail page (`view_url`). Amount cells are
    located by the table's header text when there is one (the live page
    always has it); otherwise by position among `td.ep-ao-hold__value`.
    """
    soup = BeautifulSoup(page, "html.parser")
    indexes = _column_indexes(soup)
    holdings = []
    for row in soup.select("tr.ep-ao-hold__row"):
        title = _text(row.select_one(".ep-ao-hold__title"))
        if indexes is not None:
            cells = row.find_all(["th", "td"], recursive=False)
            if max(indexes.values()) >= len(cells):
                raise HoldingsLayoutError(
                    f"EasyEquities holdings row for '{title}' has {len(cells)} cells, "
                    "fewer than the header - layout changed?"
                )
            values = [_text(cells[indexes[f]]) for f in ("purchase_value", "current_value", "current_price")]
        else:
            values = [_text(cell) for cell in row.select("td.ep-ao-hold__value")]
        if not title or len(values) < 3:
            continue
        contract = ""
        for link in row.select("a[href]"):
            match = _CONTRACT_RE.search(link["href"])
            if match:
                contract = match.group(1)
                break
        img = row.select_one("img")
        img_src = img.get("src", "") if img else ""
        if not contract and img_src:
            match = _LOGO_RE.search(img_src)
            contract = match.group(1) if match else ""
        detail = None
        item = row.find_parent("tbody")
        if item is not None:
            detail = item.select_one("[data-ep-ao-detail-url]")
        view_url = detail.get("data-ep-ao-detail-url", "") if detail else ""
        isin_match = _ISIN_RE.search(view_url)
        holdings.append({
            "name": title,
            "contract_code": contract,
            "purchase_value": values[0],
            "current_value": values[1],
            "current_price": values[2],
            "img": img_src,
            "view_url": view_url,
            "isin": isin_match.group(1) if isin_match else "",
        })
    return holdings


def _stat(soup, label: str) -> Optional[str]:
    label = label.lower()
    for dt in soup.find_all("dt"):
        if _text(dt).lower().startswith(label):
            dd = dt.find_next_sibling("dd")
            return _text(dd) if dd else None
    return None


def parse_holding_shares(page: str) -> Optional[str]:
    """Whole shares + FSRs from a holding's detail fragment, as a string.

    "121" + "0.2551" -> "121.2551". None when the page has no Shares row.
    """
    soup = BeautifulSoup(page, "html.parser")
    whole = _stat(soup, "Shares")
    if whole is None:
        return None
    whole = whole.replace(",", "").replace(" ", "").replace(" ", "")
    fsr = (_stat(soup, "Fractional share rights") or "0").replace(",", "").replace(" ", "")
    try:
        return f"{float(whole or 0) + float(fsr or 0):.6f}".rstrip("0").rstrip(".")
    except ValueError:
        return None
