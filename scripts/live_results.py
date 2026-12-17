"""Real results of the live bot, from its own log (live_fills.csv). The live runner sizes bets and stops on these; the
dashboard shows them. Conservative: a loss counts at once, a locked profit only once its game is over, and a contract
left unhedged counts as a total loss until Kalshi settles the market."""
import csv
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

SETTLE_AFTER = timedelta(hours=4)  # same as trader.SETTLE_AFTER
ARIZONA = timezone(timedelta(hours=-7))  # the loss stop's day is the owner's day (no daylight saving)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _t(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def per_fill(rows):
    """One dict per Kalshi fill. A fill can have several log rows (first try, then retries): hedges add up, its Kalshi
    fee counts once."""
    groups = {}
    for r in rows:
        groups.setdefault(r["fill_id"], []).append(r)
    out = []
    for fid, g in groups.items():
        a = g[0]
        qty, px, fee = _f(a["fill_qty"]), _f(a["fill_px"]), _f(a["kalshi_fee"])
        hedged = min(qty, sum(_f(r["hedged_qty"]) for r in g))
        spend = sum(_f(r["hedged_qty"]) * _f(r["hedge_avg_px"]) for r in g)
        pfee = sum(_f(r["pmus_fee"]) for r in g)
        left = round(qty - hedged, 4)
        left = left if left >= 0.01 else 0.0
        out.append(dict(first=a, rows=g, fill_id=fid, ticker=a["ticker"], side=a["raw_side"], qty=qty, px=px, hedged=hedged,
                        spend=spend, fees=fee + pfee, left=left, locked=(1 - px) * hedged - spend - pfee - fee,
                        filled_at=_t(a["fill_ts"]), event_time=a.get("event_time") or ""))
    return out


def read(path, mode="live"):
    p = Path(path)
    if not p.exists():
        return []
    with p.open(newline="") as fh:
        return per_fill([r for r in csv.DictReader(fh) if r.get("mode") == mode])


def game_over(x, now):
    return bool(x["event_time"]) and _t(x["event_time"]) + SETTLE_AFTER <= now


def value(x, now, settled):
    """What one fill counts for right now. settled: {ticker: YES settlement, 0..1}."""
    v = x["locked"] if x["locked"] < 0 or game_over(x, now) else 0.0
    if x["left"]:
        yes = settled.get(x["ticker"])
        worth = 0.0 if yes is None else (yes if x["side"] == "yes" else 1 - yes)
        v += x["left"] * (worth - x["px"])
    return v


def totals(fills, now, settled):
    """(result since going live, result of today's fills), today being the Arizona day."""
    day = now.astimezone(ARIZONA).date()
    vals = [(x, value(x, now, settled)) for x in fills]
    return sum(v for _, v in vals), sum(v for x, v in vals if x["filled_at"].astimezone(ARIZONA).date() == day)


def whole(n):
    return math.floor(n + 1e-9)
