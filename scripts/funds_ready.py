"""Is it time for the owner to consider adding money? (He asked on 2026-12-27 to be told.) Agreed test, all three:
  1. FILLS or more real orders filled for a contract or more, resting on Polymarket US, the last FILLS of them fully hedged
  2. everything filled in that direction adds up to more than $0, counted like the loss stops do (live_results.value)
  3. cash is still short: for MARKETS or more markets, the bot's latest decision in the last day was a skip for lack of cash
hedger.py asks before each copy of the logs and nothing is remembered, so the email only goes out while the test is true.
stop_alert.py sends it once, from its hourly check. This only reads: it never moves money and never touches the live bot."""
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import live_results
import stop_alert

FILLS, MARKETS = 10, 5
SINCE = "2026-12-27T17:21:17"  # first start of this direction
NAMES = {"0": "football, hockey and soccer", "3": "basketball"}


def cash_short(detail):
    """Where cash was short, from the text of a skip, or None."""
    m = re.search(r"Kalshi cash on exchange (\d+)", detail)
    if m:
        return f"Kalshi, {NAMES.get(m[1], 'exchange ' + m[1])}"
    return "Polymarket US" if "buying power" in detail else None


def check(data_dir, now):
    """dict(ready, fills, games, hedged, total, short, full) from the live bot's own logs."""
    d = Path(data_dir)
    st = json.loads((d / "live_state.json").read_text())
    fills = [x for x in live_results.per_fill([r for r in live_results.rows(d / "live_fills.csv") if r["mode"] == "live"])
             if not live_results.on_kalshi(x["ticker"]) and x["first"]["fill_ts"] >= SINCE]
    orders = defaultdict(list)  # an order that fills in pieces is one fill here, not many
    for x in fills:
        orders[x["first"]["kalshi_order_id"] or x["fill_id"]].append(x)
    big = sorted((o for o in orders.values() if sum(x["qty"] for x in o) >= 1), key=lambda o: max(x["filled_at"] for x in o))
    # the game part of the market's name: asc-nba-lal-bos-2026-12-28-pos-3pt5 -> nba-lal-bos-2026-12-28
    games = {re.sub(r"^[a-z]+-(.*?\d{4}-\d\d-\d\d).*$", r"\1", o[0]["ticker"]) for o in big}
    total = sum(live_results.value(x, now, st.get("settled", {})) for x in fills)
    day = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    last = {}  # market -> why it was last skipped, "" if it was placed after all
    with (d / "live_orders.csv").open(newline="") as fh:
        for r in csv.DictReader(fh):
            if r["ts"] >= day and r["mode"] == "live" and r["venue"] == "polymarket_us" and \
                    (r["action"] == "skip" or r["action"] == "place" and r["ok"] == "1"):
                last[r["market"]] = r["detail"] if r["action"] == "skip" else ""
    short = Counter(w for w in map(cash_short, last.values()) if w)
    hedged = all(not x["left"] for o in big[-FILLS:] for x in o)
    return dict(ready=len(big) >= FILLS and hedged and total > 0 and sum(short.values()) >= MARKETS,
                fills=len(big), games=len(games), hedged=hedged, total=round(total, 2), short=dict(short.most_common()),
                full=sum("orders waiting" in w for w in last.values()))


def notice(data_dir, status, now=None):
    """What the email needs while the test is true and nothing is wrong with the bot, else None."""
    now = now or datetime.now(timezone.utc)
    if stop_alert.problem(status, now):
        return None
    c = check(data_dir, now)
    return dict(c, at=now.strftime("%Y-%m-%dT%H:%M:%SZ")) if c["ready"] else None


if __name__ == "__main__":
    import sys
    print(check(sys.argv[1], datetime.now(timezone.utc)))
