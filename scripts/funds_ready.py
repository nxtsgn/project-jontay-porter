"""Is it time for the owner to consider adding money? (He asked on 2026-12-27 to be told.) Agreed test, all three:
  1. the last FILLS real fills of a contract or more, orders resting on Polymarket US, were all fully hedged
  2. everything filled in that direction adds up to more than $0, counted like the loss stops do (live_results.value)
  3. the bot still skips orders for lack of cash: MARKETS or more markets in the last day
hedger.py asks before each copy of the logs. The first "yes" is kept in funds_ready.json, so there is one email, ever, until a
person deletes that file (and the GitHub issue). It only reads: it never moves money and never touches the live bot."""
import csv
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import live_results

FILLS, MARKETS = 10, 5
SINCE = "2026-12-27T17:21:17"  # first start of this direction
NAMES = {"0": "football, hockey and soccer", "3": "basketball"}


def check(data_dir, now):
    """dict(ready, fills, hedged, total, short) from the live bot's own logs."""
    d = Path(data_dir)
    st = json.loads((d / "live_state.json").read_text())
    fills = [x for x in live_results.per_fill([r for r in live_results.rows(d / "live_fills.csv") if r["mode"] == "live"])
             if not live_results.on_kalshi(x["ticker"]) and x["first"]["fill_ts"] >= SINCE]
    big = sorted((x for x in fills if x["qty"] >= 1), key=lambda x: x["filled_at"])
    total = sum(live_results.value(x, now, st.get("settled", {})) for x in fills)
    day = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    short = defaultdict(set)
    with (d / "live_orders.csv").open(newline="") as fh:
        for r in csv.DictReader(fh):
            if r["ts"] >= day and r["mode"] == "live" and r["action"] == "skip" and r["venue"] == "polymarket_us":
                m = re.search(r"Kalshi cash on exchange (\d+)", r["detail"])
                where = f"Kalshi, {NAMES.get(m[1], 'exchange ' + m[1])}" if m else "Polymarket US" if "buying power" in r["detail"] else ""
                if where:
                    short[where].add(r["market"])
    hedged = all(not x["left"] for x in big[-FILLS:])
    counts = {k: len(v) for k, v in sorted(short.items(), key=lambda kv: -len(kv[1]))}
    return dict(ready=len(big) >= FILLS and hedged and total > 0 and len(set().union(*short.values())) >= MARKETS,
                fills=len(big), hedged=hedged, total=round(total, 2), short=counts)


def latched(data_dir, now=None):
    """What the email needs once the test has passed for the first time, else None."""
    kept = Path(data_dir) / "funds_ready.json"
    if kept.exists():
        return json.loads(kept.read_text())
    now = now or datetime.now(timezone.utc)
    c = check(data_dir, now)
    if not c["ready"]:
        return None
    c["at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    kept.write_text(json.dumps(c) + "\n")
    return c


if __name__ == "__main__":
    import sys
    print(check(sys.argv[1], datetime.now(timezone.utc)))
