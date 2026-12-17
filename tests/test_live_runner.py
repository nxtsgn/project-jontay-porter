"""Live runner state machine against a fake exchange: no network, no keys, nothing sent anywhere."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import find_arbs  # noqa: E402
import live_runner as lr  # noqa: E402
from live_runner import ApiError, Runner, desired_orders  # noqa: E402

find_arbs._SERIES_FEE["KXTEST"] = ("quadratic_with_maker_fees", 1.0)  # no network for fee lookups
T0 = 1_800_000_000.0
RUN_TS = lr.now_iso(T0)
EVENT = lr.now_iso(T0 + 6 * 3600)


def rules():
    r = json.loads((Path(__file__).resolve().parent.parent / "config" / "trading_rules.json").read_text())
    return r


def plan_rows(n=1, rest_px=0.40, hedge_px=0.55, count=10, event=EVENT):
    run = dict(ts_utc=RUN_TS, status="ok")
    latest, plans = [], []
    for i in range(n):
        tk, slug = f"KXTEST-{i}", f"slug-{i}"
        key = f"M|{tk}|yes|{slug}"
        plans.append(dict(placed_ts=RUN_TS, rest_id=tk, rest_norm_side="yes", hedge_id=slug, rest_px=rest_px,
                          hedge_px_at_plan=hedge_px, hedge_fee_coef=0.0695, event_time=event, sport="nba"))
        rest = {"ticker": tk, "side": "bid", "count": f"{count:.2f}", "price": f"{rest_px:.4f}"}
        hedge = {"marketSlug": slug, "intent": "ORDER_INTENT_BUY_SHORT", "price": {"value": f"{1 - (hedge_px + 0.03):.4f}"}}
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
        self.k, self.p = FakeKalshi(), FakePmus()
        self.r = self.make()

    def make(self):
        return Runner(self.tmp.name, self.k, self.p, "live", rules(), source=lambda: self.src, clock=lambda: self.t[0])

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
        self.k.cash_by_shard = {0: 100.0, 3: 9.0}  # each order costs 10 x 0.40 + fee = $4.05 on shard 3
        self.src = plan_rows(n=3)
        self.r.sync()
        self.assertEqual(len(self.k.orders), 2)
        self.assertIn("Kalshi cash on exchange 3 $9.00", self.rows("live_orders.csv")[-1]["detail"])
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
        self.assertEqual(self.p.calls, [("slug-0", "no", 0.58, 4)])
        row = self.rows("live_fills.csv")[0]
        self.assertEqual(row["status"], "hedged")
        # (1 - 0.40 - 0.56) x 4 - 0.05 PM-US fee - 0.02 Kalshi fee
        self.assertAlmostEqual(float(row["locked_pnl"]), 0.09, places=2)
        self.assertIn(oid, self.r.resting)  # 6 of 10 still resting
        self.assertEqual(self.r.book[("kalshi", "KXTEST-0")], 4)
        self.assertEqual(self.r.book[("polymarket_us", "slug-0")], -4)

    def test_hedged_fill_is_not_hedged_again_after_restart(self):
        self.r.sync()
        self.fill(next(iter(self.k.orders)), 4)
        self.r.poll_fills()
        self.r = self.make()  # restart right after a hedge that filled at once
        self.assertEqual(self.r.pending, [])
        self.assertEqual(self.r.book[("polymarket_us", "slug-0")], -4)
        self.r.hedge_pending()
        self.assertEqual(len(self.p.calls), 1)

    def test_partial_hedge_retried_then_kill_after_limit(self):
        self.r.sync()
        oid = next(iter(self.k.orders))
        self.p.fill_ratio = 0.5
        self.fill(oid, 4)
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
        self.k.pos, self.p.pos = {"KXTEST-0": 4}, {"slug-0": -4}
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
        w = want["M|KXTEST-0|yes|slug-0"]
        self.assertEqual((w["raw_side"], w["px"], w["count"], w["hedge_raw"]), ("yes", 0.40, 10.0, "no"))
        self.assertAlmostEqual(w["hedge_limit"], 0.58)  # BUY_SHORT payload carries the YES price 0.42

    def test_hedge_limit_rounded_to_cent(self):
        run, latest, plans = plan_rows()
        h = json.loads(latest[1]["payload"])
        h["price"]["value"] = "0.6494"  # NO limit 0.3506 -> 0.35
        latest[1]["payload"] = json.dumps(h)
        self.assertEqual(desired_orders(run, latest, plans, T0 + 10)[0]["M|KXTEST-0|yes|slug-0"]["hedge_limit"], 0.35)

    def test_kalshi_no_side_order(self):
        run, latest, plans = plan_rows()
        rest = json.loads(latest[0]["payload"])
        rest.update(side="ask", price="0.6000")  # buy NO at 0.40 = sell YES at 0.60
        latest[0]["payload"] = json.dumps(rest)
        want, _ = desired_orders(run, latest, plans, T0 + 10)
        self.assertEqual(want["M|KXTEST-0|yes|slug-0"]["raw_side"], "no")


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
            for text in ("1", "2", "2"):
                (d / "live_status.json").write_text(text)
                hedger.push_private(d, repo)
            self.assertEqual(hedger.git("ls-tree", "--name-only", "main", cwd=remote).stdout.split(), ["live_status.json"])
            self.assertEqual(hedger.git("show", "main:live_status.json", cwd=remote).stdout, "2")
            self.assertEqual(hedger.git("rev-list", "--count", "main", cwd=remote).stdout.strip(), "1")


if __name__ == "__main__":
    unittest.main()
