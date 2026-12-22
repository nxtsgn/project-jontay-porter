"""Practice test of the REVERSE direction: rest one leg on Polymarket US (makers pay no fee there), and when it fills,
buy the other leg on Kalshi at once (Kalshi taker fee). PRACTICE MODE: sends no orders.

Two halves:

 1. PLAN (collector, every run): plan_reverse() builds the mirror image of maker_sim.plan(): for every Kalshi/Polymarket US
    pair on the same quantity, rest the Polymarket US leg 1c above its best bid (tick is 0.01) and require the plan to
    clear min_edge after the Kalshi taker fee, sized against the real Kalshi book (min_hedge_depth_multiple applies).
    Saved to data/paper/reverse_plans.csv, replaced every run (unfilled plans are treated as cancelled).

 2. WATCH (Oracle server, always on): `python3 scripts/reverse_sim.py --data-dir ~/hedger-data` reads the newest
    reverse_plans.csv from the price-data branch (the hedger already fetches it every 20 s), subscribes to Polymarket US's
    trade stream for those markets (scripts/pmus_ws.py, needs the read-only API key in ~/.config/jontay/pmus.env), and
    counts a fill the same way maker_sim does for Kalshi: a taker trading into our side at or through our price while
    the order was up. On each fill it reads the live Kalshi book and "buys" the hedge at no worse than plan price +
    max_hedge_slippage_cents. Results: reverse_hedges.csv in the hedger-data worktree (pushed by hedger.py).
    cancel_if_hedge_moves applies too: orders are pulled when the Kalshi hedge price makes the trade a loser.

Conservative choices: Polymarket US maker rebates are not counted (maker fee taken as 0, never negative); the hedge
pays the Kalshi taker fee rounded up per order; a fill in the first DEFAULT_DELAY_S after the plan doesn't count
(a real order isn't up yet); trade quantity is capped at our order size; we assume we're first in line at our price
(we'd be the new best bid), which is the same assumption the Kalshi-side test makes.

Polymarket US price convention: every trade's price is the YES (long) price; taker.side is BUY/SELL on the YES book.
A resting YES bid at p fills when a taker SELLs at <= p. A resting NO bid at p is a YES offer at 1 - p, which fills
when a taker BUYs at >= 1 - p.
"""
import argparse
import csv
import json
import math
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from find_arbs import f, fee, groups, rank  # noqa: E402
from maker_sim import DEFAULT_DELAY_S, KALSHI, ORDER_LIFETIME_S, PAPER, _write, epoch, get, rule  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REV_PLANS = PAPER / "reverse_plans.csv"
REV_PLAN_FIELDS = ["placed_ts", "sport", "game_date", "teams", "market_type", "player", "event_time",
                   "rest_id", "rest_norm_side", "rest_raw_side", "rest_line", "rest_px", "rest_bid", "rest_ask",
                   "hedge_id", "hedge_norm_side", "hedge_raw_side", "hedge_line", "hedge_px_at_plan", "hedge_fee_coef",
                   "contracts", "edge_at_plan", "middle"]
LOG_FIELDS = ["placed_ts", "sport", "market_type", "player", "event_time", "rest_id", "rest_raw_side", "rest_px", "order_qty",
              "hedge_id", "hedge_raw_side", "hedge_plan_px", "hedge_limit_px", "trade_id", "fill_ts", "seen_ts", "hedged_ts",
              "seconds_fill_to_hedge", "fill_qty", "hedged_qty", "hedge_avg_px", "unhedged_qty", "kalshi_fee",
              "locked_pnl", "status"]
TICK = 0.01
MIN_HEDGE = 1.0  # contracts: smaller fills wait and are hedged together (see Watcher.on_trade)
STOP_BEFORE_START_S = 10 * 60


# ------------------------------------------------------------------ planning (runs in the collector)
def kalshi_levels(ticker, raw_side):
    """Kalshi book for BUYING raw_side, as [(price, qty)] cheapest first. Kalshi lists bids only: buying YES at p means
    matching a NO bid at 1 - p (and vice versa)."""
    d = get(f"{KALSHI}/markets/{ticker}/orderbook", {})
    ob = (d or {}).get("orderbook_fp") or {}
    other = ob.get(("no" if raw_side == "yes" else "yes") + "_dollars") or []
    return sorted((round(1 - float(p), 4), float(q)) for p, q in other)


def taker_cost(px, coef):
    return coef * px * (1 - px)


def plan_reverse(rows, ts, min_edge=0.01, budget=50.0, max_spread=0.25, max_plans=150, max_book_checks=150, min_contracts=5):
    best = {}
    for key, rs in groups(rows, ts, max_spread).items():
        ks = [r for r in rs if r["venue"] == "kalshi"]
        ps = [r for r in rs if r["venue"] == "polymarket_us"]
        for p in ps:
            for k in ks:
                for rest_side, a, b in (("yes", p, k), ("no", k, p)):
                    # hedge = YES on a (line L1) + NO on b (line L2), needs L1 <= L2; the Polymarket US leg is p
                    if f(a["line"]) > f(b["line"]):
                        continue
                    bid, ask = f(p[f"{rest_side}_bid"]), f(p[f"{rest_side}_ask"])
                    if bid is None or ask is None:
                        continue
                    px = round(bid + TICK, 2)
                    if not (0 < px < ask):
                        continue
                    hedge_side = "no" if rest_side == "yes" else "yes"
                    hp = f(k[f"{hedge_side}_ask"])
                    coef = f(k["fee_coef"]) or 0.07
                    c = math.floor(min(budget / px, budget / hp))
                    if c < 1:
                        continue
                    edge = 1 - px - hp - fee("kalshi", coef, hp, c) / c
                    if edge < min_edge:
                        continue
                    flip = lambda r, s: s if not int(r.get("flipped") or 0) else ("no" if s == "yes" else "yes")  # noqa: E731
                    o = dict(placed_ts=ts, sport=key[0], game_date=key[1], teams=key[2], market_type=key[3],
                             player=p["player"] or k["player"], event_time=min(k["event_time"], p["event_time"]),
                             rest_id=p["market_id"], rest_norm_side=rest_side, rest_raw_side=flip(p, rest_side),
                             rest_line=f(p["line"]), rest_px=px, rest_bid=bid, rest_ask=ask,
                             hedge_id=k["market_id"], hedge_norm_side=hedge_side, hedge_raw_side=flip(k, hedge_side),
                             hedge_line=f(k["line"]), hedge_px_at_plan=hp, hedge_fee_coef=coef,
                             contracts=c, edge_at_plan=round(edge, 4), middle=f(a["line"]) < f(b["line"]))
                    slot = (p["market_id"], rest_side)
                    if slot not in best or o["edge_at_plan"] > best[slot]["edge_at_plan"]:
                        best[slot] = o
    # size against the real Kalshi book: only as many contracts as 1/mult of the profitable depth
    checked, mult = [], max(1.0, float(rule("min_hedge_depth_multiple", 1.0)))
    top = sorted(best.values(), key=lambda o: rank(o, o["edge_at_plan"]))[:max_book_checks]
    # Books read 8 at a time: one by one this took ~40 s and pushed collector runs past their 2-minute slot (2026-12-10).
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        books = list(pool.map(lambda o: kalshi_levels(o["hedge_id"], o["hedge_raw_side"]), top))
    for o, book in zip(top, books):
        need, depth, usable = o["contracts"], 0.0, []
        for px, qty in book:
            if 1 - o["rest_px"] - px - taker_cost(px, o["hedge_fee_coef"]) < min_edge or depth >= need * mult:
                break
            take = min(need * mult - depth, qty)
            usable.append((px, take))
            depth += take
        c = math.floor(min(need, depth / mult))
        if c < min_contracts:
            continue
        got = spend = 0.0
        for px, qty in usable:
            take = min(c - got, qty)
            got, spend = got + take, spend + take * px
            if got >= c:
                break
        hp = spend / got
        edge = 1 - o["rest_px"] - hp - fee("kalshi", o["hedge_fee_coef"], hp, c) / c
        if edge >= min_edge:
            checked.append(dict(o, contracts=c, hedge_px_at_plan=round(hp, 4), edge_at_plan=round(edge, 4)))
    out, per = [], {}
    for o in sorted(checked, key=lambda o: rank(o, o["edge_at_plan"])):
        if per.get(o["sport"], 0) < 60 and len(out) < max_plans:
            per[o["sport"]] = per.get(o["sport"], 0) + 1
            out.append(o)
    return out


def step(rows, ts):
    """Called by collect_prices.py once per run: replace the reverse plans."""
    new = plan_reverse(rows, ts)
    _write(REV_PLANS, REV_PLAN_FIELDS, new, "w")
    _write(PAPER / "reverse_runs.csv", ["ts_utc", "plans"], [dict(ts_utc=ts, plans=len(new))], "a")
    print(f"reverse test: {len(new)} plans resting on Polymarket US")
    return new


# ------------------------------------------------------------------ watching (runs on the Oracle server)
def matches(o, tr):
    """Would this Polymarket US trade have filled our resting order? tr from pmus_ws.parse_trade."""
    if o["rest_raw_side"] == "yes":  # our YES bid at px: a taker selling YES at <= px
        return tr["taker_side"] == "ORDER_SIDE_SELL" and tr["px"] <= o["rest_px"] + 1e-9
    # our NO bid at px == a YES offer at 1 - px: a taker buying YES at >= 1 - px
    return tr["taker_side"] == "ORDER_SIDE_BUY" and tr["px"] >= 1 - o["rest_px"] - 1e-9


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def branch_plans():
    r = subprocess.run(["git", "show", "origin/price-data:data/paper/reverse_plans.csv"], cwd=ROOT,
                       capture_output=True, text=True, timeout=60)
    return list(csv.DictReader(r.stdout.splitlines())) if r.returncode == 0 else []


class Watcher:
    def __init__(self, data_dir):
        self.log = Path(data_dir) / "reverse_hedges.csv"
        self.orders, self.run_ts, self.seen, self.subscribed = {}, None, set(), set()
        self.ws, self.ws_born, self.rr = None, 0.0, 0
        self.used = {}  # (ticker, side, px) -> (time, qty) taken by practice hedges in the last minute

    def connect(self):
        from pmus_ws import MarketSocket
        if self.ws:
            self.ws.close()
        self.ws, self.ws_born, self.subscribed = MarketSocket(), time.time(), set()
        self.ws.s.settimeout(1)
        self.subscribe()

    def subscribe(self):
        want = sorted({o["rest_id"] for o in self.orders.values()} - self.subscribed)
        for i in range(0, len(want), 100):
            self.ws.n += 1
            self.ws.send_json({"subscribe": {"request_id": f"t{self.ws.n}", "subscription_type": 3,
                                             "market_slugs": want[i:i + 100]}})
        self.subscribed |= set(want)

    def sync(self):
        plans = branch_plans()
        if not plans or plans[0]["placed_ts"] == self.run_ts:
            return
        ts = plans[0]["placed_ts"]
        placed = epoch(ts)
        live = placed + DEFAULT_DELAY_S
        for o in self.orders.values():  # the new run's orders replace the old ones once they go out
            o["until"] = min(o["until"], live)
        slip = float(rule("max_hedge_slippage_cents", 3.0)) / 100
        for p in plans:
            until = placed + ORDER_LIFETIME_S
            if p.get("event_time"):
                until = min(until, epoch(p["event_time"]) - STOP_BEFORE_START_S)
            self.orders[(ts, p["rest_id"], p["rest_raw_side"])] = dict(
                p, placed=placed, live_from=live, until=until, rest_px=float(p["rest_px"]), filled=0.0,
                order_qty=float(p["contracts"]), hedge_fee_coef=float(p["hedge_fee_coef"]),
                hedge_limit=round(min(0.99, float(p["hedge_px_at_plan"]) + slip), 4))
        self.run_ts = ts
        # Polymarket US caps subscriptions per connection (~15; "max subscriptions per connection reached" on 2026-12-09),
        # so instead of adding a subscription per run, open a fresh socket with just the markets still watched.
        if self.ws and {o["rest_id"] for o in self.orders.values()} - self.subscribed:
            self.prune(time.time())
            try:
                self.connect()
            except Exception as e:  # noqa: BLE001  (the run loop retries)
                print(f"WARN reconnect: {e}", file=sys.stderr)
                self.ws = None
        print(f"{now_iso()} watching {len(plans)} reverse plans from run {ts}")

    def prune(self, t):
        self.flush(t)
        for k, o in list(self.orders.items()):
            if o["until"] + 120 < t:
                del self.orders[k]

    def on_trade(self, tr):
        if not tr or tr.get("id") in self.seen:
            return
        self.seen.add(tr.get("id"))
        tt = epoch(tr["ts"][:19] + "Z")
        for o in self.orders.values():
            if o["rest_id"] != tr["slug"] or not (o["live_from"] <= tt <= o["until"]) or not matches(o, tr):
                continue
            qty = min(tr["qty"], o["order_qty"] - o["filled"])
            if qty <= 0:
                continue
            o["filled"] += qty
            # Dust (2026-12-10): Polymarket US trades fractions down to 0.01 contracts, and hedging each one on Kalshi
            # pays a fee rounded up to 1c per order, so 0.01-contract hedges lost 1-2c apiece. A real bot collects
            # small fills and hedges once at least MIN_HEDGE contracts are waiting; what's left when the order ends
            # is hedged then (flush), fee rounding and all.
            if not o.get("pending"):
                o["pending_tr"] = tr  # the batch's first fill: its time is when the exposure started
            o["pending"] = o.get("pending", 0.0) + qty
            if o["pending"] >= MIN_HEDGE - 1e-9:
                self.hedge_pending(o)
            break

    def hedge_pending(self, o):
        qty, tr = o.pop("pending", 0.0), o.pop("pending_tr", None)
        if qty > 1e-9 and tr:
            self.record(o, tr, qty)

    def flush(self, t):
        """Hedge leftover small fills of orders that have ended."""
        for o in self.orders.values():
            if o.get("pending") and o["until"] < t:
                self.hedge_pending(o)

    def record(self, o, tr, qty):
        seen = now_iso()
        t = time.time()
        self.used = {k: v for k, v in self.used.items() if t - v[0] < 60}
        left, got, spend = qty, 0.0, 0.0
        for px, avail in kalshi_levels(o["hedge_id"], o["hedge_raw_side"]):
            if left <= 1e-9 or px > o["hedge_limit"] + 1e-9:
                break
            key = (o["hedge_id"], o["hedge_raw_side"], px)
            take = min(left, max(0.0, avail - self.used.get(key, (t, 0.0))[1]))
            if take > 0:
                self.used[key] = (t, self.used.get(key, (t, 0.0))[1] + take)
            got, spend, left = got + take, spend + take * px, left - take
        hedged = now_iso()
        avg = spend / got if got else None
        kfee = fee("kalshi", o["hedge_fee_coef"], avg, max(1, math.ceil(got))) if got else 0.0
        locked = (1 - o["rest_px"] - avg) * got - kfee if got else 0.0  # Polymarket US maker fee: 0 (rebate not counted)
        row = dict(placed_ts=o["placed_ts"], sport=o["sport"], market_type=o["market_type"], player=o.get("player", ""),
                   event_time=o.get("event_time", ""), rest_id=o["rest_id"], rest_raw_side=o["rest_raw_side"],
                   rest_px=o["rest_px"], order_qty=o["order_qty"], hedge_id=o["hedge_id"], hedge_raw_side=o["hedge_raw_side"],
                   hedge_plan_px=o["hedge_px_at_plan"], hedge_limit_px=o["hedge_limit"], trade_id=tr.get("id"),
                   fill_ts=tr["ts"], seen_ts=seen, hedged_ts=hedged,
                   seconds_fill_to_hedge=epoch(hedged) - epoch(tr["ts"][:19] + "Z"), fill_qty=round(qty, 2),
                   hedged_qty=round(got, 2), hedge_avg_px=round(avg, 4) if avg else "", unhedged_qty=round(left, 2),
                   kalshi_fee=kfee, locked_pnl=round(locked, 2),
                   status="hedged" if left <= 1e-9 else ("PARTIAL" if got else "UNHEDGED"))
        new = not self.log.exists()
        with self.log.open("a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=LOG_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)
        print(f"{seen} reverse fill {qty:g} @ {o['rest_px']} {o['rest_id']} {o['rest_raw_side']} -> {row['status']} "
              f"{got:g} @ {row['hedge_avg_px']} on Kalshi in {row['seconds_fill_to_hedge']}s, locked ${row['locked_pnl']:+.2f}")

    def check_hedges(self, t):
        """Pull orders whose Kalshi hedge moved far enough to make the trade a loser (cancel_if_hedge_moves)."""
        if not rule("cancel_if_hedge_moves", False):
            return
        live = [o for o in self.orders.values() if o["until"] > t and o["filled"] < o["order_qty"] - 1e-9]
        line = float(rule("cancel_below_edge_cents", 0.0)) / 100
        for i in range(min(10, len(live))):
            o = live[(self.rr + i) % len(live)]
            lv = kalshi_levels(o["hedge_id"], o["hedge_raw_side"])
            if lv and 1 - o["rest_px"] - lv[0][0] - taker_cost(lv[0][0], o["hedge_fee_coef"]) < line:
                o["until"] = t
        self.rr = (self.rr + 10) % max(1, len(live))


def run(data_dir):
    from pmus_ws import parse_trade
    w = Watcher(data_dir)
    last_sync = last_check = 0.0
    head = lambda: subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout  # noqa: E731
    start_head, last_head = head(), time.time()
    print(f"{now_iso()} reverse watcher started (practice mode, sends no orders)")
    while True:
        t = time.time()
        if t - last_sync >= 20:
            w.sync()
            w.prune(t)
            last_sync = t
        if w.ws is None or t - w.ws_born > 3600:  # fresh socket hourly drops subscriptions for finished games
            try:
                w.connect()
            except Exception as e:  # noqa: BLE001
                print(f"WARN connect: {e}", file=sys.stderr)
                w.ws = None
                time.sleep(15)
                continue
        if t - last_head >= 300:  # hedger.py pulls new code from main; restart on it (systemd brings us back)
            last_head = t
            if head() != start_head:
                print("code updated; exiting so systemd restarts on the new version")
                return
        if t - last_check >= 5:
            try:
                w.check_hedges(t)
            except Exception as e:  # noqa: BLE001
                print(f"WARN hedge check: {e}", file=sys.stderr)
            last_check = t
        try:
            msg = w.ws.recv()
        except socket.timeout:
            continue
        except Exception as e:  # noqa: BLE001  (dropped socket: reconnect; trades missed meanwhile are lost, not guessed)
            print(f"WARN socket: {e}", file=sys.stderr)
            w.ws = None
            continue
        if "error" in msg and "already subscribed" not in str(msg.get("error")):
            print(f"WARN ws: {str(msg)[:200]}", file=sys.stderr)
        tr = parse_trade(msg)
        if tr:
            tr["id"] = (msg.get("trade") or {}).get("id")
            w.on_trade(tr)
        if len(w.seen) > 200000:
            w.seen = set()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", help="hedger-data worktree; run the always-on watcher")
    ap.add_argument("--plan", help="plan from this snapshot file only (no writes)")
    a = ap.parse_args()
    if a.data_dir:
        return run(a.data_dir)
    import glob
    import gzip
    path = a.plan or sorted(glob.glob(str(ROOT / "data" / "prices" / "prices_us_*.csv.gz")))[-1]
    rows = list(csv.DictReader(gzip.open(path, "rt")))
    ts = max(r["ts_utc"] for r in rows)
    ps = plan_reverse([r for r in rows if r["ts_utc"] == ts], ts)
    print(f"{len(ps)} reverse plans from {path} @ {ts}")
    for o in ps[:15]:
        print(f"  edge {o['edge_at_plan']:+.3f} x{o['contracts']} {o['sport']} {o['market_type']:<8}{o['player'] or o['teams']:<20} "
              f"rest PM-US {o['rest_id']} {o['rest_raw_side']} @{o['rest_px']} (book {o['rest_bid']}/{o['rest_ask']}), "
              f"take Kalshi {o['hedge_id']} {o['hedge_raw_side']} @{o['hedge_px_at_plan']}")


if __name__ == "__main__":
    main()
