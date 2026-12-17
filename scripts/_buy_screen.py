"""Terminal buy-screen: Moneyweb movers + holding Action tags + live penny scan.

Run: .venv\\Scripts\\python.exe scripts\\_buy_screen.py [--skip-scan]
"""
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.base import SessionLocal
from app.models.portfolio import (
    EXCLUDED_PORTFOLIO_SYMBOLS, PortfolioHolding, is_jse_tracked_account,
)
from app.models.stock import StockPrice
from app.models.watchlist import WatchlistItem
from app.collectors.moneyweb import MoneywebCollector
from app.services.price_queries import get_latest_and_previous_prices


def stats_for(db, symbols):
    """Same 52w/trend stats the Portfolio Action column uses."""
    if not symbols:
        return {}
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=370)
    rows = db.query(StockPrice.symbol, StockPrice.close_price).filter(
        StockPrice.symbol.in_(symbols),
        StockPrice.timestamp >= cutoff,
        StockPrice.close_price > 0,
    ).order_by(StockPrice.symbol, StockPrice.timestamp).all()
    closes = defaultdict(list)
    for s, c in rows:
        closes[s].append(c)
    out = {}
    for s, series in closes.items():
        cur = series[-1]
        out[s] = {
            "price": cur,
            "low_52w": min(series),
            "high_52w": max(series),
            "sma20": sum(series[-20:]) / min(20, len(series)),
            "sma50": sum(series[-50:]) / min(50, len(series)),
            "mom_3m": (cur - series[-63]) / series[-63] * 100
            if len(series) >= 63 and series[-63] else 0.0,
        }
    return out


def action(gain_loss_pct, st, watch=None):
    """Copy of dashboard/portfolio._holding_action (keeps streamlit out)."""
    price = st["price"]
    losing = gain_loss_pct is not None and gain_loss_pct < 0
    if watch is not None and watch.stop_loss and price <= watch.stop_loss:
        return "Sell - stop hit"
    if (watch is not None and watch.target_price and price >= watch.target_price
            and gain_loss_pct is not None and gain_loss_pct > 0):
        return "Trim - target hit"
    mom = st["mom_3m"]
    falling = mom < -5 or (price <= st["low_52w"] * 1.02 and mom <= 0)
    if losing and gain_loss_pct <= -15 and falling and price <= st["sma20"]:
        return "Sell - still falling"
    if losing and mom > 0 and price >= st["sma20"]:
        return "Buy - recovering"
    if (gain_loss_pct is not None and gain_loss_pct > 0
            and price >= st["sma50"] and mom > 0):
        return "Buy - uptrend"
    if losing:
        return "Hold - watch"
    return "Hold"


def main() -> int:
    db = SessionLocal()
    held = {h.symbol for h in db.query(PortfolioHolding).all()}
    watched = {w.symbol for w in db.query(WatchlistItem).filter(
        WatchlistItem.is_active == True).all()}

    print("=" * 72)
    print("MONEYWEB TODAY'S MOVERS (last trade day)")
    print("=" * 72)
    res = MoneywebCollector().get_winners_and_losers()
    if res is None:
        print("  Moneyweb movers feed unreachable.")
    else:
        winners, losers = res
        mover_syms = {m["Symbol"] for m in winners[:15] + losers[:15]}
        mstats = stats_for(db, sorted(mover_syms))
        for label, movers in (("WINNERS", winners), ("LOSERS", losers)):
            print(f"\n  {label}")
            for m in movers[:15]:
                s = m["Symbol"]
                flags = []
                if s in held:
                    flags.append("HELD")
                if s in watched:
                    flags.append("watched")
                st = mstats.get(s)
                ctx = ""
                if st:
                    off_low = (st["price"] - st["low_52w"]) / st["low_52w"] * 100
                    off_high = (st["price"] - st["high_52w"]) / st["high_52w"] * 100
                    ctx = (f" | {off_low:+.0f}% off 52wL {off_high:+.0f}% off 52wH"
                           f" | 3m {st['mom_3m']:+.0f}%")
                flag = f"  [{','.join(flags)}]" if flags else ""
                print(f"  {s:7s} {str(m.get('Name') or '')[:34]:34s} "
                      f"{m.get('Change') or 0:+6.2f}%{ctx}{flag}")

    print()
    print("=" * 72)
    print("YOUR HOLDINGS - ACTION SIGNALS (stored closes)")
    print("=" * 72)
    holdings = [h for h in db.query(PortfolioHolding).all()
                if is_jse_tracked_account(h.account_type)
                and h.symbol not in EXCLUDED_PORTFOLIO_SYMBOLS]
    syms = sorted({h.symbol for h in holdings})
    prices = get_latest_and_previous_prices(db, syms)
    stats = stats_for(db, syms)
    watch_map = {w.symbol: w for w in db.query(WatchlistItem).filter(
        WatchlistItem.is_active == True).all()}
    rows = []
    for h in holdings:
        latest, _prev = prices.get(h.symbol, (None, None))
        price = latest.close_price if latest else (h.current_price or h.purchase_price)
        st = stats.get(h.symbol)
        if not st or not price:
            continue
        cost = h.purchase_price or 0
        gain_pct = (price - cost) / cost * 100 if cost else None
        rows.append((h.symbol, h.account_type, price, gain_pct,
                     action(gain_pct, st, watch_map.get(h.symbol)), st))
    order = {"Buy": 0, "Hold - watch": 1, "Hold": 2, "Trim": 3, "Sell": 4}
    rows.sort(key=lambda r: (order.get(r[4].split(" -")[0].split(" ")[0], 9), r[0]))
    for s, acc, price, gain, act, st in rows:
        gp = f"{gain:+6.1f}%" if gain is not None else "   n/a "
        print(f"  {s:7s} {acc:8s} R{price:>10,.2f}  cost {gp}  ->  {act:20s}"
              f"  (3m {st['mom_3m']:+.0f}%, "
              f"{(st['price']-st['low_52w'])/st['low_52w']*100:+.0f}% off 52wL)")

    if "--skip-scan" in sys.argv:
        return 0

    print()
    print("=" * 72)
    print("PENNY SCAN - TOP SCORES (live Yahoo, sub-R10 candidates)")
    print("=" * 72)
    from app.services.penny_scan import scan_penny_stocks
    results, scanned_at, error, missing = scan_penny_stocks()
    if error:
        print(f"  scan failed: {error}")
        return 1
    from app.services.penny_scan import is_dormant
    for r in results[:15]:
        held_tag = " [HELD]" if r["symbol"] in held else ""
        dormant = "  dormant" if is_dormant(r) else ""
        print(f"  {r['symbol']:7s} score {r['score']:3d}  "
              f"R{r['price'] or 0:>8,.2f}  setup={r['setup']:15s}  "
              f"RSI {r['rsi'] or 0:5.1f}  3m {r['mom_3m']:+.0f}%  "
              f"{r['off_low']:+.0f}% off 52wL"
              f"  last trade {r.get('last_trade')}{dormant}{held_tag}")
    print(f"\n  scanned {len(results)} candidates at "
          f"{scanned_at:%Y-%m-%d %H:%M}Z; {len(missing or [])} no-data")
    return 0


if __name__ == "__main__":
    sys.exit(main())
