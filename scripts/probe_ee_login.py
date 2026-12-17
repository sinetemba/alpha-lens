"""Probe EasyEquities' EasyID login flow. Read-only diagnostics; deletes nothing."""

import re
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests
from bs4 import BeautifulSoup

from app.config.settings import settings

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def dump_form(page, label="form"):
    f = page.find("form")
    if not f:
        print(f"{label}: <no form>")
        return None
    print(f"--- {label} id={f.get('id')!r} action={f.get('action')!r} method={f.get('method')!r}")
    for i in f.find_all("input"):
        print(f"    input name={i.get('name')!r} type={i.get('type')!r} value={(i.get('value') or '')[:80]!r}")
    for b in f.find_all("button"):
        print(f"    button name={b.get('name')!r} value={b.get('value')!r} text={b.get_text(' ', strip=True)[:50]!r}")
    return f


def main():
    s = requests.Session()
    s.headers["User-Agent"] = UA

    r = s.get("https://platform.easyequities.io/", timeout=30, allow_redirects=True)
    print("login page:", r.status_code, r.url)
    page = BeautifulSoup(r.text, "html.parser")
    for a in page.find_all("a"):
        t = a.get_text(" ", strip=True)
        if t:
            print(f"link: {t[:60]!r} -> {a.get('href')!r}")
    dump_form(page, "loginForm")

    srcs = [sc.get("src") for sc in page.find_all("script") if sc.get("src")]
    print("script srcs:", srcs)
    for sc in page.find_all("script"):
        if not sc.string:
            continue
        for line in sc.string.splitlines():
            if any(k in line for k in ("passkey", "Passkey", "CheckUsername", "Password", "password")):
                print("JS:", line.strip()[:220])


if __name__ == "__main__":
    main()
