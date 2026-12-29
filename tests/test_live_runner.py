"""Live runner state machine against a fake exchange: no network, no keys, nothing sent anywhere."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import find_arbs  # noqa: E402
import live_games  # noqa: E402
import live_runner as lr  # noqa: E402
from live_runner import ApiError, Runner, desired_orders  # noqa: E402

for series in ("KXTEST", "KXASC", "KXASTATC"):
    find_arbs._SERIES_FEE[series] = ("quadratic_with_maker_fees", 1.0)  # offline fixtures
T0 = 1_800_000_000.0
RUN_TS = lr.now_iso(T0)
EVENT = lr.now_iso(T0 + 6 * 3600)


def slug(i, game=None, kind="asc"):
    return f"{kind}-{game or f'nba-aa{i}-bb-2027-01-15'}-pos-{i}pt5"


S0 = slug(0)


class FakeGames:
    """Every game is on unless a test says otherwise."""

    def __init__(self):
        self.states, self.watched = {}, {}

    def watch(self, games):
        self.watched = dict(games)

    def state(self, key):  # a watch_key "<game>|<Kalshi event>"; tests may set either it or the bare game
        return self.states.get(key) or self.states.get(key.split("|")[0], ("pre", ""))


def rules():
    r = json.loads((Path(__file__).resolve().parent.parent / "config" / "trading_rules.json").read_text())
    # the cap tests check the mechanism with small limits (the live config has used 1000 since 2026-12-24)
    r["portfolio"].update(max_open_hedges=12, max_open_per_game=2, max_prop_hedges_open=4)
    return r


def plan_rows(n=1, rest_px=0.40, hedge_px=0.55, count=10, event=EVENT):
    run = dict(ts_utc=RUN_TS, status="ok")
    latest, plans = [], []
    for i in range(n):
        tk, hs = f"KXTEST-{i}", slug(i)
        key = f"M|{tk}|yes|{hs}"
        plans.append(dict(placed_ts=RUN_TS, rest_id=tk, rest_norm_side="yes", hedge_id=hs, rest_px=rest_px,
                          hedge_px_at_plan=hedge_px, hedge_fee_coef=0.0695, event_time=event, sport="nba"))
        rest = {"ticker": tk, "side": "bid", "count": f"{count:.2f}", "price": f"{rest_px:.4f}"}
        hedge = {"marketSlug": hs, "intent": "ORDER_INTENT_BUY_SHORT", "price": {"value": f"{1 - (hedge_px + 0.03):.4f}"}}
        latest += [dict(ts_utc=RUN_TS, strategy="maker", hedge_key=key, leg="rest", payload=json.dumps(rest)),
                   dict(ts_utc=RUN_TS, strategy="maker", hedge_key=key, leg="hedge_on_fill", payload=json.dumps(hedge))]
    return run, latest, plans


class FakeKalshi:
    sent = 1

    def __init__(self):
        self.orders, self.queue, self.n, self.fail, self.cancel_alls = {}, [], 0, False, 0
        self.pos = {}
        self.cash_by_shard, self.shard_of, self.cash_reads = {0: 100.0, 3: 100.0}, {}, 0

    def shard_cash(self):
        self._maybe_fail()
        self.cash_reads += 1
        return dict(self.cash_by_shard)

    def shard(self, ticker):
        return self.shard_of.get(ticker, 3)

    def _maybe_fail(self):
        if self.fail:
            raise ApiError("kalshi down")

    def place(self, body):
        self._maybe_fail()
        self.n += 1
        oid = f"k{self.n}"
        self.orders[oid] = body
        return oid, float(body["count"]), ""

    def cancel(self, oid, ticker):
        self._maybe_fail()
        self.orders.pop(oid, None)
        return True, {}

    def cancel_all(self):
        self.cancel_alls += 1
        self.orders.clear()
        return True, {}

    def fills(self, since):
        self._maybe_fail()
        out, self.queue = self.queue, []
        return out

    def positions(self):
        return dict(self.pos)


class FakePmus:
    sent = 1

    def __init__(self, fill_ratio=1.0, cash=100.0):
        self.fill_ratio, self.cash, self.calls, self.pos = fill_ratio, cash, [], {}

    def buy_ioc(self, slug, raw_side, limit, qty):
        self.calls.append((slug, raw_side, limit, qty))
        got = round(qty * self.fill_ratio, 2)
        return got, (0.56 if got else None), 0.05 if got else 0.0, "fake"

    def buying_power(self):
        return self.cash

    def positions(self):
        return dict(self.pos)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = [T0 + 30]
        self.src = plan_rows()
        self.book = [(0.55, 100.0)]  # NO side of the hedge, cheapest first
        lr.pmus_levels = lambda slug, raw_yes: self.book
        lr.STOP_FILE = Path(self.tmp.name) / "STOP"
        self.k, self.p, self.g = FakeKalshi(), FakePmus(), FakeGames()
        self.r = self.make()

    def make(self):
        return Runner(self.tmp.name, self.k, self.p, "live", rules(), source=lambda: self.src, clock=lambda: self.t[0],
                      games=self.g)

    def tearDown(self):
        self.tmp.cleanup()

    def fill(self, oid, qty, px=0.40):
        self.k.queue.append(dict(fill_id=f"f{len(self.k.queue)}-{oid}-{self.t[0]}", order_id=oid, ticker=self.k.orders[oid]["ticker"],
                                 raw_side="yes", px=px, qty=qty, fee=0.02, ts=lr.now_iso(self.t[0])))

    def rows(self, name):
        import csv
        p = Path(self.tmp.name) / name
        if not p.exists():
            return []
        with p.open() as fh:
            return list(csv.DictReader(fh))


class Placement(Base):
    def test_places_wanted_orders_once(self):
        self.src = plan_rows(n=3)
        self.r.sync()
        self.assertEqual(len(self.k.orders), 3)
        self.r.sync()
        self.assertEqual(len(self.k.orders), 3)
        body = next(iter(self.k.orders.values()))
        self.assertTrue(body["post_only"])
        self.assertEqual(body["time_in_force"], "good_till_canceled")
        self.assertLessEqual(body["expiration_time"], self.t[0] + lr.ORDER_LIFE_S)

    def test_dropped_order_is_cancelled(self):
        self.src = plan_rows(n=2)
        self.r.sync()
        run, latest, plans = plan_rows(n=1)
        self.src = (run, latest, plans)
        self.r.sync()
        self.assertEqual([b["ticker"] for b in self.k.orders.values()], ["KXTEST-0"])

    def test_skip_when_hedge_already_loses(self):
        self.book = [(0.62, 100.0)]  # 1 - 0.40 - 0.62 < 0
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIn("no edge", self.rows("live_orders.csv")[-1]["detail"])

    def test_pmus_buying_power_limits_orders(self):
        self.p.cash = 10.0  # each hedge needs 10 x 0.58 = $5.80
        self.src = plan_rows(n=3)
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)

    def test_kalshi_shard_cash_limits_orders(self):
        self.k.cash_by_shard = {0: 100.0, 3: 10.0}  # each order costs 10 x 0.40 + fee = $4.05 on shard 3; $1 stays
        self.src = plan_rows(n=3)
        self.r.sync()
        self.assertEqual(len(self.k.orders), 2)
        self.assertIn("Kalshi cash on exchange 3 $10.00", self.rows("live_orders.csv")[-1]["detail"])
        self.assertEqual(self.k.cash_reads, 1)  # Kalshi allows one balance read a second

    def test_kalshi_cash_on_another_shard_does_not_count(self):
        self.k.cash_by_shard = {2: 50.0}
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.k.cash_by_shard = {2: 1.0, 3: 49.0}  # the user moved it: placed on the next pass
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)

    def test_unknown_shard_skips(self):
        def boom(ticker):
            raise OSError("offline")
        self.k.shard = boom
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIsNone(self.r.killed)

    def test_not_placed_close_to_start(self):
        self.src = plan_rows(event=lr.now_iso(self.t[0] + 5 * 60))
        self.r.sync()
        self.assertEqual(self.k.orders, {})

    def test_trader_kill_cancels_everything(self):
        self.r.sync()
        self.src = (dict(ts_utc=RUN_TS, status="KILLED (TRADING_ENABLED=false)"), [], [])
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIsNone(self.r.killed)  # the trader's own kill; clears when the trader resumes

    def test_stale_run_cancels_everything(self):
        self.r.sync()
        self.t[0] += lr.STALE_RUN_S + 1
        self.r.sync()
        self.assertEqual(self.k.orders, {})

    def test_hedge_moves_cancels(self):
        self.r.sync()
        self.book = [(0.63, 100.0)]
        self.r.reprice()
        self.assertEqual(self.k.orders, {})


class Hedging(Base):
    def test_fill_is_hedged_at_once(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.fill(oid, 4)
        self.r.poll_fills()
        self.assertEqual(self.p.calls, [(S0, "no", 0.58, 4)])
        row = self.rows("live_fills.csv")[0]
        self.assertEqual(row["status"], "hedged")
        # (1 - 0.40 - 0.56) x 4 - 0.05 PM-US fee - 0.02 Kalshi fee
        self.assertAlmostEqual(float(row["locked_pnl"]), 0.09, places=2)
        self.assertIn(oid, self.r.resting)  # 6 of 10 still resting
        self.assertEqual(self.r.book[("kalshi", "KXTEST-0")], 4)
        self.assertEqual(self.r.book[("polymarket_us", S0)], -4)

    def test_hedged_fill_is_not_hedged_again_after_restart(self):
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.r = self.make()  # restart right after a hedge that filled at once
        self.assertEqual(self.r.pending, [])
        self.assertEqual(self.r.book[("polymarket_us", S0)], -4)
        self.r.hedge_pending()
        self.assertEqual(len(self.p.calls), 1)

    def test_partial_hedge_retried_then_kill_after_limit(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.p.fill_ratio = 0.5
        self.fill(oid, 6)  # 3 left at 0.40 = $1.20: over small_unhedged_usd, so it still stops the bot
        self.r.poll_fills()
        self.assertEqual(len(self.r.pending), 1)
        self.p.fill_ratio = 0.0
        self.t[0] += 10
        self.r.hedge_pending()
        self.assertIsNone(self.r.killed)
        self.t[0] += 6
        self.r.hedge_pending()
        self.assertIn("unhedged", self.r.killed["reason"])
        self.assertEqual(self.k.orders, {})  # every resting order cancelled
        self.assertEqual(self.rows("live_fills.csv")[0]["status"], "PARTIAL")
        self.assertEqual(len(self.r.pending), 1)  # remainder still being retried at the same limit
        self.assertTrue(all(c[2] == 0.58 for c in self.p.calls))  # never chased above the limit
        # the kill survives a restart until a person resets it
        self.r = self.make()
        self.r.sync()
        self.assertEqual(self.k.orders, {})

    def test_fill_above_limit_kills(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.p.buy_ioc = lambda *a: (4.0, 0.70, 0.05, "fake")  # limit is 0.58
        self.fill(oid, 4)
        self.r.poll_fills()
        self.assertIn("price convention", self.r.killed["reason"])

    def test_unhedged_fill_survives_restart(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.p.fill_ratio = 0.0
        self.fill(oid, 4)
        self.r.poll_fills()
        self.r = self.make()  # crash + restart
        self.assertEqual(len(self.r.pending), 1)
        self.p.fill_ratio = 1.0
        self.r.hedge_pending()
        self.assertEqual(self.r.pending, [])
        self.assertEqual(self.rows("live_fills.csv")[-1]["status"], "hedged")
        self.assertEqual(self.make().pending, [])

    def test_fill_just_before_cancel_is_hedged(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.fill(oid, 4)  # fills, but the order is dropped before we next read our fills
        self.src = (self.src[0], [], [])
        self.r.sync()
        self.assertEqual(self.r.resting, {})
        self.r.poll_fills()
        self.assertEqual([c[3] for c in self.p.calls], [4])
        self.assertEqual(self.rows("live_fills.csv")[-1]["status"], "hedged")

    def test_fill_just_before_cancel_all_is_hedged(self):
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 4)
        lr.STOP_FILE.write_text("stop")
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.r.poll_fills()
        self.assertEqual([c[3] for c in self.p.calls], [4])

    def test_fill_during_restart_is_hedged_once(self):
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 4)
        late = list(self.k.queue)
        self.r = self.make()  # crashed before reading the fill
        self.assertLessEqual(self.r.fills_since, T0 + 30)
        self.r.poll_fills()
        self.assertEqual([c[3] for c in self.p.calls], [4])
        self.k.queue = late  # the venue reports the same fill again after another restart
        self.r = self.make()
        self.r.poll_fills()
        self.assertEqual(len(self.p.calls), 1)

    def test_order_without_an_answer(self):
        real = self.k.place

        def lost(body):
            real(body)
            raise ApiError("timeout")
        self.k.place = lost
        with self.assertRaises(ApiError):
            self.r.sync()
        self.assertEqual(self.k.orders, {})  # cancelled although we never learned its id
        self.k.pos = {"KXTEST-0": 4}  # ...but it had filled
        self.r.reconcile()
        self.r.reconcile()
        self.assertIn("positions differ", self.r.killed["reason"])

    def test_own_manual_positions_are_ignored(self):
        self.r.sync()
        self.k.pos, self.p.pos = {"KXOTHER": -1.32}, {"crossd-x": 40.45}
        self.r.reconcile()
        self.r.reconcile()
        self.assertIsNone(self.r.killed)

    def test_unexpected_error_does_not_stop_loop(self):
        def boom():
            raise ValueError("bad data")
        self.r.sync = boom
        self.r.step()  # logged, not raised

    def test_three_api_errors_kill(self):
        self.r.sync()
        self.k.fail = True
        for _ in range(3):
            with self.assertRaises(ApiError):
                self.r.poll_fills()
        self.assertIn("3 API errors", self.r.killed["reason"])
        self.assertEqual(self.k.cancel_alls, 1)

    def test_unhedged_exposure_blocks_new_orders(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.p.fill_ratio = 0.0
        self.fill(oid, 10, px=0.60)  # $6 unhedged > $5 limit
        self.r.poll_fills()
        self.assertIn("unhedged exposure", self.r.blocked())


class KillSwitches(Base):
    def test_stop_file(self):
        self.r.sync()
        lr.STOP_FILE.write_text("stop")
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIn("STOP", self.r.killed["reason"])

    def test_position_mismatch_twice_kills(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.fill(oid, 4)
        self.r.poll_fills()
        self.k.pos, self.p.pos = {"KXTEST-0": 4}, {S0: -4}
        self.r.reconcile()
        self.assertIsNone(self.r.killed)
        self.k.pos = {"KXTEST-0": 7}  # someone else traded, or we missed a fill
        self.r.reconcile()
        self.assertIsNone(self.r.killed)  # once could be a fill still being processed
        self.r.reconcile()
        self.assertIn("positions differ", self.r.killed["reason"])


class Parsing(unittest.TestCase):
    def test_desired_orders_from_trader_files(self):
        run, latest, plans = plan_rows(n=2)
        want, why = desired_orders(run, latest, plans, T0 + 10)
        self.assertEqual(why, "")
        w = want[f"M|KXTEST-0|yes|{S0}"]
        self.assertEqual((w["raw_side"], w["px"], w["count"], w["hedge_raw"]), ("yes", 0.40, 10.0, "no"))
        self.assertAlmostEqual(w["hedge_limit"], 0.58)  # BUY_SHORT payload carries the YES price 0.42

    def test_hedge_limit_rounded_to_cent(self):
        run, latest, plans = plan_rows()
        h = json.loads(latest[1]["payload"])
        h["price"]["value"] = "0.6494"  # NO limit 0.3506 -> 0.35
        latest[1]["payload"] = json.dumps(h)
        self.assertEqual(desired_orders(run, latest, plans, T0 + 10)[0][f"M|KXTEST-0|yes|{S0}"]["hedge_limit"], 0.35)

    def test_kalshi_no_side_order(self):
        run, latest, plans = plan_rows()
        rest = json.loads(latest[0]["payload"])
        rest.update(side="ask", price="0.6000")  # buy NO at 0.40 = sell YES at 0.60
        latest[0]["payload"] = json.dumps(rest)
        want, _ = desired_orders(run, latest, plans, T0 + 10)
        self.assertEqual(want[f"M|KXTEST-0|yes|{S0}"]["raw_side"], "no")


class DryVenues(unittest.TestCase):
    def test_dry_kalshi_fill_rule(self):
        trades = []
        k = lr.KalshiDry(tape=lambda a, b: trades)
        oid, rem, _ = k.place({"ticker": "KXTEST-1", "side": "bid", "count": "5.00", "price": "0.4000"})
        k.orders[oid]["t"] = T0
        ts = lr.now_iso(T0 + 5)
        trades += [dict(trade_id="a", ticker="KXTEST-1", taker_side="yes", yes_price_dollars="0.40", no_price_dollars="0.60", count_fp="3", created_time=ts),
                   dict(trade_id="b", ticker="KXTEST-1", taker_side="no", yes_price_dollars="0.41", no_price_dollars="0.59", count_fp="3", created_time=ts),
                   dict(trade_id="c", ticker="KXTEST-1", taker_side="no", yes_price_dollars="0.39", no_price_dollars="0.61", count_fp="9", created_time=ts)]
        f = k.fills(T0)
        self.assertEqual([(x["fill_id"], x["qty"]) for x in f], [("c", 5.0)])  # only a taker SELLING YES at <= 0.40

    def test_dry_pmus_walks_book_to_limit(self):
        p = lr.PmusDry(levels=lambda s, y: [(0.55, 2.0), (0.57, 3.0), (0.60, 10.0)])
        got, avg, fee_, _ = p.buy_ioc("s", "no", 0.58, 10)
        self.assertEqual(got, 5.0)
        self.assertAlmostEqual(avg, (2 * 0.55 + 3 * 0.57) / 5)
        self.assertEqual(p.buy_ioc("s", "no", 0.58, 10)[0], 0.0)  # depth already taken in the last minute


class Fast(Base):
    """The fill feed's bell makes the runner hedge between two requests of whatever else it is doing."""

    def test_bell_hedges_in_the_middle_of_placing_orders(self):
        self.src = plan_rows(n=3)
        real, log = self.k.place, []

        def place(body):
            out = real(body)
            log.append("place")
            if len(log) == 1:  # the first order fills while the others are still to be placed
                self.fill(out[0], 4)
                self.r.bell.set()
            return out
        self.k.place = place
        hedge = self.p.buy_ioc
        self.p.buy_ioc = lambda *a: (log.append("hedge"), hedge(*a))[1]
        self.r.sync()
        self.assertEqual(log, ["place", "hedge", "place", "place"])

    def test_nothing_new_is_placed_while_a_fill_is_unhedged(self):
        self.src = plan_rows(n=1)
        self.r.sync()
        self.p.fill_ratio = 0.0
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.src = plan_rows(n=3)
        self.r.sync()
        self.assertEqual(self.k.n, 1)

    def test_small_leftover_does_not_stop_the_bot(self):
        # Dec 23: 0.30 contracts (10c) that couldn't be hedged stopped everything
        self.src = plan_rows(n=1)
        self.r.sync()
        self.p.fill_ratio = 0.0
        self.fill(next(iter(self.k.orders)), 2)  # $0.80 unhedged in all
        self.r.poll_fills()
        self.t[0] += 16
        self.r.hedge_pending()
        self.assertIsNone(self.r.killed)
        self.assertEqual(self.rows("live_fills.csv")[0]["status"], "UNHEDGED")  # logged and counted in results
        self.assertEqual(len(self.r.pending), 1)  # still retried at the same limit
        self.assertTrue(self.r.pending[0]["small"])
        self.assertFalse(self.r.hedging())
        self.r.write_status()  # still shown as unhedged on the status the dashboard reads
        self.assertEqual(json.loads((Path(self.tmp.name) / "live_status.json").read_text())["unhedged_contracts"], 2)
        self.src = plan_rows(n=3)
        n = self.k.n
        self.r.sync()
        self.assertGreater(self.k.n, n)  # new orders go out again
        self.t[0] += 700  # its later retries don't stop the bot either
        self.r.hedge_pending()
        self.assertIsNone(self.r.killed)
        self.assertTrue(all(c[2] == 0.58 for c in self.p.calls))  # never chased above the limit

    def test_small_leftover_hedged_later_clears(self):
        self.r.sync()
        self.p.fill_ratio = 0.0
        self.fill(next(iter(self.k.orders)), 2)
        self.r.poll_fills()
        self.t[0] += 16
        self.r.hedge_pending()
        self.p.fill_ratio = 1.0
        self.t[0] += 11
        self.r.hedge_pending()
        self.assertEqual(self.r.pending, [])
        self.assertIsNone(self.r.killed)

    def test_small_leftovers_add_up_to_a_stop(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.p.fill_ratio = 0.0
        self.fill(oid, 2)  # $0.80
        self.r.poll_fills()
        self.t[0] += 16
        self.r.hedge_pending()
        self.assertIsNone(self.r.killed)
        self.fill(oid, 1)  # another $0.40: $1.20 unhedged in all
        self.r.poll_fills()
        self.t[0] += 16
        self.r.hedge_pending()
        self.assertIn("unhedged", self.r.killed["reason"])
        self.assertEqual(self.k.orders, {})

    def test_without_the_setting_any_leftover_stops_the_bot(self):
        self.r.limits["portfolio"].pop("small_unhedged_usd", None)
        self.r.sync()
        self.p.fill_ratio = 0.0
        self.fill(next(iter(self.k.orders)), 1)
        self.r.poll_fills()
        self.t[0] += 16
        self.r.hedge_pending()
        self.assertIn("unhedged", self.r.killed["reason"])

    def test_late_remainder_is_retried_calmly(self):
        self.r.sync()
        self.p.fill_ratio = 0.0
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.t[0] += 16
        self.r.hedge_pending()
        n = len(self.p.calls)
        for _ in range(8):
            self.t[0] += 0.5
            self.r.hedge_pending()
        self.assertLessEqual(len(self.p.calls), n + 1)
        self.assertEqual(len(self.rows("live_fills.csv")), 1)

    def test_bell_without_a_fill_is_harmless(self):
        self.r.bell.set()
        self.r.tend()
        self.assertFalse(self.r.bell.is_set())

    def test_epoch_keeps_fractions(self):
        self.assertAlmostEqual(lr.epoch("2026-12-18T01:00:00.25Z") - lr.epoch("2026-12-18T01:00:00Z"), 0.25)


class RealResults(Base):
    def log_fill(self, hedged=10, avg=0.5, left=0.0, px=0.4, qty=10, hours_to_game=-5, fid="a", at=None, mode="live", ticker="KXTEST-9"):
        row = dict(mode=mode, fill_id=fid, kalshi_order_id="o", fill_ts=lr.now_iso(self.t[0] if at is None else at), ticker=ticker,
                   raw_side="yes", fill_px=px, fill_qty=qty, kalshi_fee=0, hedged_qty=hedged, hedge_avg_px=avg, pmus_fee=0,
                   unhedged_qty=left, event_time=lr.now_iso(self.t[0] + hours_to_game * 3600))
        if mode == self.r.mode:
            self.r.results()  # as in a running bot, which has its own copy of the log before the first fill
            self.r.record(row)
        else:
            self.r.log("live_fills.csv", lr.FILL_FIELDS, row)

    def test_base_size_with_no_results(self):
        self.r.sync()
        self.assertEqual((self.r.size, float(next(iter(self.k.orders.values()))["count"])), (1.0, 10))

    def test_dry_run_results_do_not_count(self):
        self.log_fill(hedged=0, left=10, px=0.9, mode="dry_run")
        self.r.sync()
        self.assertEqual(self.r.real["result"], 0)

    def test_daily_loss_stop_pauses_until_tomorrow(self):
        self.r.sync()
        self.log_fill(hedged=0, left=20, qty=20, px=0.3, hours_to_game=5)  # $6 unhedged, counted as lost
        self.r.sync()
        self.assertIn("daily loss stop", self.r.note)
        self.assertEqual(self.k.orders, {})
        self.assertIsNone(self.r.killed)
        self.t[0] += 24 * 3600
        self.r.settlement = lambda ticker: None
        self.r.results()
        self.assertEqual(self.r.loss_stop, "")

    def test_total_loss_stop_kills_until_reset(self):
        self.r.sync()
        self.log_fill(hedged=0, left=40, qty=40, px=0.4, hours_to_game=5, at=self.t[0] - 2 * 86400)  # $16, two days ago
        self.r.sync()
        self.assertIn("below their high", self.r.killed["reason"])
        self.assertEqual(self.k.orders, {})
        self.r = self.make()
        self.assertIsNotNone(self.r.killed)

    def test_losses_shrink_orders(self):
        self.log_fill(hedged=0, left=5, qty=5, px=0.4, hours_to_game=5)  # $2 down: equity $98
        self.r.sync()
        self.assertEqual(self.r.size, 0.9)
        self.assertEqual(float(next(iter(self.k.orders.values()))["count"]), 9)
        self.r.sync()
        self.assertEqual(self.k.n, 1)  # not replaced on every sync

    def test_profit_counts_only_once_the_game_is_over(self):
        self.log_fill(hedged=200, avg=0.5, qty=200, hours_to_game=5)  # +$20 locked
        self.r.results()
        self.assertEqual(self.r.size, 1.0)
        self.t[0] += 10 * 3600
        self.r.results()
        self.assertEqual(self.r.size, 1.2)

    def test_growth_needs_hedge_depth(self):
        self.log_fill(hedged=500, avg=0.5, qty=500)  # +$50: 1.5x
        self.book = [(0.55, 18.0)]
        self.r.sync()
        self.assertEqual(float(next(iter(self.k.orders.values()))["count"]), 12)  # 18 deep / 1.5, not 15
        self.r.sync()
        self.assertEqual(self.k.n, 1)

    def test_settled_leftover_stops_counting_as_lost(self):
        real = lr.kalshi_settlement
        try:
            self.log_fill(hedged=0, left=10, px=0.4)
            lr.kalshi_settlement = lambda tk: None
            self.r.results()
            self.assertEqual(self.r.real["result"], -4.0)
            lr.kalshi_settlement = lambda tk: 1.0
            self.t[0] += 601
            self.r.results()
            self.assertEqual(self.r.real["result"], 6.0)
        finally:
            lr.kalshi_settlement = real

    def test_unreadable_results_stop_new_orders(self):
        (Path(self.tmp.name) / "live_fills.csv").write_text("mode,fill_id\nlive,x\n")
        self.r.sync()
        self.assertIn("can't work out real results", self.r.note)
        self.assertEqual(self.k.orders, {})

    def test_hedge_without_a_price_counts_at_its_limit(self):
        real = lr.signed
        answers = iter([(200, {"id": "x"}), (200, {"order": {"cumQuantity": "4"}})])
        lr.signed = lambda *a, **k: next(answers)
        try:
            self.assertEqual(lr.PmusLive().buy_ioc(S0, "no", 0.58, 4)[:2], (4.0, 0.58))
        finally:
            lr.signed = real


class DamagedLog(Base):
    """A damaged fill log must stop new orders, never read as a smaller loss."""

    log_fill = RealResults.log_fill

    def setUp(self):
        super().setUp()
        self.log_fill(hedged=0, avg="", left=20, qty=20, px=0.3, hours_to_game=5)  # $6 lost: over the $5 daily stop
        self.r.sync()
        self.assertIn("daily loss stop: $6.00", self.r.note)
        self.path = Path(self.tmp.name) / "live_fills.csv"
        self.good = self.path.read_text()

    def blocked(self, why="the fill log is damaged"):
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIn(why, self.r.blocked())

    def test_any_damaged_value(self):
        row = dict(zip(self.good.splitlines()[0].split(","), self.good.splitlines()[1].split(",")))
        for k, junk in (("fill_px", ("abc", "", "nan", "-0.3", "30")), ("fill_qty", ("", "0", "inf", "-20", "2O")),
                        ("kalshi_fee", ("", "x")), ("hedged_qty", ("", "x", "-1", "nan")), ("raw_side", ("", "y")), ("ticker", ("",)),
                        ("fill_ts", ("", "yesterday")), ("fill_id", ("",)), ("mode", ("", "liv", "LIVE"))):
            for v in junk:
                self.path.write_text(self.good.splitlines()[0] + "\n" + ",".join(dict(row, **{k: v}).values()) + "\n")
                with self.subTest(field=k, value=v):
                    self.blocked()
                    self.r.write_status()
                    self.assertTrue(json.loads((Path(self.tmp.name) / "live_status.json").read_text())["results_error"])

    def test_any_plausible_but_wrong_value(self):
        """Every one of these reads as a smaller loss."""
        lines = self.good.splitlines()
        row = dict(zip(lines[0].split(","), lines[1].split(",")))
        for ch in (dict(pmus_fee="-50"), dict(kalshi_fee="-900"), dict(fill_ts="2062" + row["fill_ts"][4:]), dict(fill_qty="2"),
                   dict(hedged_qty="20", hedge_avg_px="0.5"), dict(fill_px="0.03"), dict(raw_side="no"), dict(mode="dry_run")):
            self.path.write_text(lines[0] + "\n" + ",".join(dict(row, **ch).values()) + "\n")
            with self.subTest(ch):
                self.blocked()
                self.assertEqual(self.r.real["today"], -6.0)  # the loss itself is still known

    def test_missing_shortened_or_emptied_file(self):
        self.log_fill(fid="b", hours_to_game=5)
        self.r.sync()
        both = self.path.read_text().splitlines(keepends=True)
        for text in (None, "", both[0], both[0] + both[2], both[0] + both[1] + both[2][:30]):
            self.path.unlink(missing_ok=True) if text is None else self.path.write_text(text)
            for restart in (False, True):
                with self.subTest(text=text and text[-40:], restart=restart):
                    if restart:
                        self.r = self.make()
                    self.blocked()

    def test_new_fills_do_not_make_up_for_lost_ones(self):
        self.path.unlink()
        self.blocked()
        self.log_fill(fid="b", hours_to_game=5)
        self.blocked()
        self.assertEqual(self.r.real["today"], -6.0)

    def test_repaired_file_is_read_again(self):
        self.log_fill(fid="b", hedged=0, avg="", left=1, qty=1, hours_to_game=5)
        self.log_fill(fid="b", hedged=1, left=0, qty=1, hours_to_game=5)  # a retry: two rows, one fill
        good = self.path.read_text()
        for bad in ("junk", good.replace(",b,", ",c,", 1)):
            self.path.write_text(bad)
            self.blocked()
            self.path.write_text(good)
            self.blocked("daily loss stop: $6")
            self.assertIsNone(self.r.results_error)

    def test_reset_keeps_the_losses(self):
        for damage in (False, True):
            if damage:
                self.path.unlink()
            GamesOff.reset_with(self, None)
            self.r = self.make()
            self.blocked("the fill log is damaged" if damage else "daily loss stop: $6.00")
            self.assertEqual(self.r.real["today"], -6.0)

    def test_state_file_gone(self):
        (Path(self.tmp.name) / "live_state.json").unlink()
        self.r = self.make()
        self.blocked("daily loss stop: $6.00")  # from the log

    def test_first_start_needs_every_fill_seen(self):
        state = Path(self.tmp.name) / "live_state.json"
        st = json.loads(state.read_text())
        del st["fills"]
        state.write_text(json.dumps(dict(st, seen_fills=["a", "gone"])))
        self.r = self.make()
        self.blocked("can't work out real results")
        self.assertIn("lacks 1 fill", self.r.loss_stop)
        self.log_fill(fid="gone", hours_to_game=5)  # still hedged and kept, and it was the one missing
        self.blocked("daily loss stop: $6.00")


class Crash(Base):
    """A fill is on disk as being hedged or as logged, whatever fails in between."""

    def setUp(self):
        super().setUp()
        self.src = plan_rows(n=2)
        self.r.sync()
        self.p.fill_ratio = 0
        self.oid = next(iter(self.k.orders))

    def unhedged_fill(self):
        self.fill(self.oid, 10)  # $4
        self.r.poll_fills()
        self.t[0] += 20

    def full_disk(self, *names):
        real = self.r.disk
        self.r.disk = lambda what, fn: real(what, (lambda: (_ for _ in ()).throw(OSError("No space left"))) if what in names or not names else fn)
        return real

    def test_crash_between_state_and_log(self):
        self.unhedged_fill()

        def die():
            raise KeyboardInterrupt
        self.r.write_unlogged = die
        with self.assertRaises(KeyboardInterrupt):
            self.r.poll_fills()
        self.assertEqual(self.rows("live_fills.csv"), [])
        for _ in range(2):
            self.r = self.make()
            self.r.results()
            self.assertEqual((self.r.real["result"], self.r.results_error), (-4.02, None))
            self.assertEqual(len(self.rows("live_fills.csv")), 1)

    def test_failed_log_write_still_kills_and_is_made_up_for(self):
        for names in (("live_fills.csv",), ()):
            with self.subTest(names):
                self.setUp()
                self.unhedged_fill()
                real = self.full_disk(*names)
                self.r.poll_fills()
                self.assertIn("unhedged", self.r.killed["reason"])
                self.assertEqual(self.k.orders, {})
                self.assertEqual(len(self.r.pending), 1)  # still retried
                self.r.disk = real
                self.r.sync()
                self.assertEqual((self.r.real["result"], self.r.results_error, self.r.write_errors), (-4.02, None, {}))
                self.assertEqual(len(self.rows("live_fills.csv")), 1)
                self.assertTrue(json.loads((Path(self.tmp.name) / "live_state.json").read_text())["killed"])

    def test_full_disk_stops_new_orders_until_it_works_again(self):
        real = self.full_disk()
        self.r.save()
        n = self.k.n
        self.t[0] += 20
        self.r.sync()
        self.assertEqual((self.k.orders, self.k.n), ({}, n))
        self.assertIn("No space left", self.r.note)
        self.r.disk = real
        self.t[0] += 20
        self.r.sync()
        self.assertEqual(len(self.k.orders), 2)

    def test_restart_on_a_full_disk_sends_nothing(self):
        n, real = self.k.n, lr.write_whole
        lr.write_whole = lambda *a: (_ for _ in ()).throw(OSError("No space left"))
        try:
            self.r.kill("test")
            self.r = self.make()
            for _ in range(3):
                self.t[0] += 20
                self.r.sync()
            self.assertEqual(self.k.n, n)
        finally:
            lr.write_whole = real

    def test_order_log_alone_unwritable(self):
        real = self.full_disk("live_orders.csv")
        self.r.log_order("skip", "kalshi", "x", "", "", 0, 0)
        n = self.k.n
        for _ in range(3):
            self.t[0] += 20
            self.r.sync()
            self.r.save()
        self.assertEqual((self.k.orders, self.k.n), ({}, n))
        self.r.disk = real
        self.t[0] += 20
        self.r.sync()
        self.assertEqual(len(self.k.orders), 2)

    def test_failed_reset_loses_nothing(self):
        self.unhedged_fill()
        self.r.poll_fills()
        state, real = Path(self.tmp.name) / "live_state.json", lr.write_whole
        before = state.read_text()
        lr.write_whole = lambda *a: (_ for _ in ()).throw(OSError("No space left"))
        try:
            with self.assertRaises(OSError):
                GamesOff.reset_with(self, None)
        finally:
            lr.write_whole = real
        self.assertEqual(state.read_text(), before)

    def test_reset_in_the_middle_of_a_hedge(self):
        self.fill(self.oid, 10)
        self.r.poll_fills()
        GamesOff.reset_with(self, None)
        self.r = self.make()
        self.r.results()
        self.assertEqual(self.r.real["result"], -4.02)

    def test_rows_after_a_half_row_or_in_an_empty_file(self):
        p = Path(self.tmp.name) / "live_fills.csv"
        for text in ("", "mode,fill_id\nlive,x"):
            p.write_text(text)
            self.r.log("live_fills.csv", lr.FILL_FIELDS, dict(mode="live", fill_id="z"))
            self.assertTrue(p.read_text().startswith(text or "mode,hedge_key"))
            self.assertTrue(p.read_text().splitlines()[-1].startswith("live,"))


def plans_for(markets, count=10):
    """The trader's files for [(kalshi ticker, hedge slug)], best first."""
    run, latest, plans = plan_rows(n=len(markets), count=count)
    for i, (tk, sl) in enumerate(markets):
        key = f"M|{tk}|yes|{sl}"
        plans[i].update(rest_id=tk, hedge_id=sl)
        for leg, field, v in ((latest[2 * i], "ticker", tk), (latest[2 * i + 1], "marketSlug", sl)):
            leg.update(hedge_key=key, payload=json.dumps(dict(json.loads(leg["payload"]), **{field: v})))
    return run, latest, plans


def markets(game, n, kind="asc"):
    """n markets on one game, e.g. game 'LALMIN' -> KXA-27JAN15LALMIN-0."""
    return [(f"KX{kind.upper()}-27JAN15{game}-{i}", slug(i, f"nba-{game[:3].lower()}-{game[3:].lower()}-2027-01-15", kind))
            for i in range(n)]


class Caps(Base):
    """12 hedges in total, 2 per game, 4 props: waiting orders, fills and real positions all count."""

    def test_live_config_size_and_stops(self):
        # Nii 2026-12-27: $5 per side on every trade, 1c resting-order edge; no practical count limits; loss stops unchanged
        r = json.loads((Path(__file__).resolve().parent.parent / "config" / "trading_rules.json").read_text())
        self.assertEqual(r["per_hedge"]["max_cost_per_leg"], 5.0)
        self.assertEqual(r["per_hedge"]["min_net_edge_maker_cents"], 1.0)
        self.assertEqual(r["portfolio"]["max_cost_per_prop_leg"], 5.0)
        self.assertGreaterEqual(min(r["portfolio"][k] for k in ("max_open_hedges", "max_open_per_game", "max_prop_hedges_open")), 1000)
        self.assertEqual((r["loss_limits"]["daily_loss_stop"], r["loss_limits"]["total_drawdown_kill"]), (5.0, 15.0))
        self.assertEqual(r["portfolio"]["max_unhedged_exposure"], 5.0)

    def resting(self):
        return sorted(b["ticker"] for b in self.k.orders.values())

    def later(self, s=20):
        self.t[0] += s

    def fill_all(self, oid, ratio=1.0):
        n = float(self.k.orders[oid]["count"]) * ratio
        tk = self.k.orders[oid]["ticker"]
        self.fill(oid, n)
        self.r.poll_fills()
        if ratio == 1.0:
            self.k.orders.pop(oid)
        self.k.pos[tk] = self.k.pos.get(tk, 0) + n
        return tk

    def test_two_per_game(self):
        self.src = plans_for(markets("LALMIN", 5) + markets("BOSNYK", 1))
        self.r.sync()
        self.assertEqual(self.resting(), ["KXASC-27JAN15BOSNYK-0", "KXASC-27JAN15LALMIN-0", "KXASC-27JAN15LALMIN-1"])
        self.assertIn("2 open or waiting on this game (limit 2)", self.rows("live_orders.csv")[-2]["detail"])
        n = len(self.rows("live_orders.csv"))
        self.r.sync()
        self.assertEqual(len(self.rows("live_orders.csv")), n)  # the same refusal is logged once

    def test_four_props_but_game_lines_go_on(self):
        self.src = plans_for([m for g in ("AAABBB", "CCCDDD", "EEEFFF", "GGGHHH") for m in markets(g, 2, "astatc")]
                             + markets("IIIJJJ", 1))
        self.r.sync()
        self.assertEqual(sum("ASTATC" in t for t in self.resting()), 4)
        self.assertIn("KXASC-27JAN15IIIJJJ-0", self.resting())

    def test_twelve_in_total(self):
        self.k.cash_by_shard, self.p.cash = {3: 1000.0}, 1000.0
        self.src = plan_rows(n=15)
        self.r.sync()
        self.assertEqual(len(self.k.orders), 12)

    def test_filled_market_is_not_refilled(self):
        for _ in range(4):
            self.r.sync()
            for oid in list(self.k.orders):
                self.fill_all(oid)
            self.later()
        self.assertEqual(self.k.n, 1)

    def test_partly_filled_order_is_not_replaced(self):
        self.r.sync()
        self.fill_all(next(iter(self.k.orders)), 0.4)
        self.later()
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)  # the rest of it keeps waiting
        self.src = plan_rows(rest_px=0.41)  # the trader wants a new price: cancelled, and no fresh 10 on top of the 4
        self.r.sync()
        self.later()
        self.r.sync()
        self.assertEqual((self.k.n, self.k.orders), (1, {}))

    def test_fills_count_with_waiting_orders(self):
        self.src = plans_for(markets("LALMIN", 3))
        self.r.sync()
        self.fill_all(next(iter(self.k.orders)))
        self.later()
        self.r.sync()
        self.assertEqual(self.k.n, 2)

    def test_caps_hold_after_restart_and_after_reset(self):
        self.src = plans_for(markets("LALMIN", 4))
        self.r.sync()
        for oid in list(self.k.orders):
            self.fill_all(oid)
        self.p.pos = {sl: -10 for _, sl in markets("LALMIN", 2)}
        for wipe in (False, True):
            if wipe:  # --reset deletes the state file; the logs and the venues still know
                (Path(self.tmp.name) / "live_state.json").unlink()
            self.later()
            self.r = self.make()
            self.r.sync()
            self.assertEqual(self.k.n, 2)

    def test_position_alone_counts(self):
        """A fill we never logged (lost answer, crash): the venue's position is enough."""
        self.src = plans_for(markets("LALMIN", 2))
        self.r.sync()
        self.k.orders.clear()
        self.k.pos = {tk: 10 for tk, _ in markets("LALMIN", 2)}
        (Path(self.tmp.name) / "live_state.json").unlink()
        self.r = self.make()
        self.src = plans_for(markets("LALMIN", 5))
        self.r.sync()
        self.assertEqual(self.k.orders, {})

    def test_position_counts_after_the_game_until_it_settles(self):
        self.src = plans_for(markets("LALMIN", 1))
        self.r.sync()
        self.fill_all(next(iter(self.k.orders)))
        self.t[0] += 24 * 3600
        self.r.read_positions()
        self.assertEqual(len(self.r.held()), 1)
        self.k.pos = {}
        self.r.read_positions()
        self.assertEqual(self.r.held(), {})  # settled and paid out: the slot is free again

    def test_users_own_positions_do_not_count(self):
        self.k.pos = {f"KXBTC15M-{i}": 5 for i in range(20)}
        self.p.pos = {"crossd-x": 40.45}
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)

    def test_unreadable_positions_place_nothing(self):
        for venue in (self.k, self.p):
            real, venue.positions = venue.positions, lambda: None
            self.r.sync()
            self.assertEqual(self.k.orders, {})
            self.assertIn("can't count what is open", self.r.note)
            self.assertIsNone(self.r.count_open())  # unknown, not zero
            venue.positions = real
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)

    def test_at_the_cap_positions_are_not_read_again(self):
        self.src = plans_for(markets("LALMIN", 5))
        self.r.sync()
        reads, real = [], self.k.positions
        self.k.positions = lambda: (reads.append(1), real())[1]
        for _ in range(5):
            self.later()
            self.r.sync()
        self.assertEqual(reads, [])

    def test_never_placed_on_an_old_position_read(self):
        """The game turns out to be on between the first look and the loop: wait for a fresh read."""
        answers = [("unknown", "x"), ("unknown", "x"), ("pre", "")]
        self.g.state = lambda g: answers.pop(0) if len(answers) > 1 else answers[0]
        reads, real = [], self.k.positions
        self.k.positions = lambda: (reads.append(1), real())[1]
        for _ in range(4):
            self.r.sync()
            self.assertTrue(reads or not self.k.orders)
            self.later(2)
        self.assertEqual(len(self.k.orders), 1)

    def test_failed_position_read_places_nothing(self):
        def down():
            raise ApiError("HTTP 503")
        self.r.sync()  # an earlier good read must not be reused
        self.k.orders.clear()
        self.r.resting.clear()
        self.later()
        self.k.positions = down
        self.r.guarded(self.r.sync)
        self.assertEqual(self.k.n, 1)
        self.assertIn("can't read positions", self.r.note)  # not a quiet day

    def test_unreadable_order_log_places_nothing(self):
        (Path(self.tmp.name) / "live_orders.csv").write_text("nonsense\nx\n")
        self.r = self.make()
        self.r.sync()
        self.assertEqual(self.k.orders, {})

    def test_late_fill_of_a_cancelled_order_is_not_doubled(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.fill(oid, 10)  # filled, but not seen yet when the price changes
        self.src = plan_rows(rest_px=0.41)
        self.r.sync()
        self.assertEqual(self.k.n, 1)  # waits for a last fill to show up
        self.r.poll_fills()
        self.later(3)
        self.r.sync()
        self.assertEqual(self.k.n, 1)

    def test_replacement_follows_within_seconds(self):
        self.r.sync()
        self.src = plan_rows(rest_px=0.41)
        self.r.last["sync"] = self.t[0]
        self.r.sync()
        self.assertLessEqual(self.r.last["sync"] + lr.SYNC_S - self.t[0], 3)
        self.later(3)
        self.r.sync()
        self.assertEqual((self.k.n, len(self.k.orders)), (2, 1))


class GamesOff(Base):
    G = "nba-aa0-bb-2027-01-15"

    def test_waiting_order_is_cancelled_without_a_kill(self):
        self.r.sync()
        self.g.states[self.G] = ("off", "Kalshi says postponed")
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIsNone(self.r.killed)
        self.r.sync()
        self.assertEqual(self.k.n, 1)

    def test_each_pairing_is_checked_on_its_own(self):
        # the order's own Kalshi event is what gets compared, not whichever event another order paired with the game
        self.r.sync()
        (oid, o), = self.r.resting.items()
        key = live_games.watch_key(o["ticker"], o["hedge_slug"])
        self.assertIn(key, self.g.watched)
        self.g.states[key] = ("off", "start times differ: may not be the same game")
        self.g.states[self.G + "|KXOTHER-26DEC19OTHER"] = ("pre", "")
        self.r.sync()
        self.assertEqual(self.k.orders, {})

    def test_waiting_order_is_cancelled_when_the_game_starts(self):
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)
        self.g.states[self.G] = ("started", "Polymarket US: Q1")
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIsNone(self.r.killed)

    def test_position_on_a_postponed_game_kills(self):
        self.src = plan_rows(n=2)
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.g.states[self.G] = ("off", "Polymarket US says POST")
        self.r.sync()
        self.assertIn("a game we hold is off", self.r.killed["reason"])
        self.assertEqual(self.k.orders, {})  # both games' orders

    def test_found_by_the_position_check_when_the_trader_is_silent(self):
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 10)
        self.r.poll_fills()
        self.k.pos, self.p.pos = {"KXTEST-0": 10}, {S0: -10}
        self.g.states[self.G] = ("off", "Kalshi says cancelled")
        self.r.reconcile()
        self.assertIn("is off", self.r.killed["reason"])

    def test_found_after_restart(self):
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 10)
        self.r.poll_fills()
        self.r = self.make()
        self.g.states[self.G] = ("off", "Kalshi says postponed")
        self.r.sync()
        self.assertIn("is off", self.r.killed["reason"])

    def reset_with(self, text):
        if text is not None:
            (Path(self.tmp.name) / "live_state.json").write_text(text)
        argv, sys.argv = sys.argv, ["x", "--data-dir", self.tmp.name, "--reset"]
        env, lr.load_env_files = lr.load_env_files, lambda demo=False: None
        try:
            lr.main()
        finally:
            sys.argv, lr.load_env_files = argv, env

    def test_reset_is_not_undone_by_the_same_game(self):
        self.test_position_on_a_postponed_game_kills()
        state = Path(self.tmp.name) / "live_state.json"
        self.reset_with(None)
        kept = json.loads(state.read_text())
        self.assertEqual((kept["off_killed"], len(kept["fills"]["live"])), ([self.G], 1))
        self.assertFalse({"killed", "pending", "peak"} & set(kept))
        for junk in ('{"mode": "li', ""):  # a cut-off state file can still be reset
            self.reset_with(junk)
            self.assertFalse(state.exists())
        state.write_text(json.dumps({"off_killed": [self.G]}))
        self.t[0] += 60
        self.r = self.make()
        self.r.sync()
        self.assertIsNone(self.r.killed)
        self.assertEqual([b["ticker"] for b in self.k.orders.values()], ["KXTEST-1"])  # the other game only

    def test_unhedged_fill_on_a_postponed_game_is_still_hedged(self):
        self.r.sync()
        self.p.fill_ratio = 0.0
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.g.states[self.G] = ("off", "Kalshi says postponed")
        self.r.reconcile()
        self.assertIsNotNone(self.r.killed)
        self.p.fill_ratio = 1.0
        self.t[0] += 1
        self.r.hedge_pending()
        self.assertEqual(self.r.pending, [])

    def test_unknown_or_started_game_takes_no_order(self):
        for s in ("unknown", "started"):
            self.g.states[self.G] = (s, "why")
            self.r.sync()
            self.assertEqual(self.k.orders, {})
            self.assertIsNone(self.r.killed)
        self.g.states.clear()
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)

    def test_unknown_keeps_what_is_waiting(self):
        self.r.sync()
        self.g.states[self.G] = ("unknown", "can't read")
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)

    def test_slug_without_a_game_takes_no_order(self):
        self.src = plans_for([("KXTEST-0", "weird")])
        self.r.sync()
        self.assertEqual(self.k.orders, {})


    def test_postponement_while_already_stopped_is_reported(self):
        """A postponed game is a likely reason for a hedge to fail, so both can happen at once."""
        self.r.sync()
        self.p.fill_ratio = 0.0
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.t[0] += 16
        self.r.hedge_pending()
        self.assertIn("unhedged", self.r.killed["reason"])
        self.g.states[self.G] = ("off", "Kalshi says postponed")
        self.r.reconcile()
        for x in (self.r, self.make()):
            self.assertIn("unhedged", x.killed["reason"])
            self.assertIn("is off", x.killed["reason"])
        self.r.reconcile()
        self.assertEqual(self.r.killed["reason"].count("is off"), 1)

    def test_found_even_if_positions_cannot_be_read(self):
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.g.states[self.G] = ("off", "Kalshi says postponed")

        def down():
            raise ApiError("HTTP 503")
        self.k.positions = down
        self.r.guarded(self.r.reconcile)
        self.assertIn("is off", self.r.killed["reason"])


class Lost(Base):
    """An order that got no answer may be resting without us knowing its id."""

    def setUp(self):
        super().setUp()
        self.src = plans_for(markets("LALMIN", 3))
        real_place, real_cancel = self.k.place, self.k.cancel_all

        def place(body):
            real_place(body)
            self.k.place = real_place
            raise ApiError("timeout")

        def no_cancel():
            raise ApiError("HTTP 503")
        self.k.place, self.k.cancel_all, self.real_cancel = place, no_cancel, real_cancel
        self.r.guarded(self.r.sync)

    def test_nothing_new_until_the_cancel_gets_through(self):
        for _ in range(3):
            self.t[0] += 20
            self.r.sync()
        self.assertEqual(len(self.k.orders), 1)  # only the lost one
        self.assertIn("no answer", self.r.note)
        self.r = self.make()  # a restart doesn't forget it
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)
        self.k.cancel_all = self.real_cancel
        self.r.sync()
        self.t[0] += 20
        self.r.sync()
        # Other markets resume. The lost order's own market remains blocked across restart.
        self.assertGreater(self.r.unsure["KXASC-27JAN15LALMIN-0"], self.t[0])
        self.assertEqual(sorted(b["ticker"] for b in self.k.orders.values()), ["KXASC-27JAN15LALMIN-1", "KXASC-27JAN15LALMIN-2"])

    def test_it_expires_by_itself(self):
        self.t[0] += lr.ORDER_LIFE_S + 61
        self.assertEqual(self.r.blocked(), "")


class Reserve(Base):
    def test_kept_when_an_order_fills_during_the_same_sync(self):
        self.k.cash_by_shard = {3: 12.5}
        self.src = plan_rows(n=3)
        real = self.k.place

        def place(body):
            out = real(body)
            if self.k.n == 1:
                self.fill(out[0], 10)
                self.r.bell.set()
            return out
        self.k.place = place
        self.r.sync()
        self.assertEqual(self.k.n, 2)  # a third would leave $0.44

    def test_one_dollar_stays_on_the_exchange(self):
        self.k.cash_by_shard = {3: 5.0}  # the order needs $4.05; $0.95 would be left
        self.r.sync()
        self.assertEqual(self.k.orders, {})
        self.assertIn("$1.00 reserve", self.rows("live_orders.csv")[-1]["detail"])
        self.k.cash_by_shard = {3: 5.10}
        self.r.sync()
        self.assertEqual(len(self.k.orders), 1)

    def test_it_scales_with_the_bets(self):
        self.r.limits = lr.trader.scaled(self.r.rules, 2.0)
        self.k.cash_by_shard = {3: 5.10}
        w = next(iter(desired_orders(*self.src, self.t[0])[0].values()))
        self.assertIn("$2.00 reserve", self.r.kalshi_short(w))


class KeptConnection(unittest.TestCase):
    def test_each_read_uses_its_own_timeout(self):
        """Against a local server that answers once and then hangs."""
        import http.server
        import threading
        import time
        import urllib.error
        done = threading.Event()

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version, log_message = "HTTP/1.1", lambda *a: None

            def do_GET(self):
                if self.path == "/hang":
                    done.wait(5)
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        real, host = lr.http.client.HTTPSConnection, f"https://127.0.0.1:{srv.server_port}"
        lr.http.client.HTTPSConnection = lr.http.client.HTTPConnection
        try:
            self.assertEqual(lr.kept_get(host + "/ok", {}, 10), b"{}")
            t = time.time()
            with self.assertRaises(urllib.error.URLError):
                lr.kept_get(host + "/hang", {}, 0.3)
            self.assertLess(time.time() - t, 2)
        finally:
            lr.http.client.HTTPSConnection = real
            done.set()
            srv.shutdown()
            srv.server_close()


class Positions(unittest.TestCase):
    """An error answer used to read as 'no positions'."""

    def ask(self, venue, *answers):
        real, seq = lr.signed, list(answers)
        lr.signed = lambda *a, **k: seq.pop(0)
        try:
            return venue.positions()
        finally:
            lr.signed = real

    def test_kalshi(self):
        k = lr.KalshiLive()
        p = lambda t, n: {"ticker": t, "position_fp": str(n)}  # noqa: E731
        self.assertEqual(self.ask(k, (200, {"market_positions": [p("A", 3), p("B", 0)], "cursor": ""})), {"A": 3.0})
        self.assertEqual(self.ask(k, (200, {"market_positions": [p("A", 3)], "cursor": "n"}),
                                  (200, {"market_positions": [p("C", -2)]})), {"A": 3.0, "C": -2.0})
        self.assertIsNone(self.ask(k, (400, {"error": "x"})))
        self.assertIsNone(self.ask(k, (200, {})))
        self.assertIsNone(self.ask(k, (200, {"market_positions": [p("A", 3)], "cursor": "n"}), (404, {"error": "x"})))

    def test_pmus(self):
        k = lr.PmusLive()
        self.assertEqual(self.ask(k, (200, {"positions": {"s": {"netPosition": "-4"}}, "eof": True})), {"s": -4.0})
        self.assertIsNone(self.ask(k, (200, {})))
        self.assertEqual(self.ask(k, (200, {"positions": {}})), {})
        self.assertIsNone(self.ask(k, (404, {"error": "x"})))
        self.assertEqual(self.ask(k, (200, {"positions": {"s": {"netPosition": "1"}}, "nextCursor": "a"}),
                                  (200, {"positions": {"t": {"netPosition": "2"}}, "eof": True})), {"s": 1.0, "t": 2.0})


class Private(unittest.TestCase):
    def test_live_logs_are_never_pushed(self):
        import hedger
        self.assertFalse([n for n in hedger.PUBLISHED if n.startswith("live_")])
        with tempfile.TemporaryDirectory() as t:
            d, remote = Path(t) / "d", Path(t) / "r"
            hedger.git("init", "-q", "--bare", str(remote), cwd=t)
            hedger.git("init", "-q", str(d), cwd=t)
            for k, v in (("user.name", "t"), ("user.email", "t@t")):
                hedger.git("config", k, v, cwd=d)
            hedger.git("remote", "add", "origin", str(remote), cwd=d)
            (d / "live_fills.csv").write_text("x")
            hedger.git("add", ".", cwd=d)
            hedger.git("commit", "-qm", "old", cwd=d)
            h = hedger.Hedger.__new__(hedger.Hedger)
            h.data_dir = d
            h.push()
            files = hedger.git("ls-tree", "--name-only", "hedger-data", cwd=remote).stdout.split()
            self.assertEqual(files, ["status.json"])
            self.assertTrue((d / "live_fills.csv").exists())  # still on the server

    def test_private_copy_keeps_one_commit_and_skips_state(self):
        import hedger
        with tempfile.TemporaryDirectory() as t:
            d, remote, repo = Path(t) / "d", Path(t) / "r", Path(t) / "p"
            d.mkdir()
            (d / "live_state.json").write_text("{}")
            (d / "live_status.json").write_text("1")
            hedger.push_private(d, repo)  # not set up: does nothing
            self.assertFalse(repo.exists())
            hedger.git("init", "-q", "--bare", str(remote), cwd=t)
            hedger.git("init", "-q", str(repo), cwd=t)
            for k, v in (("user.name", "t"), ("user.email", "t@t")):
                hedger.git("config", k, v, cwd=repo)
            hedger.git("remote", "add", "origin", str(remote), cwd=repo)
            show = lambda ref: hedger.git("show", f"{ref}:live_status.json", cwd=remote).stdout  # noqa: E731

            start = int(time.time())

            def copy(n, killed=None):
                text = json.dumps(dict(at=lr.now_iso(start + n - 10), mode="live", killed=killed, note=""))
                (d / "live_status.json").write_text(text)
                hedger.push_private(d, repo)
                return text
            copy(1)
            two = copy(2)
            copy(2)
            self.assertEqual(hedger.git("ls-tree", "-r", "--name-only", "main", cwd=remote).stdout.split(),
                             [".github/workflows/alerts.yml", "live_status.json", "stop_alert.py"])
            self.assertEqual(show("main"), two)
            self.assertEqual(hedger.git("rev-list", "--count", "main", cwd=remote).stdout.strip(), "1")
            # the alert branch moves only when the bot stops, gives a new reason or recovers
            self.assertEqual(show("alert"), "")
            k = dict(reason="STOP file", at="2026-12-18T20:03:00Z")
            stopped = copy(3, k)
            self.assertEqual(show("alert"), stopped)
            copy(4, k)
            self.assertEqual(show("alert"), stopped)
            worse = copy(5, dict(k, reason="STOP file; also a game we hold is off"))
            self.assertEqual(show("alert"), worse)
            ok = copy(6)
            self.assertEqual(show("alert"), ok)
            # a push that fails is tried again with the next copy
            hedger.git("config", "receive.denyDeletes", "true", cwd=remote)
            hook = remote / "hooks" / "update"
            hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/alert ]\n')
            hook.chmod(0o755)
            copy(7, k)
            self.assertEqual(show("alert"), ok)
            hook.unlink()
            again = copy(8, k)
            self.assertEqual(show("alert"), again)
            # the live bot dies straight after a recovery: its files stop changing, and that is sent once, then its return
            copy(9)
            head = lambda: hedger.git("rev-parse", "alert", cwd=remote).stdout  # noqa: E731
            seen, real = [head()], hedger.datetime
            later = real.now(hedger.timezone.utc) + timedelta(minutes=31)
            try:
                hedger.datetime = type("Later", (real,), {"now": classmethod(lambda cls, tz=None: later)})
                for _ in range(2):
                    hedger.push_private(d, repo)
                    seen.append(head())
            finally:
                hedger.datetime = real
            self.assertNotEqual(seen[0], seen[1])
            self.assertEqual(seen[1], seen[2])
            self.assertIn("quiet", (repo / ".git" / "alert-sent").read_text())
            copy(9.5)
            self.assertNotEqual(head(), seen[2])
            self.assertEqual((repo / ".git" / "alert-sent").read_text(), "ok")
            # a leftover git lock: a stop isn't marked as sent before it is, and an old lock is removed
            lock = repo / ".git" / "index.lock"
            lock.write_text("")
            copy(9.6, k)
            self.assertEqual((repo / ".git" / "alert-sent").read_text(), "ok")
            os.utime(lock, (1, 1))
            stopped = copy(9.7, k)
            self.assertEqual(show("alert"), stopped)


if __name__ == "__main__":
    unittest.main()
