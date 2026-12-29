"""The live bot's other direction: orders rest on Polymarket US (no maker fee there) and each fill is hedged on Kalshi with an
immediate-or-cancel order (Kalshi's taker fee applies). Chosen with allowed.rest_on = "polymarket_us" in the config; live only.
Everything not in this file (loss stops, kill switches, caps, position checks, logs) is live_runner.Runner's.

Hedge cash       Kalshi must be able to pay for every order of the reverse_cover_games games that need the most, on each of its
                 exchanges, not for all games at once: fills are rare. After a fill, trim() cancels what the cash left can't cover.
Which orders     data/paper/reverse_plans.csv, which the collector replaces every run. select() applies the rules: allowed
                 sports, $ per side, minimum profit after fees. Soonest game first: those orders fill the most.
Fills            Polymarket US gives an order's filled total, not a feed we have proven, so the open orders are read every
                 0.5 s (OrderWatch) and a change rings the bell. An order that left the open list is read by itself until its
                 final state is known, so a fill that beat a cancel is still hedged.
Small fills      Polymarket US fills down to 0.01 contract. Under MIN_HEDGE contracts wait for more, or for the order's end.
Lost replies     every hedge has our own id, saved before it is sent. If Kalshi doesn't answer, that id is looked up before
                 anything is sent again, so a hedge can't be bought twice.
"""
import math
import sys
import threading
import time
import uuid
import urllib.error

import live_games
import live_runner as lr
import venues
from find_arbs import fee
from learn import market_kind
from live_runner import ApiError, Busy, Runner, now_iso, signed

MIN_HEDGE = 1.0  # contracts
WATCH_S = 0.5
LOOKUP_AFTER_S = 2.0  # a hedge whose reply was lost counts as "never arrived" only if Kalshi doesn't list it this long after
PACE_S = 0.08  # between two requests to Polymarket US: it allows about 20-25 a second, and refuses (429) beyond that
READS, CANCELS = 5, 5  # ended orders read, and orders trimmed, per pass (1.5 s): many can end at once
HOLDS_S = (2, 3)  # after "too many requests" (HTTP 429): no reads for this long, the first time and every time after
BLIND_CANCEL_S, BLIND_KILL_S = 6, 60  # no complete look at our orders for this long because of it: cancel them all; stop the bot
UNREAD_S = 30  # an order we cancelled whose last state is still refused after this long counts as not seen too
RECANCEL_S = 10  # an order still open this long after its cancel is cancelled again
FINAL = {"ORDER_STATE_FILLED", "ORDER_STATE_CANCELED", "ORDER_STATE_REJECTED", "ORDER_STATE_EXPIRED"}


# ======================================================================================================== choosing orders
def git_source():
    import hedger
    runs = hedger.branch_csv("data/paper/trader_runs.csv")
    return (runs[-1] if runs else None), hedger.branch_csv("data/paper/reverse_plans.csv")


def edge_of(px, hedge_px, coef, n):
    """Profit per contract after Kalshi's taker fee on n contracts."""
    n = max(1, int(n))
    return 1 - px - hedge_px - fee("kalshi", coef, hedge_px, n) / n


def select(rules, run, plans, now, taken=(), existing=None):
    """{key: spec} of the orders to have resting, or (None, reason) to cancel everything. taken: markets we already hold."""
    if not run:
        return None, "no trader run found"
    if run["status"] != "ok":
        return None, f"trader status: {run['status']}"
    if now - lr.epoch(run["ts_utc"]) > lr.STALE_RUN_S:
        return None, f"trader's last run {run['ts_utc']} is over {lr.STALE_RUN_S // 60} min old (collector stalled?)"
    ph, pf, al = rules["per_hedge"], rules["portfolio"], rules["allowed"]
    out, taken = {}, set(taken)
    for p in sorted(plans, key=lambda p: (p.get("event_time") or "9", -float(p["edge_at_plan"]))):
        if p["placed_ts"] != run["ts_utc"] or now - lr.epoch(p["placed_ts"]) > lr.STALE_RUN_S or not p.get("event_time") \
                or p["rest_id"] in taken or p["hedge_id"] in taken:  # one order per market
            continue
        hours = (lr.epoch(p["event_time"]) - now) / 3600
        # a margin line at 0 is a moneyline whichever way round the pair is
        kind = market_kind(p["market_type"], float(p["rest_line"] or 1), float(p["hedge_line"] or 1))
        if p["sport"] not in al["sports"] or kind not in al["market_types"] \
                or hours > al["enter_only_if_game_starts_within_hours"] \
                or hours * 60 < al["stop_new_entries_minutes_before_start"]:
            continue
        px, hp, coef = float(p["rest_px"]), float(p["hedge_px_at_plan"]), float(p["hedge_fee_coef"])
        cap = pf["max_cost_per_prop_leg"] if kind == "prop" or live_games.is_prop(p["rest_id"]) else ph["max_cost_per_leg"]
        n = math.floor(min(float(p["contracts"]), ph["max_contracts"], cap / px, cap / hp) + 1e-9)
        if n < ph["min_contracts"]:
            continue
        key = f"R|{p['rest_id']}|{p['rest_raw_side']}|{p['hedge_id']}"
        edge = edge_of(px, hp, coef, n) * 100
        # Keep our own best bid only if a current, otherwise eligible plan confirms it.
        old = (existing or {}).get(key)
        if (edge < ph["min_net_edge_maker_cents"] - 1e-9 and old
                and abs(old["px"] - float(p["rest_bid"])) < 1e-9 and abs(px - old["px"] - 0.01) < 1e-9
                and now - old.get("edge_at", 0) < 60
                and ph["min_net_edge_maker_cents"] - 1e-9 <= old.get("edge", -1) * 100 <= ph.get("max_plausible_edge_cents", 15) + 1e-9):
            px = old["px"]
            edge = edge_of(px, hp, coef, n) * 100
        if not ph["min_net_edge_maker_cents"] - 1e-9 <= edge <= ph.get("max_plausible_edge_cents", 15) + 1e-9:
            continue
        limit = math.floor(min(0.99, hp + ph["max_hedge_slippage_cents"] / 100) * 100 + 1e-6) / 100
        out[key] = dict(key=key, ticker=p["hedge_id"], hedge_slug=p["rest_id"], raw_side=p["rest_raw_side"], px=px, count=float(n),
                        hedge_raw=p["hedge_raw_side"], hedge_limit=limit, hedge_plan=hp, fee_coef=coef, event_time=p["event_time"],
                        sport=p["sport"], best_bid=float(p["rest_bid"]))
        taken |= {p["rest_id"], p["hedge_id"]}
    return out, ""


# ======================================================================================================== venues
def amount(v):
    return float((v.get("value") if isinstance(v, dict) else v) or 0)


class PmusRest(lr.PmusLive):
    """Polymarket US with resting orders. Requests are spaced PACE_S apart, over all threads, and after a 429 everything but
    cancel_all() waits (Busy). (Hedges go to Kalshi: never held up.)"""
    _lock, _last, _hold, _refused = threading.Lock(), 0.0, 0.0, 0

    _generation = 0

    @classmethod
    def pace(cls):
        while True:
            with cls._lock:
                now = time.monotonic()
                if now < cls._hold:
                    raise Busy("polymarket_us: waiting after HTTP 429")
                delay = cls._last + PACE_S - now
                if delay <= 0:
                    cls._last = now
                    return cls._generation
            time.sleep(delay)  # another worker may receive a 429 while we wait

    @classmethod
    def busy(cls):
        with cls._lock:
            return time.monotonic() < cls._hold

    @classmethod
    def refused(cls):
        with cls._lock:
            now = time.monotonic()
            if now < cls._hold:
                return
            wait = HOLDS_S[min(cls._refused, len(HOLDS_S) - 1)]
            cls._hold = now + wait
            cls._refused += 1
            cls._generation += 1
        print(f"{now_iso()} Polymarket US: too many requests, waiting {wait} s", file=sys.stderr)

    def ask(self, fn, *a, **kw):
        generation = self.pace()
        try:
            out = fn(*a, **kw)
        except ApiError as e:
            if "HTTP 429" not in str(e):
                raise
            self.refused()
            raise Busy(str(e)) from e
        with self._lock:
            if generation == self._generation:
                PmusRest._refused = 0
        return out

    def cancel_all(self):
        # Emergency cancellation bypasses the hold, but a refusal still affects other requests.
        try:
            return super().cancel_all()
        except ApiError as e:
            if "HTTP 429" not in str(e):
                raise
            self.refused()
            raise Busy(str(e)) from e

    def buying_power(self):
        return self.ask(super().buying_power)

    def positions(self):
        return super().positions(request=lambda *a, **kw: self.ask(signed, *a, **kw))

    def place(self, body):
        st, d = self.ask(signed, "polymarket_us", "POST", venues.PMUS_API, venues.PMUS_ORDER_PATH, body=body)
        lr.check_placement_status(st)
        if st in (200, 201) and not lr.valid_id(d.get("id")):
            raise ApiError("Polymarket US accepted order without an id")
        if st not in (200, 201):
            return None, 0.0, d.get("error", str(d))
        return d["id"], float(body["quantity"]), ""  # refused later (e.g. it would trade at once)? new_fills() reads its state

    def cancel(self, order_id, slug):
        st, d = self.ask(signed, "polymarket_us", "POST", venues.PMUS_API, f"/v1/order/{order_id}/cancel", body={"marketSlug": slug}, timeout=3)
        return st in (200, 201, 202, 204, 400, 404, 409), d  # refused = it ended by itself; either way its state is read until final

    def open_orders(self):
        st, d = self.ask(signed, "polymarket_us", "GET", venues.PMUS_API, "/v1/orders/open", timeout=4)
        if st != 200 or "error" in d:
            raise ApiError(f"polymarket_us open orders: HTTP {st} {str(d)[:200]}")
        rows = d.get("orders")
        if not isinstance(rows, list) or any(not isinstance(o, dict) or not lr.valid_id(o.get("id")) for o in rows):
            raise ApiError("polymarket_us: invalid open orders list")
        orders = {o["id"]: o for o in rows}
        if len(orders) != len(rows):
            raise ApiError("polymarket_us: duplicate open order id")
        # Validate each quantity when booking. One bad row must not hide other fills.
        return orders

    def order(self, order_id):
        """One order, or None if Polymarket US doesn't know it (yet)."""
        st, d = self.ask(signed, "polymarket_us", "GET", venues.PMUS_API, f"/v1/order/{order_id}", timeout=4)
        if st == 404:
            return None
        if st != 200:
            raise ApiError(f"polymarket_us order {order_id}: HTTP {st} {str(d)[:200]}")
        order = validate_order(d.get("order", d))
        if order.get("id", order_id) != order_id:
            raise ApiError("polymarket_us: wrong order id")
        return order


class HistoryPending(Exception):
    """Continue the bounded history scan before considering a retry."""


class AcceptedUnknown(ApiError):
    """An accepted hedge cannot safely be sent again, even if it is absent from the latest order list."""


def quantity(d, key):
    value = d.get(key)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as e:
        raise ApiError(f"missing or invalid {key}") from e
    if isinstance(value, bool) or not math.isfinite(number) or number < 0:
        raise ApiError(f"invalid {key}")
    return number


def validate_order(d, o=None):
    """The venue's cumulative fill may not erase a known fill or a sub-contract remainder."""
    if not isinstance(d, dict) or not isinstance(d.get("state"), str) or not d["state"].startswith("ORDER_STATE_"):
        raise ApiError("polymarket_us: missing or invalid order state")
    cum = quantity(d, "cumQuantity")
    if d["state"] in ("ORDER_STATE_FILLED", "ORDER_STATE_PARTIALLY_FILLED") and cum == 0:
        raise ApiError("polymarket_us: filled order has zero quantity")
    if o is not None:
        if cum + 1e-9 < o["filled"] + o.get("waiting", 0) or cum > o["count"] + 1e-9:
            raise ApiError("polymarket_us: inconsistent cumulative quantity")
        if d["state"] == "ORDER_STATE_FILLED" and cum < o["count"] - 1e-9:
            raise ApiError("polymarket_us: filled order has incomplete quantity")
    return d


class KalshiHedge(lr.KalshiLive):
    """Kalshi with immediate-or-cancel buys."""

    def buy_ioc(self, ticker, raw_side, limit_px, qty, client_id):
        """-> (filled, avg price of that side, fee, detail). Raises ApiError when it isn't known whether the order arrived."""
        body = venues.kalshi_order(ticker, raw_side, limit_px, qty)["body"]
        body["client_order_id"] = client_id
        st, d = signed("kalshi", "POST", self.base, lr.KPATH + "/portfolio/events/orders", body=body)
        if 200 <= st < 300 and st not in (200, 201):
            raise AcceptedUnknown(f"kalshi: unexpected acceptance HTTP {st}")
        if st == 409:
            raise AcceptedUnknown("kalshi: client order id conflict")
        if st not in (200, 201):
            return 0.0, None, 0.0, f"refused: {d.get('error', d)}"
        try:
            got = quantity(d, "fill_count")
            if not lr.valid_id(d.get("order_id")) or got > qty + 1e-9 or ("remaining_count" in d and quantity(d, "remaining_count") > 0):
                raise ApiError("inconsistent IOC reply")
        except ApiError as e:
            raise AcceptedUnknown(f"kalshi hedge: {e}") from e
        if not got:
            return 0.0, None, 0.0, f"id={d.get('order_id')}"
        try:
            paid = quantity(d, "average_fee_paid") * got if d.get("average_fee_paid") is not None else None
        except ApiError:
            paid = None  # use the configured fee formula, never retry a known fill over a bad fee
        return got, self.price(d.get("order_id"), raw_side, got, limit_px), paid, f"id={d.get('order_id')}"

    def price(self, order_id, raw_side, got, limit_px):
        """What we paid per contract, from the order's fills: they name the yes and the no price separately, which the order's own
        average doesn't. If they aren't all there yet, our limit, which is the worst it can have been."""
        for wait in (0, 0.15, 0.3):  # the list can trail the order by a moment
            time.sleep(wait)
            try:
                fills = signed("kalshi", "GET", self.base, lr.KPATH + "/portfolio/fills", {"order_id": order_id}, timeout=4)[1]["fills"]
                n = sum(float(x["count_fp"]) for x in fills)
                if abs(n - got) < 0.005:
                    return sum(float(x["count_fp"]) * float(x[f"{raw_side}_price_dollars"]) for x in fills) / n
            except (ApiError, KeyError, TypeError, ValueError):
                break
        return limit_px

    def find(self, ticker, raw_side, client_id, limit_px):
        """What became of an order whose reply was lost: like buy_ioc, or None if Kalshi has no such order."""
        # Keep each lookup bounded. If history continues, resume on the next pass.
        # Only an unacknowledged POST can retry, always under the same client ID.
        if not hasattr(self, "_history"):
            self._history = {}
        cursor = self._history.pop(client_id, None)
        for _ in range(2):
            params = {"ticker": ticker, "limit": 50}
            if cursor:
                params["cursor"] = cursor
            st, d = signed("kalshi", "GET", self.base, lr.KPATH + "/portfolio/orders", params, timeout=3)
            if st != 200 or not isinstance(d.get("orders"), list) or any(not isinstance(row, dict) for row in d["orders"]):
                raise ApiError(f"kalshi orders: HTTP {st} {str(d)[:200]}")
            o = next((x for x in d["orders"] if x.get("client_order_id") == client_id), None)
            if o is not None:
                break
            if d.get("cursor") in (None, ""):
                return None
            if not lr.valid_id(d["cursor"]) or d["cursor"] == cursor:
                raise ApiError("kalshi orders: invalid or stalled cursor")
            cursor = d["cursor"]
        else:
            self._history[client_id] = cursor
            raise HistoryPending
        try:
            got = quantity(o, "fill_count_fp")
            if not lr.valid_id(o.get("order_id")) or o.get("status") not in ("executed", "canceled"):
                raise ApiError("hedge outcome not final")
            if o["status"] == "executed" and not got:
                raise ApiError("executed hedge reports no fills")
        except ApiError as e:
            raise AcceptedUnknown(f"kalshi hedge lookup: {e}") from e
        try:
            paid = quantity(o, "taker_fees_dollars") if o.get("taker_fees_dollars") is not None else None
        except ApiError:
            paid = None
        return got, (self.price(o["order_id"], raw_side, got, limit_px) if got else None), paid, f"id={o['order_id']}"


class OrderWatch(threading.Thread):
    """Reads our open Polymarket US orders every WATCH_S and rings the runner's bell when one filled or ended. It books nothing:
    the runner reads the order itself, so there is one path that books and hedges a fill."""

    def __init__(self, runner):
        super().__init__(daemon=True, name="order-watch")
        self.r, self.up, self.told = runner, False, {}

    def look(self):
        mine = dict(self.r.resting)
        if self.r.blind_since is not None:  # after a refusal the runner's own reads come first; keep it looking, whatever it is doing
            self.r.bell.set()
            return
        if not mine:
            self.told = {}
            return
        try:
            open_ = self.r.p.open_orders()
        except Busy:
            self.r.mark_blind(self.r.clock())
            return
        ring = False
        for oid, o in mine.items():
            now = float(open_[oid].get("cumQuantity") or 0) if oid in open_ else "ended"
            if self.told.get(oid, 0.0) != now:
                self.told[oid] = now
                ring = True
        self.told = {k: v for k, v in self.told.items() if k in mine}
        if ring:
            self.r.bell.set()

    def run(self):
        while True:
            try:
                self.look()
                self.up = True
                time.sleep(WATCH_S)
            except Exception as e:  # noqa: BLE001  (the runner's own reads carry on meanwhile)
                if self.up:
                    print(f"{now_iso()} order watch: {e!r}", file=sys.stderr)
                self.up = False
                time.sleep(3)


# ======================================================================================================== runner
class ReverseRunner(Runner):
    rest_venue, hedge_venue = "polymarket_us", "kalshi"
    REPRICE_N = 15
    TEND_WAITS = (0,)  # the order's own state is read, which doesn't trail
    blind_since, blind_try = None, 0.0  # first refused read since the last complete look at our orders; when blind() last cancelled
    _blind_lock = threading.Lock()

    def __init__(self, *args, **kwargs):
        self._unsaved_gaps = set()
        super().__init__(*args, **kwargs)

    def mark_blind(self, t):
        with self._blind_lock:
            if self.blind_since is None:
                self.blind_since = t
            return self.blind_since

    def clear_blind(self):
        with self._blind_lock:
            self.blind_since = None

    unread = ()  # orders that left the open list, and whose own read was refused

    @property
    def rest(self):
        return self.p

    def rest_mkt(self, o):
        return o["hedge_slug"]

    def hedge_mkt(self, o):
        return o["ticker"]

    # ------------------------------------------------------------------ orders
    def desired(self, src, now):
        try:
            held = self.held(strict=False)
        except Exception:  # noqa: BLE001  (sync() refuses new orders by itself then)
            held = {}
        # a market with an order still up stays in the plan even when part of it has filled, or the rest would be cancelled
        up = {m for o in self.resting.values() for m in (o["ticker"], o["hedge_slug"])}
        want, why = select(self.rules, *src, now, taken={*held, *held.values()} - up,
                           existing={o["key"]: o for o in self.resting.values()})
        if want is None:
            return want, why
        for o in self.resting.values():
            w = want.get(o["key"])
            if w and abs(w["best_bid"] - o["px"]) < 1e-9:
                # the best bid is our own order: the collector would have us outbid ourselves by a cent every run
                n = self.sized(w)
                if self.hedge_edge(o, w["hedge_plan"]) * 100 > self.ph("max_plausible_edge_cents", 15) + 1e-9:
                    del want[o["key"]]
                elif n and n["count"] >= o["asked"]:
                    want[o["key"]] = dict(w, px=o["px"], count=o["base_count"])
        return want, why

    def same_order(self, o, w):
        return super().same_order(o, w) or (abs(w["px"] - o["px"]) <= 1e-9 and w["count"] > o["asked"])  # keep its place in line

    def over_cap(self, w, held):
        """Also: one order per Polymarket US market (yes and no in one market would trade with each other), and nothing new in a
        market until the last order's final state is known."""
        if w["hedge_slug"] in set(held.values()) | {o["hedge_slug"] for o in self.resting.values()}:
            return "already in this Polymarket US market"
        if any(not o.get("final") and w["hedge_slug"] == o["hedge_slug"] for o in self.gone.values()):
            self.sync_soon(lr.GONE_SETTLE_S)
            return "its last order just ended"
        if self.p.busy():
            self.sync_soon(5)
            return "Polymarket US is busy: not read yet"
        if len(self.resting) >= self.pf("reverse_max_resting", 30):
            return f"{len(self.resting)} orders waiting (limit {self.pf('reverse_max_resting', 30)})"
        return super().over_cap(w, held)

    def hedge_edge(self, o, hedge_px):
        return edge_of(o["px"], hedge_px, o["fee_coef"], o["count"])

    def hedge_levels(self, o):
        """Kalshi's book for buying the hedge side, cheapest first. Kalshi lists bids only: buying YES at p meets a NO bid at 1 - p."""
        d = lr.public_get(f"{lr.KALSHI_PUBLIC}/markets/{o['ticker']}/orderbook", timeout=4)
        bids = (d.get("orderbook_fp") or {}).get(("no" if o["hedge_raw"] == "yes" else "yes") + "_dollars") or []
        return sorted((round(1 - float(p), 4), float(q)) for p, q in bids)

    def rest_body(self, w, now):
        w.setdefault("base_count", w.get("base", w["count"]))
        body = venues.pmus_order(w["hedge_slug"], w["raw_side"], w["px"], w["count"], resting=True)["body"]
        return dict(body, tif="TIME_IN_FORCE_GOOD_TILL_DATE", goodTillTime=now_iso(now + lr.ORDER_LIFE_S))

    def cash_short(self, w):
        if not self.k_cash_read:  # a new sync: both balances are read again, once
            self.bp = None
        short = self.kalshi_short(w)
        if short:
            return short
        if self.bp is None:
            # Polymarket US lets waiting orders in different markets share the same money, and cancels those it can no longer
            # fund after a fill, so each order only has to fit by itself
            self.bp = self.call("polymarket_us", self.p.buying_power)
        b = self.limits["bankroll"]
        bp = self.bp - b.get("reserve_polymarket_us", b.get("reserve_per_venue", 0.0))
        return "" if w["count"] * w["px"] <= bp + 1e-9 else \
            f"Polymarket US buying power ${bp:.2f} < ${w['count'] * w['px']:.2f} for the order"

    def kalshi_cost(self, o, n):
        return n * o["hedge_limit"] + max(fee("kalshi", o["fee_coef"], p, max(1, math.ceil(n))) for p in (o["hedge_limit"], o["hedge_plan"]))

    def kalshi_need(self, shard, orders, trimming=False):
        """The most hedge cash that orders of any reverse_cover_games games can need, plus fills still being hedged. Orders that
        ended but whose final state isn't known yet still count (while trimming, not those trim() itself just cancelled)."""
        games = {}
        for o in [*orders, *(o for o in self.gone.values() if not o.get("final") and not (trimming and o.get("trimmed")))]:
            if o.get("shard") == shard and o["count"] > o["filled"]:
                g = live_games.game_of(o["hedge_slug"])
                games[g] = games.get(g, 0.0) + self.kalshi_cost(o, o["count"] - o["filled"])
        owed = sum(self.kalshi_cost(x["o"], x["left"]) for x in self.pending if x["o"].get("shard") == shard and x["left"] >= 0.01)
        return owed + sum(sorted(games.values(), reverse=True)[:self.pf("reverse_cover_games", 2)])

    def trim(self):
        """Cancel orders until the cash on each exchange covers the rest again, largest game first, its latest order first. A few per
        pass, and none while a new fill waits: the rest follows on the next pass."""
        done = 0
        if self.k_cash is None:
            return
        b = self.limits["bankroll"]
        keep = b.get("reserve_kalshi", b.get("reserve_per_venue", 0.0))
        for shard in {o.get("shard") for o in self.resting.values()}:
            while True:
                mine = {oid: o for oid, o in self.resting.items() if o.get("shard") == shard}
                if not mine or self.kalshi_need(shard, mine.values(), trimming=True) <= self.k_cash.get(shard, 0.0) - keep + 1e-9:
                    break
                if done >= CANCELS or self.bell.is_set():
                    self.spent = True
                    return
                done += 1
                games = {}
                for o in mine.values():
                    g = live_games.game_of(o["hedge_slug"])
                    games[g] = games.get(g, 0.0) + self.kalshi_cost(o, o["count"] - o["filled"])
                top = max(games, key=games.get)
                oid = [k for k, o in mine.items() if live_games.game_of(o["hedge_slug"]) == top][-1]
                self.cancel_one(oid, "not enough Kalshi cash left to hedge it")
                if oid in self.resting:  # the cancel didn't get through: tried again on the next pass
                    self.spent = True
                    break
                self.gone[oid]["trimmed"] = True  # or it would go on counting until its final state is read

    def hedge_pending(self):
        spent, self.spent = getattr(self, "spent", False), False
        super().hedge_pending()
        if self.spent or spent:
            if self.hedging():  # hedge first
                self.spent = True
            else:
                self.trim()

    unknown_try = 0.0

    def check_unknown(self, orders):
        # Dedicated account: even a timed-out placement can arrive after cancel-all.
        unknown = orders.keys() - self.resting.keys() - self.gone.keys()
        if not unknown:
            return True
        if not self.killed or (self.clock() >= self.lost_until and self.clock() - self.unknown_try >= lr.CANCEL_AGAIN_S):
            self.unknown_try = self.clock()
            self.lost()
            self.kill(f"untracked open Polymarket US order {min(unknown)}: reconcile both venues")
        return False

    def uncertain_orders_clear(self):
        try:
            return self.check_unknown(self.call("polymarket_us", self.p.open_orders))
        except ApiError:
            return False

    def reconcile(self):
        super().reconcile()
        if self.resting and not self.killed:  # the cash may also have changed without us (a transfer, a withdrawal)
            if self.clock() - self.k_cash_at > 1.5:  # Kalshi allows one balance read a second
                self.k_cash, self.k_cash_at = self.call("kalshi", self.k.shard_cash), self.clock()
            if self.hedging():
                self.spent = True  # hedge first
            else:
                self.trim()

    # ------------------------------------------------------------------ fills
    def poll_fills(self):
        super().poll_fills()
        # A slow cancellation may never stand between a known fill and its hedge.
        # Rotate through stuck orders, at most one additional request per pass.
        if self.recancel and not self.hedge_due():
            oid = min(self.recancel, key=lambda k: self.gone[k].get("again", 0))
            o = self.gone[oid]
            o["again"] = self.clock()
            try:
                self.call("polymarket_us", self.p.cancel, oid, o["hedge_slug"])
            except ApiError:
                pass

    def new_fills(self):
        """What our orders filled since we last looked. Marks orders whose final state is known."""
        t, out = self.clock(), []
        follow = {**{k: o for k, o in self.gone.items() if not o.get("final")}, **self.resting}
        self.recancel = []
        if not follow and not self.unsure and t >= self.lost_until:
            self.clear_blind()
            return out
        # Only urgent retries come before the open list. A recent cancel must not block other fills.
        got, busy, open_, listed = {}, False, {}, False
        stop_reads = False

        def urgent(o):
            return o.get("left_by_itself") or t - o.get("gone", t) > UNREAD_S

        attempted = set()
        for oid in [k for k in self.unread if k in follow and urgent(follow[k])][:1]:
            attempted.add(oid)
            follow[oid]["read_at"] = t
            try:
                d = self.read_tracked(oid, follow[oid])
            except ApiError:
                # This id already had its turn. Other orders still need a read.
                break
            if d == "busy":
                busy = True
                break
            got[oid] = d
        # Once an urgent retry confirms a fill, get it to Kalshi before another read.
        ready = any(d and float(d["cumQuantity"]) - follow[k]["filled"] >=
                    (0.01 if d["state"] in FINAL else MIN_HEDGE) - 1e-9 for k, d in got.items())
        if not busy and not ready:
            try:
                open_, listed = self.call("polymarket_us", self.p.open_orders), True
            except Busy:
                busy = True
            except ApiError:
                if not got:
                    raise
        if listed:
            self.check_unknown(open_)
        # Ended orders are read one by one, a few per pass: first those we didn't cancel (they may have filled), then the ones not
        # read for longest. "Too many requests" just ends the reading for now: it doesn't count as an API error.
        left = [k for k in follow if k not in open_ and k not in attempted] if listed else []
        for k in left:
            if k in self.resting:
                follow[k]["left_by_itself"] = True
        left.sort(key=lambda k: (not follow[k].get("left_by_itself"), follow[k].get("read_at", 0)))
        unread = [k for k in self.unread if k in follow and (k not in got or (got[k] is None and not listed)) and k not in open_]
        read_start = self.clock()  # a slow but successful open list still gets an ended-order read
        for oid in [*got, *(k for k in follow if k in open_ and k not in got), *left[:READS - len(attempted)]]:
            o = follow[oid]
            if busy and oid not in open_ and oid not in got:
                unread.append(oid)
                continue
            try:
                d = got.get(oid)
                if oid in open_:
                    fresh = open_[oid]
                    self.validate_tracked(oid, o, fresh)
                    if not d or float(fresh.get("cumQuantity") or 0) > float(d.get("cumQuantity") or 0):
                        d = fresh
                if d is None and oid not in got:
                    if out or stop_reads or self.clock() - read_start >= 3:
                        if out and o.get("left_by_itself"):
                            # Resume from the known ended IDs without paying for another slow list first.
                            unread.extend(k for k in left[left.index(oid):] if follow[k].get("left_by_itself"))
                            self.bell.set()
                        break
                    o["read_at"] = t
                    d = self.read_tracked(oid, follow[oid])
                    if d == "busy":
                        busy = True
                        unread.append(oid)
                        continue
                if d is None:
                    # A single 404 can be temporary. Require a successful open-list check
                    # and repeated absence after expiry before retiring a cancelled order.
                    if listed and oid in self.gone and t >= o["expires"] and not o.get("waiting"):
                        o["not_found"] = o.get("not_found", 0) + 1
                        if o["not_found"] >= 3 and t - o["gone"] >= lr.GONE_KEEP_S:
                            o["missing"] = True
                    continue
                o.pop("not_found", None)
                cum, state = float(d["cumQuantity"]), d["state"]
                # Optional accounting fields must never suppress a confirmed fill.
                avg, paid = None, 0.0
                try:
                    avg = amount(d.get("avgPx"))
                    paid = amount(d.get("commissionNotionalTotalCollected"))
                    if not 0 <= avg <= 1 or not math.isfinite(paid) or paid < 0:
                        raise ValueError("invalid accounting values")
                except (ValueError, TypeError, OverflowError):
                    avg, paid = None, 0.0
                    self.kill(f"invalid price or fee on {oid}: verify fill cost before restarting")
            except Exception as e:  # noqa: BLE001  (the fills already found in this pass must still be returned)
                if oid not in open_:
                    stop_reads = True
                if not isinstance(e, ApiError):  # call() has counted and logged those
                    print(f"{now_iso()} ERROR reading order {oid}: {e!r}", file=sys.stderr)
                continue
            final = state in FINAL or cum >= o["count"] - 1e-9
            new = round(cum - o["filled"], 4)
            # the docs don't say if avgPx is the yes price or our side's; matching our price either way is right
            if new > 0 and avg and (avg if o["raw_side"] == "yes" else 1 - avg) > o["px"] + 0.005 and abs(avg - o["px"]) > 0.005:
                self.kill(f"order on {o['hedge_slug']} filled at a YES price of {avg}, worse than its {o['raw_side']} price {o['px']}: "
                          "check the Polymarket US price convention (venues.py)")
            o["waiting"] = 0.0
            if new >= 0.01 and (new >= MIN_HEDGE - 1e-9 or final):
                out.append(dict(fill_id=f"{oid}:{cum:g}", order_id=oid, start_qty=o["filled"], raw_side=o["raw_side"], px=o["px"], qty=new,
                                fee=paid * new / cum, ts=self.stamp(t)))
            elif new > 0:
                o["waiting"] = new
            if final:
                if oid in self.resting:
                    if cum < o["count"] - 1e-9:  # not by us: refused, expired, or cancelled by the exchange
                        self.log_order("cancel", self.rest_venue, o["hedge_slug"], o["raw_side"], o["px"], round(o["count"] - cum, 2), 1, oid,
                                       f"ended by Polymarket US: {state}")
                    self.drop(oid)
                if new < 0.01:  # only once everything it filled is booked: until then it is read again on every pass
                    self.gone[oid]["final"] = True
            elif oid in self.gone and t - self.gone[oid].get("again", self.gone[oid]["gone"]) > RECANCEL_S:
                self.recancel.append(oid)
        self.unread = sorted(dict.fromkeys(unread), key=lambda k: (not follow[k].get("left_by_itself"), follow[k].get("read_at", 0)))
        if out and any(follow[k].get("left_by_itself") for k in self.unread):
            self.bell.set()
        # Orders we cancelled ourselves may take a while to read, many end at once; one that left the list by itself has probably filled.
        if busy and (not listed or any(urgent(follow[k]) for k in self.unread)):
            self.blind(t)
        elif listed:
            self.clear_blind()
        return out

    def blind(self, t):
        """Polymarket US refuses our reads (429), so a fill may go unseen and unhedged: take the orders down, and stop if it lasts."""
        gone = t - self.mark_blind(t)
        if gone > BLIND_KILL_S and not self.killed:
            self.kill(f"no complete look at our Polymarket US orders for {gone:.0f} s: too many requests (HTTP 429)")
        elif gone > BLIND_CANCEL_S and (self.resting or t < self.lost_until) and t - self.blind_try >= 3:
            self.blind_try = t
            self.cancel_everything(f"can't see fills: Polymarket US has refused reads for {gone:.0f} s (HTTP 429)", force=True)

    def cancel_one(self, oid, why):
        """A cancel that keeps failing (it isn't sent at all just after a 429) becomes a cancel-all, which always goes out."""
        if oid not in self.resting:  # a cancel-all a moment ago took it down too
            return
        super().cancel_one(oid, why)
        o, t = self.resting.get(oid), self.clock()
        if o:
            if t - o.get("cancel_failed", 0) > 45:  # retries come within 20 s: an older failure was another occasion
                o["cancel_since"] = t
            o["cancel_failed"] = t
            if t - o["cancel_since"] > BLIND_CANCEL_S:
                self.cancel_everything(f"a cancel didn't get through: {why}")

    def failed_order_read(self, oid, order, error):
        order["read_errors"] = order.get("read_errors", 0) + 1
        if order["read_errors"] >= 3 and not self.killed:
            self.kill(f"3 API errors reading Polymarket US order {oid}: {error}")

    def validate_tracked(self, oid, order, d):
        try:
            validate_order(d, order)
        except ApiError as e:
            self.failed_order_read(oid, order, e)
            raise
        order.pop("read_errors", None)
        return d

    def read_tracked(self, oid, order):
        try:
            result = self.call("polymarket_us", self.read_ended, oid)
        except Busy:
            return "busy"
        except ApiError as e:
            self.failed_order_read(oid, order, e)
            raise
        return self.validate_tracked(oid, order, result) if result is not None else None

    def read_ended(self, oid):
        try:
            d = self.p.order(oid)
            return validate_order(d) if d is not None else None
        except ApiError as e:
            if "HTTP 429" in str(e) and not isinstance(e, Busy):
                raise Busy(str(e)) from e
            raise

    @staticmethod
    def stamp(t):
        """Now, to the millisecond. Polymarket US's order doesn't say when it filled, so hedge times count from our noticing it."""
        return now_iso(t)[:-1] + f".{int(t % 1 * 1000):03d}Z"

    def not_yet_booked(self, venue, market):
        if venue != "polymarket_us":
            return 0.0
        return sum(o.get("waiting", 0.0) * (1 if o["raw_side"] == "yes" else -1)
                   for o in [*self.resting.values(), *self.gone.values()] if o["hedge_slug"] == market)

    # ------------------------------------------------------------------ hedges
    def save(self):
        saved = super().save()
        if saved:
            self._unsaved_gaps = set()
        return saved

    def finish(self, x, now, status):
        # A sub-cent remainder or a timed-out fill without a retry leaves pending.
        # Until saved, a restart could regroup it with a later fill of this order.
        if x["left"] > 0 and not any(y is not x and y["fill"] is x["fill"] for y in self.pending):
            self._unsaved_gaps.add(x["fill"]["order_id"])
        super().finish(x, now, status)

    def buy_hedge(self, x):
        o = x["o"]
        if x.get("sent_id"):
            try:
                res = self.call("kalshi", self.k.find, o["ticker"], o["hedge_raw"], x["sent_id"], o["hedge_limit"])
            except HistoryPending:
                return 0.0, None, 0.0, "checking older orders before retry"
            except AcceptedUnknown:
                x["accepted"] = True
                self.save()
                raise
            if res is not None:
                if res[0] > x["left"] + 1e-9:
                    raise ApiError("kalshi: hedge lookup exceeds outstanding quantity")
                x.pop("sent_id")
                x.pop("accepted", None)
                if res[0] and "start_qty" in x["fill"]:
                    x["hedge_attempt"] = 0
                return self.paid(o, res)
            if x.get("accepted") or self.clock() - x["sent_at"] < LOOKUP_AFTER_S:
                return 0.0, None, 0.0, "waiting to learn what the last try did"
        qty = math.floor(round(x["left"] * 100, 4)) / 100
        if x.get("whole") and qty >= 1:
            qty = float(math.floor(qty))
        # Retry a lost network request with the same identifier, even after a restart.
        new_attempt = not x.get("sent_id")
        if new_attempt:
            # Replay the same attempt ID if a crash followed a failed disk write.
            # A confirmed zero/partial result advances the attempt on the next buy.
            attempt = x.get("hedge_attempt", 0)
            # The ending quantity can grow before a restart. Identify the start of
            # this unhedged interval instead, so the previous IOC is discoverable.
            f = x["fill"]
            if "start_qty" in f:
                start = f["start_qty"] + f["qty"] - x["left"]
                name = f"jontay:{o['ticker']}:{f['order_id']}:{start:.4f}:{attempt}"
            else:
                # Preserve original IDs for separate pending fills from an older state.
                name = f"jontay:{o['ticker']}:{f['fill_id']}:{attempt}"
            x["sent_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, name))
            x["hedge_attempt"] = attempt + 1
            if f["order_id"] in self.recovered_orders:
                # The previous process may have hedged while the state disk was full.
                x["sent_at"] = self.clock() - LOOKUP_AFTER_S
                return self.buy_hedge(x)
        x["sent_at"] = self.clock()
        if not self.save():
            # With no durable record a restart only sees the total filled. Keep the
            # hedged quantity contiguous so replay never jumps over an unfilled gap.
            f = x["fill"]
            if f["order_id"] in self._unsaved_gaps or any(
                    y is not x and y["fill"]["order_id"] == f["order_id"] and y["left"] > 0
                    and y["fill"].get("start_qty", 0) < f.get("start_qty", 0) for y in self.pending):
                if new_attempt:
                    x.pop("sent_id")
                    x["hedge_attempt"] = attempt
                return 0.0, None, 0.0, "waiting for earlier portion of this order during disk failure"
        try:
            res = self.call("kalshi", self.k.buy_ioc, o["ticker"], o["hedge_raw"], o["hedge_limit"], qty, x["sent_id"])
        except ApiError as e:
            x["sent_at"] = self.clock()
            if isinstance(e, AcceptedUnknown):
                x["accepted"] = True
            self.save()
            raise
        x.pop("sent_id")
        if res[0] and "start_qty" in x["fill"]:
            x["hedge_attempt"] = 0
        if str(res[3]).startswith("refused"):
            # A refused request has no order-history row. Reuse its slot so recovery
            # can still locate a later successful hedge if storage remains unavailable.
            x["hedge_attempt"] = max(0, x.get("hedge_attempt", 1) - 1)
            if qty > 1 and qty != math.floor(qty):
                x["whole"] = True  # this market may not take fractions
        return self.paid(o, res)

    def paid(self, o, res):
        """The cash is gone from that exchange until the balance is read again."""
        got, avg, cost, _ = res
        self.spent = self.spent or bool(got)
        if got and self.k_cash and self.shards.get(o["ticker"]) in self.k_cash:
            self.k_cash[self.shards[o["ticker"]]] -= got * avg + (cost or 0.0)
        return res

    def settlement(self, market):
        if live_games.game_of(market) is None:
            return super().settlement(market)
        return pmus_settlement(market, self.p)


def pmus_settlement(slug, venue):
    """What YES paid on a settled Polymarket US market (0..1), or None if it hasn't settled."""
    try:
        venue.pace()
        s = lr.public_get(f"{lr.PMUS_GATEWAY}/v1/markets/{slug}/settlement", timeout=3).get("settlement")
        return None if s is None else float(s)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            venue.refused()
        return None
    except Exception:  # noqa: BLE001
        return None
