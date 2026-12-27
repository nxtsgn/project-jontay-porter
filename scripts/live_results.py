"""Real results of the live bot, from its own log (live_fills.csv). The live runner sizes bets and stops on these; the
dashboard shows them. Conservative: a loss counts at once, a locked profit only once its game is over, and a contract
left unhedged counts as a total loss until Kalshi settles the market.

Anything in a row that can't be right raises: a damaged number must never read as 0, which would hide a loss from the stops.
The live runner keeps its own copy of every row and places nothing new when the two differ (Runner.check_log)."""
import csv
import io
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

SETTLE_AFTER = timedelta(hours=4)  # same as trader.SETTLE_AFTER
ARIZONA = timezone(timedelta(hours=-7))  # the loss stop's day is the owner's day (no daylight saving)


MODES = {"live", "dry_run", "kalshi-demo"}


def _n(r, k, lo=None, hi=None):
    """One number from a row, or ValueError: missing, not a number, nan/inf, or outside lo..hi."""
    try:
        v = float(r[k])
    except (KeyError, TypeError, ValueError):
        v = math.nan
    if not math.isfinite(v) or (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ValueError(f"fill {r.get('fill_id')}: {k} is {r.get(k)!r}")
    return v


def on_kalshi(market):
    """Kalshi tickers start with KX; Polymarket US slugs are lower case."""
    return market.startswith("KX")


def pair(rest_market, hedge_market):
    """(Kalshi ticker, Polymarket US slug) of a hedge, whichever leg rested."""
    return (rest_market, hedge_market) if on_kalshi(rest_market) else (hedge_market, rest_market)


def _hedge(r, fee_col):
    """(contracts hedged, price, fee) of one row. Price and fee are blank only when nothing was hedged."""
    got = _n(r, "hedged_qty", 0)
    return (got, _n(r, "hedge_avg_px", 0, 1), _n(r, fee_col)) if got else (0.0, 0.0, 0.0)


def _t(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def per_fill(rows):
    """One dict per fill of a resting order (on either venue: "ticker" is the market it rested in). A fill can have several log
    rows (first try, then retries): hedges add up, the fill's own fee counts once."""
    groups = {}
    for r in rows:
        groups.setdefault(r["fill_id"], []).append(r)
    out = []
    for fid, g in groups.items():
        a = g[0]
        if not fid or not a["ticker"] or a["raw_side"] not in ("yes", "no"):
            raise ValueError(f"fill {fid!r}: market {a['ticker']!r}, side {a['raw_side']!r}")
        rest_fee, hedge_fee = ("kalshi_fee", "pmus_fee") if on_kalshi(a["ticker"]) else ("pmus_fee", "kalshi_fee")
        qty, px, fee = _n(a, "fill_qty", 1e-9), _n(a, "fill_px", 0, 1), _n(a, rest_fee)
        if any((_n(r, "fill_qty"), _n(r, "fill_px")) != (qty, px) for r in g):
            raise ValueError(f"fill {fid}: its rows disagree")
        legs = [_hedge(r, hedge_fee) for r in g]
        hedged = min(qty, sum(n for n, _, _ in legs))
        spend = sum(n * p for n, p, _ in legs)
        pfee = sum(c for _, _, c in legs)
        left = round(qty - hedged, 4)
        left = left if left >= 0.01 else 0.0
        out.append(dict(first=a, rows=g, fill_id=fid, ticker=a["ticker"], side=a["raw_side"], qty=qty, px=px, hedged=hedged,
                        spend=spend, fees=fee + pfee, left=left, locked=(1 - px) * hedged - spend - pfee - fee,
                        filled_at=_t(a["fill_ts"]), event_time=a.get("event_time") or ""))
    return out


def as_text(row, fields):
    """A row the way it comes back from the csv file."""
    return {k: "" if row.get(k) is None else str(row[k]) for k in fields}


def parse(text):
    """The rows of a fill log, every mode. A row with a damaged mode raises: it would otherwise just drop out."""
    out = list(csv.DictReader(io.StringIO(text, newline=""), strict=True))
    for r in out:
        if r.get("mode") not in MODES or None in r or None in r.values():
            raise ValueError(f"unreadable row in live_fills.csv: {str(list(r.values()))[:120]}")
    return out


def rows(path):
    p = Path(path)
    return parse(p.read_bytes().decode()) if p.exists() else []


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
