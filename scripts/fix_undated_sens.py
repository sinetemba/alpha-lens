"""Repair SENS announcements stored without a date (one-off, idempotent).

An early parser (2026-11-21/22) stored 183 rows with published_at NULL and
the placeholder headline "(SENS)". The daily refresh fills a row in when
Moneyweb still lists it on the company page, but that page only shows the
~10 latest announcements - older rows would stay undated forever. This
fetches each row's own announcement page (public) and takes the publish
time and headline from its meta tags.

    python scripts\\fix_undated_sens.py            # dry run - shows what would change
    python scripts\\fix_undated_sens.py --apply    # write it (back up first)

Rows whose page can't be read are left as they are (they're harmless: never
shown, never matched). Filled-in rows keep alerted_at NULL, so a decision-
type announcement that is still open (<365 days) gets the usual one-time
"Still open" alert on the next SENS refresh - the dry run lists those.
"""
import argparse
import sys
import time
from datetime import timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.collectors.moneyweb import MoneywebCollector  # noqa: E402
from app.models.base import SessionLocal, utcnow_naive  # noqa: E402
from app.models.sens_announcement import SensAnnouncement  # noqa: E402
from app.services.holding_sens import CORPORATE_ACTION_DAYS, is_corporate_action  # noqa: E402

SPACING_SECONDS = 0.5


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the repairs (default: dry run)")
    args = parser.parse_args()

    db = SessionLocal()
    collector = MoneywebCollector()
    try:
        rows = db.query(SensAnnouncement).filter(
            SensAnnouncement.published_at.is_(None)
        ).order_by(SensAnnouncement.id).all()
        print(f"{len(rows)} undated SENS row(s)")
        fixed, unresolved, would_alert = 0, [], []
        cutoff = utcnow_naive() - timedelta(days=CORPORATE_ACTION_DAYS)
        for i, ann in enumerate(rows):
            if i:
                time.sleep(SPACING_SECONDS)
            meta = collector.get_announcement_meta(ann.source_url)
            if not meta:
                unresolved.append(ann.source_url)
                continue
            published = meta["published_at"].astimezone(timezone.utc).replace(tzinfo=None)
            headline = (meta.get("headline") or ann.headline or "")[:500]
            print(f"  {ann.symbol:7} {published:%Y-%m-%d}  {headline[:80]}")
            if is_corporate_action(headline) and published >= cutoff and ann.alerted_at is None:
                would_alert.append(f"{ann.symbol}: {headline}")
            if args.apply:
                ann.published_at = published
                ann.headline = headline
                ann.name = ann.name or meta.get("name")
            fixed += 1
        if args.apply:
            db.commit()
        print(f"\n{'Fixed' if args.apply else 'Would fix'} {fixed} row(s); "
              f"{len(unresolved)} page(s) could not be read (left as they are).")
        for url in unresolved:
            print(f"  unresolved: {url}")
        if would_alert:
            print(f"\n{len(would_alert)} still-open decision-type announcement(s) will get a one-time "
                  "'Still open' alert on the next SENS refresh:")
            for line in would_alert:
                print(f"  {line}")
        if not args.apply:
            print("\nDry run - nothing written. Re-run with --apply (take a backup first: "
                  "python scripts\\run_updater.py --backup).")
        return 0
    except Exception as e:
        db.rollback()
        print(f"Repair failed: {e}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
