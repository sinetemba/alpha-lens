import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
import requests
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session
from app.config.settings import settings
from app.models.dividend import MoneywebDividendWatch
from loguru import logger


class AuthError(Exception):
    """Login rejected - credentials/account problem. Never retried."""


def sens_body_text(html: str) -> str:
    """The announcement text of a Moneyweb SENS page, without site chrome."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    start = min((i for i in (text.find("Share code"), text.find("Share Code"),
                             text.find("JSE Share code"), text.find("ISIN")) if i >= 0), default=0)
    end = text.find("Produced by the JSE SENS Department", start)
    return text[start:end if end > 0 else None]


def _headline_from_slug(url: Optional[str]) -> Optional[str]:
    """'.../mny_sens/interest-payment-notification-727/' -> 'Interest payment notification'."""
    if not url:
        return None
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    words = slug.split("-")
    while words and words[-1].isdigit():   # Moneyweb's de-dup suffix
        words.pop()
    text = " ".join(words).strip()
    return text[:1].upper() + text[1:] if text else None


def parse_announcement_meta(html: str) -> Optional[Dict[str, Any]]:
    """Publish time, company name and headline of one SENS announcement page.

    From `<meta property="article:published_time">` and og:title
    ("NAME – headline - Sens"). Used to repair rows stored undated by an
    early parser (2026-11-21/22). None when the page has no publish time.
    """
    soup = BeautifulSoup(html, "html.parser")
    published_tag = soup.find("meta", attrs={"property": "article:published_time"})
    try:
        published = datetime.fromisoformat(published_tag["content"]) if published_tag else None
    except (KeyError, ValueError):
        published = None
    if published is None:
        return None
    title_tag = soup.find("meta", attrs={"property": "og:title"})
    title = (title_tag.get("content") or "").strip() if title_tag else ""
    if title.endswith(" - Sens"):
        title = title[: -len(" - Sens")].strip()
    name, headline = None, title
    for sep in (" – ", " - "):
        if sep in title:
            name, headline = (part.strip() for part in title.split(sep, 1))
            break
    return {"published_at": published, "name": name, "headline": headline or None}


def parse_sens_rows(html: str, default_symbol: Optional[str] = None) -> List[Dict[str, Any]]:
    """Parse Moneyweb `div.sens-row` announcements (SENS page and company pages).

    Returns [{published_at, symbol, name, headline, source_url}]. Company
    pages carry no per-row ticker link - `default_symbol` fills it in.
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for row in soup.select("div.sens-row"):
        link_el = row.select_one('a[href*="mny_sens"]')
        if not link_el:
            continue
        time_el = row.select_one("time")
        published = None
        if time_el and time_el.get("datetime"):
            try:
                published = datetime.fromisoformat(time_el["datetime"])
            except ValueError:
                pass
        ticker_el = row.select_one('a[href*="click-a-company"]')
        strong = link_el.find("strong")
        name = strong.get_text(strip=True) if strong else None
        full_text = link_el.get_text(" ", strip=True)
        # Headline follows "NAME – headline"; when there is no
        # company prefix (ticker-less announcements) it is the title.
        headline = full_text
        if name and any(c.islower() for c in name):
            # Not a company name (those are upper-case): Moneyweb's markup for
            # bond/noteholder notices puts a TRUNCATED title in <strong> and a
            # mangled tail after it ("Interest payment notificatio – st payment
            # notification"). The URL slug carries the real title.
            # Either can be the truncated one (the slug is cut on long titles
            # too), so keep the longer.
            slug = _headline_from_slug(link_el.get("href")) or ""
            headline = slug if len(slug) > len(name) else name
            name = None
        elif name and full_text.startswith(name):
            headline = full_text[len(name):].lstrip(" -–").strip()
        if not headline:
            headline = full_text
            name = None
        rows.append({
            "published_at": published,
            "symbol": ticker_el.get_text(strip=True) if ticker_el else default_symbol,
            "name": name,
            "headline": headline,
            "source_url": link_el.get("href"),
        })
    return rows


class MoneywebCollector:
    """Collector for scraping authenticated Moneyweb data pages.

    Moneyweb does not expose an official API for subscriber-only data, so this
    logs in through the public WordPress /wp-login.php form and reuses the
    resulting session cookie for subsequent requests.
    """

    def __init__(self, max_retries: int = 3, base_delay: float = 1.0):
        self.username = settings.moneyweb_username
        self.password = settings.moneyweb_password
        self.enabled = bool(self.username and self.password)
        self.last_error: Optional[str] = None
        self.max_retries = max_retries
        self.base_delay = base_delay
        self._session: Optional[requests.Session] = None
        self._authenticated = False

    def _get_session(self) -> requests.Session:
        """Return a reusable requests Session."""
        if self._session is not None:
            return self._session

        s = requests.Session()
        s.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.5",
            "DNT": "1",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        })
        self._session = s
        return s

    def _call_with_retry(self, label: str, fn) -> Optional[Any]:
        """Run a callable with exponential-backoff retries."""
        last_exception: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                result = fn()
                if attempt > 1:
                    logger.info(f"{label} succeeded on attempt {attempt}")
                self.last_error = None
                return result
            except AuthError as e:
                self.last_error = str(e)
                logger.error(f"{label} failed: {e}")
                return None
            except Exception as e:
                last_exception = e
                # Log the class name, not str(e) - client exceptions can echo
                # server response text containing session details.
                logger.warning(
                    f"{label} failed on attempt {attempt}: {e.__class__.__name__}")
                if attempt < self.max_retries:
                    sleep_seconds = self.base_delay * (2 ** (attempt - 1))
                    logger.info(f"Retrying {label} in {sleep_seconds:.1f}s")
                    time.sleep(sleep_seconds)

        self.last_error = str(last_exception) if last_exception else "unknown error"
        logger.error(f"{label} failed after {self.max_retries} attempts")
        return None

    def _login(self) -> bool:
        """Log in to Moneyweb and store the authenticated session."""
        if not self.enabled:
            logger.warning("Moneyweb credentials not configured")
            return False

        if self._authenticated:
            return True

        def _do_login():
            s = self._get_session()
            login_url = "https://www.moneyweb.co.za/wp-login.php"

            # Hit the login page first so the WordPress test cookie is set.
            s.get(login_url, timeout=20)

            data = {
                "log": self.username,
                "pwd": self.password,
                "wp-submit": "Log In",
                "redirect_to": "https://www.moneyweb.co.za/wp-admin/",
                "testcookie": "1",
                "rememberme": "forever",
            }
            r = s.post(login_url, data=data, timeout=20, allow_redirects=False)

            # WordPress sets a wordpress_logged_in_* cookie only on success;
            # a failed login also returns a 302 (back to wp-login.php), so the
            # status code alone is not proof of authentication.
            if r.status_code in (302, 303):
                # RequestsCookieJar iterates Cookie objects - read .name.
                if any(c.name.startswith("wordpress_logged_in") for c in s.cookies):
                    self._authenticated = True
                    return True
                raise AuthError("Login failed: no auth cookie returned (check credentials)")

            text = r.text.lower()
            if "login_error" in text or "invalid" in text or "incorrect" in text:
                raise AuthError("Login failed: invalid credentials")
            if 400 <= r.status_code < 500:
                # 429 isn't a credential problem but retrying in ~3s only
                # makes the rate limiter angrier - fail fast either way.
                raise AuthError(f"Login rejected with HTTP {r.status_code}")
            if r.status_code >= 400:
                raise Exception(f"Login failed with HTTP {r.status_code}")
            raise Exception("Login failed: unexpected response")

        return bool(self._call_with_retry("Moneyweb login", _do_login))

    def get_dividend_watch(self) -> Optional[List[Dict[str, Any]]]:
        """Return the authenticated Dividend Watch table as a list of dicts."""
        if not self._login():
            return None

        def _do_fetch():
            s = self._get_session()
            url = "https://www.moneyweb.co.za/tools-and-data/dividend-watch/"
            r = s.get(url, timeout=30)
            r.raise_for_status()

            soup = BeautifulSoup(r.text, "html.parser")
            table = soup.find("table", {"id": "dividend-watch-table"})
            if not table:
                raise Exception("Dividend watch table not found in page")

            thead = table.find("thead")
            tbody = table.find("tbody")
            if not thead or not tbody:
                raise Exception("Dividend watch table missing thead/tbody")

            headers = [th.get_text(strip=True) for th in thead.find_all("th")]
            rows = []
            for tr in tbody.find_all("tr"):
                cells = [td.get_text(strip=True) for td in tr.find_all("td")]
                if not cells or not any(cells):
                    continue
                row = {h: v for h, v in zip(headers, cells) if h}
                rows.append(row)

            return rows

        return self._call_with_retry("Moneyweb dividend watch", _do_fetch)

    def save_dividend_watch(self, db: Session) -> int:
        """Fetch the latest Moneyweb Dividend Watch and persist it to the DB."""
        rows = self.get_dividend_watch()
        if rows is None:
            return 0

        # Naive UTC to match the naive DateTime columns.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        watch_rows = []
        for row in rows:
            instrument = str(row.get("Instrument", "")).strip()
            if not instrument:
                continue

            watch_rows.append(MoneywebDividendWatch(
                instrument=instrument,
                declared_date=self._parse_date(row.get("Declared date")),
                last_day_to_trade=self._parse_date(row.get("Last day to trade")),
                pay_date=self._parse_date(row.get("Pay date")),
                dividend_type=row.get("Type"),
                value=row.get("Value"),
                fetched_at=now,
            ))

        if not watch_rows:
            return 0

        try:
            db.query(MoneywebDividendWatch).delete()
            db.add_all(watch_rows)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"Error saving Moneyweb dividend watch rows: {e}")
            return 0
        return len(watch_rows)

    SENS_URL = "https://www.moneyweb.co.za/tools-and-data/moneyweb-sens/"

    def get_sens_announcements(self) -> Optional[List[Dict[str, Any]]]:
        """Latest SENS announcements from the public Moneyweb page (no login).

        Returns [{published_at, symbol, name, headline, source_url}].
        """
        def _do_fetch():
            s = self._get_session()
            resp = s.get(self.SENS_URL, timeout=15)
            resp.raise_for_status()
            return parse_sens_rows(resp.text)

        return self._call_with_retry("Moneyweb SENS", _do_fetch)

    def get_announcement_text(self, url: str) -> Optional[str]:
        """Plain text of one SENS announcement page (public), trimmed to the
        announcement itself - from its 'Share code'/'ISIN' header to the JSE
        disclaimer. None on failure."""
        def _do_fetch():
            s = self._get_session()
            resp = s.get(url, timeout=20)
            resp.raise_for_status()
            return sens_body_text(resp.text)

        return self._call_with_retry("Moneyweb SENS announcement", _do_fetch)

    def get_announcement_meta(self, url: str) -> Optional[Dict[str, Any]]:
        """parse_announcement_meta() of one public SENS page. None on failure
        or when the page has no publish time."""
        def _do_fetch():
            s = self._get_session()
            resp = s.get(url, timeout=20)
            resp.raise_for_status()
            return parse_announcement_meta(resp.text)

        return self._call_with_retry("Moneyweb SENS announcement meta", _do_fetch)

    COMPANY_URL = "https://www.moneyweb.co.za/tools-and-data/click-a-company/{symbol}/"

    def get_company_sens(self, symbol: str) -> Optional[List[Dict[str, Any]]]:
        """One company's recent SENS announcements (~10, newest first) from
        its public Moneyweb page - no login. The all-company SENS page only
        spans about one trading day, so a missed run would lose announcements
        for good; the company page keeps a history. None on failure."""
        def _do_fetch():
            s = self._get_session()
            resp = s.get(self.COMPANY_URL.format(symbol=symbol), timeout=15)
            resp.raise_for_status()
            rows = parse_sens_rows(resp.text, default_symbol=symbol)
            if not rows:
                # A listed company's page always carries SENS history, so a
                # 200 page with zero rows means the markup changed - a silent
                # [] would pass as "no announcements" and end SENS alerts for
                # it for good while source health stays green.
                raise ValueError(
                    f"Moneyweb company page for {symbol}: no SENS rows parsed - layout changed?"
                )
            return rows

        return self._call_with_retry(f"Moneyweb SENS for {symbol}", _do_fetch)

    @staticmethod
    def _parse_date(value: Optional[Any]) -> Optional[date]:
        """Parse a Moneyweb date string (yyyy/mm/dd) into a Python date."""
        if not value:
            return None
        try:
            return datetime.strptime(str(value).strip(), "%Y/%m/%d").date()
        except ValueError:
            return None

    def get_winners_and_losers(self) -> Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]]:
        """Return the daily top winners and losers from Moneyweb as (winners, losers).

        The mover tables are the public AJAX feed behind Moneyweb's "Latest
        winners and losers" page - no login. (It used to log in first, so a
        wp-login.php rate limit - HTTP 429 - or a login bug blanked the Home
        page's movers even though the feed itself was reachable. Checked
        2026-11-19: the feed serves anonymous requests.)
        """
        def _do_fetch():
            s = self._get_session()
            url = "https://cache.moneyweb.co.za/mny-mover-tables.php"
            headers = {
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://www.moneyweb.co.za/tools-and-data/latest-winners-and-losers/",
                "Origin": "https://www.moneyweb.co.za",
                "Accept": "application/json, text/javascript, */*; q=0.01",
            }

            winners = self._fetch_mover_table(s, url, "winnersfull", "winners-feed-table", headers)
            losers = self._fetch_mover_table(s, url, "losersfull", "losers-feed-table", headers)
            return winners, losers

        return self._call_with_retry("Moneyweb winners and losers", _do_fetch)

    def _fetch_mover_table(
        self,
        s: requests.Session,
        url: str,
        feed_id: str,
        table_id: str,
        headers: Dict[str, str],
    ) -> List[Dict[str, Any]]:
        r = s.post(
            url,
            data={
                "action": "mover_tables",
                "tableId": table_id,
                "records": "all",
                "tableType": "data-feed",
                "act": feed_id,
            },
            headers=headers,
            timeout=30,
        )
        r.raise_for_status()

        raw_rows = r.json()
        rows = []
        for row in raw_rows:
            if len(row) < 4:
                continue

            share = self._parse_share_cell(row[0])
            rows.append({
                "Symbol": share["symbol"],
                "Name": share["name"],
                "Price": self._parse_number(row[1]),
                "Move": self._parse_number(row[2]),
                "Change": self._parse_percent(row[3]),
            })
        return rows

    GRAPH_URL = "https://cache.moneyweb.co.za/mny-graphs.php"

    def get_price_series(
        self, symbol: str, instrument_type: str = "share", months: int = 1,
    ) -> Optional[List[Tuple[date, float]]]:
        """Daily price/NAV series [(date, ZAR price)] for one JSE instrument
        from Moneyweb's public graph feed - the same anonymous AJAX call their
        own charts make (like the movers feed, no login).

        instrument_type: "share" (equity) or "fund" (ETF/unit trust). Share
        series end at the last trade; fund series end at the last daily NAV
        (can lag a trading day). None on fetch failure; empty list when the
        feed simply has no data for that code/type."""
        def _do_fetch():
            s = self._get_session()
            r = s.post(
                self.GRAPH_URL,
                data={
                    "action": "mny_load_graphs",
                    "instruments[0][code]": symbol,
                    "instruments[0][title]": symbol,
                    "instruments[0][type]": instrument_type,
                    "graphType": instrument_type,
                    "graphAction": "hist",
                    "graphPeriod": str(months),
                },
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://www.moneyweb.co.za/tools-and-data/",
                    "Origin": "https://www.moneyweb.co.za",
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                },
                timeout=30,
            )
            r.raise_for_status()
            pts = []
            for p in (r.json() or {}).get(symbol) or []:
                try:
                    pts.append((datetime.fromisoformat(p["dt"]).date(), float(p["i"])))
                except (KeyError, TypeError, ValueError):
                    continue
            pts.sort()
            return pts

        return self._call_with_retry(f"Moneyweb graph {symbol}", _do_fetch)

    def get_latest_price(
        self, symbol: str, instrument_type: str = "share",
    ) -> Optional[Tuple[date, float]]:
        """Latest (date, ZAR price) for a symbol. Tries instrument_type first,
        then the other - ETFs unit-trust pages serve "fund" series while
        equities serve "share", and a wrong guess just returns empty."""
        other = "share" if instrument_type == "fund" else "fund"
        for gtype in (instrument_type, other):
            pts = self.get_price_series(symbol, gtype)
            if pts:
                return pts[-1]
        return None

    @staticmethod
    def _parse_share_cell(html: str) -> Dict[str, str]:
        """Extract the share code and name from the Moneyweb HTML share cell."""
        soup = BeautifulSoup(html, "html.parser")
        a = soup.find("a")
        if a:
            href = a.get("href", "")
            symbol = href.rstrip("/").split("/")[-1] if href else ""
            name = a.get_text(strip=True)
            return {"symbol": symbol, "name": name}
        text = soup.get_text(strip=True)
        return {"symbol": text, "name": text}

    @staticmethod
    def _clean_html_text(html: str) -> str:
        """Strip HTML tags and extra whitespace from a cell value."""
        return BeautifulSoup(str(html), "html.parser").get_text(strip=True)

    @staticmethod
    def _parse_number(value: Any) -> Optional[float]:
        """Parse a Moneyweb numeric cell into a float."""
        text = MoneywebCollector._clean_html_text(value).replace(",", "").strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def _parse_percent(value: Any) -> Optional[float]:
        """Parse a Moneyweb percentage cell like '13.76%' into a float."""
        text = MoneywebCollector._clean_html_text(value).replace("%", "").replace(",", "").strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
