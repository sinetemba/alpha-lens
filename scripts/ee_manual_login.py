"""One-time manual EasyEquities login -> harvest session cookies.

Launches a real browser (Edge/Chrome, non-headless - Windows Hello passkeys
need the installed browser, not Playwright's bundled Chromium) with a
persistent profile. You sign in - including any passkey or 2FA prompt -
then the script saves the session cookies to data/ee_cookies.json.

EasyEquitiesCollector loads that file so holdings syncs keep working while
password auth is rejected (a locked account still accepts passkey sign-in).
Re-run this whenever the saved session expires.

    pip install playwright
    python scripts\\ee_manual_login.py

No `playwright install` download is needed - it uses the installed
Edge/Chrome.
"""

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
PROFILE = DATA / "ee_browser_profile"
COOKIES_FILE = DATA / "ee_cookies.json"

PLATFORM = "https://platform.easyequities.io"
PROBE = f"{PLATFORM}/AccountOverview"
WAIT_SECONDS = 600  # manual sign-in can take a while (2FA, passkey prompt)

# CloudFront 403s non-browser User-Agents (the collector comments note the
# same) - the APIRequestContext probe needs a browser UA or it can never
# see a logged-in 200.
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _record_signed_in() -> None:
    """Start the sign-in lifetime clock (app/collectors/ee_session.py) -
    Settings shows how long each sign-in lasted. Best effort."""
    try:
        sys.path.insert(0, str(ROOT))
        from app.collectors.ee_session import record_signed_in
        record_signed_in()
    except Exception as e:
        print(f"(could not record the sign-in time: {e.__class__.__name__})")


def _on_platform(url: str) -> bool:
    """A signed-in platform page: on platform.easyequities.io and off any
    login/OIDC path (logged-out visits bounce to identity.openeasy.io)."""
    url = (url or "").lower()
    return (
        "platform.easyequities.io" in url
        and "login" not in url
        and "/connect/" not in url
        and "signin" not in url
    )


def _logged_in(context) -> bool:
    """True once a window shows a signed-in platform page.

    The page URL is the reliable signal: the sign-in finishes with an OIDC
    form_post that only a real page executes, so an APIRequestContext probe
    of /AccountOverview alone never saw a signed-in 200 (2026-12-18: the
    user signed in, the script kept waiting and nothing was saved). The
    request probe stays as a fallback for an already-signed-in profile.
    """
    for page in context.pages:
        try:
            if _on_platform(page.url) and "error" not in (page.title() or "").lower():
                return True
        except Exception:
            continue
    try:
        r = context.request.get(PROBE, headers={"User-Agent": _UA})
    except Exception:
        return False
    return r.status == 200 and _on_platform(r.url)


def _launch_context(p):
    """Persistent context on the installed browser, best available channel."""
    for channel in ("msedge", "chrome", None):
        try:
            context = p.chromium.launch_persistent_context(
                str(PROFILE), headless=False, channel=channel)
            print(f"Launched {channel or 'Playwright Chromium'}")
            return context
        except Exception:
            continue
    return None


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed. Run: pip install playwright")
        return 1

    DATA.mkdir(exist_ok=True)
    with sync_playwright() as p:
        context = _launch_context(p)
        if context is None:
            print(
                "Could not launch a browser. Install Edge/Chrome, or run "
                "`playwright install chromium` for the bundled browser "
                "(note: bundled Chromium may not support Windows Hello "
                "passkeys)."
            )
            return 1
        try:
            page = context.new_page()
            page.goto(PLATFORM)
            print(
                "\nA browser window is open on EasyEquities.\n"
                "Sign in manually (passkey / password / 2FA).\n"
                f"Waiting up to {WAIT_SECONDS // 60} minutes for the sign-in "
                "to complete..."
            )

            deadline = time.time() + WAIT_SECONDS
            next_status = time.time() + 30
            while time.time() < deadline:
                if not context.pages:
                    print(
                        "\nBrowser closed before sign-in was detected - no cookies "
                        "saved. Keep the window open until this script says "
                        "'Signed in'."
                    )
                    return 1
                if time.time() >= next_status:
                    next_status = time.time() + 30
                    urls = ", ".join(pg.url.split("?")[0] for pg in context.pages)
                    print(f"  still waiting - window shows: {urls}", flush=True)
                if _logged_in(context):
                    cookies = [
                        c for c in context.cookies()
                        if "easyequities.io" in c.get("domain", "")
                        or "openeasy.io" in c.get("domain", "")
                    ]
                    COOKIES_FILE.write_text(json.dumps(cookies, indent=2))
                    _record_signed_in()
                    print(
                        f"\nSigned in. Saved {len(cookies)} session cookies "
                        f"to {COOKIES_FILE}\n"
                        "Holdings syncs use them until EasyEquities expires "
                        "the session - re-run this script to refresh."
                    )
                    return 0
                time.sleep(2)

            print("\nTimed out waiting for sign-in - no cookies saved.")
            return 1
        finally:
            try:
                context.close()
            except Exception:
                pass  # the user already closed the window


if __name__ == "__main__":
    sys.exit(main())
