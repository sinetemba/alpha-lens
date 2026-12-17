import json
import time
from pathlib import Path
from typing import Any, List, Dict, Optional
from app.config.settings import settings
from loguru import logger


# EasyEquities contract codes look like "EQU.ZA.NPN" or "ETF.ZA.SYCP".
# The first segment is a rough instrument-class indicator.
_INSTRUMENT_TYPE_MAP = {
    "EQU": "Equity",
    "ETF": "ETF",
    "FND": "Fund",
    "PRO": "Property",
    "BND": "Bond",
    "CASH": "Cash",
}


# Cookies harvested by scripts/ee_manual_login.py - a manual (passkey) login
# still works while EasyID rejects the password flow. Under data/ so it's
# gitignored and dockerignored - a session cookie IS the logged-in session.
# Anchored at the repo root (the writer's location), NOT CWD-relative - a
# scheduled task running elsewhere must still find it.
EE_COOKIES_FILE = Path(__file__).resolve().parents[2] / "data" / "ee_cookies.json"


class AuthError(Exception):
    """Login rejected - credentials/account problem. Never retried."""


class AccountLockedError(AuthError):
    """EasyEquities reports the account itself is locked.

    The identity server's /Passkey/CheckUsername returns accountLocked=true
    ("Unable to authenticate. Please check your email or try again later") -
    EE locked/flagged the account and emailed the user, so the fix is
    account-side, not a retry. Surfaced on collector.account_locked so the
    dashboard can explain it instead of showing a generic sync failure.
    """


def _is_auth_failure(e: Exception) -> bool:
    """True when a client.login() exception smells like rejected credentials."""
    msg = str(e).lower()
    return any(k in msg for k in ("credential", "password", "login", "auth", "401", "403"))


class EasyEquitiesCollector:
    """Collector for pulling real holdings from a user's EasyEquities account.

    EasyEquities has no official public API, so this drives the same HTTP
    endpoints the web platform itself uses (via the unofficial
    `easy-equities-client` package), authenticated with the account's own
    login credentials.

    This class acts as a thin, defensive adapter: it retries transient
    failures, masks credentials in logs, and surfaces clear error messages.
    """

    def __init__(self, max_retries: int = 3, base_delay: float = 1.0):
        self.username = settings.easyequities_username
        self.password = settings.easyequities_password
        self.enabled = bool(self.username and self.password)
        self.last_error: str | None = None
        self.max_retries = max_retries
        self.base_delay = base_delay
        self._last_funds_raw: Dict[str, Any] = {}
        self._client: Any | None = None
        self._client_authenticated = False
        self.account_locked = False
        # Set when data/ee_cookies.json existed but probed expired - the
        # actionable fix is re-running scripts\ee_manual_login.py.
        self.saved_session_expired = False
        # Password login is disabled (see _login) - a failed auth means the
        # user must run scripts\ee_manual_login.py, so the UI can say so
        # instead of the generic "check your credentials".
        self.manual_login_required = False
        # Stored positions, set by the sync before a fetch:
        # {(account_type, symbol): (quantity, cost basis in Rand)}. Lets
        # _account_holdings skip the per-holding detail request (one per
        # position - ~35s for 48 holdings) when nothing about it changed.
        self.known_positions: Dict[tuple, tuple] = {}
        self.detail_requests_skipped = 0

    def _call_with_retry(self, label: str, fn):
        """Run a callable with exponential-backoff retries.

        Catches all Exceptions because the third-party client can raise a
        variety of transport/parsing errors. Logs are careful not to expose
        credentials. AuthErrors are NOT retried - wrong credentials can only
        get the account locked out.
        """
        last_exception: Optional[Exception] = None
        relogin_attempted = False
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
                if (
                    not relogin_attempted
                    and label != "EasyEquities login"
                    and self._client is not None
                    and _is_auth_failure(e)
                ):
                    # The session cookie likely expired mid-run - the retry
                    # loop alone can't fix that, so re-login once. When the
                    # re-login itself fails the call can never succeed.
                    relogin_attempted = True
                    self._client_authenticated = False
                    if self._login(self._client):
                        logger.info(f"Re-authenticated - retrying {label}")
                        continue
                    self.last_error = "EasyEquities session expired and re-login failed"
                    return None
                if attempt < self.max_retries:
                    sleep_seconds = self.base_delay * (2 ** (attempt - 1))
                    logger.info(f"Retrying {label} in {sleep_seconds:.1f}s")
                    time.sleep(sleep_seconds)

        self.last_error = str(last_exception) if last_exception else "unknown error"
        logger.error(f"{label} failed after {self.max_retries} attempts")
        return None

    def _get_client(self):
        """Return an authenticated client, creating one if necessary."""
        if not self.enabled:
            logger.warning("EasyEquities credentials not configured")
            return None

        if self._client is not None:
            return self._client

        try:
            from easy_equities_client.clients import EasyEquitiesClient
            client = EasyEquitiesClient()
            # EasyEquities' CDN (CloudFront) returns 403 for requests with no/bare
            # User-Agent header (e.g. the default "python-requests/x.x"), so a
            # browser-like one is required to get past it.
            client.session.headers["User-Agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
            # The client package never passes a timeout, so a stalled socket
            # would hang the retry loop forever. Wrap session.request with a
            # default - this covers login, accounts.* and direct session.get calls.
            original_request = client.session.request
            def _request_with_timeout(method, url, **kwargs):
                kwargs.setdefault("timeout", 30)
                return original_request(method, url, **kwargs)
            client.session.request = _request_with_timeout
            self._client = client
            self._client_authenticated = False
            return client
        except Exception as e:
            logger.error(f"Error creating EasyEquities client: {e}")
            return None

    def _apply_saved_session(self, client) -> bool:
        """Seed cookies harvested by scripts/ee_manual_login.py and probe
        whether they're still valid.

        Runs before _platform_login: a manual passkey sign-in can succeed
        while EasyID rejects the password flow outright, so valid harvested
        cookies skip the password POST entirely.
        """
        from easy_equities_client import constants

        if not EE_COOKIES_FILE.exists():
            return False
        try:
            cookies = json.loads(EE_COOKIES_FILE.read_text())
            for c in cookies:
                client.session.cookies.set(
                    c["name"], c["value"],
                    domain=c.get("domain"), path=c.get("path") or "/")
            probe = client.session.get(
                client._url(constants.PLATFORM_ACCOUNT_OVERVIEW_PATH),
                timeout=30, allow_redirects=False)
        except Exception as e:
            logger.warning(f"Could not use {EE_COOKIES_FILE}: {e}")
            return False
        from app.collectors import ee_session
        if probe.status_code == 200:
            logger.info("EasyEquities: authenticated via harvested session cookies")
            ee_session.record_ok(renewed=False)
            return True
        # The platform session lapses after ~30 min idle, but the EasyID
        # session behind it lives on - renew silently like a browser does.
        if self._silent_renew(client):
            return True
        # Back to the EasyID login page = the sign-in itself expired; flag it
        # so the error message can name the fix (re-run the script).
        self.saved_session_expired = True
        logger.info("EasyEquities: harvested session cookies expired")
        ee_session.record_expired()
        return False

    _PLATFORM_ORIGIN = "https://platform.easyequities.io"

    def _silent_renew(self, client) -> bool:
        """Renew the platform session from the still-valid EasyID session.

        A lapsed platform cookie redirects to identity.openeasy.io's
        /connect/authorize; while the EasyID session is alive that returns
        an auto-submit form_post (code, state, session_state...) back to the
        platform instead of the login form - the browser just POSTs it. Seen
        2026-12-18: harvested cookies were dead after ~30 min, which would
        have made every daily sync need a manual sign-in.

        Sends no credentials, and only ever POSTs to the platform origin. A
        login form means the EasyID session itself expired -> False.
        Renewed cookies are written back to EE_COOKIES_FILE.
        """
        from bs4 import BeautifulSoup
        from easy_equities_client import constants

        try:
            response = client.session.get(client._url(constants.PLATFORM_ACCOUNT_OVERVIEW_PATH))
            if self._is_platform_page(response):
                self._save_session_cookies(client)
                return True
            soup = BeautifulSoup(response.text, "html.parser")
            form = soup.find("form")
            if soup.select_one("#loginForm") or form is None:
                return False
            action = (form.get("action") or "").strip()
            if not action.startswith(self._PLATFORM_ORIGIN):
                return False
            data = {
                field.get("name"): field.get("value", "")
                for field in form.find_all("input") if field.get("name")
            }
            if "code" not in data:
                return False
            renewed = client.session.post(action, data=data)
            if not self._is_platform_page(renewed):
                return False
        except Exception as e:
            logger.warning(f"EasyEquities silent session renewal failed: {e.__class__.__name__}")
            return False
        logger.info("EasyEquities: platform session renewed from the EasyID session")
        self._save_session_cookies(client)
        from app.collectors import ee_session
        ee_session.record_ok(renewed=True)
        return True

    @staticmethod
    def _is_platform_page(response) -> bool:
        final = (response.url or "").lower()
        return (
            response.status_code == 200
            and final.startswith("https://platform.easyequities.io")
            and "login" not in final
            and "/connect/" not in final
        )

    @staticmethod
    def _save_session_cookies(client) -> None:
        """Write the session's EasyEquities/EasyID cookies back to the file.

        Keeps the freshest values (renewals rotate them) - best effort.
        """
        try:
            cookies = [
                {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path or "/"}
                for c in client.session.cookies
                if "easyequities.io" in (c.domain or "") or "openeasy.io" in (c.domain or "")
            ]
            if cookies:
                tmp = EE_COOKIES_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(cookies, indent=2))
                tmp.replace(EE_COOKIES_FILE)
        except Exception as e:
            logger.warning(f"Could not save renewed EasyEquities cookies: {e.__class__.__name__}")

    def _login(self, client) -> bool:
        """Authenticate the client. Returns True on success.

        Harvested-cookie sessions only - the EasyID password flow is
        disabled: it is rejected outright on this account and every POST
        risks extending the lockout. The user signs in once in a real
        browser via scripts/ee_manual_login.py (passkey/2FA works), which
        writes data/ee_cookies.json for _apply_saved_session to consume.
        _platform_login stays for when EE accepts passwords again.
        """
        if self._client is client and self._client_authenticated:
            return True
        self.saved_session_expired = False

        def _do_login():
            if self._apply_saved_session(client):
                return True
            raise AuthError(
                "EasyEquities manual sign-in required - run "
                "`python scripts\\ee_manual_login.py` (a browser opens for "
                "passkey/2FA; the session is saved to data/ee_cookies.json)"
                + (" - the previously saved session expired"
                   if self.saved_session_expired else "")
            )

        success = bool(self._call_with_retry("EasyEquities login", _do_login))
        if success:
            self._client = client
            self._client_authenticated = True
            self.account_locked = False
            self.manual_login_required = False
        else:
            self.manual_login_required = True
        return success

    def _platform_login(self, client) -> None:
        """Run EasyEquities' OIDC login flow on the client's session.

        The easy-equities-client package posts to the retired
        {platform}/Account/SignIn endpoint - EE moved authentication to
        identity.openeasy.io (OIDC + optional passkey), so the browser flow
        runs here instead: platform root -> identity login form -> POST ->
        OIDC callback -> optional auto-submit form -> platform. Success is
        verified by AccountOverview rendering instead of redirecting to login.
        Raises AuthError on rejected credentials so the retry loop stays out.
        """
        import urllib.parse
        from bs4 import BeautifulSoup
        from easy_equities_client import constants

        session = client.session
        r = session.get(client._url("/"), timeout=30, allow_redirects=True)
        r.raise_for_status()

        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", id="loginForm") or soup.find("form")
        if form is None or not form.find("input", attrs={"name": "Password"}):
            raise Exception("login form not found on EasyEquities sign-in page")
        data = {i["name"]: i.get("value") or ""
                for i in form.find_all("input") if i.get("name")}
        user_field = next(
            (c for c in ("Username", "UserName", "UserIdentifier", "Email")
             if c in data), None)
        if user_field is None:
            raise Exception("username field not found on EasyEquities login form")
        data[user_field] = self.username
        data["Password"] = self.password
        if "IsUsernameProvided" in data:
            # Two-step form (username -> password); single POST supplies both.
            data["IsUsernameProvided"] = "true"
        data["button"] = "login"

        post_url = urllib.parse.urljoin(r.url, form.get("action") or "")

        # Mirror the browser's "Continue" step: fidoLogin.js asks the identity
        # server whether the account may log in at all BEFORE the password is
        # sent. A locked account gets accountLocked=true ("Unable to
        # authenticate. Please check your email or try again later") - fail
        # fast rather than POSTing a password against a locked account.
        try:
            probe = session.post(
                urllib.parse.urljoin(post_url, "/Passkey/CheckUsername"),
                json={"username": self.username}, timeout=30)
            payload = probe.json() if probe.ok else {}
        except Exception:
            payload = {}
        if payload.get("accountLocked"):
            self.account_locked = True
            raise AccountLockedError(
                "EasyEquities login rejected: "
                + (payload.get("message") or "account is locked"))

        resp = session.post(post_url, data=data, timeout=30, allow_redirects=False)
        resp.raise_for_status()
        if resp.status_code == 200:
            # Rejected credentials re-render the form with validation text.
            page = BeautifulSoup(resp.text, "html.parser")
            msgs = [el.get_text(" ", strip=True)
                    for el in page.select(
                        ".validation-summary-errors li, [data-valmsg-for]")
                    if el.get_text(strip=True)]
            joined = "; ".join(msgs) or "invalid credentials"
            # The lock message can surface here instead of in the pre-check:
            # once a passkey is registered on the account CheckUsername
            # stops reporting accountLocked (it serves WebAuthn options) but
            # the password POST is still rejected - classify it as locked,
            # not bad credentials. Seen 2026-12-17.
            if "unable to authenticate" in joined.lower():
                self.account_locked = True
                raise AccountLockedError(f"EasyEquities login rejected: {joined}")
            raise AuthError(f"EasyEquities login rejected: {joined}")
        if resp.status_code not in (301, 302, 303, 307):
            raise Exception(
                f"EasyEquities login: unexpected HTTP {resp.status_code}")

        # OIDC callback -> optional auto-submit form -> platform.
        cb = session.get(
            urllib.parse.urljoin(post_url, resp.headers["Location"]),
            timeout=30, allow_redirects=True)
        cb.raise_for_status()
        cb_form = BeautifulSoup(cb.text, "html.parser").find("form")
        if cb_form is not None and cb_form.find_all("input"):
            cb_data = {i["name"]: i.get("value") or ""
                       for i in cb_form.find_all("input") if i.get("name")}
            session.post(
                urllib.parse.urljoin(cb.url, cb_form.get("action") or ""),
                data=cb_data, timeout=30, allow_redirects=True)

        check = session.get(
            client._url(constants.PLATFORM_ACCOUNT_OVERVIEW_PATH),
            timeout=30, allow_redirects=False)
        if check.status_code in (301, 302, 303, 307):
            raise AuthError(
                "EasyEquities login rejected: platform still redirects to sign-in")

    def _fetch_page(self, client, path: str) -> str:
        """GET a platform page; a bounce onto the EasyID login means the
        harvested session expired (AuthError - never retried)."""
        response = client.session.get(client._url(path))
        response.raise_for_status()
        final = (response.url or "").lower()
        if "openeasy.io" in final or "/account/login" in final:
            # Lapsed mid-sync (~30 min idle timeout): renew once and retry.
            if self._silent_renew(client):
                response = client.session.get(client._url(path))
                response.raise_for_status()
                final = (response.url or "").lower()
        if "openeasy.io" in final or "/account/login" in final:
            self.saved_session_expired = True
            self._client_authenticated = False
            from app.collectors import ee_session
            ee_session.record_expired()
            raise AuthError("EasyEquities session expired - re-run scripts/ee_manual_login.py")
        return response.text

    def _accounts(self, client) -> list:
        """Trust accounts, parsed from the redesigned overview page.

        `client.accounts.list()` asserts the old "My Investments" wording and
        then finds nothing in the new markup (2026-12-18) - see
        collectors/easyequities_pages.py. The library parser is kept as a
        fallback in case the old layout is ever served again.
        """
        from easy_equities_client import constants
        from easy_equities_client.accounts.parsers import AccountOverviewParser
        from app.collectors.easyequities_pages import parse_accounts

        page = self._fetch_page(client, constants.PLATFORM_ACCOUNT_OVERVIEW_PATH)
        accounts = parse_accounts(page) or AccountOverviewParser(page).extract_accounts()
        if not accounts:
            raise RuntimeError(
                "EasyEquities account overview had no accounts - page layout changed?"
            )
        return accounts

    # value / price must imply the stored count within 1% plus the 2-decimal
    # price rounding (half a cent: R0.02 can be R0.015..R0.025, i.e. 25%).
    # Still far below a consolidation/split (10x+, ORN 20x), which keeps the
    # cost basis and is exactly what this check exists to catch.
    _REUSE_SHARES_TOLERANCE = 0.01
    _PRICE_ROUNDING = 0.005
    _REUSE_MAX_TOLERANCE = 0.5

    @staticmethod
    def _amount(value) -> Optional[float]:
        from easy_equities_client.accounts.parsers import get_amount_and_currency_from_string
        try:
            return float(get_amount_and_currency_from_string(value or "")[2])
        except Exception:
            return None

    def _reusable_shares(self, account_name: Optional[str], holding: dict) -> Optional[float]:
        """The stored share count when this position provably hasn't changed.

        Unchanged = EE's purchase value equals the stored cost basis to the
        cent (any buy or sell changes it) AND value / price implies the stored
        count within 1% (catches splits/bonus issues, which keep the cost).
        Anything else - unknown position, zero price, USD account (stored
        cost is in Rand) - returns None and the detail page is fetched.
        """
        if not account_name or not self.known_positions:
            return None
        from app.services.easyequities_sync import _normalize_account_type

        symbol = (holding.get("contract_code") or "").split(".")[-1]
        known = self.known_positions.get((_normalize_account_type(account_name), symbol))
        if not known:
            return None
        quantity, cost = known
        purchase = self._amount(holding.get("purchase_value"))
        value = self._amount(holding.get("current_value"))
        price = self._amount(holding.get("current_price"))
        if not quantity or quantity <= 0 or cost is None or purchase is None:
            return None
        if abs(purchase - cost) > 0.015:
            return None
        if price is None or value is None or price <= 0:
            return None  # suspended / unpriced - read the real count
        tolerance = self._REUSE_SHARES_TOLERANCE + self._PRICE_ROUNDING / price
        if tolerance > self._REUSE_MAX_TOLERANCE:
            return None  # sub-1c-ish price: value / price says nothing
        if abs(value / price - quantity) / quantity > tolerance:
            return None
        return quantity

    def _account_holdings(self, client, account_id: str, account_name: Optional[str] = None) -> list:
        """Library-shaped holding dicts (string amounts + `shares`) for one account.

        `account_name` enables reusing stored share counts (known_positions)
        for unchanged positions instead of one detail request each.
        """
        from easy_equities_client import constants
        from app.collectors.easyequities_pages import parse_holding_shares, parse_holdings

        client.accounts._switch_account(account_id)
        page = self._fetch_page(client, constants.PLATFORM_HOLDINGS_PATH)
        holdings = parse_holdings(page)
        if not holdings and "holding-inner-container" in page:
            # Old layout - the library still knows it (incl. share counts).
            return client.accounts.holdings(account_id, include_shares=True)
        for holding in holdings:
            reused = self._reusable_shares(account_name, holding)
            if reused is not None:
                holding["shares"] = repr(float(reused))
                self.detail_requests_skipped += 1
                continue
            shares = None
            if holding.get("view_url"):
                shares = parse_holding_shares(self._fetch_page(client, holding["view_url"]))
            if shares is None:
                # A zero share count would make the sync treat the position
                # as sold - fail the account instead.
                raise RuntimeError(
                    f"EasyEquities share count missing for {holding.get('contract_code') or holding.get('name')}"
                )
            holding["shares"] = shares
        for holding in holdings:
            self._check_holding_consistent(holding)
        return holdings

    # current value must equal shares x price within this (plus the price's
    # 2-decimal rounding) - EE computes it exactly that way (largest gap over
    # 43 live holdings on 2026-12-18: 0.0034%), so a bigger gap means a
    # column was misread. A swap is only invisible when purchase and current
    # value are within ~1% of each other - and then it's harmless.
    _CONSISTENCY_TOLERANCE = 0.01

    def _check_holding_consistent(self, holding: dict) -> None:
        """Raise when value != shares x price - a misread column, not data.

        Catches a partial redesign that swaps/relabels amounts (e.g. purchase
        value read as current value) before the sync stores it. Skipped when
        the price is too coarse to say anything (sub-cent rounding).
        """
        label = holding.get("contract_code") or holding.get("name")
        try:
            shares = float(str(holding.get("shares") or "0").replace(",", ""))
        except ValueError:
            raise RuntimeError(f"EasyEquities share count unreadable for {label}")
        value = self._amount(holding.get("current_value"))
        price = self._amount(holding.get("current_price"))
        if value is None or price is None:
            raise RuntimeError(f"EasyEquities amounts unreadable for {label} - layout changed?")
        if price <= 0:
            if value > 0.01:
                raise RuntimeError(
                    f"EasyEquities {label}: value {value} with a zero price - layout changed?"
                )
            return  # suspended / unpriced: R0 at R0
        tolerance = self._CONSISTENCY_TOLERANCE + self._PRICE_ROUNDING / price
        if tolerance > self._REUSE_MAX_TOLERANCE:
            return
        expected = shares * price
        if abs(value - expected) > tolerance * max(expected, value):
            raise RuntimeError(
                f"EasyEquities {label}: current value {value:.2f} != shares {shares:g} x "
                f"price {price:g} ({expected:.2f}) - a column was misread? Not syncing."
            )

    def list_accounts(self) -> Optional[List[Dict]]:
        """List the trust accounts (e.g. ZAR, TFSA, USD) on the EasyEquities profile."""
        client = self._get_client()
        if not client or not self._login(client):
            return None

        def _do_list():
            accounts = self._accounts(client)
            parsed = [
                {"id": a.id, "name": a.name, "trading_currency_id": a.trading_currency_id}
                for a in accounts
            ]
            logger.info(f"EasyEquities returned {len(parsed)} account(s)")
            return parsed

        return self._call_with_retry("EasyEquities list accounts", _do_list)

    def get_holdings(self, account_id: str) -> Optional[List[Dict]]:
        """Get holdings for a given account, with amounts parsed to floats."""
        client = self._get_client()
        if not client or not self._login(client):
            return None

        def _do_get():
            holdings = self._account_holdings(client, account_id)
            parsed = [self._parse_holding(h) for h in holdings]
            logger.info(f"EasyEquities returned {len(parsed)} holding(s) for account {account_id}")
            return parsed

        return self._call_with_retry(f"EasyEquities get holdings ({account_id})", _do_get)

    def get_all_holdings(self) -> Optional[List[Dict]]:
        """Get holdings for every account and tag each row with its account name."""
        client = self._get_client()
        if not client or not self._login(client):
            return None

        def _do_get_all():
            parsed_holdings = []
            self.detail_requests_skipped = 0
            from app.models.portfolio import EXCLUDED_ACCOUNT_TYPES
            for account in self._accounts(client):
                account_name = account.name or ""
                if account_name.strip().replace("EasyEquities ", "") in EXCLUDED_ACCOUNT_TYPES:
                    continue  # never synced (Demo ZAR) - don't pay its requests
                holdings = self._account_holdings(client, account.id, account_name)
                for holding in holdings:
                    parsed = self._parse_holding(holding)
                    parsed["account_name"] = account_name
                    parsed_holdings.append(parsed)
            logger.info(
                f"EasyEquities returned {len(parsed_holdings)} holding(s) across all accounts "
                f"({self.detail_requests_skipped} unchanged - share count reused)"
            )
            return parsed_holdings

        return self._call_with_retry("EasyEquities get all holdings", _do_get_all)

    def get_funds_to_invest_by_account(self) -> Optional[Dict[str, float]]:
        """Return a mapping of account name -> Funds to Invest value (ZAR) for each account."""
        client = self._get_client()
        if not client or not self._login(client):
            return None

        accounts = self._call_with_retry(
            "EasyEquities list accounts for funds", lambda: self._accounts(client)
        )
        if not accounts:
            return None

        from easy_equities_client import constants

        funds: Dict[str, float] = {}
        self._last_funds_raw = {}
        for account in accounts:
            def _fetch(account=account):
                client.accounts._switch_account(account.id)
                response = client.session.get(
                    client.accounts._url(
                        constants.PLATFORM_ACCOUNT_VALUATIONS_PATH,
                        query=f"trustAccountId={account.id}",
                    )
                )
                response.raise_for_status()
                data = response.json()
                # Some ASP.NET endpoints wrap the JSON payload in a JSON string.
                if isinstance(data, str):
                    data = json.loads(data)
                self._last_funds_raw[account.name] = data
                return self._extract_funds_to_invest(data)

            value = self._call_with_retry(
                f"EasyEquities funds to invest for {account.name}", _fetch
            )
            if value is not None:
                funds[account.name] = value
        return funds

    _FUNDS_KEYWORDS = (
        "funds to invest",
        "funds available",
        "available to invest",
        "buying power",
        "cash",
        "free cash",
    )

    @staticmethod
    def _parse_funds_value(value) -> Optional[float]:
        """Turn a string/number/currency value into a float, or None if not parseable."""
        if isinstance(value, (int, float)):
            return float(value)
        if not isinstance(value, str) or not value.strip():
            return None

        text = value.strip().replace(",", "")
        # Try the package's currency parser first (e.g. "R 1 234.56")
        try:
            from easy_equities_client.accounts.parsers import get_amount_and_currency_from_string
            parsed = get_amount_and_currency_from_string(text)
            numeric = parsed[2] if len(parsed) > 2 and parsed[2] is not None else None
            return float(numeric) if numeric is not None else None
        except Exception:
            pass

        # Fallback: plain number like "1234.56" or "1234.56 ZAR"
        try:
            return float(text)
        except ValueError:
            return None

    # Lines that mention cash but are NOT spendable funds - the valuations
    # payload lists "Total Interest on Free Cash" (NetInterestOnCashItems)
    # before FundSummaryItems' "Your Funds to Invest", and the first-match
    # search returned the R74 interest instead of R671 funds (2026-12-18).
    _FUNDS_EXCLUDE = ("interest", "fee", "vat", "cost", "accrual", "unsettled", "locked")

    @staticmethod
    def _extract_funds_to_invest(data) -> Optional[float]:
        """Find the 'Funds to Invest' line item in a valuations JSON.

        Keywords are tried in priority order over the WHOLE payload (exact
        "funds to invest" first, loose "cash" last), so a broader keyword
        earlier in the payload can't shadow the real line.
        """
        for keyword in EasyEquitiesCollector._FUNDS_KEYWORDS:
            result = EasyEquitiesCollector._find_funds_item(data, keyword)
            if result is not None:
                return result
        return None

    @staticmethod
    def _find_funds_item(data, keyword: str) -> Optional[float]:
        def matches(label) -> bool:
            text = str(label).lower()
            return keyword in text and not any(x in text for x in EasyEquitiesCollector._FUNDS_EXCLUDE)

        if isinstance(data, dict):
            # Some endpoints return { "Funds to Invest": "R 123.45" }
            for key, value in data.items():
                if isinstance(key, str) and matches(key) and not isinstance(value, (dict, list)):
                    parsed = EasyEquitiesCollector._parse_funds_value(value)
                    if parsed is not None:
                        return parsed
            # Others return [ { "Label": "Funds to Invest", "Value": "R 123.45" } ]
            label = data.get("Label", "")
            value = data.get("Value")
            if label and value is not None and matches(label):
                parsed = EasyEquitiesCollector._parse_funds_value(value)
                if parsed is not None:
                    return parsed
            for value in data.values():
                result = EasyEquitiesCollector._find_funds_item(value, keyword)
                if result is not None:
                    return result
        elif isinstance(data, list):
            for item in data:
                result = EasyEquitiesCollector._find_funds_item(item, keyword)
                if result is not None:
                    return result
        return None

    @staticmethod
    def _parse_holding(holding: Dict) -> Dict:
        """Convert a raw holding dict (string amounts, image-derived contract code) into numeric fields."""
        from easy_equities_client.accounts.parsers import get_amount_and_currency_from_string

        def parse_amount(value: str) -> tuple:
            """(amount, currency_code) - the parser resolves the currency
            symbol ("R" -> ZAR, "$" -> USD); it was previously discarded."""
            if not value:
                return 0.0, None
            try:
                parsed = get_amount_and_currency_from_string(value)
                numeric = parsed[2] if len(parsed) > 2 and parsed[2] is not None else None
                currency = parsed[1] if len(parsed) > 1 else None
                return (float(numeric) if numeric is not None else 0.0), currency
            except Exception as e:
                logger.warning(f"Could not parse EasyEquities amount '{value}': {e}")
                return 0.0, None

        contract_code = holding.get("contract_code", "")
        # Contract codes look like "EQU.ZA.NPN" - the JSE ticker is usually the last segment.
        symbol = contract_code.split(".")[-1] if contract_code else ""
        instrument_prefix = contract_code.split(".")[0] if contract_code else ""
        instrument_type = _INSTRUMENT_TYPE_MAP.get(instrument_prefix, instrument_prefix or "Unknown")

        shares_str = (holding.get("shares") or "0").replace(",", "").strip()
        try:
            shares = float(shares_str)
        except ValueError:
            logger.warning(f"Could not parse EasyEquities shares '{shares_str}'")
            shares = 0.0

        purchase_value, _pv_currency = parse_amount(holding.get("purchase_value", ""))
        current_price, price_currency = parse_amount(holding.get("current_price", ""))
        current_value, value_currency = parse_amount(holding.get("current_value", ""))

        return {
            "symbol": symbol,
            "name": holding.get("name", ""),
            "contract_code": contract_code,
            "instrument_type": instrument_type,
            "isin": holding.get("isin", ""),
            "shares": shares,
            "purchase_value": purchase_value,
            "purchase_price": (purchase_value / shares) if shares else 0.0,
            "current_price": current_price,
            "current_value": current_value,
            "currency": value_currency or price_currency,
        }
