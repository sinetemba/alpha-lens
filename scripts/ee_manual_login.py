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


def _logged_in(context) -> bool:
    """True when AccountOverview renders - logged-out requests redirect onto
    the EasyID login flow, so the final URL must stay on the platform and
    off any login/connect path."""
    try:
        r = context.request.get(PROBE, headers={"User-Agent": _UA})
    except Exception:
        return False
    final = r.url.lower()
    return (
        r.status == 200
        and "easyequities.io" in final
        and "login" not in final
        and "/connect/" not in final
    )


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
            while time.time() < deadline:
                if page.is_closed() or not context.pages:
                    print("\nBrowser closed before sign-in - no cookies saved.")
                    return 1
                if _logged_in(context):
                    cookies = [
                        c for c in context.cookies()
                        if "easyequities.io" in c.get("domain", "")
                        or "openeasy.io" in c.get("domain", "")
                    ]
                    COOKIES_FILE.write_text(json.dumps(cookies, indent=2))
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
            context.close()


if __name__ == "__main__":
    sys.exit(main())
