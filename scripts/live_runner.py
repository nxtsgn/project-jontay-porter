"""Live order runner: the always-on process that would trade real money. DRY RUN unless every gate passes.

Runs on the Oracle server next to the practice hedger (deploy/oracle/jontay-live.service). Strategy: the resting-Kalshi /
Polymarket-US-hedge orders the collector's trader picked (data/paper/trader_latest.csv on the price-data branch).

  every 20 s  fetch the trader's latest run. Orders it no longer wants are cancelled, new ones placed (post-only, with an
              expiration so nothing is left behind if this process dies). A KILLED / DAILY STOP run, or no new run for
              8 minutes (collector stalled), cancels everything.
  on a fill   Kalshi's private fill feed (websocket) rings a bell the moment an order fills. The runner drops what it is
              doing between two requests, reads the fill and buys the hedge on Polymarket US: immediate-or-cancel at no
              worse than plan price + max_hedge_slippage_cents. Whatever doesn't fill is retried twice a second. The
              fills are also read every 1.5 s in case the feed is down.
  every 10 s  re-price the hedges of resting orders (round robin); cancel an order whose hedge would now lose money.
  every 60 s  (live) compare each venue's positions with our own count of fills and hedges.

Kill switches (each cancels every resting order, keeps hedging what is already filled, and stops new orders until a
person runs `--reset`): total_drawdown_kill on REAL results, a STOP file (~/.config/jontay/STOP), 3 API errors in a row on
either venue, an unhedged fill older than max_unhedged_seconds, a hedge filled above its limit, a game we hold being postponed
or cancelled (live_games.py), and a position mismatch between a venue and our books seen twice in a row. Pauses, which cancel
the resting orders and end by themselves: the trader's kill, unhedged exposure over max_unhedged_exposure, and daily_loss_stop
(real results, until the next day in Arizona).

Caps. max_open_hedges, max_open_per_game and max_prop_hedges_open count Kalshi markets with an order of ours resting, a fill
whose game isn't over, or a real position on either venue (held()). A market we already hold gets no second order. If any
of that can't be read, nothing new is placed. Real results also set the bet size: the trader plans base-size orders, scaled here.

Mode. LIVE only if trader.live_allowed() passes: rules approved, mode "live", TRADING_ENABLED=true (in
~/.config/jontay/live.env), all four API keys present, the Polymarket US NO-price convention verified and
LIVE_RUNNER_BUILT. Otherwise DRY RUN: the same code path, but the venues are simulated: Kalshi fills come from Kalshi's
public trade tape (a trade through our price fills us, as in hedger.py) and hedges walk Polymarket US's public book.
Every request the live runner would have sent is logged with sent=0.
--kalshi-demo sends the Kalshi side to Kalshi's fake-money demo exchange (needs a demo key) while Polymarket US stays
simulated, and needs no approval because no real money is involved.

Logs (in --data-dir on the server only, never pushed: the repo is public): live_orders.csv (every request), live_fills.csv (every fill and
its hedge), live_status.json (heartbeat, mode, kill reason).

    python scripts/live_runner.py --data-dir ~/hedger-data            # run forever
    python scripts/live_runner.py --data-dir ~/hedger-data --status   # mode, gate, kill state
    python scripts/live_runner.py --data-dir ~/hedger-data --reset    # clear a kill (a person decides)
    python scripts/live_runner.py --data-dir ~/hedger-data --reset --accept-positions   # ...and stop comparing against the old
                                                                      # position record (after a person fixed positions by hand)
    python scripts/live_runner.py --verify-pmus SLUG                  # Polymarket US order PREVIEW (places nothing)
    python scripts/live_runner.py --kalshi-demo-smoke                 # one 1c post-only order on Kalshi DEMO, then cancel
"""
import argparse
import base64
import csv
import http.client
import io
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if __name__ == "__main__":  # live_reverse imports this file by name: give it this module, not a second copy with its own classes
    sys.modules["live_runner"] = sys.modules["__main__"]
import live_games  # noqa: E402
import live_results  # noqa: E402
import trader  # noqa: E402
import venues  # noqa: E402
from find_arbs import fee, kalshi_maker_fee  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONF = Path(os.path.expanduser("~/.config/jontay"))
STOP_FILE = CONF / "STOP"
KALSHI_PROD = "https://api.elections.kalshi.com"
KALSHI_DEMO = "https://demo-api.kalshi.co"
KALSHI_PUBLIC = KALSHI_PROD + "/trade-api/v2"
KPATH = "/trade-api/v2"
PMUS_GATEWAY = "https://gateway.polymarket.us"

SYNC_S, LOOP_S, REPRICE_S, RECONCILE_S, STATUS_S = 20, 1.5, 10, 60, 30
STALE_RUN_S = 8 * 60  # no new trader run for this long = collector stalled: cancel everything
ORDER_LIFE_S = 15 * 60  # resting orders expire on their own after this (safety if this process dies)
REFRESH_LEFT_S = 4 * 60  # replace a still-wanted order when less than this is left of its life
STOP_BEFORE_START_S = 10 * 60
MIN_PMUS_QTY = 0.01
HEDGE_RETRY_S = 0.5  # while a fill is unhedged
LATE_RETRY_S, LATE_LOG_S = 10, 600  # after max_unhedged_seconds (bot already stopped): keep trying, but calmly
FEED_PATH, FEED_SILENT_S = "/trade-api/ws/v2", 25  # Kalshi pings its feed every 10 s; silent for longer = dead, reconnect
GONE_SETTLE_S = 3  # an order that just stopped resting still counts toward the caps: a last fill may not have shown up yet
GONE_KEEP_S = 30 * 60  # how long a cancelled/expired order's late fills are still recognised (and hedged)
CANCEL_TIMEOUT_S = 4  # a cancel that hangs must not hold up a hedge
CANCEL_BUDGET_S = 4  # after a failed cancel-all: no further single cancel is started once this much time has gone into them
UNSURE_S = 150  # no new order in a market whose last one got no answer: it may have filled before it was cancelled, and the
#                 position check (every 60 s, twice in a row) has to see that first
CANCEL_AGAIN_S = 5  # and how soon the rest is tried again
ORDER_FIELDS = ["ts", "mode", "sent", "action", "venue", "market", "side", "price", "qty", "ok", "order_id", "detail"]
FILL_FIELDS = ["mode", "hedge_key", "kalshi_order_id", "fill_id", "fill_ts", "seen_ts", "hedged_ts", "seconds_to_hedge",
               "ticker", "raw_side", "fill_px", "fill_qty", "kalshi_fee", "hedge_market", "hedge_side", "hedge_limit",
               "hedged_qty", "hedge_avg_px", "pmus_fee", "unhedged_qty", "locked_pnl", "status", "event_time"]


def now_iso(t=None):
    return datetime.fromtimestamp(time.time() if t is None else t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_whole(path, text):
    """Replace a file in one step, so a crash or a full disk leaves the old one and never half of the new one."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def epoch(s):
    """Epoch seconds, keeping the fraction (Kalshi's fill times have microseconds; hedge times are measured from them)."""
    frac = s[19:].rstrip("Z")
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() \
        + (float("0" + frac) if frac[:1] == "." and frac[1:].isdigit() else 0.0)


def load_env_files(demo=False):
    """KEY=VALUE lines from ~/.config/jontay/{pmus,kalshi,live}.env into os.environ (existing values win). A Kalshi key
    stored as a file path (KALSHI_PRIVATE_KEY_PATH) is read into KALSHI_PRIVATE_KEY, which venues.py signs with.
    demo=True uses the fake-money demo exchange's key (kalshi-demo.env) instead of the real one."""
    for name in ("pmus.env", "kalshi-demo.env" if demo else "kalshi.env", "live.env"):
        p = CONF / name
        if p.exists():
            for line in p.read_text().splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
    kp = os.environ.get("KALSHI_PRIVATE_KEY_PATH")
    if kp and not os.environ.get("KALSHI_PRIVATE_KEY") and Path(os.path.expanduser(kp)).exists():
        os.environ["KALSHI_PRIVATE_KEY"] = Path(os.path.expanduser(kp)).read_text()


def public_get(url, params=None, timeout=10):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    return json.loads(kept_get(url + q, {"User-Agent": "jontay-live-runner", "Accept": "application/json"}, timeout))


_conns = threading.local()


def kept_get(url, headers, timeout=10):
    """GET over a connection kept open per host: about 25 ms instead of 100 ms, most of which was the TLS handshake. Only
    reads go this way. A kept connection the server has dropped is replaced and the read repeated once; repeating an
    ORDER like that could send it twice, so orders always use a connection of their own (urlopen in signed())."""
    u = urllib.parse.urlsplit(url)
    pool = _conns.__dict__.setdefault("pool", {})
    for fresh in (False, True):
        if fresh or u.netloc not in pool:
            pool[u.netloc] = http.client.HTTPSConnection(u.netloc, timeout=timeout)
        c = pool[u.netloc]
        c.timeout = timeout  # a kept connection would go on using the timeout it was opened with
        if c.sock:
            c.sock.settimeout(timeout)
        try:
            c.request("GET", u.path + (f"?{u.query}" if u.query else ""), headers=headers)
            r = c.getresponse()
            raw = r.read()
            if r.status >= 300:
                raise urllib.error.HTTPError(url, r.status, r.reason, r.headers, io.BytesIO(raw))
            return raw
        except (http.client.HTTPException, OSError) as e:
            if isinstance(e, urllib.error.HTTPError):  # an answer, not a broken connection
                raise
            c.close()
            pool.pop(u.netloc, None)
            if fresh or isinstance(e, TimeoutError):
                raise urllib.error.URLError(e) from e


class ApiError(Exception):
    """A failure that counts toward the 3-in-a-row kill (network, 5xx, 401/403, 429). An order the venue refuses
    (HTTP 400/409, e.g. post-only would cross) is a normal rejection and is returned, not raised."""


class Busy(ApiError):
    """Polymarket US said "too many requests" while the bot rests orders there. Not counted toward the 3-in-a-row kill: the requests
    slow down, and live_reverse.blind() decides how long
    the bot may go without seeing its orders."""


def error_text(e):
    """The body of an HTTP error, never empty and never an exception of its own (the body can be cut off too)."""
    try:
        text = e.read().decode(errors="replace")[:400]
    except (http.client.HTTPException, OSError):
        text = ""
    return text or f"HTTP {e.code}"


def parsed(what, raw):
    """A reply as a dict. One we can't read is no answer at all: the request may have worked."""
    try:
        d = json.loads(raw) if raw else {}
    except ValueError as e:
        raise ApiError(f"{what}: unreadable reply {raw[:100]!r}") from e
    if not isinstance(d, dict):
        raise ApiError(f"{what}: unexpected reply {raw[:100]!r}")
    return d


def signed(venue, method, base, path, query=None, body=None, timeout=None):
    """-> (HTTP status, reply). Raises ApiError whenever it isn't known what the request did."""
    what = f"{venue} {method} {path}"
    if timeout is None:
        timeout = CANCEL_TIMEOUT_S if method == "DELETE" or path.endswith("/cancel") else 10
    hdr = (venues._kalshi_headers if venue == "kalshi" else venues._pmus_headers)(method, path)
    hdr["Accept"] = "application/json"
    url = base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
    if method == "GET":
        try:
            raw = kept_get(url, hdr, timeout)
            return 200, parsed(what, raw)
        except urllib.error.HTTPError as e:
            text = error_text(e)
            if e.code in (400, 404, 409, 422):
                return e.code, {"error": text}
            raise ApiError(f"{what}: HTTP {e.code} {text[:200]}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ApiError(f"{what}: {e}") from e
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        text = error_text(e)
        if e.code in (400, 404, 409, 422):
            return e.code, {"error": text}
        raise ApiError(f"{what}: HTTP {e.code} {text[:200]}") from e
    except (http.client.HTTPException, OSError) as e:  # OSError: URLError and TimeoutError too; HTTPException: a reply cut off
        raise ApiError(f"{what}: {e!r}") from e
    d = parsed(what, raw)
    if method == "POST" and (path == KPATH + "/portfolio/events/orders" and not d.get("order_id")
                             or path == venues.PMUS_ORDER_PATH and not d.get("id") and not d.get("executions")):
        raise ApiError(f"{what}: HTTP {status} without an order id: {str(d)[:200]}")
    return status, d


def pmus_levels(slug, raw_yes):
    """Polymarket US public book for buying one side, as [(price of that side, qty)], cheapest first."""
    md = (public_get(f"{PMUS_GATEWAY}/v1/markets/{slug}/book", timeout=4) or {}).get("marketData") or {}
    if raw_yes:
        lv = [(float(x["px"]["value"]), float(x["qty"])) for x in md.get("offers") or []]
    else:
        lv = [(round(1 - float(x["px"]["value"]), 4), float(x["qty"])) for x in md.get("bids") or []]
    return sorted(lv)


# ======================================================================================================== venues
def valid_id(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def position_quantity(row, primary, fallback):
    value = row.get(primary, row.get(fallback))
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


def check_placement_status(status):
    if 200 <= status < 300 and status not in (200, 201):
        raise ApiError(f"unknown order outcome: HTTP {status}")


class KalshiLive:
    sent = 1

    def __init__(self, demo=False):
        self.base = KALSHI_DEMO if demo else KALSHI_PROD

    def place(self, body):
        st, d = signed("kalshi", "POST", self.base, KPATH + "/portfolio/events/orders", body=body)
        check_placement_status(st)
        if st not in (200, 201):
            return None, 0.0, d.get("error", str(d))
        if not valid_id(d.get("order_id")):
            raise ApiError("kalshi: invalid placement id")
        try:
            return d["order_id"], float(d["remaining_count"]), ""
        except (KeyError, TypeError, ValueError) as e:
            raise ApiError(f"kalshi order: incomplete reply {str(d)[:200]}") from e

    def cancel(self, order_id, ticker):
        st, d = signed("kalshi", "DELETE", self.base, f"{KPATH}/portfolio/events/orders/{order_id}", {"market_ticker": ticker})
        return st in (200, 201, 404), d

    def cancel_all(self):
        st, d = signed("kalshi", "DELETE", self.base, KPATH + "/portfolio/events/orders")
        return st in (200, 201, 204), d  # Kalshi answers 204 (no content)

    def fills(self, since):
        """Our fills since `since` (epoch s): [dict(fill_id, order_id, ticker, raw_side, px, qty, fee, ts)]."""
        out, cursor = [], None
        for _ in range(5):
            q = {"min_ts": int(since), "limit": 200}
            if cursor:
                q["cursor"] = cursor
            st, d = signed("kalshi", "GET", self.base, KPATH + "/portfolio/fills", q)
            for x in d.get("fills") or []:
                side = x.get("outcome_side") or x.get("side")
                out.append(dict(fill_id=x.get("fill_id") or x.get("trade_id"), order_id=x.get("order_id"),
                                ticker=x.get("market_ticker") or x.get("ticker"), raw_side=side,
                                px=float(x["yes_price_dollars"] if side == "yes" else x["no_price_dollars"]),
                                qty=float(x.get("count_fp") or x.get("count") or 0), fee=float(x.get("fee_cost") or 0),
                                ts=x.get("created_time") or now_iso()))
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    def cash(self):
        st, d = signed("kalshi", "GET", self.base, KPATH + "/portfolio/balance")
        return float(d.get("balance_dollars") or (d.get("balance") or 0) / 100)

    def shard_cash(self):
        """{exchange shard: cash}. Kalshi splits cash by shard (3 = basketball/baseball/tennis, 0 = football, hockey, soccer)
        and an API order can only spend the cash on its own market's shard; nothing is moved for us."""
        st, d = signed("kalshi", "GET", self.base, KPATH + "/portfolio/balance")
        return {int(x["exchange_index"]): float(x["balance"]) for x in d.get("balance_breakdown") or []}

    def shard(self, ticker):
        """Exchange shard a market trades on."""
        return int(public_get(f"{self.base}{KPATH}/markets/{ticker}")["market"]["exchange_index"])

    def positions(self):
        """{ticker: signed YES contracts} (negative = NO), or None if the answer can't be trusted to be complete."""
        out, cursor = {}, None
        for _ in range(10):
            q = {"limit": 200, **({"cursor": cursor} if cursor else {})}
            st, d = signed("kalshi", "GET", self.base, KPATH + "/portfolio/positions", q, timeout=4)
            if st != 200 or not isinstance(d.get("market_positions"), list) or "error" in d:
                return None
            for p in d["market_positions"]:
                if not isinstance(p, dict) or not valid_id(p.get("ticker")):
                    return None
                v = position_quantity(p, "position_fp", "position")
                if v is None or p["ticker"] in out:
                    return None
                if v:
                    out[p["ticker"]] = v
            cursor = d.get("cursor")
            if not cursor:
                return out
        return None


class PmusLive:
    sent = 1

    def buy_ioc(self, slug, raw_side, limit_px, qty):
        """Buy up to qty of raw_side at no worse than limit_px (price of that side). -> (filled, avg side price, fee)."""
        body = venues.pmus_order(slug, raw_side, limit_px, round(qty, 2))["body"]
        body.update(synchronousExecution=True, maxBlockTime="2")
        st, d = signed("polymarket_us", "POST", venues.PMUS_API, venues.PMUS_ORDER_PATH, body=body)
        check_placement_status(st)
        if st not in (200, 201):
            return 0.0, None, 0.0, d.get("error", str(d))
        got = spend = fee_paid = 0.0
        for e in d.get("executions") or []:
            if e.get("type") in ("EXECUTION_TYPE_PARTIAL_FILL", "EXECUTION_TYPE_FILL"):
                q = float(e["lastShares"])
                if not math.isfinite(q) or q <= 0 or got + q > qty + 1e-9:
                    raise ApiError("invalid Polymarket hedge execution")
                px = e.get("lastPx")
                px = float(px.get("value") if isinstance(px, dict) else px)
                got += q
                spend += q * (px if raw_side == "yes" else 1 - px)  # prices are YES prices on Polymarket US
                c = e.get("commissionNotionalCollected")
                fee_paid += float(c.get("value") if isinstance(c, dict) else (c or 0))
        if not d.get("executions") and not valid_id(d.get("id")):
            raise ApiError("unknown Polymarket hedge order")
        if not d.get("executions") and d.get("id"):  # synchronous wait ran out: ask for the order's final state
            st2, o = signed("polymarket_us", "GET", venues.PMUS_API, f"/v1/order/{d['id']}")
            o = o.get("order") or o
            got = float(o["cumQuantity"])
            if (st2 != 200 or not math.isfinite(got) or got < 0 or got > qty + 1e-9
                    or (got < qty and o.get("state") not in ("ORDER_STATE_CANCELED", "ORDER_STATE_EXPIRED", "ORDER_STATE_REJECTED"))):
                raise ApiError("unconfirmed Polymarket hedge quantity")
            ap = o.get("avgPx")
            ap = float((ap.get("value") if isinstance(ap, dict) else ap) or 0)
            # no price in the answer: count the worst one it can have been, our limit
            spend = got * (limit_px if not ap else ap if raw_side == "yes" else 1 - ap)
        return got, (spend / got if got else None), fee_paid, f"id={d.get('id')}"

    def cancel_all(self):
        st, d = signed("polymarket_us", "POST", venues.PMUS_API, "/v1/orders/open/cancel", body={})
        return st in (200, 201), d

    def buying_power(self):
        st, d = signed("polymarket_us", "GET", venues.PMUS_API, "/v1/account/balances")
        return sum(float(b.get("buyingPower") or 0) for b in d.get("balances") or [])

    def positions(self, request=None):
        """{slug: signed YES contracts}, or None if the answer can't be trusted to be complete."""
        out, cursor = {}, None
        for _ in range(10):
            st, d = (request or signed)("polymarket_us", "GET", venues.PMUS_API, "/v1/portfolio/positions",
                           {"cursor": cursor} if cursor else None, timeout=4)
            if st != 200 or "error" in d:
                return None
            pos = d.get("positions")
            if not isinstance(pos, (dict, list)) or (d.get("eof") is False and not d.get("nextCursor")):
                return None
            for slug, p in (pos.items() if isinstance(pos, dict) else enumerate(pos)):
                if not isinstance(p, dict):
                    return None
                if isinstance(pos, list):
                    slug = p.get("marketSlug")
                v = position_quantity(p, "netPositionDecimal", "netPosition")
                if not valid_id(slug) or v is None or slug in out:
                    return None
                if v:
                    out[slug] = v
            if d.get("eof") or not d.get("nextCursor"):  # no eof field can also mean "not the end"
                return out
            if d["nextCursor"] == cursor:
                return None
            cursor = d["nextCursor"]
        return None


class KalshiDry:
    """Simulated Kalshi: remembers our resting orders; a public trade through our price is a fill (hedger.py rule)."""
    sent = 0

    TAPE_EVERY_S = 5  # the practice hedger reads the same public tape from this server; 1.5 s polling hit HTTP 429

    def __init__(self, tape=None):
        self.orders, self.seen, self.n = {}, set(), 0
        self.tape = tape or self._tape
        self.last_read = 0.0

    @staticmethod
    def _tape(since, until):
        out, cursor = [], None
        for _ in range(10):
            q = {"min_ts": int(since), "max_ts": int(until), "limit": 1000}
            if cursor:
                q["cursor"] = cursor
            d = public_get(KALSHI_PUBLIC + "/markets/trades", q)
            out += d.get("trades") or []
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    def place(self, body):
        self.n += 1
        oid = f"dry-{self.n}"
        side = "yes" if body["side"] == "bid" else "no"
        px = float(body["price"]) if side == "yes" else round(1 - float(body["price"]), 4)
        self.orders[oid] = dict(ticker=body["ticker"], raw_side=side, px=px, left=float(body["count"]), t=time.time())
        return oid, float(body["count"]), ""

    def cancel(self, order_id, ticker):
        self.orders.pop(order_id, None)
        return True, {}

    def cancel_all(self):
        self.orders.clear()
        return True, {}

    def fills(self, since):
        if not self.orders or time.time() - self.last_read < self.TAPE_EVERY_S:
            return []
        self.last_read = time.time()
        try:
            trades = self.tape(since - 5, time.time())
        except Exception as e:  # noqa: BLE001  (public data for the simulation; not a venue error)
            print(f"WARN dry-run tape: {e}", file=sys.stderr)
            self.last_read += 10
            return []
        by = {}
        for oid, o in self.orders.items():
            by.setdefault(o["ticker"], []).append((oid, o))
        out = []
        for tr in sorted((x for x in trades if x["ticker"] in by), key=lambda x: x["created_time"]):
            if tr["trade_id"] in self.seen:
                continue
            for oid, o in by[tr["ticker"]]:
                px = float(tr["yes_price_dollars"] if o["raw_side"] == "yes" else tr["no_price_dollars"])
                if tr.get("taker_side") == o["raw_side"] or px > o["px"] + 1e-9 or epoch(tr["created_time"]) < o["t"]:
                    continue
                q = min(float(tr.get("count_fp") or 0), o["left"])
                if q <= 0:
                    continue
                self.seen.add(tr["trade_id"])
                o["left"] -= q
                out.append(dict(fill_id=tr["trade_id"], order_id=oid, ticker=o["ticker"], raw_side=o["raw_side"],
                                px=o["px"], qty=q, fee=kalshi_maker_fee(o["ticker"], o["px"], max(1, math.ceil(q))),
                                ts=tr["created_time"]))
                break
        return out

    def cash(self):
        return None

    def shard_cash(self):
        return None  # simulated orders need no cash

    def positions(self):
        return None


class PmusDry:
    """Simulated Polymarket US: an IOC hedge walks the live public book, remembering depth already 'taken' for a minute."""
    sent = 0

    def __init__(self, levels=None, cash=None):
        self.levels = levels or pmus_levels
        self.used = {}
        self.cash = cash  # the bankroll the rules give Polymarket US, so the buying-power check runs in dry run too

    def buy_ioc(self, slug, raw_side, limit_px, qty):
        t = time.time()
        self.used = {k: v for k, v in self.used.items() if t - v[0] < 60}
        left, got, spend = qty, 0.0, 0.0
        try:
            levels = self.levels(slug, raw_side == "yes")
        except Exception as e:  # noqa: BLE001
            return 0.0, None, None, f"book read failed: {e}"
        for px, avail in levels:
            if left <= 1e-9 or px > limit_px + 1e-9:
                break
            key = (slug, raw_side, px)
            take = min(left, max(0.0, avail - self.used.get(key, (t, 0.0))[1]))
            if take > 0:
                self.used[key] = (t, self.used.get(key, (t, 0.0))[1] + take)
            got, spend, left = got + take, spend + take * px, left - take
        return got, (spend / got if got else None), None, "simulated"

    def cancel_all(self):
        return True, {}

    def buying_power(self):
        return self.cash

    def positions(self):
        return None


class FillFeed(threading.Thread):
    """Kalshi's private fill feed. It only rings `bell`; the fill itself is then read over REST, so there is one path that
    books and hedges a fill and it can't be hedged twice. If the feed is down the 1.5 s reads still find every fill."""

    def __init__(self, bell):
        super().__init__(daemon=True, name="fill-feed")
        self.bell, self.up = bell, False

    def run(self):
        from pmus_ws import MarketSocket
        while True:
            t = time.time()
            try:
                hdr = venues._kalshi_headers("GET", FEED_PATH)
                hdr.pop("Content-Type", None)
                ws = MarketSocket(FEED_SILENT_S, urllib.parse.urlsplit(KALSHI_PROD).netloc, FEED_PATH, hdr)
                ws.send_json({"id": 1, "cmd": "subscribe", "params": {"channels": ["fill"]}})
                while True:
                    kind = ws.recv().get("type")
                    if kind == "subscribed":
                        self.up = True
                        self.bell.set()  # catch anything that filled while we were not connected
                    elif kind == "fill":
                        self.bell.set()
                    elif kind == "error":
                        raise ConnectionError("subscription refused")
            except Exception as e:  # noqa: BLE001  (reconnect; the 1.5 s reads carry on meanwhile)
                self.up = False
                print(f"{now_iso()} fill feed down ({e!r}), reconnecting", file=sys.stderr)
                time.sleep(1 if time.time() - t > 60 else 10)


# ======================================================================================================== source
def git_source():
    """The trader's latest run from the price-data branch: (run row, chosen rest+hedge legs, plans by key). Reads the
    ref the practice hedger fetches every 20 s (a second fetcher on the same checkout would fight it for git's locks);
    if the hedger stops, the run goes stale and everything is cancelled."""
    import hedger
    runs = hedger.branch_csv("data/paper/trader_runs.csv")
    return (runs[-1] if runs else None), hedger.branch_csv("data/paper/trader_latest.csv"), \
        hedger.branch_csv("data/paper/maker_plans.csv")


def desired_orders(run, latest, plans, now):
    """{hedge_key: spec} the trader wants resting right now, or (None, reason) to cancel everything."""
    if not run:
        return None, "no trader run found"
    if run["status"] != "ok":
        return None, f"trader status: {run['status']}"
    if now - epoch(run["ts_utc"]) > STALE_RUN_S:
        return None, f"trader's last run {run['ts_utc']} is over {STALE_RUN_S // 60} min old (collector stalled?)"
    info = {f"M|{p['rest_id']}|{p['rest_norm_side']}|{p['hedge_id']}": p for p in plans if p["placed_ts"] == run["ts_utc"]}
    legs = {}
    for r in latest:
        if r.get("strategy") == "maker" and r["ts_utc"] == run["ts_utc"]:
            legs.setdefault(r["hedge_key"], {})[r["leg"]] = json.loads(r["payload"])
    out = {}
    for key, lg in legs.items():
        p = info.get(key)
        if not p or "rest" not in lg or "hedge_on_fill" not in lg:
            continue
        rest, hedge = lg["rest"], lg["hedge_on_fill"]
        raw_side = "yes" if rest["side"] == "bid" else "no"
        hedge_raw = "yes" if hedge["intent"] == "ORDER_INTENT_BUY_LONG" else "no"
        limit = float(hedge["price"]["value"]) if hedge_raw == "yes" else round(1 - float(hedge["price"]["value"]), 4)
        limit = math.floor(limit * 100 + 1e-6) / 100  # Polymarket US prices are whole cents; round toward less slippage
        out[key] = dict(key=key, ticker=rest["ticker"], raw_side=raw_side, count=float(rest["count"]),
                        px=float(p["rest_px"]), hedge_slug=hedge["marketSlug"], hedge_raw=hedge_raw, hedge_limit=limit,
                        hedge_plan=float(p["hedge_px_at_plan"]), fee_coef=float(p["hedge_fee_coef"]),
                        event_time=p.get("event_time") or "", sport=p.get("sport", ""))
    return out, ""


# ======================================================================================================== runner
RECOVERY_KEYS = ("killed", "off_killed", "orders", "pending", "seen_fills", "touched", "book", "lost_until", "unsure", "peak", "settled")


def restore_live(state):
    """A sparse live snapshot replaces all simulation fields, even those omitted by reset."""
    live = state.pop("live_recovery")
    for key in RECOVERY_KEYS:
        state.pop(key, None)
    state.update(live, mode="live")
    return state


class Runner:
    """Rests on Kalshi, hedges on Polymarket US. live_reverse.ReverseRunner is the mirror image: it overrides the hooks below.
    Either way an order's "ticker" is its Kalshi market and "hedge_slug" its Polymarket US market; "raw_side"/"px" belong to
    the resting leg and "hedge_raw"/"hedge_limit" to the hedge."""
    rest_venue, hedge_venue = "kalshi", "polymarket_us"
    REPRICE_N = 10
    TEND_WAITS = (0, 0.05, 0.1, 0.25, 0.5)

    @property
    def rest(self):
        return self.k

    def rest_mkt(self, o):
        return o["ticker"]

    def hedge_mkt(self, o):
        return o["hedge_slug"]

    def desired(self, src, now):
        return desired_orders(*src, now)

    def same_order(self, o, w):
        """Is the order we have resting still the one wanted?"""
        return abs(w["px"] - o["px"]) <= 1e-9 and abs(w["count"] - o.get("asked", o["count"])) <= 1e-9

    def new_fills(self):
        t = self.clock()
        fills = self.call("kalshi", self.k.fills, self.fills_since - 10)
        self.fills_since = t
        return fills

    def buy_hedge(self, x):
        o = x["o"]
        # Unlike the Kalshi client ID, an ambiguous PMUS hedge cannot safely be retried.
        if x.get("pmus_unconfirmed"):
            if not self.killed:
                self.kill("unconfirmed Polymarket US hedge: reconcile both venues")
            raise ApiError("Polymarket US hedge requires reconciliation")
        if isinstance(self.p, PmusLive):
            x["pmus_unconfirmed"] = True
            self.save()  # block entries on disk errors but keep hedging
        try:
            result = self.call("polymarket_us", self.p.buy_ioc, o["hedge_slug"], o["hedge_raw"], o["hedge_limit"], x["left"])
        except Exception:
            if x.get("pmus_unconfirmed"):
                self.kill("unconfirmed Polymarket US hedge: reconcile both venues")
            raise
        x.pop("pmus_unconfirmed", None)
        return result

    def hedge_levels(self, o):
        return pmus_levels(o["hedge_slug"], o["hedge_raw"] == "yes")

    def settlement(self, market):
        return kalshi_settlement(market)

    def unresolved(self, o):
        """Could this order, no longer resting, still show a fill? On Polymarket US until its final state has been read, however long
        that takes, unless the exchange has said it doesn't know the order ("missing"). On Kalshi every fill is listed by time."""
        return o.get("rest") == "polymarket_us" and not o.get("final") and not o.get("missing")

    def not_yet_booked(self, venue, market):
        """Signed YES contracts we know are filled but have not booked (and hedged) yet."""
        return 0.0

    def __init__(self, data_dir, kalshi, pmus, mode, rules=None, source=git_source, clock=time.time, games=None):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.k, self.p, self.mode, self.source, self.clock = kalshi, pmus, mode, source, clock
        self.rules = rules or trader.load_rules()
        self.state_file = self.dir / "live_state.json"
        st = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        # Keep live recovery data separate while a simulation writes its own state.
        self.live_recovery = st.get("live_recovery")
        if mode != "live" and st.get("mode") == "live":
            self.live_recovery = {k: st[k] for k in RECOVERY_KEYS if k in st}
            st = {k: v for k, v in st.items() if k not in RECOVERY_KEYS}
        elif mode == "live" and self.live_recovery is not None:
            st = restore_live(drop_first_tries(st, self.clock()))
            self.live_recovery = None
        elif mode == "live" and st.get("mode") in ("dry_run", "kalshi-demo"):
            # A simulation without a prior live snapshot must not seed live safety state.
            st = drop_first_tries(st, self.clock())
            st = {k: v for k, v in st.items() if k not in RECOVERY_KEYS}
        self.killed = st.get("killed")  # survives restarts until a person runs --reset
        self.resting = {}  # kalshi order id -> spec + placed/expires
        # fills still (partly) unhedged and our own position count survive a restart: a crash must never forget a hedge
        self.pending = st.get("pending", []) if st.get("mode") == mode else []
        self.book = {tuple(k.split("|", 1)): v for k, v in st.get("book", {}).items()} if st.get("mode") == mode else {}
        self.errors = {"kalshi": 0, "polymarket_us": 0}
        self.mismatch = 0
        self.shards, self.k_cash, self.k_cash_read, self.k_cash_at = {}, None, False, 0.0  # market -> shard; shard -> cash, read once per sync
        self.fills_since = self.clock() - 60
        self.seen_fills = set()
        # Orders no longer resting. A fill can land just before a cancel (or a crash) and only show up afterwards; it must
        # still be hedged, so cancelled orders and (live) the orders of the previous process stay known for a while.
        self.gone = {}
        # every Kalshi market we sent an order for: an unexplained position there means we missed a fill
        self.touched = set()
        if st.get("mode") == mode and kalshi.sent:
            self.gone = {oid: dict(o, gone=self.clock()) for oid, o in st.get("orders", {}).items()}
            self.seen_fills, self.touched = set(st.get("seen_fills", [])), set(st.get("touched", []))
            if self.gone:
                self.fills_since = min(self.fills_since, min(o["placed"] for o in self.gone.values()))
        # Left by the other direction: its orders can't be followed from here (main() cancels them all, and reconcile() stops
        # the bot if one filled), and a fill it hadn't hedged is for a person to look at.
        self.gone = {oid: o for oid, o in self.gone.items() if o.get("rest", "kalshi") == self.rest_venue}
        self.recovered_orders = set(self.gone)
        other = [x for x in self.pending if x["o"].get("rest", "kalshi") != self.rest_venue]
        if other:
            names = ", ".join(x["o"]["ticker"] for x in other[:3])
            self.killed = self.killed or dict(reason=f"unhedged fill from the other direction: {names}", at=now_iso(self.clock()))
            st = drop_first_tries(dict(st, pending=other), self.clock())
            self.pending = [x for x in self.pending if x not in other]
        self.rr = 0
        self.last = dict(sync=0.0, reprice=0.0, reconcile=0.0, status=0.0)
        self.note = ""
        self._had_pending = bool(self.pending)
        self.bell, self.feed = threading.Event(), None
        self._hedging_now, self._cancel_after = False, None  # see hedges_first()
        self.cancel_tries, self.cancel_failed_at = 0, 0.0
        self.unsure = st.get("unsure", {}) if st.get("mode") == mode else {}
        self.uncertain_checks = {}  # restart requires fresh position checks
        # caps and game status
        self.games = games or live_games.GameWatch(clock=clock)
        self.pos = None  # (read at, Kalshi positions, Polymarket US positions)
        self.ours = self.load_ours()  # {Kalshi ticker: hedge slug} of every order ever sent in this mode; None = unreadable
        self.off_killed = set(st.get("off_killed", []))  # postponed games that already stopped us; survives --reset
        self.want_games, self.asked, self.skips, self.told = {}, set(), {}, {}
        self.last_pos = None  # the last good position read, for checks that use whatever is known
        self.lost_until = st.get("lost_until", 0)  # orders may be resting that we don't know of, until this time
        # real results: bet size, daily loss stop and total loss stop (see results())
        self.peak, self.settled, self.settle_tried = st.get("peak"), dict(st.get("settled", {})), {}
        self.size, self.limits, self.loss_stop, self.real = 1.0, self.rules, "", {}
        self.results_error, self.write_errors = None, {}  # file -> why its last write failed
        # Every row of live_fills.csv is also kept in the state file, per mode. Results are worked out from this copy, and the
        # log must say exactly the same (check_log), so damage to either one shows. None = no copy yet (adopt_log).
        st = drop_first_tries(st, self.clock()) if st.get("mode") != mode else st
        self.kept, self.unlogged = st.get("fills", {}), st.get("unlogged", [])  # unlogged: rows not yet known to be in the log
        self.ledger = self.kept.get(mode)
        self._same, self._per_fill = None, (None, [])

    # ------------------------------------------------------------------ rules
    def ph(self, k, d=None):
        return self.rules["per_hedge"].get(k, d)

    def pf(self, k, d=None):
        return self.rules["portfolio"].get(k, d)

    # ------------------------------------------------------------------ what we hold
    def load_ours(self):
        """Read from the order log, which neither a restart nor --reset clears."""
        p, out = self.dir / "live_orders.csv", {}
        try:
            if p.exists():
                with p.open(newline="") as fh:
                    for r in csv.DictReader(fh):
                        if r["action"] == "place" and r["mode"] == self.mode and (r["ok"] == "1" or "no answer" in r["detail"]):
                            w = r["detail"].split()
                            slug = w[w.index("hedge") + 1] if "hedge" in w[:-1] else None
                            if r["venue"] == "polymarket_us":  # rested there: the hedge is the Kalshi market
                                if slug:
                                    out[slug] = r["market"]
                                continue
                            out[r["market"]] = slug or out.get(r["market"])
            return out
        except Exception as e:  # noqa: BLE001
            print(f"{now_iso()} ERROR can't read {p}: {e!r}", file=sys.stderr)
            return None

    def read_positions(self):
        """(Kalshi, Polymarket US) positions, None where unreadable (always None on a simulated venue)."""
        self.pos = None
        kp = self.call("kalshi", self.k.positions)
        self.tend()  # a fill never waits for both reads
        pp = self.call("polymarket_us", self.p.positions)
        if not (self.k.sent and kp is None) and not (self.p.sent and pp is None):
            self.pos = self.last_pos = (self.clock(), kp, pp)
        return kp, pp

    def fill_log(self):
        """One dict per fill (live_results.per_fill), from our own copy of the rows."""
        if self.ledger is None:
            self.adopt_log()
        if self._per_fill[0] != len(self.ledger):  # asked for every order in every sync; rows are only ever added
            self._per_fill = (len(self.ledger), live_results.per_fill(self.ledger))
        return self._per_fill[1]

    def adopt_log(self):
        """First start with this code, or the state file is gone: the log is all there is. Raises if it can't be right."""
        rows = [r for r in live_results.rows(self.dir / "live_fills.csv") if r["mode"] == self.mode]
        rows += [r for r in self.unlogged if r["mode"] == self.mode and r not in rows]
        live_results.per_fill(rows)
        missing = self.seen_fills - {r["fill_id"] for r in rows} - {x["fill"]["fill_id"] for x in self.pending}
        if missing:
            raise ValueError(f"live_fills.csv lacks {len(missing)} fill(s) the bot has seen: {sorted(missing)[:3]}")
        self.ledger = rows
        self.save()

    def record(self, row):
        """Add one row to our copy and the log. Our copy is saved first, so a crash in between loses nothing."""
        row = live_results.as_text(row, FILL_FIELDS)
        if self.ledger is not None:
            self.ledger.append(row)
        self.unlogged.append(row)
        self.save()
        self.write_unlogged()

    def write_unlogged(self):
        """Rows whose write to the log failed, or was cut off by a crash."""
        if not self.unlogged or self.ledger is None:
            return
        try:
            there = live_results.rows(self.dir / "live_fills.csv")
        except (OSError, ValueError, csv.Error):
            there = []  # damaged: new rows still go at its end
        for r in list(self.unlogged):
            if r not in there and not self.log("live_fills.csv", FILL_FIELDS, r):
                return
            self.unlogged.remove(r)
        self.save()

    def check_log(self):
        """Raises unless the log has exactly the rows of our own copy."""
        p = self.dir / "live_fills.csv"
        st = p.stat() if p.exists() else None
        stamp = (st and (st.st_mtime_ns, st.st_size), len(self.ledger))
        if self._same == stamp:
            return
        log = [r for r in live_results.rows(p) if r["mode"] == self.mode]
        key = lambda r: sorted(r.items())  # noqa: E731
        if sorted(log, key=key) != sorted(self.ledger, key=key):
            odd = next((r for r in log if r not in self.ledger), None) or next((r for r in self.ledger if r not in log), log[0] if log else {})
            raise ValueError(f"live_fills.csv ({len(log)} rows) differs from the bot's own copy ({len(self.ledger)} rows), "
                             f"first at fill {odd.get('fill_id')}")
        self._same = stamp

    def held(self, strict=True):
        """{Kalshi ticker: hedge slug} we hold: fills whose game isn't over, fills being hedged, and real positions in any
        market we ever sent an order for. The user's own positions in other markets don't count. Raises if it can't tell; strict=False gives what is known."""
        if self.ours is None and strict:
            raise ValueError("the order log can't be read")
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        out = dict(live_results.pair(x["ticker"], x["first"]["hedge_market"]) for x in self.fill_log()
                   if not live_results.game_over(x, now))
        out.update({x["o"]["ticker"]: x["o"]["hedge_slug"] for x in self.pending})
        if self.k.sent or self.p.sent:
            if self.pos is None and strict:
                raise ValueError("positions can't be read")
            _, kp, pp = self.pos or self.last_pos or (None, None, None)
            ours = self.ours or {}
            out.update({tk: slug for tk, slug in ours.items() if (kp or {}).get(tk) and tk not in out})
            for tk, slug in ours.items():  # one leg can settle before the other
                if (pp or {}).get(slug) and slug not in out.values():
                    out[tk] = slug
        return out

    def over_cap(self, w, held):
        """Why this order would break a cap (or "")."""
        t = self.clock()
        open_ = dict(held)
        open_.update({o["ticker"]: o["hedge_slug"] for o in self.resting.values()})
        settling = {o["ticker"]: o["hedge_slug"] for o in self.gone.values() if t - o["gone"] < GONE_SETTLE_S}
        if w["ticker"] in held:
            return "already holding this market"
        if w["ticker"] in open_:
            return "already have an order in this market"
        if settling.keys() - open_.keys():
            open_.update(settling)
            self.sync_soon(GONE_SETTLE_S)
        if w["ticker"] in settling:
            return "its last order just ended"
        game, day = live_games.game_of(w["hedge_slug"]), w["ticker"].split("-")[1:2]
        if not game:
            return f"can't tell which game {w['hedge_slug']} is"
        if len(open_) >= self.pf("max_open_hedges", 12):
            return f"{len(open_)} hedges open or waiting (limit {self.pf('max_open_hedges', 12)})"
        same = sum(live_games.game_of(s) == game or tk.split("-")[1:2] == day for tk, s in open_.items())
        if same >= self.pf("max_open_per_game", 2):
            return f"{same} open or waiting on this game (limit {self.pf('max_open_per_game', 2)})"
        props = sum(live_games.is_prop(s) for s in open_.values())
        if live_games.is_prop(w["hedge_slug"]) and props >= self.pf("max_prop_hedges_open", 4):
            return f"{props} player props open or waiting (limit {self.pf('max_prop_hedges_open', 4)})"
        return ""

    def sync_soon(self, s):
        self.last["sync"] = min(self.last["sync"], self.clock() - SYNC_S + s)

    def check_games(self):
        """Cancel orders on a game that has started or is off; if we hold a position on a game that is off, stop (the
        rules leave the rest to a person)."""
        try:
            held = self.held(strict=False)
        except Exception:  # noqa: BLE001  (fill log unreadable: still check waiting orders and fills being hedged)
            held = {x["o"]["ticker"]: x["o"]["hedge_slug"] for x in self.pending}
        mine = dict(held, **{o["ticker"]: o["hedge_slug"] for o in self.resting.values()})
        # watched per (Polymarket US game, Kalshi event), so an order whose two legs are on different games is caught even
        # when another order pairs the same Polymarket US game correctly
        games = {live_games.watch_key(tk, s): live_games.kalshi_event(tk) for tk, s in mine.items() if live_games.game_of(s)}
        self.games.watch({**self.want_games, **games})
        for g in games:
            state, why = self.games.state(g)
            if state == "started":
                for oid, o in list(self.resting.items()):
                    if live_games.watch_key(o["ticker"], o["hedge_slug"]) == g:
                        self.tend()
                        self.cancel_one(oid, f"game has started: {why}")
            if state != "off":
                continue
            for oid, o in list(self.resting.items()):
                if live_games.watch_key(o["ticker"], o["hedge_slug"]) == g:
                    self.tend()
                    self.cancel_one(oid, f"game is off: {why}")
            name = g.split("|")[0]  # off_killed holds game names (saved state from before 2026-12-21 does too)
            if name not in self.off_killed and any(live_games.watch_key(tk, s) == g for tk, s in held.items()):
                self.off_killed.add(name)
                msg = f"a game we hold is off: {name} ({why})"
                if self.killed:  # already stopped for another reason: whoever resets it must see this too
                    self.also(msg)
                else:
                    self.kill(msg)

    # ------------------------------------------------------------------ logging
    def disk(self, what, fn):
        """Run one file write. A failed one (full disk) must not cut short the hedge, kill or cancel it is part of: it stops
        new orders instead (blocked()) until that file can be written again. True if it worked."""
        try:
            fn()
            self.write_errors.pop(what, None)
            return True
        except OSError as e:
            self.write_errors[what] = f"can't write {what}: {e}"
            print(f"{now_iso()} ERROR {self.write_errors[what]}", file=sys.stderr)
            return False

    def log(self, name, fields, row):
        path = self.dir / name

        def write():
            text = io.StringIO()
            w = csv.DictWriter(text, fieldnames=fields, extrasaction="ignore")
            old = path.stat().st_size if path.exists() else 0
            if not old:
                w.writeheader()
            w.writerow(row)
            try:
                with path.open("ab+") as fh:
                    if old:  # a row cut off by a crash must not swallow this one
                        fh.seek(-1, os.SEEK_END)
                        if fh.read(1) != b"\n":
                            fh.write(b"\r\n")
                    fh.write(text.getvalue().encode())
            except OSError:  # no half rows
                if path.exists():
                    os.truncate(path, old)
                raise
        return self.disk(name, write)

    def log_order(self, action, venue, market, side, price, qty, ok, order_id="", detail=""):
        self.log("live_orders.csv", ORDER_FIELDS, dict(
            ts=now_iso(self.clock()), mode=self.mode, sent=(self.k if venue == "kalshi" else self.p).sent, action=action,
            venue=venue, market=market, side=side, price=price, qty=qty, ok=int(bool(ok)), order_id=order_id,
            detail=str(detail)[:300]))

    def write_status(self):
        unhedged = sum(x["left"] for x in self.pending)
        self.disk("live_status.json", lambda: write_whole(self.dir / "live_status.json", json.dumps(dict(
            at=now_iso(self.clock()), mode=self.mode, rests_on=self.rest_venue, killed=self.killed, resting=len(self.resting),
            unhedged_contracts=round(unhedged, 2), note=self.note, results_error=self.results_error, real=self.real, open_hedges=self.count_open(),
            fill_feed=bool(self.feed and self.feed.up),
            gate=trader.live_allowed(self.rules) if self.mode != "live" else True), indent=1) + "\n"))

    def count_open(self):
        try:
            return len(self.held())
        except Exception:  # noqa: BLE001
            return None  # unknown, which is not zero

    # ------------------------------------------------------------------ calls with error counting
    def call(self, venue, fn, *a):
        try:
            out = fn(*a)
            self.errors[venue] = 0
            return out
        except Busy:
            raise
        except ApiError as e:
            self.errors[venue] += 1
            print(f"{now_iso()} API error {self.errors[venue]}/3: {e}", file=sys.stderr)
            if self.errors[venue] >= 3:
                self.kill(f"3 API errors in a row on {venue}: {e}")
            raise

    # ------------------------------------------------------------------ kill
    def save(self):
        text = json.dumps(dict(
            live_recovery=self.live_recovery, unsure=self.unsure,
            mode=self.mode, killed=self.killed, lost_until=self.lost_until, peak=self.peak, settled=self.settled, pending=self.pending, orders={**self.gone, **self.resting},
            off_killed=sorted(self.off_killed), seen_fills=sorted(self.seen_fills), touched=sorted(self.touched),
            book={f"{v}|{m}": q for (v, m), q in self.book.items()}, unlogged=self.unlogged,
            fills={**self.kept, **({} if self.ledger is None else {self.mode: self.ledger})}), indent=1) + "\n"
        return self.disk("live_state.json", lambda: write_whole(self.state_file, text))

    def drop(self, oid):
        """An order stops resting: remember it, so a fill that beat the cancel is still hedged."""
        o = self.resting.pop(oid, None)
        if o:
            self.gone[oid] = dict(o, gone=self.clock())

    def kill(self, why):
        if not self.killed:
            self.killed = dict(reason=why, at=now_iso(self.clock()))
            self.save()
            print(f"{now_iso()} KILLED: {why}", file=sys.stderr)
        self.cancel_everything(f"kill: {why}", force=self.clock() < self.lost_until)

    def also(self, msg):
        """Something else went wrong after the bot stopped: whoever resets it must see this too."""
        self.killed["reason"] += f"; also {msg}"
        print(f"{now_iso()} {msg}", file=sys.stderr)
        self.save()

    @contextmanager
    def hedges_first(self):
        """While fills are being read and hedged, cancel_everything() only notes what it was asked: it runs right after them.
        (A kill still stops new orders at once.)"""
        outer, self._hedging_now = self._hedging_now, True
        try:
            yield
        finally:
            self._hedging_now = outer
            if not outer:
                self.cancel_noted()

    def cancel_noted(self):
        if self._cancel_after is None:
            return
        (why, force), self._cancel_after = self._cancel_after, None
        outer, self._hedging_now = self._hedging_now, False
        try:
            self.cancel_everything(why, force)
        finally:
            self._hedging_now = outer

    def hedge_due(self):
        """A fill is waiting to be read, or a hedge to be (re)tried."""
        t = self.clock()  # x["next"] is LATE_RETRY_S after its last try
        return self.bell.is_set() or any(t >= x.get("next", 0) - (0 if x.get("retry") else LATE_RETRY_S - HEDGE_RETRY_S)
                                         for x in self.pending)

    def cancel_everything(self, why, force=False, again=False):
        """True if nothing rests any more. If the cancel-all fails, orders are cancelled one by one, but only for CANCEL_BUDGET_S and
        until a hedge is due; sync() does the rest. Orders also expire on their own within ORDER_LIFE_S."""
        if not self.resting and not force:
            if self.clock() >= self.lost_until:
                self.cancel_failed_at = 0.0
            return True
        if self._hedging_now:
            self._cancel_after = (why, force or bool(self._cancel_after and self._cancel_after[1]))
            return False
        if self.killed and not (force or again) and 0 <= self.clock() - self.cancel_failed_at < CANCEL_AGAIN_S:
            return False  # it failed a moment ago and sync() repeats it: callers going through many orders must not hold up hedges
        self.cancel_tries += 1
        refused = False
        try:
            ok, d = self.rest.cancel_all()  # not via call(): a kill must not recurse
        except ApiError as e:
            ok, d, refused = False, str(e), isinstance(e, Busy) or "HTTP 429" in str(e)
        self.log_order("cancel_all", self.rest_venue, "*", "", "", len(self.resting), ok, detail=why if ok else f"{why} | {str(d)[:100]}")
        if ok:
            self.cancel_failed_at = 0.0
            for oid in list(self.resting):
                self.drop(oid)
            self.lost_until = 0
        elif not refused:  # PmusRest already started the hold on 429. Skip individual cancels then.
            t = self.clock()
            # the ones not tried for longest first, so a few that hang can't keep the others up
            for oid in sorted(self.resting, key=lambda k: self.resting[k].get("cancel_tried", 0)):
                if self.clock() - t >= CANCEL_BUDGET_S or self.hedge_due():
                    break
                o = self.resting[oid]
                o["cancel_tried"] = self.clock()
                try:
                    if self.rest.cancel(oid, self.rest_mkt(o))[0]:
                        self.drop(oid)
                except Busy:
                    break
                except ApiError as e:
                    if "HTTP 429" in str(e):
                        break
        if not ok:
            retry = self.resting or self.clock() < self.lost_until
            self.cancel_failed_at = self.clock() if retry else 0.0
            if retry:
                self.sync_soon(CANCEL_AGAIN_S)
        self.save()
        return ok

    def lost(self):
        """Orders may be resting at Kalshi that we have no id for, so they can't be counted or hedged: nothing new until a
        cancel-all gets through or they have expired by themselves."""
        self.lost_until = self.clock() + ORDER_LIFE_S + 60
        self.save()

    def blocked(self):
        """Why no new orders may be placed right now (or "")."""
        if self.killed:
            return f"killed: {self.killed['reason']}"
        if STOP_FILE.exists():
            return f"STOP file {STOP_FILE}"
        unhedged_usd = sum(x["left"] * x["fill_px"] for x in self.pending)
        if unhedged_usd > self.limits["portfolio"].get("max_unhedged_exposure", 5.0):
            return f"unhedged exposure ${unhedged_usd:.2f} over the limit"
        if self.clock() < self.lost_until:
            return "an order got no answer and couldn't be cancelled yet"
        return next(iter(self.write_errors.values()), "") or self.loss_stop

    # ------------------------------------------------------------------ real results
    def results(self):
        """Bet size and loss stops from what the live bot really won and lost. Anything unreadable stops new orders, and so
        does a log that isn't the same as our own copy; the loss limits are still checked then, on our copy."""
        if "live_state.json" in self.write_errors:  # try again what failed (write_unlogged does the fill log)
            self.save()
        if "live_orders.csv" in self.write_errors:
            self.log_order("disk_check", "kalshi", "*", "", "", 0, 1)
        try:
            now = datetime.fromtimestamp(self.clock(), timezone.utc)
            fills = self.fill_log()
            for x in fills:
                if x["left"] and live_results.game_over(x, now) and x["ticker"] not in self.settled \
                        and self.clock() - self.settle_tried.get(x["ticker"], 0) > 600:
                    self.settle_tried[x["ticker"]] = self.clock()
                    yes = self.settlement(x["ticker"])
                    if yes is not None:
                        self.settled[x["ticker"]] = yes
            total, today = live_results.totals(fills, now, self.settled)
        except Exception as e:  # noqa: BLE001
            self.results_error = self.loss_stop = f"can't work out real results: {e!r}"
            return
        b = self.rules["bankroll"]
        equity = b["kalshi_start"] + b["polymarket_us_start"] + total
        peak = max(equity, self.peak if self.peak is not None else equity)
        if peak != self.peak:
            self.peak = peak
            self.save()
        self.size = trader.scale_for(self.rules, equity)
        self.limits = trader.scaled(self.rules, self.size)
        ll = self.limits["loss_limits"]
        self.real = dict(result=round(total, 2), today=round(today, 2), below_high=round(peak - equity, 2), bet_size=self.size,
                         max_per_side=self.limits["per_hedge"]["max_cost_per_leg"],
                         max_unhedged=self.limits["portfolio"]["max_unhedged_exposure"],
                         daily_loss_stop=ll["daily_loss_stop"], drawdown_kill=ll["total_drawdown_kill"])
        self.loss_stop = f"daily loss stop: ${-today:.2f} lost today" if -today >= ll["daily_loss_stop"] else ""
        if peak - equity >= ll["total_drawdown_kill"] and not self.killed:
            self.kill(f"real results are ${peak - equity:.2f} below their high (limit ${ll['total_drawdown_kill']:.2f})")
        self.results_error = None
        try:
            self.write_unlogged()
            self.check_log()
        except Exception as e:  # noqa: BLE001
            self.results_error = self.loss_stop = f"the fill log is damaged: {e}"

    def sized(self, w):
        """The trader plans at base size; scale to the size real results allow. None if that is too small to trade."""
        n = live_results.whole(w["count"] * self.size) if self.size != 1.0 else w["count"]
        return dict(w, count=float(n), base=w["count"]) if n >= self.ph("min_contracts", 1) else None

    # ------------------------------------------------------------------ orders
    def uncertain_orders_clear(self):
        return True

    def market_uncertain(self, w):
        """Both legs stay blocked for at least UNSURE_S and two clean position checks."""
        return w["ticker"] in self.unsure or w["hedge_slug"] in self.unsure

    def sync(self):
        # Never wait on plan generation to take orders down, even if the source is broken.
        tries = self.cancel_tries
        if STOP_FILE.exists() and not self.killed:
            self.kill(f"STOP file {STOP_FILE}")
        if self.cancel_tries == tries:
            if self.clock() < self.lost_until:
                self.cancel_everything("an earlier order got no answer", force=True)
            elif self.killed or self.cancel_failed_at:
                self.cancel_everything(self.blocked() or "retry failed cancel-all", again=True)
        if self.killed or self.clock() < self.lost_until:
            self.note = self.blocked()
            self.results()
            return
        src = self.source()
        if src is None:
            return
        now = self.clock()
        want, why = self.desired(src, now)
        self.results()
        stop = self.blocked()
        if STOP_FILE.exists() and not self.killed:
            self.kill(f"STOP file {STOP_FILE}")
            stop = self.blocked()
        if want is None or stop:
            self.note = why or stop
            if self.cancel_tries == tries:  # once per sync: a second one that hangs would only hold up hedges
                self.cancel_everything(self.note, again=True)
            return
        self.note = ""
        want = {key: s for key, s in ((key, self.sized(w)) for key, w in want.items()) if s}
        self.want_games = {live_games.watch_key(w["ticker"], w["hedge_slug"]): live_games.kalshi_event(w["ticker"])
                           for w in want.values() if live_games.game_of(w["hedge_slug"])}
        self.asked &= set(self.want_games)
        self.guarded(self.check_games)
        if self.killed:
            return
        for oid, o in list(self.resting.items()):  # cancel what's no longer wanted (or changed, or about to expire)
            self.tend()
            if oid not in self.resting:
                continue
            w = want.get(o["key"])
            if w is None or not self.same_order(o, w) \
                    or o["expires"] - now < REFRESH_LEFT_S or self.too_close(o, now):
                self.cancel_one(oid, "no longer wanted" if w is None else "replace/expiry/start")
        have = {o["key"] for o in self.resting.values()}
        self.k_cash_read = False
        new = {key: w for key, w in want.items() if key not in have and not self.too_close(w, now)
               and not self.market_uncertain(w)}
        self.skips = {key: why for key, why in self.skips.items() if key in new}
        self.told = {key: why for key, why in self.told.items() if key in new}
        if not new:
            return
        try:  # what we already know rules most orders out: don't read positions every 20 s for an order at a cap
            known = self.held(strict=False)
            maybe = any(not (self.over_cap(w, known) or self.not_on(w)) for w in new.values())
        except Exception:  # noqa: BLE001
            maybe = True
        if maybe:
            self.note = "no new orders: can't read positions"  # stays if the read fails: that ends this sync
            self.read_positions()
            self.note = ""
        for key, w in new.items():
            self.tend()
            if self.hedging() or self.blocked():  # hedge first; nothing new while a fill is unhedged
                return
            try:
                held = self.held(strict=maybe)  # again for each order: the one before may have filled
            except Exception as e:  # noqa: BLE001
                self.note = f"no new orders: can't count what is open ({e})"
                return
            why = self.over_cap(w, held) or self.not_on(w)
            if why:
                if self.skips.get(key) != why and not why.endswith(("just ended", "not read yet")):  # once, not every 20 s
                    self.log_order("skip", self.rest_venue, self.rest_mkt(w), w["raw_side"], w["px"], w["count"], 0, detail=why)
                self.skips[key] = why
                continue
            if not maybe:  # allowed only since we looked: positions weren't read this time, so next time
                self.sync_soon(2)
                continue
            self.skips.pop(key, None)
            self.place(w, now)

    def not_on(self, w):
        """Why this game takes no orders (or "")."""
        g = live_games.watch_key(w["ticker"], w["hedge_slug"])
        state, why = self.games.state(g)
        if state == "unknown" and g not in self.asked:  # first time we see this game: the answer takes about a second
            self.asked.add(g)
            self.sync_soon(2)
        return "" if state == "pre" else f"game {state}: {why}"

    def hedging(self):
        """A fill still being hedged, other than small leftovers already past their deadline (those are retried in the
        background and count toward max_unhedged_exposure; they don't hold up new orders)."""
        return any(not x.get("small") for x in self.pending)

    def too_close(self, o, now):
        return bool(o.get("event_time")) and epoch(o["event_time"]) - now < STOP_BEFORE_START_S

    def hedge_edge(self, o, hedge_px):
        n = max(1, int(o["count"]))
        return 1 - o["px"] - hedge_px - o["fee_coef"] * hedge_px * (1 - hedge_px) - kalshi_maker_fee(o["ticker"], o["px"], n) / n

    def skip(self, w, detail):
        """Log why an order isn't placed: once, not every 20 s with slightly different numbers."""
        why = re.sub(r"[\d.]+", "#", detail)
        if self.told.get(w["key"]) != why:
            self.log_order("skip", self.rest_venue, self.rest_mkt(w), w["raw_side"], w["px"], w["count"], 0, detail=detail)
        self.told[w["key"]] = why

    def valid_edge(self, edge):
        return self.ph("cancel_below_edge_cents", 0.0) - 1e-9 <= edge * 100 <= self.ph("max_plausible_edge_cents", 15) + 1e-9

    def place(self, w, now):
        # fresh check of the hedge: never post an order whose hedge already loses money
        try:
            lv = self.hedge_levels(w)
        except Exception as e:  # noqa: BLE001
            self.skip(w, f"hedge book: {e}")
            return
        edge = self.hedge_edge(w, lv[0][0]) if lv else None
        if edge is None or not self.valid_edge(edge):
            why = "implausible edge" if edge is not None and edge * 100 > self.ph("max_plausible_edge_cents", 15) else "no edge"
            self.skip(w, f"hedge now {lv[0][0] if lv else 'empty'}: {why}")
            return
        if lv[0][0] > w["hedge_limit"] + 1e-9:
            self.skip(w, f"hedge now {lv[0][0]}, over its limit {w['hedge_limit']}")
            return
        w = dict(w, asked=w["count"])
        if w["count"] > w.get("base", w["count"]):  # bigger than the trader checked: the hedge's depth must allow it
            depth = sum(q for px, q in lv if self.hedge_edge(w, px) >= 0) / self.ph("min_hedge_depth_multiple", 1.5)
            w["count"] = float(max(w["base"], min(w["count"], live_results.whole(depth))))
        short = self.cash_short(w)
        if short:
            self.skip(w, short)
            return
        self.touched.add(self.rest_mkt(w))
        # A crash after dispatch but before the reply is also an unknown placement.
        markets = (w["ticker"], w["hedge_slug"])
        if self.rest.sent:
            for market in markets:
                self.unsure[market] = self.clock() + UNSURE_S
        saved = self.save()
        if self.rest.sent:
            for market in markets:
                self.unsure.pop(market, None)  # the durable guard remains until the outcome is saved
        if not saved:
            return
        self.ours[w["ticker"]] = w["hedge_slug"]
        row = (self.rest_venue, self.rest_mkt(w), w["raw_side"], w["px"], w["count"])
        # A third API failure also triggers kill(). Coalesce its cancellation with the
        # forced cancellation below, after the ambiguous placement is recorded on disk.
        with self.hedges_first():
            try:
                oid, remaining, err = self.call(self.rest_venue, self.rest.place, self.rest_body(w, now))
                if oid is not None and (not valid_id(oid) or oid in self.resting or oid in self.gone
                                        or not math.isfinite(remaining) or not 0 <= remaining <= w["count"]):
                    raise ApiError("invalid or reused placement id or remaining quantity")
                if not oid and not err:
                    raise ApiError("no order id and no refusal")
            except Busy as e:  # turned away at the door: no order was made
                self.log_order("place", *row, 0, detail=f"refused: {e}")
                return
            except Exception as e:  # noqa: BLE001
                # no answer, or one that makes no sense: the order may be resting without us knowing its id. Cancel everything; reconcile() catches a fill
                self.log_order("place", *row, 0, detail=f"hedge {self.hedge_mkt(w)} {w['hedge_raw']} no answer: {e}")
                self.unsure[w["ticker"]] = self.unsure[w["hedge_slug"]] = self.clock() + UNSURE_S
                for market in (w["ticker"], w["hedge_slug"]):
                    self.uncertain_checks.pop(market, None)
                self.lost()
                self.cancel_everything("an order got no answer", force=True)
                raise
        self.log_order("place", *row, bool(oid),
                       oid or "", err or f"hedge {self.hedge_mkt(w)} {w['hedge_raw']} <= {w['hedge_limit']}")
        if oid:
            w = dict(w, shard=self.shards.get(w["ticker"]), rest=self.rest_venue)
            self.resting[oid] = dict(w, placed=now, expires=now + ORDER_LIFE_S, filled=0.0)
            if remaining <= 0:  # taken, but nothing rests: if it filled, that fill must be recognised
                self.drop(oid)
            self.save()

    def rest_body(self, w, now):
        return venues.kalshi_order(w["ticker"], w["raw_side"], w["px"], w["count"], resting=True,
                                   expires_ts=int(now + ORDER_LIFE_S))["body"]

    def cash_short(self, w):
        """Why the cash on either venue can't cover this order and its hedge (or "")."""
        # Polymarket US must be able to pay for the hedge of every resting order at once
        need = sum(o["count"] * o["hedge_limit"] for o in self.resting.values()) + w["count"] * w["hedge_limit"]
        bp = self.call("polymarket_us", self.p.buying_power)
        b = self.limits["bankroll"]
        if bp is not None:
            bp -= b.get("reserve_polymarket_us", b.get("reserve_per_venue", 0.0))
        if bp is not None and need > bp:
            return f"Polymarket US buying power ${bp:.2f} < ${need:.2f} needed for hedges"
        return self.kalshi_short(w)

    def kalshi_need(self, shard, orders):
        """Kalshi cash these orders need on one exchange."""
        return sum(self.kalshi_cost(o, o["count"] - o["filled"]) for o in orders if o.get("shard") == shard and o["count"] > o["filled"])

    def kalshi_cost(self, o, n):
        """Kalshi cash n contracts of this order can take."""
        return n * o["px"] + kalshi_maker_fee(o["ticker"], o["px"], max(1, math.ceil(n)))

    def kalshi_short(self, w):
        """Why Kalshi's cash can't cover this order (or ""). Cash already promised to our other resting orders on the same
        shard is subtracted: if Kalshi's balance is already net of them this only makes us place fewer orders."""
        if not self.k_cash_read:  # once per sync: Kalshi allows one balance read a second
            self.k_cash = self.call("kalshi", self.k.shard_cash)
            self.k_cash_read, self.k_cash_at = True, self.clock()
        if self.k_cash is None:
            return ""
        if w["ticker"] not in self.shards:
            try:
                self.shards[w["ticker"]] = self.k.shard(w["ticker"])
            except Exception as e:  # noqa: BLE001  (public data; not a trading error)
                return f"Kalshi exchange shard unknown: {e}"
        shard = self.shards[w["ticker"]]
        need = self.kalshi_need(shard, [*self.resting.values(), dict(w, filled=0.0, shard=shard)])
        cash, b = self.k_cash.get(shard, 0.0), self.limits["bankroll"]
        keep = b.get("reserve_kalshi", b.get("reserve_per_venue", 0.0))  # on each exchange: cash on another can't pay its fees
        return "" if need <= cash - keep + 1e-9 else \
            f"Kalshi cash on exchange {shard} ${cash:.2f} < ${need:.2f} needed + ${keep:.2f} reserve"

    def cancel_one(self, oid, why):
        o = self.resting.get(oid)
        if o is None:  # a cancel-all a moment ago took it down too
            return
        if self.killed and self.errors[self.rest_venue] >= 3:  # not answering: sync() repeats the cancel-all, not every caller
            return
        try:
            ok, d = self.call(self.rest_venue, self.rest.cancel, oid, self.rest_mkt(o))
        except ApiError:
            return
        self.log_order("cancel", self.rest_venue, self.rest_mkt(o), o["raw_side"], o["px"], o["count"] - o["filled"], ok, oid, why)
        if ok:
            self.drop(oid)
            self.save()

    def reprice(self):
        """cancel_if_hedge_moves: re-read up to REPRICE_N resting orders' hedge books per pass, round robin."""
        if not self.ph("cancel_if_hedge_moves", True) or not self.resting:
            return
        ids = list(self.resting)
        batch = [ids[(self.rr + i) % len(ids)] for i in range(min(self.REPRICE_N, len(ids)))]
        self.rr = (self.rr + len(batch)) % max(1, len(ids))
        now = self.clock()
        for oid in batch:
            self.tend()
            o = self.resting.get(oid)
            if not o:
                continue
            if self.too_close(o, now):
                self.cancel_one(oid, "10 min before start")
                continue
            try:
                lv = self.hedge_levels(o)
            except Exception:  # noqa: BLE001
                continue
            # over its hedge limit a fill could not be hedged, however good the edge: cancel, and the next plan sets a new limit
            ok = lv and lv[0][0] <= o["hedge_limit"] + 1e-9
            o["edge"], o["edge_at"] = self.hedge_edge(o, lv[0][0]) if ok else -1.0, now
            if not ok or not self.valid_edge(o["edge"]):
                self.cancel_one(oid, f"hedge moved to {lv[0][0] if lv else 'empty'}")

    # ------------------------------------------------------------------ fills and hedges
    def tend(self):
        """If the feed says we were filled, hedge now. Called between any two requests of the slower jobs. Kalshi's REST list
        can trail its feed by a moment, so look a few times; the 1.5 s reads remain as a backstop."""
        if not self.bell.is_set():
            return
        self.bell.clear()
        for wait in self.TEND_WAITS:
            time.sleep(wait)
            n = len(self.seen_fills)
            self.guarded(self.poll_fills)
            if len(self.seen_fills) > n:
                return

    def poll_fills(self):
        with self.hedges_first():
            try:
                self.book_fills()
            finally:  # whatever went wrong with the reading: fills already known are hedged
                self.hedge_pending()

    def book_fills(self):
        t = self.clock()
        fills = self.new_fills()
        for f in fills:
            o = self.resting.get(f["order_id"]) or self.gone.get(f["order_id"])
            if f["fill_id"] in self.seen_fills or o is None:
                continue
            self.seen_fills.add(f["fill_id"])
            if self.rest is self.k and self.k_cash and o.get("shard") in self.k_cash:  # spent since the balance was read
                self.k_cash[o["shard"]] -= f["qty"] * f["px"] + f["fee"]
            o["filled"] += f["qty"]
            if o["filled"] >= o["count"] - 1e-9:
                self.drop(f["order_id"])
            sign = 1 if f["raw_side"] == "yes" else -1
            leg = (self.rest_venue, self.rest_mkt(o))
            self.book[leg] = self.book.get(leg, 0.0) + sign * f["qty"]
            self.pending.append(dict(o=o, fill=f, left=f["qty"], got=0.0, spend=0.0, pfee=0.0, fill_px=f["px"],
                                     first=epoch(f["ts"]), seen=t))
            self.save()
        # only now: after a long time without an answer, the fills just read can be of orders older than this
        before = len(self.gone)
        self.gone = {oid: o for oid, o in self.gone.items() if t - o["gone"] < GONE_KEEP_S or self.unresolved(o)}
        if len(self.gone) != before:
            self.save()

    def hedge_pending(self):
        with self.hedges_first():
            self.hedge_all()
            self.cancel_noted()  # here already: an override goes on after this

    def hedge_all(self):
        now = self.clock()
        for x in list(self.pending):
            o, f = x["o"], x["fill"]
            if x.get("retry") and now < x.get("next", 0):
                continue
            x["next"] = now + LATE_RETRY_S
            # Normalize decimal contract balances, including restored state. A one-cent
            # remainder (e.g. 3 - 2.99) must stay eligible for hedging.
            x["left"] = round(x["left"], 9)
            if x["left"] >= MIN_PMUS_QTY:
                try:
                    got, avg, pfee, detail = self.buy_hedge(x)
                except Exception as e:  # noqa: BLE001  (the other fills must still be hedged)
                    got, avg, pfee, detail = 0.0, None, 0.0, "API error" if isinstance(e, ApiError) else f"error {e!r}"
                    self.cancel_noted()  # hedging doesn't work right now: don't let orders fill meanwhile
                self.log_order("hedge_ioc", self.hedge_venue, self.hedge_mkt(o), o["hedge_raw"], o["hedge_limit"],
                               round(x["left"], 2), got > 0, detail=f"filled {got:g} @ {avg} {detail}")
                if got and avg is not None and avg > o["hedge_limit"] + 0.005:
                    # impossible if the venue prices orders the way its docs say (YES price, NO = 1 - price); a
                    # fill above our limit means the convention is wrong, so stop after this one hedge
                    self.kill(f"hedge on {self.hedge_mkt(o)} filled at {avg:.4f}, above its limit {o['hedge_limit']}: "
                              f"check the {self.hedge_venue} price convention (venues.py)")
                if got:
                    if pfee is None:  # simulated: the fee the venue would charge
                        pfee = fee(self.hedge_venue, o["fee_coef"], avg, max(1, math.ceil(got)))
                    x["got"] += got
                    x["spend"] += got * avg
                    x["pfee"] += pfee
                    x["left"] = round(x["left"] - got, 9)
                    sign = 1 if o["hedge_raw"] == "yes" else -1
                    leg = (self.hedge_venue, self.hedge_mkt(o))
                    self.book[leg] = self.book.get(leg, 0.0) + sign * got
            done = x["left"] < MIN_PMUS_QTY
            late = self.clock() - x["first"] > (LATE_LOG_S if x.get("retry") else self.pf("max_unhedged_seconds", 15))
            if done or late:
                # all that is unhedged right now, this fill included (what we paid for it is what we can lose)
                at_risk = sum(y["left"] * y["fill_px"] for y in self.pending)
                small = not done and at_risk < self.limits["portfolio"].get("small_unhedged_usd", 0.0)
                # Save the kill and replacement retry together with the late fill record.
                # A crash while writing the log must not leave an unhedged fill without a retry.
                stop_reason = None
                if not done:
                    if small:  # a sliver (e.g. 0.30 contracts, 10c) doesn't stop the bot; it is retried calmly
                        print(f"{now_iso()} small unhedged: {x['left']:g} {o['ticker']} (${at_risk:.2f} unhedged in all, "
                              f"under ${self.limits['portfolio']['small_unhedged_usd']:g}); not stopping, retrying",
                              file=sys.stderr)
                    else:
                        stop_reason = (f"fill on {o['ticker']} still {x['left']:g} contracts unhedged after "
                                  f"{self.pf('max_unhedged_seconds', 15)} s (hedge limit {o['hedge_limit']})")
                    # keep the remainder on the list: it is retried at the same limit until the game starts
                    if not self.too_close(o, now):
                        self.pending.append(dict(x, first=now, got=0.0, spend=0.0, pfee=0.0, retry=True, small=small))
                if stop_reason and not self.killed:
                    self.killed = dict(reason=stop_reason, at=now_iso(self.clock()))
                    print(f"{now_iso()} KILLED: {stop_reason}", file=sys.stderr)
                self.finish(x, self.clock(), "hedged" if done else ("PARTIAL" if x["got"] else "UNHEDGED"))
                if stop_reason:
                    self.kill(stop_reason)
        if self.pending or self._had_pending:  # save while anything is unhedged, and once more when it clears
            self.save()
        self._had_pending = bool(self.pending)
        if self.blocked() and not self.killed and self.resting and self.clock() - self.cancel_failed_at >= CANCEL_AGAIN_S:
            self.cancel_everything(self.blocked())

    def finish(self, x, now, status):
        self.pending.remove(x)
        row = fill_row(x, now, status, self.mode)
        # saves at once, and both changes together: a fill is on disk as being hedged or as logged, never both or neither
        self.record(row)
        o, f = x["o"], x["fill"]
        print(f"{now_iso(now)} [{self.mode}] fill {f['qty']:g} {o['ticker']} {f['raw_side']} @ {f['px']} -> {status} "
              f"{x['got']:g} @ {row['hedge_avg_px'] or None}, locked ${row['locked_pnl']:+.2f}")

    # ------------------------------------------------------------------ reconciliation (live only)
    def reconcile(self):
        self.check_games()  # first: it must not depend on the reads below
        try:
            kp, pp = self.read_positions()
        except Exception:
            self.uncertain_checks.clear()
            raise
        if kp is None or pp is None:
            self.uncertain_checks.clear()
            return
        bad = []
        books = {("kalshi" if live_results.on_kalshi(m) else "polymarket_us", m): 0.0 for m in self.touched} | self.book
        for (venue, mkt), mine in books.items():
            mine += self.not_yet_booked(venue, mkt)
            theirs = (kp if venue == "kalshi" else pp).get(mkt, 0.0)
            if theirs == 0.0 and abs(mine) > 0:
                continue  # settled and paid out (or not yet visible); settlement removes it on both sides
            if abs(theirs - mine) > 0.011:
                bad.append((f"{venue} {mkt}:", f"venue {theirs:g} vs ours {mine:g}"))
        if self.unsure:
            if bad or self.clock() < self.lost_until or not self.uncertain_orders_clear():
                self.uncertain_checks.clear()
            else:
                for market, until in list(self.unsure.items()):
                    checks = self.uncertain_checks.get(market, 0) + 1
                    self.uncertain_checks[market] = checks
                    if checks >= 2 and self.clock() >= until:
                        del self.unsure[market], self.uncertain_checks[market]
                self.save()
        self.mismatch = self.mismatch + 1 if bad else 0
        if self.mismatch >= 2:  # twice in a row, so a fill that is still being processed doesn't trip it
            if not self.killed:
                self.kill("positions differ from our books: " + "; ".join(" ".join(b) for b in bad[:3]))
            else:  # already stopped: add what isn't in the reason yet, each market once
                new = [b for b in bad if b[0] not in self.killed["reason"]]
                if new:
                    self.also("positions differ from our books: " + "; ".join(" ".join(b) for b in new[:3]))

    # ------------------------------------------------------------------ loop
    def guarded(self, fn):
        """Run one part of the loop. API errors are already counted by call(); anything else is logged and the loop
        goes on, because exiting would stop the hedging of fills already made."""
        try:
            fn()
        except ApiError:
            pass
        except Exception as e:  # noqa: BLE001
            import traceback
            print(f"{now_iso()} ERROR in {fn.__name__}: {e!r}\n{traceback.format_exc(limit=3)}", file=sys.stderr)

    def step(self):
        t = self.clock()
        self.tend()
        self.guarded(self.poll_fills)  # fills before anything slower
        if t - self.last["sync"] >= SYNC_S:
            self.last["sync"] = t
            self.guarded(self.sync)
            self.tend()
        for k, every, fn in (("reprice", REPRICE_S, self.reprice), ("reconcile", RECONCILE_S, self.reconcile)):
            if t - self.last[k] >= every:
                self.last[k] = t
                self.guarded(fn)
        if t - self.last["status"] >= STATUS_S:
            self.last["status"] = t
            self.write_status()


def fill_row(x, now, status, mode):
    """The live_fills.csv row of one fill being hedged (an entry of Runner.pending)."""
    o, f = x["o"], x["fill"]
    avg = x["spend"] / x["got"] if x["got"] else None
    locked = (1 - f["px"] - avg) * x["got"] - x["pfee"] - f["fee"] * (x["got"] / f["qty"]) if x["got"] else -f["fee"]
    on_pmus = o.get("rest") == "polymarket_us"  # which leg rested decides which venue charged which fee
    mkt, hedge = (o["hedge_slug"], o["ticker"]) if on_pmus else (o["ticker"], o["hedge_slug"])
    kfee, pfee = (x["pfee"], f["fee"]) if on_pmus else (f["fee"], x["pfee"])
    return dict(
        mode=mode, hedge_key=o["key"], kalshi_order_id=f["order_id"], fill_id=f["fill_id"], fill_ts=f["ts"],
        seen_ts=now_iso(x["seen"]), hedged_ts=now_iso(now), seconds_to_hedge=round(now - x["first"], 2),
        ticker=mkt, raw_side=f["raw_side"], fill_px=f["px"], fill_qty=f["qty"], kalshi_fee=round(kfee, 6),
        hedge_market=hedge, hedge_side=o["hedge_raw"], hedge_limit=o["hedge_limit"],
        hedged_qty=round(x["got"], 2), hedge_avg_px=round(avg, 4) if avg else "", pmus_fee=round(pfee, 4),
        unhedged_qty=round(max(0.0, x["left"]), 2), locked_pnl=round(locked, 2),
        status=("retry " if x.get("retry") else "") + status, event_time=o.get("event_time", ""))


def drop_first_tries(st, now):
    """A state whose list of fills being hedged is about to be dropped (--reset, or another mode): log each one as it
    stands, so what it cost still counts."""
    if not st.get("pending"):
        return st
    # a fill in retry is in the log already; only what its retry hedged since is new
    new = [live_results.as_text(fill_row(x, now, "PARTIAL" if x["got"] else "UNHEDGED", st["mode"]), FILL_FIELDS)
           for x in st["pending"] if x["got"] or not x.get("retry")]
    fills = dict(st.get("fills", {}))
    if st["mode"] in fills:
        fills[st["mode"]] = fills[st["mode"]] + new
    return dict(st, pending=[], fills=fills, unlogged=st.get("unlogged", []) + new)


def kalshi_settlement(ticker):
    """What YES paid on a settled Kalshi market (0..1), or None if it hasn't settled."""
    try:  # one short try (same reading as grade.venue_yes_settlement, which retries for seconds and would hold up hedges)
        m = public_get(f"{KALSHI_PUBLIC}/markets/{ticker}", timeout=3).get("market") or {}
    except Exception:  # noqa: BLE001
        return None
    if m.get("result") in ("yes", "no"):
        return 1.0 if m["result"] == "yes" else 0.0
    v = m.get("settlement_value_dollars")
    return float(v) if m.get("status") in ("settled", "finalized") and v not in (None, "") else None


def hedger_git(*args):
    import hedger
    return hedger.git(*args)


def decide_mode(rules, demo=False):
    """('live' | 'kalshi-demo' | 'dry_run', kalshi venue, pmus venue, gate)."""
    gate = trader.live_allowed(rules)
    pm_cash = rules["bankroll"]["polymarket_us_start"]
    if demo:
        return "kalshi-demo", KalshiLive(demo=True), PmusDry(cash=pm_cash), gate
    if gate is True:
        return "live", KalshiLive(), PmusLive(), gate
    return "dry_run", KalshiDry(), PmusDry(cash=pm_cash), gate


# ======================================================================================================== one-off checks
def verify_pmus(slug):
    """POST /v1/order/preview for a tiny BUY_SHORT (buy NO) at a NO price of 0.40, which venues.py sends as YES price 0.60.
    Preview validates an order without submitting it; nothing is placed."""
    body = venues.pmus_order(slug, "no", 0.40, 1)["body"]
    st, d = signed("polymarket_us", "POST", venues.PMUS_API, venues.PMUS_PREVIEW_PATH, body={"request": body})
    print("sent price.value:", body["price"]["value"], "intent:", body["intent"])
    print("HTTP", st)
    print(json.dumps(d, indent=1)[:2500])


def kalshi_demo_smoke():
    """Fake-money check of the real Kalshi request path: balance, one 1c post-only YES bid on an open demo market,
    read it back through fills, cancel it."""
    k = KalshiLive(demo=True)
    print("demo cash:", k.cash())
    mk = public_get(KALSHI_DEMO + KPATH + "/markets", {"status": "open", "limit": 50}).get("markets") or []
    m = next((x for x in mk if float(x.get("yes_bid_dollars") or 0) > 0.02), mk[0] if mk else None)
    if not m:
        sys.exit("no open demo market found")
    body = venues.kalshi_order(m["ticker"], "yes", 0.01, 1, resting=True, expires_ts=int(time.time() + 120))["body"]
    oid, rem, err = k.place(body)
    print("placed:", m["ticker"], oid, "remaining", rem, err)
    print("fills in last minute:", len(k.fills(time.time() - 60)))
    if oid:
        print("cancel:", k.cancel(oid, m["ticker"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=os.path.expanduser("~/hedger-data"))
    ap.add_argument("--kalshi-demo", action="store_true", help="Kalshi side on the fake-money demo exchange")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--check", action="store_true", help="build the bot as it would start, say what it is, send nothing")
    ap.add_argument("--reset", action="store_true", help="clear a kill (a person's decision)")
    ap.add_argument("--accept-positions", action="store_true", help="with --reset: drop the bot's own position record, after a person "
                    "has checked or fixed the positions on both exchanges")
    ap.add_argument("--verify-pmus", metavar="SLUG")
    ap.add_argument("--kalshi-demo-smoke", action="store_true")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    if a.accept_positions and not a.reset:
        ap.error("--accept-positions only goes with --reset")
    load_env_files(demo=a.kalshi_demo or a.kalshi_demo_smoke)
    if a.verify_pmus:
        return verify_pmus(a.verify_pmus)
    if a.kalshi_demo_smoke:
        return kalshi_demo_smoke()
    state = Path(a.data_dir) / "live_state.json"
    if a.reset:
        try:
            old = json.loads(state.read_text())
        except (OSError, ValueError) as e:  # none, or damaged: a reset must still work
            if a.accept_positions:
                ap.error("cannot accept positions without a readable state file")
            old = {}
            if state.exists():
                backup = state.with_name("live_state.damaged.json")
                if backup.exists():
                    backup = state.with_name(f"live_state.damaged.{time.time_ns()}.json")
                os.replace(state, backup)
            print(f"WARNING: live_state.json can't be read ({e}). The bot will take its results from live_fills.csv alone: "
                  "check that every fill on Kalshi and Polymarket US is in it before you restart")
        snapshot = old.get("live_recovery") if old.get("live_recovery") is not None else old
        unresolved = [oid for oid, o in snapshot.get("orders", {}).items()
                      if not o.get("final") and (o.get("waiting") or o.get("filled", 0) < o.get("count", float("inf")))]
        pending = snapshot.get("pending", [])
        if a.accept_positions and (unresolved or pending or snapshot.get("unsure") or snapshot.get("lost_until", 0) > time.time()):
            ap.error("cannot accept positions with unresolved orders or pending hedges. State unchanged. "
                     "Do not restart after a manual hedge until all outstanding fills are reconciled.")
        if unresolved:
            print(f"WARNING: {len(unresolved)} unresolved order(s). Restart can automatically hedge unread fills. "
                  "If you already hedged by hand, do not restart until the orders have been reconciled.")
        for x in pending:
            print(f"WARNING: reset ends hedge retries for {x['o']['ticker']}, {x['left']:g} contract(s) outstanding.")
        # kept: the fills (a reset must not lose a loss), postponed games that already stopped the bot, and what a fill nobody has
        # seen yet is recognised by: orders whose last state isn't known, the fills already counted, and our own position record
        old = drop_first_tries(old, time.time())
        if old.get("live_recovery") is not None:
            # A reset after simulation must apply to the saved live positions too.
            old = drop_first_tries(restore_live(old), time.time())
        keep = {k: old[k] for k in ("off_killed", "fills", "unlogged") if old.get(k)}
        track = {k: old[k] for k in ("orders", "seen_fills", "lost_until", "unsure", "book", "touched") if old.get(k)
                 and not (a.accept_positions and k in ("book", "touched"))}
        if track or (keep.get("off_killed") and old.get("mode")):
            keep.update(track, mode=old.get("mode"))
        if track.get("book") or track.get("touched"):
            print("The bot will continue comparing both exchanges with its position record. Only use --reset --accept-positions "
                  "after all orders are resolved and both venues reconciled by hand.")
        if keep:  # replaced in one step: if the write fails, the old state (and its kill) is still there
            write_whole(state, json.dumps(keep) + "\n")
        else:
            state.unlink(missing_ok=True)
        print("kill cleared; restart the service to resume")
        return
    rules = trader.load_rules()
    mode, k, p, gate = decide_mode(rules, a.kalshi_demo)
    if a.status:
        print(f"mode: {mode}\nlive gate: {gate}\nkill: {json.loads(state.read_text()) if state.exists() else None}"
              f"\nSTOP file: {STOP_FILE.exists()}")
        return
    reverse = mode == "live" and rules["allowed"].get("rest_on") == "polymarket_us"  # dry runs simulate only the Kalshi side
    if reverse:
        import live_reverse
        k, p = live_reverse.KalshiHedge(), live_reverse.PmusRest()
        live_games.before = lambda url: p.pace() if url.startswith(live_games.PMUS) else None
        live_games.refused = p.refused
        r = live_reverse.ReverseRunner(a.data_dir, k, p, mode, rules, source=live_reverse.git_source)
    else:
        r = Runner(a.data_dir, k, p, mode, rules)
    print(f"{now_iso()} live runner started in {mode.upper()} mode, resting on {r.rest_venue}" + ("" if mode == "live" else f" (live gate: {gate})"))
    if a.check:  # built exactly as it would run, nothing sent
        print(f"kill: {r.killed}; unhedged: {len(r.pending)}; {type(r).__name__} with {type(r.k).__name__} and {type(r.p).__name__}")
        return
    if k.sent:  # start clean: orders left by an earlier run of this process are unknown to us (use a dedicated account)
        ok, d = k.cancel_all()
        print("cancel all resting Kalshi orders at start:", (ok, d))
        if not ok:
            r.lost()
    if mode == "live":  # both venues, whichever direction runs: the other one may have left orders
        try:
            ok, d = p.cancel_all()
        except ApiError as e:
            ok, d = False, str(e)
        print("cancel all resting Polymarket US orders at start:", (ok, d))
        if not ok:
            r.lost()
    r.games.start()
    if mode == "live":
        r.feed = live_reverse.OrderWatch(r) if reverse else FillFeed(r.bell)
        r.feed.start()
    head = lambda: hedger_git("rev-parse", "HEAD").stdout  # noqa: E731
    start_head, last_code = head(), time.time()
    while True:
        t = time.time()
        r.step()
        if a.once:
            r.write_status()
            return
        # hedger.py pulls new code from main; a dry run restarts on it. A live runner keeps running the code it was
        # started with until a person restarts it, so a push can never change live behaviour on its own.
        if mode != "live" and t - last_code >= 300:
            last_code = t
            if head() != start_head:
                r.cancel_everything("code update")
                print("code updated; exiting so systemd restarts on the new version")
                return
        r.bell.wait(max(0.0, (HEDGE_RETRY_S if any(not x.get("retry") for x in r.pending) else LOOP_S) - (time.time() - t)))


if __name__ == "__main__":
    main()
