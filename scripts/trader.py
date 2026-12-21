"""Trading engine, PRACTICE MODE. Applies config/trading_rules.json to each run's opportunities and builds the exact orders
it would send, but sends nothing. Runs inside the collector (collect_prices.py calls cycle()) every ~5 minutes.

What it does each run:
  0. Bet size grows (or shrinks) with the balance: every dollar limit is multiplied by settled equity / starting bankroll,
     in 10% steps, within the min/max set in "scale_with_balance". Equity counts only SETTLED results of what this
     trader chose, minus any unhedged position still open (counted as lost), so unsettled or lucky paper gains never
     raise the bet size.
  1. Kill switch / loss stops: TRADING_ENABLED=false (GitHub repo variable), daily loss stop, drawdown kill (measured from
     the highest equity so far). Both include the resting-order results, not just the instant hedges.
  2. Taker-taker hedges (from find_arbs): resize to the rules' caps, re-check profit after fees, check open-hedge / per-game /
     prop / per-venue capital limits, then build both IOC orders. Accepted hedges go into the practice ledger as if both
     legs filled at the quoted price (optimistic; depth was checked when the hedge was found).
  3. Resting Kalshi orders (from maker_sim): same checks, build the post-only Kalshi order plus the Polymarket US hedge
     order the bot would send on a fill. Fills themselves are tracked by maker_sim, not here.
  4. Grade ledger hedges once both markets settle, so the loss stops use real practice results.
Files (data/paper/): trader_orders.csv (every payload), trader_ledger.csv (practice positions), trader_runs.csv (one line
per run, including how many candidates each rule rejected).

Live trading is refused by live_allowed() until: rules approved + mode "live" + TRADING_ENABLED=true + all four API keys
present + Polymarket US NO-price convention verified + the always-on runner exists. The runner is scripts/live_runner.py
on the Oracle server: it places the orders this trader picks and hedges fills within seconds (dry run until this gate passes).

    python scripts/trader.py --status        # rules, gate, ledger summary
"""
import argparse
import csv
import json
import math
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import learn  # noqa: E402
import paper_store  # noqa: E402
import venues  # noqa: E402
from find_arbs import f, fee, kalshi_maker_fee  # noqa: E402
from learn import market_kind  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "config" / "trading_rules.json"
PAPER = ROOT / "data" / "paper"
ORDERS, LEDGER, RUNS = PAPER / "trader_orders.csv", PAPER / "trader_ledger.csv", PAPER / "trader_runs.csv"
LATEST = PAPER / "trader_latest.csv"
ORDER_FIELDS = ["ts_utc", "mode", "strategy", "hedge_key", "leg", "venue", "market_id", "payload"]
LEDGER_FIELDS = ["ts_utc", "hedge_key", "sport", "game_date", "teams", "market_type", "player", "event_time",
                 "a_venue", "a_id", "a_flipped", "a_price", "b_venue", "b_id", "b_flipped", "b_price",
                 "contracts", "cost", "fees", "net_per_contract", "net_total", "a_settle", "b_settle", "payout", "pnl"]
RUN_FIELDS = ["ts_utc", "mode", "status", "taker_candidates", "taker_accepted", "maker_candidates", "maker_accepted",
              "open_hedges", "deployed_kalshi", "deployed_pmus", "realized_today", "realized_total", "rejections",
              "equity", "scale"]
MAKER_OUTCOMES, MAKER_BAGS = PAPER / "maker_outcomes.csv", PAPER / "maker_bags.csv"
SETTLE_AFTER = timedelta(hours=4)
# Equity recorded before this time included a +$16 "instant hedge" priced off a bad quote; the high-water mark for the
# drawdown kill starts here so that correction isn't mistaken for a loss.
EQUITY_RESET_TS = "2026-11-14T21:00:00Z"
LIVE_RUNNER_BUILT = True  # scripts/live_runner.py (2026-12-10): the always-on process that hedges within seconds


def load_rules(path=RULES):
    r = json.loads(Path(path).read_text())
    for k in ("bankroll", "per_hedge", "portfolio", "loss_limits", "allowed", "kill_switch"):
        if k not in r:
            raise ValueError(f"trading_rules.json is missing '{k}'")
    if r["mode"] not in ("paper", "dry_run", "live"):
        raise ValueError(f"unknown mode {r['mode']!r}")
    return r


def kill_switch_off():
    """True when someone has turned trading off (repo variable TRADING_ENABLED=false)."""
    return os.environ.get("TRADING_ENABLED", "").strip().lower() == "false"


def live_allowed(rules):
    """True, or the first reason live trading is refused."""
    checks = [
        (rules.get("approved") is True, "rules not approved (config/trading_rules.json approved=false)"),
        (rules.get("mode") == "live", f"mode is {rules.get('mode')!r}, not 'live'"),
        (os.environ.get("TRADING_ENABLED", "").strip().lower() == "true", "TRADING_ENABLED is not 'true'"),
        (not venues.keys_present(), f"missing API keys: {', '.join(venues.keys_present())}"),
        (venues.PMUS_SHORT_PRICE_IS_YES_PRICE_VERIFIED, "Polymarket US NO-order price convention not verified"),
        (LIVE_RUNNER_BUILT, "always-on runner not built (5-minute collector can't hedge within 2 minutes)"),
    ]
    for ok, why in checks:
        if not ok:
            return why
    return True


# ------------------------------------------------------------------------------------------------------ helpers
def own_edge(o):
    """The candidate's own expected profit per contract, as the detector priced it."""
    return f(o.get("edge_at_plan")) or f(o.get("net_per_contract")) or 0.0


FILL_RATE_LAG = timedelta(days=1)  # only outcomes this old count, so a run never sees its own or very recent results
FILL_RATE_PRIOR_N, FILL_RATE_PRIOR = 200, 0.001  # a kind of order starts as if 200 past orders filled 0.1% of the time


def fill_group(o):
    """Kind of resting order for fill rates: sport, market kind, Kalshi price band."""
    p = f(o.get("rest_px")) or 0.0
    band = "<20" if p < .2 else "20-50" if p < .5 else "50-80" if p < .8 else "80+"
    return (o.get("sport", ""), market_kind(o["market_type"], f(o.get("rest_line")), f(o.get("hedge_line"))), band)


def fill_rates(outcomes, now):
    """{group: (orders, fills)} from resting-order outcomes placed more than FILL_RATE_LAG ago."""
    cut = (now - FILL_RATE_LAG).strftime("%Y-%m-%dT%H:%M:%S")
    out = {}
    for o in outcomes:
        if o.get("placed_ts", "9")[:19] >= cut:
            continue
        g = out.setdefault(fill_group(o), [0, 0])
        g[0] += 1
        g[1] += (f(o.get("filled")) or 0) > 0
    return out


def fill_chance(rates, o):
    n, k = (rates or {}).get(fill_group(o), (0, 0))
    return (k + FILL_RATE_PRIOR * FILL_RATE_PRIOR_N) / (n + FILL_RATE_PRIOR_N)


def ranked(rules, cands, groups_fn, rej, rates=None):
    """Order in which candidates get capital: biggest own edge first, tilted by what the learner has seen for that kind
    of trade (its conservative per-contract value). Learning can also drop groups it is confident lose money; it can
    never loosen a rule. (Until 2026-11-13 the order used the learner's score alone, which let thin-edge props use up
    the Kalshi capital before 5-9c spreads and totals were considered.)"""
    lr = rules.get("learning") or {}
    # resting orders only (rates given): weight by how often that kind of order has filled, so capital doesn't sit in
    # orders that almost never fill (Dec 2026: NBA totals took ~40% of orders and filled 0 times). Re-orders only.
    tilt = (lambda o: fill_chance(rates, o)) if rates is not None and lr.get("fill_rate_tilt") else (lambda o: 1.0)
    if not lr.get("enabled"):
        return sorted(cands, key=lambda o: -own_edge(o) * tilt(o))
    model, keep = learn.load(), []
    for o in cands:
        sc, action, _ = learn.score(model, groups_fn(o), lr.get("min_samples_to_skip", 30))
        if action == "skip":
            rej.update(["learned: this kind of trade loses money"])
            continue
        keep.append(((own_edge(o) + sc) * tilt(o), o))
    keep.sort(key=lambda t: -t[0])  # stable: ties keep the detector's order
    return [o for _, o in keep]


def _ts(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def _read(path):
    return paper_store.read_rows(path)  # live file + archived days


def _write(path, fields, rows, mode="a"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "a" and path.exists():
        with path.open() as fh:
            header = next(csv.reader(fh), [])
        if header != fields:  # columns were added: rewrite the old rows under the new header (missing values stay blank)
            rows = paper_store.read_rows(path, keep_mixed=True) + list(rows)
            mode = "w"
    new = mode == "w" or not path.exists()
    with path.open(mode, newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def rules_pnl(now, outcomes=None):
    """Conservative practice P&L of what THIS trader chose (not every plan at full size): (settled_total, settled_today,
    open_risk). Resting orders: hedged contracts count once the game is over; unhedged ones count when they settle and,
    until then, as a total loss (open_risk). Instant hedges: graded ledger P&L. Same rules as the dashboard."""
    chosen = {}
    for r in _read(ORDERS):
        if r["strategy"] == "maker" and r["leg"] == "rest":
            _, rid, side, hid = r["hedge_key"].split("|")
            chosen[(r["ts_utc"], rid, side, hid)] = float(json.loads(r["payload"])["count"])
    bags = {(b["placed_ts"], b["rest_id"]): f(b["bag_pnl"]) for b in _read(MAKER_BAGS)}
    today = now.strftime("%Y-%m-%d")
    total = day = risk = 0.0
    for o in (outcomes if outcomes is not None else _read(MAKER_OUTCOMES)):
        k = (o["placed_ts"], o["rest_id"], o["rest_norm_side"], o["hedge_id"])
        if k not in chosen or f(o["filled"]) <= 0:
            continue
        share = chosen[k] / max(f(o["contracts"]), 1)
        done = bool(o.get("event_time")) and _ts(o["event_time"]) + SETTLE_AFTER <= now
        v = f(o["locked_pnl"]) * share if done else 0.0
        q = f(o["unhedged_qty"])
        if q > 0:
            bag = bags.get((o["placed_ts"], o["rest_id"]))
            if bag is None:
                risk += q * f(o["rest_px"]) * share
            else:
                v += bag * share
        total += v
        day += v if o.get("event_time", "")[:10] == today else 0.0
    for h in _read(LEDGER):
        if h.get("pnl") not in ("", None) and f(h.get("net_per_contract")) <= learn.MAX_PLAUSIBLE_EDGE:
            total += float(h["pnl"])
            day += float(h["pnl"]) if h["ts_utc"].startswith(today) else 0.0
    return total, day, risk


def scale_for(rules, equity):
    """Bet-size multiplier from equity: equity / starting bankroll, rounded DOWN to the step, kept within min..max."""
    s = rules.get("scale_with_balance") or {}
    if not s.get("enabled"):
        return 1.0
    b = rules["bankroll"]
    start = b["kalshi_start"] + b["polymarket_us_start"]
    step = s.get("step", 0.1)
    k = math.floor(equity / start / step + 1e-9) * step
    return round(max(s.get("min_scale", 0.5), min(s.get("max_scale", 2.0), k)), 4)


def scaled(rules, k):
    """A copy of the rules with every dollar limit (and the contract cap) multiplied by k. Edges, counts of positions,
    time limits and min_contracts are not money, so they stay as written."""
    r = json.loads(json.dumps(rules))
    if k == 1.0:
        return r
    for sec, keys in (("bankroll", tuple(k for k in ("kalshi_start", "polymarket_us_start", "reserve_per_venue",
                                                      "reserve_kalshi", "reserve_polymarket_us") if k in r["bankroll"])),
                      ("per_hedge", ("max_cost_per_leg",)),
                      ("portfolio", ("max_unhedged_exposure", "max_cost_per_prop_leg")),
                      ("loss_limits", ("daily_loss_stop", "total_drawdown_kill"))):
        for key in keys:
            r[sec][key] = round(r[sec][key] * k, 2)
    r["per_hedge"]["max_contracts"] = max(r["per_hedge"]["min_contracts"], math.floor(r["per_hedge"]["max_contracts"] * k))
    return r


class Book:
    """Practice positions and capital, rebuilt from the ledger each run. practice=False: an empty book (the ledger's
    practice-only taker trades left out), for the resting orders the real bot places once the rules say live."""

    def __init__(self, rules, now, practice=True):
        self.rules, self.now = rules, now
        self.ledger = _read(LEDGER)
        self.open = [h for h in self.ledger if h.get("pnl") in ("", None) and _ts(h["event_time"]) + SETTLE_AFTER > now] \
            if practice else []
        self.deployed = Counter()
        for h in self.open:
            c = float(h["contracts"])
            self.deployed[h["a_venue"]] += c * float(h["a_price"])
            self.deployed[h["b_venue"]] += c * float(h["b_price"])
        self.per_game = Counter((h["sport"], h["game_date"], h["teams"]) for h in self.open)
        self.props = sum(market_kind(h["market_type"]) == "prop" for h in self.open)
        self.keys = {h["hedge_key"] for h in self.open}
        today = now.strftime("%Y-%m-%d")
        graded = [h for h in self.ledger if h.get("pnl") not in ("", None)]
        self.realized_total = sum(float(h["pnl"]) for h in graded)
        self.realized_today = sum(float(h["pnl"]) for h in graded if h["ts_utc"].startswith(today))

    def room(self, venue):
        b = self.rules["bankroll"]
        start = b["kalshi_start"] if venue == "kalshi" else b["polymarket_us_start"]
        reserve = b.get(f"reserve_{venue}", b["reserve_per_venue"])  # a per-venue reserve overrides the shared one
        return max(0.0, start - reserve - self.deployed[venue])

    def add(self, venue_costs, game, prop, key):
        for v, c in venue_costs:
            self.deployed[v] += c
        self.per_game[game] += 1
        self.props += prop
        self.keys.add(key)


def common_checks(rules, book, o, kind, now, rej):
    al, pf = rules["allowed"], rules["portfolio"]
    start = _ts(o["event_time"])
    if o["sport"] not in al["sports"]:
        return rej.update(["sport not allowed"])
    if kind not in al["market_types"]:
        return rej.update(["market type not allowed"])
    if start - now > timedelta(hours=al["enter_only_if_game_starts_within_hours"]):
        return rej.update(["game too far away"])
    if start - now < timedelta(minutes=al["stop_new_entries_minutes_before_start"]):
        return rej.update(["too close to start / started"])
    if len(book.open) >= pf["max_open_hedges"]:
        return rej.update(["max open hedges"])
    if book.per_game[(o["sport"], o["game_date"], o["teams"])] >= pf["max_open_per_game"]:
        return rej.update(["max per game"])
    if kind == "prop" and book.props >= pf["max_prop_hedges_open"]:
        return rej.update(["max prop hedges"])
    return True


def size(rules, book, kind, legs):
    """Largest contract count within per-leg caps and each venue's remaining capital. legs = [(venue, price, depth)]."""
    ph, pf = rules["per_hedge"], rules["portfolio"]
    cap = pf["max_cost_per_prop_leg"] if kind == "prop" else ph["max_cost_per_leg"]
    c = ph["max_contracts"]
    need = Counter()
    for v, px, depth in legs:
        need[v] += px
        c = min(c, math.floor(cap / px + 1e-9), math.floor(depth + 1e-9) if depth is not None else c)
    for v, px_sum in need.items():
        c = min(c, math.floor(book.room(v) / px_sum + 1e-9))
    return max(c, 0)


# ------------------------------------------------------------------------------------------------------ strategies
def taker(rules, book, opps, ts, now, rej):
    out = []
    for o in ranked(rules, opps, lambda o: learn.taker_groups(dict(o, ts_utc=ts)), rej):
        kind = market_kind(o["market_type"], f(o["a_line"]), f(o["b_line"]))
        key = f"T|{o['a_id']}|{o['b_id']}"
        if key in book.keys:
            rej.update(["already holding this hedge"])
            continue
        if common_checks(rules, book, o, kind, now, rej) is not True:
            continue
        pa, pb = float(o["a_price"]), float(o["b_price"])
        c = size(rules, book, kind, [(o["a_venue"], pa, f(o.get("a_depth"))), (o["b_venue"], pb, f(o.get("b_depth")))])
        if c < rules["per_hedge"]["min_contracts"]:
            rej.update(["too few contracts after caps"])
            continue
        fees = fee(o["a_venue"], f(o.get("a_fee_coef")) or (0.07 if o["a_venue"] == "kalshi" else 0.0695), pa, c) + \
            fee(o["b_venue"], f(o.get("b_fee_coef")) or (0.07 if o["b_venue"] == "kalshi" else 0.0695), pb, c)
        net = 1 - pa - pb - fees / c
        if net * 100 > rules["per_hedge"].get("max_plausible_edge_cents", 15):
            rej.update(["edge too good to be real (bad quote?)"])
            continue
        if net * 100 < rules["per_hedge"]["min_net_edge_taker_cents"]:
            rej.update(["edge below minimum after resize"])
            continue
        legs = [("a", venues.build_leg(o["a_venue"], o["a_id"], "yes", o["a_flipped"], pa, c)),
                ("b", venues.build_leg(o["b_venue"], o["b_id"], "no", o["b_flipped"], pb, c))]
        out.append(dict(key=key, legs=legs, ledger=dict(
            ts_utc=ts, hedge_key=key, **{k: o[k] for k in ("sport", "game_date", "teams", "market_type", "player", "event_time",
                                                           "a_venue", "a_id", "a_flipped", "b_venue", "b_id", "b_flipped")},
            a_price=pa, b_price=pb, contracts=c, cost=round(pa + pb, 4), fees=round(fees, 2),
            net_per_contract=round(net, 4), net_total=round(net * c, 2))))
        book.add([(o["a_venue"], c * pa), (o["b_venue"], c * pb)], (o["sport"], o["game_date"], o["teams"]), kind == "prop", key)
        book.open.append(out[-1]["ledger"])
    return out


def maker(rules, book, plans, ts, now, rej, rates=None):
    out = []
    expires = (now + timedelta(minutes=6)).timestamp()  # replaced next run, so never left stale on the book
    for o in ranked(rules, plans, learn.maker_groups, rej, rates):
        kind = market_kind(o["market_type"], f(o["rest_line"]), f(o["hedge_line"]))
        key = f"M|{o['rest_id']}|{o['rest_norm_side']}|{o['hedge_id']}"
        if common_checks(rules, book, o, kind, now, rej) is not True:
            continue
        rp, hp = float(o["rest_px"]), float(o["hedge_px_at_plan"])
        # A plan already under the minimum at its own (larger) size can't pass at a smaller one, so say so before
        # sizing; otherwise these were all logged as "too few contracts after caps" once Kalshi capital ran out (2026-12-09).
        if f(o.get("edge_at_plan")) is not None and f(o["edge_at_plan"]) * 100 < rules["per_hedge"]["min_net_edge_maker_cents"]:
            rej.update(["edge below minimum"])
            continue
        c = size(rules, book, kind, [("kalshi", rp, None), ("polymarket_us", hp, float(o["contracts"]))])
        if c < rules["per_hedge"]["min_contracts"] and book.room("kalshi") < rules["per_hedge"]["min_contracts"] * rp:
            rej.update(["Kalshi capital tied up in better resting orders"])
            continue
        if c < rules["per_hedge"]["min_contracts"]:
            rej.update(["too few contracts after caps"])
            continue
        edge = 1 - rp - hp - (fee("polymarket_us", float(o["hedge_fee_coef"]), hp, c) + kalshi_maker_fee(o["rest_id"], rp, c)) / c
        if edge * 100 > rules["per_hedge"].get("max_plausible_edge_cents", 15):
            rej.update(["edge too good to be real (bad quote?)"])
            continue
        if edge * 100 < rules["per_hedge"]["min_net_edge_maker_cents"]:
            rej.update(["edge below minimum after resize"])
            continue
        worst_hedge = min(0.99, hp + rules["per_hedge"]["max_hedge_slippage_cents"] / 100)
        legs = [("rest", venues.kalshi_order(o["rest_id"], o["rest_raw_side"], rp, c, resting=True, expires_ts=expires)),
                ("hedge_on_fill", venues.build_leg("polymarket_us", o["hedge_id"], o["hedge_norm_side"], o["hedge_flipped"],
                                                   worst_hedge, c))]
        out.append(dict(key=key, legs=legs))
        # a resting order ties up Kalshi capital while it sits; the hedge capital is needed only on a fill
        book.deployed["kalshi"] += c * rp
    return out


# ------------------------------------------------------------------------------------------------------ grading
def grade_ledger(now):
    rows = _read(LEDGER)
    if not rows:
        return
    from grade import venue_yes_settlement
    changed = False
    for h in rows:
        if h.get("pnl") not in ("", None) or _ts(h["event_time"]) + SETTLE_AFTER > now:
            continue
        sa, sb = venue_yes_settlement(h["a_venue"], h["a_id"]), venue_yes_settlement(h["b_venue"], h["b_id"])
        if sa is None or sb is None:
            continue
        ya = 1 - sa if h["a_flipped"] in ("1", 1) else sa
        yb = 1 - sb if h["b_flipped"] in ("1", 1) else sb
        payout = ya + (1 - yb)
        h.update(a_settle=sa, b_settle=sb, payout=round(payout, 4),
                 pnl=round((payout - float(h["cost"])) * float(h["contracts"]) - float(h["fees"]), 2))
        changed = True
    if changed:
        _write(LEDGER, LEDGER_FIELDS, rows, "w")


# ------------------------------------------------------------------------------------------------------ one run
def cycle(taker_opps, maker_plans, ts, rules=None):
    base = rules or load_rules()
    now = _ts(ts)
    mode = base["mode"] if live_allowed(base) is True else ("paper" if base["mode"] == "paper" else "dry_run")
    grade_ledger(now)
    outcomes = _read(MAKER_OUTCOMES)  # read once: P&L and fill rates
    settled, settled_today, open_risk = rules_pnl(now, outcomes)
    start = base["bankroll"]["kalshi_start"] + base["bankroll"]["polymarket_us_start"]
    equity = start + settled - open_risk
    # Once the rules say live, paper results no longer size bets or stop trading: orders are planned at the base size, and
    # live_runner.py scales and stops them on real results (which never leave the server). Equity is still logged.
    real = base["mode"] == "live"
    k = 1.0 if real else scale_for(base, equity)
    rules = scaled(base, k)
    book = Book(rules, now)
    # Live: the real bot places only the resting (maker) orders, and live_runner.py applies the real caps and cash. The
    # taker strategy stays practice-only, so its ledger trades must not use up the real orders' caps or Kalshi money
    # (2026-12-18: two practice trades held $25.66 of the $49 budget for over a day). Paper and dry run share one book.
    mbook = Book(rules, now, practice=False) if real else book
    rej, status = Counter(), "ok"
    ll = rules["loss_limits"]
    peak = max([start, equity] + [f(r.get("equity")) for r in _read(RUNS) if r.get("equity") and r["ts_utc"] >= EQUITY_RESET_TS])
    if kill_switch_off():
        status = "KILLED (TRADING_ENABLED=false): would cancel all open orders on both venues"
    elif not real and peak - equity >= ll["total_drawdown_kill"]:
        status = f"KILLED (down ${peak - equity:.2f} from the ${peak:.2f} high): would cancel all open orders and wait for a reset"
    elif not real and -settled_today >= ll["daily_loss_stop"]:
        status = f"DAILY STOP (lost ${-settled_today:.2f} today)"
    t_acc, m_acc = [], []
    if status == "ok":
        t_acc = taker(rules, book, taker_opps or [], ts, now, rej)
        if "kalshi_maker_pmus_hedge" in rules["allowed"]["strategies"]:
            m_acc = maker(rules, mbook, maker_plans or [], ts, now, rej, fill_rates(outcomes, now))
    orders = [dict(ts_utc=ts, mode=mode, strategy="taker" if a["key"][0] == "T" else "maker", hedge_key=a["key"], leg=leg,
                   venue=p["venue"], market_id=p["body"].get("ticker") or p["body"].get("marketSlug"), payload=json.dumps(p["body"]))
              for a in t_acc + m_acc for leg, p in a["legs"]]
    if orders:
        _write(ORDERS, ORDER_FIELDS, orders)
    _write(LATEST, ORDER_FIELDS, orders, "w")  # just this run's orders, for the always-on hedger (scripts/hedger.py)
    if t_acc:
        _write(LEDGER, LEDGER_FIELDS, [a["ledger"] for a in t_acc])
    _write(RUNS, RUN_FIELDS, [dict(ts_utc=ts, mode=mode, status=status, taker_candidates=len(taker_opps or []),
                                   taker_accepted=len(t_acc), maker_candidates=len(maker_plans or []), maker_accepted=len(m_acc),
                                   open_hedges=len(mbook.open), deployed_kalshi=round(mbook.deployed["kalshi"], 2),
                                   deployed_pmus=round(mbook.deployed["polymarket_us"], 2),
                                   realized_today=round(settled_today, 2), realized_total=round(settled, 2),
                                   rejections=json.dumps(dict(rej)), equity=round(equity, 2), scale=k)])
    print(f"trader [{mode}] {status}: equity ${equity:.2f}, bet size x{k}; taker {len(t_acc)}/{len(taker_opps or [])}, resting {len(m_acc)}/{len(maker_plans or [])} "
          f"accepted; open {len(mbook.open)}; Kalshi ${mbook.deployed['kalshi']:.2f} / PM-US ${mbook.deployed['polymarket_us']:.2f} "
          f"in use; rejected {dict(rej.most_common(4))}")
    return t_acc, m_acc


def status():
    rules = load_rules()
    print(f"rules: approved={rules['approved']} mode={rules['mode']}")
    print(f"live trading: {live_allowed(rules)}")
    led, runs = _read(LEDGER), _read(RUNS)
    graded = [h for h in led if h.get("pnl") not in ("", None)]
    print(f"practice ledger: {len(led)} hedges, {len(graded)} graded, expected ${sum(float(h['net_total']) for h in graded):+.2f}, "
          f"realized ${sum(float(h['pnl']) for h in graded):+.2f}")
    if runs:
        rej = Counter()
        for r in runs:
            rej.update(json.loads(r["rejections"] or "{}"))
        print(f"{len(runs)} runs; resting orders built {sum(int(r['maker_accepted']) for r in runs)}; "
              f"most common rejections: {dict(rej.most_common(6))}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.parse_args()
    status()
