"""The live bot's other direction (rest on Polymarket US, hedge on Kalshi) against fake venues: nothing is sent anywhere."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_export  # noqa: E402
import live_results  # noqa: E402
import live_reverse as rv  # noqa: E402
import live_runner as lr  # noqa: E402
from test_live_runner import FakeGames, FakeKalshi, FakePmus, T0, rules  # noqa: E402

RUN = lr.now_iso(T0)


def plan(i=0, px=0.40, hp=0.55, n=100, hours=6, edge=0.03, bid=None, **kw):
    return {**dict(placed_ts=RUN, sport="nba", market_type="margin", event_time=lr.now_iso(T0 + hours * 3600),
                   rest_id=f"asc-nba-aa{i}-bb-2027-01-15-pos-3pt5", rest_raw_side="yes", rest_line="3.5", rest_px=px,
                   rest_bid=round(px - 0.01, 2) if bid is None else bid, hedge_id=f"KXNBASPREAD-27JAN15AA{i}BB-AA4", hedge_raw_side="no",
                   hedge_line="3.5", hedge_px_at_plan=hp, hedge_fee_coef=0.07, contracts=n, edge_at_plan=edge), **kw}


class P(FakePmus):
    """Resting orders with a filled total and a state, like Polymarket US."""

    def __init__(self):
        super().__init__(cash=49.0)
        self.o, self.fail, self.cancel_alls, self.bodies, self.stuck = {}, False, 0, [], False

    def busy(self):
        return False

    def place(self, body):
        if self.fail:
            raise lr.ApiError("no answer")
        self.bodies.append(body)
        oid = f"p{len(self.bodies)}"
        self.o[oid] = dict(id=oid, slug=body["marketSlug"], quantity=body["quantity"], cumQuantity=0, state="ORDER_STATE_NEW")
        return oid, body["quantity"], ""

    def cancel(self, oid, slug):
        if not self.stuck and self.o[oid]["state"] not in rv.FINAL:
            self.o[oid]["state"] = "ORDER_STATE_CANCELED"
        return True, {}

    def cancel_all(self):
        self.cancel_alls += 1
        for oid in self.o:
            self.cancel(oid, "")
        return True, {}

    def open_orders(self):
        return {k: dict(o) for k, o in self.o.items() if o["state"] not in rv.FINAL}

    def order(self, oid):
        return dict(self.o[oid])

    def fill(self, oid, total, state=None):
        self.o[oid].update(cumQuantity=total, state=state or ("ORDER_STATE_FILLED" if total >= self.o[oid]["quantity"] else "ORDER_STATE_PARTIALLY_FILLED"))


class K(FakeKalshi):
    def __init__(self):
        super().__init__()
        self.hedges, self.ratio, self.lose_reply, self.known, self.no_fractions = [], 1.0, False, {}, False

    def buy_ioc(self, ticker, side, limit, qty, cid):
        if self.no_fractions and qty != int(qty):
            return 0.0, None, 0.0, "refused: fractional"
        got = qty * self.ratio
        res = (got, 0.56 if got else None, 0.02 if got else 0.0, "id=x")
        self.hedges.append((ticker, side, limit, qty))
        self.known[cid] = res
        if self.lose_reply:
            self.lose_reply = False
            raise lr.ApiError("timeout")
        return res

    def find(self, ticker, side, cid, limit):
        return self.known.get(cid)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t, self.book = [T0 + 30], [(0.55, 500.0)]
        lr.STOP_FILE = Path(self.tmp.name) / "STOP"
        self.plans = [plan()]
        self.k, self.p, self.g = K(), P(), FakeGames()
        self.r = self.make()

    def make(self):
        r = rv.ReverseRunner(self.tmp.name, self.k, self.p, "live", rules(), clock=lambda: self.t[0], games=self.g,
                             source=lambda: (dict(ts_utc=RUN, status="ok"), self.plans))
        r.hedge_levels = lambda o: self.book
        return r

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, name):
        p = Path(self.tmp.name) / name
        return list(csv.DictReader(p.read_text().splitlines())) if p.exists() else []


class Choosing(unittest.TestCase):
    def pick(self, *plans, r=None):
        return list(rv.select(r or rules(), dict(ts_utc=RUN, status="ok"), list(plans), T0 + 30)[0].values())

    def test_size_and_limit(self):
        w, = self.pick(plan())
        self.assertEqual((w["count"], w["hedge_limit"], w["ticker"][:2]), (9.0, 0.58, "KX"))  # $5 / 0.55 on the dearer leg

    def test_soonest_first(self):
        w = self.pick(plan(1, hours=20, edge=0.05), plan(2, hours=2))
        self.assertEqual([x["hedge_slug"][8:11] for x in w], ["aa2", "aa1"])

    def test_rules(self):
        self.assertEqual(self.pick(plan(sport="mlb"), plan(hours=49), plan(hours=0.1), plan(n=2), plan(hp=0.58), plan(hp=0.30, px=0.40)), [])

    def test_old_plans_and_a_stopped_trader(self):
        self.assertEqual(self.pick(plan(placed_ts=lr.now_iso(T0 - 3600))), [])
        self.assertIsNone(rv.select(rules(), dict(ts_utc=RUN, status="KILLED"), [plan()], T0)[0])


class Orders(Base):
    def test_rests_on_polymarket_post_only_with_expiry(self):
        self.r.sync()
        b, = self.p.bodies
        self.assertTrue(b["participateDontInitiate"])
        self.assertEqual((b["tif"], b["goodTillTime"]), ("TIME_IN_FORCE_GOOD_TILL_DATE", lr.now_iso(self.t[0] + lr.ORDER_LIFE_S)))
        self.assertEqual(self.k.orders, {})
        row = self.rows("live_orders.csv")[-1]
        self.assertEqual((row["venue"], row["action"], row["ok"]), ("polymarket_us", "place", "1"))
        self.assertEqual(live_export.on_kalshi_terms(row), ("KXNBASPREAD-27JAN15AA0BB-AA4", "yes"))

    def test_does_not_outbid_itself(self):
        self.r.sync()
        self.plans = [plan(px=0.41, edge=0.02)]  # our 0.40 is now the best bid
        self.r.sync()
        self.assertEqual((len(self.p.bodies), len(self.r.resting)), (1, 1))
        self.plans = [plan(px=0.42, hp=0.54)]  # someone else is at 0.41
        self.r.sync()
        self.r.poll_fills()
        self.t[0] += 5
        self.r.sync()
        self.assertEqual([b["price"]["value"] for b in self.p.bodies], ["0.4000", "0.4200"])

    def test_withdrawn_or_implausible_plan_cancels_despite_recent_edge(self):
        self.r.sync()
        self.r.reprice()
        self.plans = [plan(hp=0.25)]
        self.assertEqual(self.r.desired(self.r.source(), self.t[0])[0], {})
        self.plans = []
        self.r.sync()
        self.assertEqual(self.r.resting, {})

    def test_keeps_valid_bid_when_another_cent_would_not_pay(self):
        self.plans = [plan(n=8)]
        self.r.sync()
        self.r.reprice()
        self.plans = [plan(px=0.41, hp=0.565)]
        self.r.sync()
        self.assertEqual((len(self.r.resting), len(self.p.bodies)), (1, 1))

    def test_fresh_book_rejects_implausible_edge_before_placement(self):
        self.book = [(0.25, 500.0)]
        self.r.sync()
        self.assertEqual(self.p.bodies, [])

    def test_reprice_rejects_implausible_edge(self):
        self.r.sync()
        self.book = [(0.25, 500.0)]
        self.r.reprice()
        self.assertEqual(self.r.resting, {})

    def test_hedge_cash_on_the_right_exchange(self):
        self.k.cash_by_shard = {0: 100.0, 3: 5.0}
        self.r.sync()
        self.assertEqual(self.p.bodies, [])
        self.assertIn("Kalshi cash on exchange 3", self.rows("live_orders.csv")[-1]["detail"])

    def test_cancelled_when_the_hedge_passes_its_limit(self):
        self.plans = [plan(px=0.78, hp=0.11, n=6)]  # 10c of profit, so the edge alone would let the hedge move 9c
        self.book = [(0.11, 500.0)]
        self.r.sync()
        self.assertEqual(len(self.r.resting), 1)
        self.book = [(0.18, 500.0)]  # limit 0.14
        self.r.reprice()
        self.assertEqual(self.r.resting, {})
        self.r.poll_fills()
        self.t[0] += 5
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 1)  # and not placed again until a plan allows for it
        self.plans = [plan(px=0.78, hp=0.18, n=6)]
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 2)

    def test_unfinished_orders_keep_their_kalshi_cash(self):
        self.r.sync()
        self.p.stuck = True
        self.r.cancel_one("p1", "test")
        self.k.cash_by_shard = {3: 8.0}  # one hedge costs 9 x 0.58 + fee
        self.plans = [plan(1)]
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 1)

    def test_polymarket_cash(self):
        self.p.cash = 3.0
        self.r.sync()
        self.assertEqual(self.p.bodies, [])

    def test_one_order_per_polymarket_market(self):
        self.plans = [plan(), plan(rest_raw_side="no", hedge_raw_side="yes", hedge_id="KXNBASPREAD-27JAN15AA0BB-AA6")]
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 1)

    def test_no_new_order_until_the_last_one_has_ended(self):
        self.r.sync()
        self.p.stuck = True
        self.plans = [plan(px=0.42, hp=0.54, bid=0.41)]
        self.r.sync()
        self.t[0] += 5
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 1)
        self.p.stuck, self.t[0] = False, self.t[0] + 11
        self.r.poll_fills()  # still open long after its cancel: cancelled again
        self.r.poll_fills()
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 2)

    def test_lost_order_blocks_same_resting_market_with_new_hedge_after_restart(self):
        self.p.fail = True
        self.r.guarded(self.r.sync)
        self.p.fail = False
        self.r = self.make()
        self.plans = [plan(1, rest_id=plan()["rest_id"])]
        self.t[0] += 20
        self.r.sync()
        self.assertFalse(self.p.bodies)
        self.r.reconcile()
        self.t[0] += lr.UNSURE_S - 20
        self.r.reconcile()
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 1)

    def test_late_order_after_cancel_all_stops_before_retry(self):
        real = self.p.place
        self.p.place = mock.Mock(side_effect=lr.ApiError("timeout"))
        self.r.guarded(self.r.sync)
        real(self.p.place.call_args.args[0])
        self.p.place = real
        self.r.poll_fills()
        self.assertIn("untracked", self.r.killed["reason"])
        self.assertEqual(self.p.open_orders(), {})
        self.t[0] += 210
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 1)

    def test_previous_run_plan_is_not_current(self):
        self.assertEqual(rv.select(rules(), dict(ts_utc=lr.now_iso(T0 + 300), status="ok"),
                                   [plan()], T0 + 300)[0], {})

    def test_no_answer_cancels_all(self):
        self.p.fail = True
        with self.assertRaises(lr.ApiError):
            self.r.sync()
        self.assertEqual(self.p.cancel_alls, 1)

    def test_refused_after_the_fact(self):
        self.r.sync()
        self.p.o["p1"]["state"] = "ORDER_STATE_REJECTED"
        self.r.poll_fills()
        self.assertEqual((self.r.resting, self.k.hedges), ({}, []))
        self.assertIn("REJECTED", self.rows("live_orders.csv")[-1]["detail"])


class HedgeCash(Base):
    """One hedge here costs 9 x 0.58 + 0.16 = $5.38. Every plan(i) is another game."""

    def test_covers_two_games_not_all(self):
        self.k.cash_by_shard = {3: 12.0}
        self.plans = [plan(i) for i in range(6)]
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 6)

    def test_less_than_two_games(self):
        self.k.cash_by_shard = {3: 11.0}  # $10 after the reserve: only one game fits
        self.plans = [plan(i) for i in range(6)]
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 1)

    def test_one_game_needs_all_its_orders_covered(self):
        self.k.cash_by_shard = {3: 12.0}
        self.plans = [plan(0, rest_id=f"asc-nba-aa0-bb-2027-01-15-pos-{i}pt5", hedge_id=f"KXNBASPREAD-27JAN15AA0BB-AA{i}") for i in range(4)]
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 2)

    def test_trims_after_a_fill(self):
        self.k.cash_by_shard = {3: 12.0}
        self.plans = [plan(i) for i in range(4)]
        self.r.sync()
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.assertEqual((len(self.k.hedges), self.r.pending), (1, []))
        self.assertEqual(len(self.r.resting), 1)  # $6.94 left, less the reserve, hedges one more game
        self.assertIn("not enough Kalshi cash", self.rows("live_orders.csv")[-1]["detail"])

    def test_trims_when_cash_is_moved_away(self):
        self.r.sync()
        self.k.cash_by_shard = {3: 2.0}
        self.t[0] += 5
        self.r.reconcile()
        self.assertEqual(self.r.resting, {})

    def test_limit_on_waiting_orders(self):
        self.r.rules["portfolio"]["max_open_hedges"] = 1000
        self.plans = [plan(i) for i in range(35)]
        self.r.sync()
        self.assertEqual(len(self.p.bodies), 30)

    def refuse(self, on=True):
        self.p.open_orders = (lambda: (_ for _ in ()).throw(lr.Busy("polymarket_us GET /v1/orders/open: HTTP 429"))) if on else \
            P.open_orders.__get__(self.p)

    def test_refused_reads_are_not_a_kill(self):
        """2026-12-27 19:04 UTC: three 429s in 3 s stopped the bot."""
        self.r.sync()
        self.r.poll_fills()
        self.refuse()
        for _ in range(4):
            self.t[0] += 1.5
            self.r.guarded(self.r.poll_fills)
        self.assertEqual((self.r.killed, len(self.r.resting), self.p.cancel_alls), (None, 1, 0))
        self.refuse(False)
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)

    def test_blind_cancels_then_kills(self):
        self.r.sync()
        self.r.poll_fills()
        self.refuse()
        self.p.fill("p1", 4)  # unseen
        for _ in range(6):
            self.t[0] += 1.5
            self.r.guarded(self.r.poll_fills)
        self.assertEqual((self.r.killed, self.r.resting, self.p.cancel_alls), (None, {}, 1))
        for _ in range(36):
            self.t[0] += 1.5
            self.r.guarded(self.r.poll_fills)
        self.assertIn("HTTP 429", self.r.killed["reason"])
        self.refuse(False)  # stopped, but what filled unseen is still hedged
        self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [4])

    def test_a_full_fill_whose_own_read_is_refused(self):
        """The open list can still be read, but the order that left it can't: that is blindness too."""
        self.plans = [plan(i) for i in range(3)]
        self.r.sync()
        self.r.poll_fills()
        self.p.fill("p1", 9)
        self.p.order = lambda oid: (_ for _ in ()).throw(lr.Busy("HTTP 429"))
        for _ in range(6):
            self.t[0] += 1.5
            self.r.poll_fills()
        self.assertEqual((self.r.killed, self.r.resting, self.p.cancel_alls), (None, {}, 1))
        order = []
        self.p.order = lambda oid: order.append(oid) or P.order(self.p, oid)
        self.refuse()  # only that one read gets through
        self.r.poll_fills()
        self.assertEqual((order[0], len(self.k.hedges)), ("p1", 1))

    def test_unseen_fill_survives_long_hold_reset_and_second_restart(self):
        self.r.sync()
        self.p.fill("p1", 9)
        self.refuse()
        self.r.poll_fills()
        for delay in (8, 61, lr.GONE_KEEP_S + 1):
            self.t[0] += delay
            self.r.poll_fills()
        self.assertIn("p1", self.r.gone)
        self.assertIsNotNone(self.r.killed)
        self.r.save()
        with mock.patch.object(sys, "argv", ["x", "--reset", "--data-dir", self.tmp.name]), mock.patch.object(lr, "load_env_files"):
            lr.main()
        self.refuse(False)
        for _ in range(2):
            self.r = self.make()
            self.r.poll_fills()
            self.r.save()
        self.assertEqual([h[3] for h in self.k.hedges], [9])

    def test_a_long_sync_is_not_blindness(self):
        self.r.sync()
        self.r.poll_fills()
        self.t[0] += 30
        self.refuse()
        self.r.poll_fills()
        self.assertEqual(self.p.cancel_alls, 0)

    def test_the_watch_steps_aside_after_a_refusal(self):
        self.r.sync()
        self.refuse()
        w = rv.OrderWatch(self.r)
        w.look()
        self.assertEqual(self.r.blind_since, self.t[0])
        self.refuse(False)
        self.p.open_orders = mock.Mock(side_effect=self.p.open_orders)
        w.look()
        self.assertEqual((self.p.open_orders.call_count, self.r.bell.is_set()), (0, True))
        self.r.poll_fills()
        self.assertIsNone(self.r.blind_since)

    def test_a_cancel_that_keeps_failing_becomes_a_cancel_all(self):
        self.r.sync()
        self.p.cancel = lambda *a: (_ for _ in ()).throw(lr.Busy("HTTP 429"))
        self.book = [(0.75, 500.0)]
        self.r.reprice()
        self.assertEqual((len(self.r.resting), self.p.cancel_alls), (1, 0))
        self.t[0] += 10
        self.p.cancel_all = mock.Mock(return_value=(True, {}))
        self.r.reprice()
        self.assertEqual((self.r.resting, self.p.cancel_all.call_count), ({}, 1))

    def test_a_cancel_that_failed_long_ago_does_not_count(self):
        self.plans = [plan(i) for i in range(2)]
        self.r.sync()
        self.p.cancel = lambda *a: (_ for _ in ()).throw(lr.Busy("HTTP 429"))
        self.p.cancel_all = mock.Mock(return_value=(True, {}))  # the fake's own goes through cancel()
        self.r.cancel_one("p1", "x")
        self.t[0] += 300
        self.r.cancel_one("p1", "x")
        self.assertEqual((len(self.r.resting), self.p.cancel_all.call_count), (2, 0))
        self.t[0] += 10
        for oid in list(self.r.resting):  # the first takes all down; the second is gone by then
            self.r.cancel_one(oid, "x")
        self.assertEqual((self.r.resting, self.p.cancel_all.call_count), ({}, 1))

    def test_a_refused_placement(self):
        self.p.place = lambda body: (_ for _ in ()).throw(lr.Busy("HTTP 429"))
        self.r.errors["polymarket_us"] = 2
        self.r.place(self.r.sized(list(self.r.desired(self.r.source(), self.t[0])[0].values())[0]), self.t[0])
        self.assertEqual((self.r.lost_until, self.p.cancel_alls, self.r.resting), (0, 0, {}))
        self.assertEqual(self.rows("live_orders.csv")[-1]["detail"][:8], "refused:")

    def test_orders_of_the_last_process_while_refused(self):
        """cancel_all failed at the start: it is tried again every few seconds."""
        self.r.sync()
        self.r = self.make()
        self.r.lost()
        self.refuse()
        real, self.p.cancel_all = self.p.cancel_all, mock.Mock(return_value=(False, {}))
        for _ in range(12):
            self.t[0] += 1.5
            self.r.poll_fills()
        self.assertGreaterEqual(self.p.cancel_all.call_count, 3)
        self.p.cancel_all = real
        self.t[0] += 3
        self.r.poll_fills()
        self.assertEqual([o["state"] for o in self.p.o.values()], ["ORDER_STATE_CANCELED"])

    def test_other_errors_still_kill(self):
        self.r.sync()
        self.p.open_orders = lambda: (_ for _ in ()).throw(lr.ApiError("HTTP 503"))
        for _ in range(3):
            self.r.guarded(self.r.poll_fills)
        self.assertIn("3 API errors", self.r.killed["reason"])

    def test_nothing_new_while_busy(self):
        self.p.busy = lambda: True
        self.r.sync()
        self.assertEqual((self.p.bodies, self.rows("live_orders.csv")), ([], []))

    def busy_venue(self, n=30):
        """n orders resting; Polymarket US answers 3 single-order reads per pass and refuses the rest."""
        self.r.rules["portfolio"]["max_open_hedges"] = 1000
        self.plans = [plan(i) for i in range(n)]
        self.r.sync()
        self.assertEqual(len(self.r.resting), n)
        real, self.reads = self.p.order, []

        def order(oid):
            self.reads.append(oid)
            if len(self.reads) > 3:
                raise lr.ApiError("polymarket_us order: HTTP 429 error code: 1015")
            return real(oid)
        self.p.order = order

    def test_multiple_ended_fills_are_hedged_between_reads(self):
        self.busy_venue(3)
        for oid in self.p.o:
            self.p.fill(oid, 9)
        for n in range(1, 4):
            self.r.bell.clear()
            self.reads.clear()
            self.r.poll_fills()
            self.assertEqual(len(self.k.hedges), n)
            if n < 3:
                self.assertTrue(self.r.bell.is_set())

    def test_hedge_precedes_slow_reads(self):
        self.busy_venue(6)
        for oid in list(self.r.resting)[1:]:
            self.r.cancel_one(oid, "test")
        self.p.fill("p1", 5)
        self.p.order = mock.Mock(side_effect=lr.ApiError("timeout"))
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)
        self.p.order.assert_not_called()
        self.r.poll_fills()
        self.assertEqual(self.p.order.call_count, 1)

    def test_recancels_follow_hedging_and_are_bounded(self):
        self.busy_venue(12)
        for oid in list(self.r.resting)[1:]:
            self.r.drop(oid)
        self.t[0] += 11
        self.p.fill("p1", 5)
        def slow(*args):
            self.assertEqual(len(self.k.hedges), 1)
            self.t[0] += 3
            return False, {}
        self.p.cancel = mock.Mock(side_effect=slow)
        self.r.poll_fills()
        self.assertEqual(self.p.cancel.call_count, 1)

    def test_cancelled_order_refusals_do_not_hide_live_fills(self):
        self.busy_venue(2)
        self.r.cancel_one("p1", "test")
        self.p.order = mock.Mock(side_effect=lr.Busy("HTTP 429"))
        self.r.poll_fills()
        self.p.fill("p2", 5)
        self.t[0] += 8
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)
        self.assertIsNone(self.r.blind_since)

    def test_persistent_order_error_counted_once_per_pass(self):
        self.r.sync()
        self.r.cancel_one("p1", "test")
        self.t[0] += 31
        self.r.unread = ["p1"]
        self.p.order = mock.Mock(side_effect=lr.ApiError("HTTP 500"))
        for _ in range(3):
            self.r.poll_fills()
        self.assertEqual(self.p.order.call_count, 3)
        self.assertIn("3 API errors", self.r.killed["reason"])

    def test_newer_open_quantity_wins(self):
        self.r.sync()
        self.r.unread = ["p1"]
        self.r.resting["p1"]["left_by_itself"] = True
        self.p.fill("p1", 5)
        self.p.order = mock.Mock(return_value=dict(self.p.o["p1"], cumQuantity=0.4))
        self.assertEqual(self.r.new_fills()[0]["qty"], 5)

    def test_watch_does_not_extend_blindness(self):
        self.r.sync()
        def delayed():
            self.r.mark_blind(T0)
            raise lr.Busy("HTTP 429")
        self.p.open_orders = delayed
        rv.OrderWatch(self.r).look()
        self.assertEqual(self.r.blind_since, T0)

    def test_many_orders_ending_at_once_is_not_a_kill(self):
        self.busy_venue()
        self.r.cancel_everything("pause")
        for _ in range(15):
            self.reads.clear()
            self.r.guarded(self.r.poll_fills)
            self.assertLessEqual(len(self.reads), rv.READS)
            self.t[0] += 1.5
        self.assertIsNone(self.r.killed)
        self.assertTrue(all(o.get("final") for o in self.r.gone.values()))

    def test_a_filled_order_is_read_before_cancelled_ones(self):
        self.busy_venue()
        self.r.cancel_everything("pause")
        self.p.fill("p29", 9)
        self.r.gone, self.r.resting = {k: v for k, v in self.r.gone.items() if k != "p29"}, {"p29": self.r.gone["p29"]}
        self.r.poll_fills()
        self.assertEqual(self.reads[0], "p29")
        self.assertEqual(len(self.k.hedges), 1)

    def test_trim_in_steps_and_new_fills_first(self):
        self.k.cash_by_shard = {3: 12.0}
        self.busy_venue()
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.assertEqual(len(self.r.resting), 29 - rv.CANCELS)
        self.r.bell.set()
        self.r.trim()
        self.assertEqual(len(self.r.resting), 29 - rv.CANCELS)  # a fill is waiting: nothing cancelled
        self.r.bell.clear()
        for _ in range(8):
            self.reads.clear()
            self.t[0] += 1.5
            self.r.poll_fills()
        self.assertEqual((len(self.r.resting), self.r.killed), (1, None))

    def test_failed_cancel_is_tried_again_on_the_next_pass(self):
        self.k.cash_by_shard = {3: 12.0}
        self.plans = [plan(i) for i in range(4)]
        self.r.sync()
        self.p.fill("p1", 9)
        real, self.p.cancel = self.p.cancel, lambda *a: (_ for _ in ()).throw(lr.ApiError("down"))
        self.r.poll_fills()
        self.assertEqual(len(self.r.resting), 3)
        self.p.cancel = real
        self.r.poll_fills()
        self.assertEqual((len(self.r.resting), self.r.killed), (1, None))

    def test_requests_are_spaced(self):
        import time
        t = time.monotonic()
        for _ in range(4):
            rv.PmusRest.pace()
        self.assertGreaterEqual(time.monotonic() - t, 3 * rv.PACE_S - 0.001)

    def test_balances_read_once_and_skips_logged_once(self):
        reads = []
        self.p.buying_power = lambda: reads.append(1) or 1.0
        self.plans = [plan(i) for i in range(5)]
        self.r.sync()
        self.assertEqual((len(reads), self.k.cash_reads), (1, 1))
        n = len(self.rows("live_orders.csv"))
        self.r.sync()
        self.assertEqual((len(reads), len(self.rows("live_orders.csv"))), (2, n))


class Fills(Base):
    def setUp(self):
        super().setUp()
        self.r.sync()

    def test_hedged_on_kalshi(self):
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.assertEqual(self.k.hedges, [("KXNBASPREAD-27JAN15AA0BB-AA4", "no", 0.58, 9.0)])
        row, = self.rows("live_fills.csv")
        self.assertEqual((row["ticker"][:3], row["status"], float(row["kalshi_fee"]), float(row["pmus_fee"])), ("asc", "hedged", 0.02, 0.0))
        self.assertAlmostEqual(float(row["locked_pnl"]), 9 * 0.04 - 0.02, places=2)
        x, = self.r.fill_log()
        self.assertAlmostEqual(x["locked"], 9 * 0.04 - 0.02)
        self.assertEqual(self.r.book, {("polymarket_us", row["ticker"]): 9.0, ("kalshi", row["hedge_market"]): -9.0})
        self.assertEqual(self.r.held(strict=False), {row["hedge_market"]: row["ticker"]})
        with mock.patch.object(live_export.de, "game_names", return_value=("AA vs BB", "AA|BB")):
            t, = live_export.fill_table([row])
        self.assertEqual((t["side"], t["status"]), ("yes", "Hedged"))
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)
        self.r.check_log()

    def test_partial_fills_add_up(self):
        for total in (3, 3, 7.5, 9):
            self.p.fill("p1", total)
            self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [3.0, 4.5, 1.5])

    def test_rest_of_a_partly_filled_order_stays_up(self):
        self.p.fill("p1", 3)
        self.r.poll_fills()
        self.r.sync()
        self.assertEqual((list(self.r.resting), len(self.p.bodies)), (["p1"], 1))

    def test_slivers_wait(self):
        self.p.fill("p1", 0.4)
        self.r.poll_fills()
        self.assertEqual(self.k.hedges, [])
        self.p.pos = {"asc-nba-aa0-bb-2027-01-15-pos-3pt5": 0.4}
        self.r.reconcile()
        self.r.reconcile()
        self.assertIsNone(self.r.killed)  # known, just not booked yet
        self.p.fill("p1", 1.2)
        self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [1.2])

    def test_sliver_hedged_when_the_order_ends(self):
        self.p.fill("p1", 0.4, "ORDER_STATE_EXPIRED")
        self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [0.4])

    def test_fill_that_beat_the_cancel(self):
        self.p.fill("p1", 5)
        self.r.cancel_one("p1", "test")
        self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [5.0])
        self.assertNotIn("final", self.r.gone["p1"])
        self.r.poll_fills()
        self.assertTrue(self.r.gone["p1"]["final"])  # only after its fill is booked
        self.assertEqual(len(self.k.hedges), 1)

    def test_fill_while_the_bot_was_down(self):
        self.p.fill("p1", 9)
        self.r = self.make()
        self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [9.0])

    def test_lost_reply_is_not_hedged_twice(self):
        self.k.lose_reply = True
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.assertEqual(len(self.r.pending), 1)
        self.r = self.make()  # even across a crash
        self.r.hedge_pending()
        self.assertEqual((len(self.k.hedges), self.r.pending), (1, []))
        self.assertEqual(self.rows("live_fills.csv")[-1]["hedged_qty"], "9.0")

    def test_lost_order_is_sent_again(self):
        self.k.lose_reply = True
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.k.known.clear()  # it never arrived
        self.r.hedge_pending()
        self.assertEqual(len(self.k.hedges), 1)  # too early to tell
        self.t[0] += 2
        self.r.hedge_pending()
        self.assertEqual((len(self.k.hedges), self.r.pending), (2, []))

    def test_market_without_fractions(self):
        self.k.no_fractions = True
        self.p.fill("p1", 4.3)
        for _ in range(3):
            self.r.poll_fills()
            self.t[0] += 0.5
        self.assertEqual([h[3] for h in self.k.hedges], [4.0])
        self.t[0] += 20
        self.r.poll_fills()
        self.assertIsNone(self.r.killed)  # 0.3 contracts is a small leftover

    def test_unhedged_fill_kills(self):
        self.k.ratio = 0.0
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.t[0] += 16
        self.r.poll_fills()
        self.assertIn("unhedged", self.r.killed["reason"])
        x, = self.r.fill_log()
        self.assertEqual(x["left"], 9)
        self.assertAlmostEqual(live_results.value(x, lr.datetime.now(lr.timezone.utc), {}), -3.6)

    def test_bad_price_kills(self):
        self.p.o["p1"]["avgPx"] = {"value": "0.60"}
        self.p.fill("p1", 9)
        self.r.poll_fills()
        self.assertIn("price convention", self.r.killed["reason"])
        self.assertEqual(len(self.k.hedges), 1)  # still hedged

    def test_one_unreadable_order_does_not_lose_the_others_fill(self):
        self.unreadable(lr.ApiError("down"))

    def test_nor_does_one_with_a_garbled_answer(self):
        self.unreadable(ValueError("bad json"))

    def unreadable(self, err):
        self.plans = [plan(), plan(1)]
        self.r.sync()
        self.p.fill("p1", 9)
        self.p.o["p2"]["state"] = "ORDER_STATE_CANCELED"
        real = self.p.order

        def order(oid):
            if oid == "p2":
                raise err
            return real(oid)
        self.p.order = order
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)

    def test_watch_rings_on_a_fill(self):
        w = rv.OrderWatch(self.r)
        w.look()
        self.assertFalse(self.r.bell.is_set())
        self.p.fill("p1", 2)
        w.look()
        self.assertTrue(self.r.bell.is_set())
        self.r.bell.clear()
        w.look()
        self.assertFalse(self.r.bell.is_set())


class KalshiSide(unittest.TestCase):
    """The hedge venue's reading of Kalshi's answers (shapes as returned on 2026-12-27)."""

    def answer(self, fills, side="no"):
        sent = []

        def signed(venue, method, base, path, query=None, body=None, timeout=10):
            sent.append((method, path, body))
            if method == "POST":
                return 201, dict(order_id="o1", fill_count="6.00", remaining_count="0.00", average_fee_paid="0.0100")
            return 200, dict(fills=fills)
        old, rv.signed = rv.signed, signed
        try:
            return rv.KalshiHedge().buy_ioc("KXT-1", side, 0.30, 6, "cid"), sent
        finally:
            rv.signed = old

    def test_no_side_price_and_body(self):
        res, sent = self.answer([dict(count_fp="6.00", yes_price_dollars="0.7200", no_price_dollars="0.2800")])
        self.assertAlmostEqual(res[1], 0.28)
        self.assertAlmostEqual(res[2], 0.06)
        b = sent[0][2]
        self.assertEqual((b["side"], b["price"], b["time_in_force"], b["client_order_id"]), ("ask", "0.7000", "immediate_or_cancel", "cid"))

    def test_fills_not_listed_yet_counts_the_limit(self):
        self.assertEqual(self.answer([])[0][1], 0.30)


class TooManyRequests(unittest.TestCase):
    """PmusRest itself, with signed() faked."""

    def setUp(self):
        self.sent, self.answer, self.now = [], None, [1000.0]
        rv.PmusRest._hold, rv.PmusRest._refused, rv.PmusRest._last = 0.0, 0, 0.0
        self.addCleanup(lambda: (setattr(rv.PmusRest, "_hold", 0.0), setattr(rv.PmusRest, "_refused", 0), setattr(rv.PmusRest, "_last", 0.0)))

        def signed(venue, method, base, path, *a, **kw):
            self.sent.append(path)
            if self.answer:
                raise lr.ApiError(self.answer)
            return 200, dict(id="x", orders=[], balances=[], positions={}, eof=True)
        clock = mock.Mock(monotonic=lambda: self.now[0], sleep=lambda s: self.now.__setitem__(0, self.now[0] + s))
        for p in (mock.patch.object(rv, "signed", signed), mock.patch.object(lr, "signed", signed), mock.patch.object(rv, "time", clock)):
            p.start()
            self.addCleanup(p.stop)
        self.p = rv.PmusRest()

    def test_waits_after_a_refusal_then_carries_on(self):
        self.answer = "polymarket_us GET /v1/orders/open: HTTP 429 error code: 1015"
        self.assertRaises(lr.Busy, self.p.open_orders)
        for fn in (self.p.open_orders, self.p.buying_power, self.p.positions, lambda: self.p.order("a"), lambda: self.p.cancel("a", "m")):
            self.assertRaises(lr.Busy, fn)
        self.assertRaises(lr.Busy, self.p.place, {"quantity": 5})
        self.assertEqual(len(self.sent), 1)
        self.now[0] += 2.1
        self.assertRaises(lr.Busy, self.p.open_orders)
        self.now[0] += 2.1
        self.assertTrue(self.p.busy())  # 3 s the second time
        self.assertRaises(lr.ApiError, self.p.cancel_all)  # goes out all the same
        self.now[0] += 1
        self.answer = None
        self.assertEqual(self.p.open_orders(), {})
        self.assertEqual((self.p.busy(), rv.PmusRest._refused), (False, 0))

    def test_refusal_while_queued_blocks_dispatch(self):
        self.p.open_orders()
        rv.time.sleep = lambda delay: self.p.refused()
        self.assertRaises(lr.Busy, self.p.open_orders)
        self.assertEqual(len(self.sent), 1)

    def test_old_success_does_not_reset_new_refusal(self):
        self.p.ask(self.p.refused)
        self.assertEqual(rv.PmusRest._refused, 1)

    def test_positions_paces_every_page(self):
        times = []
        def page(*a, **kw):
            times.append(self.now[0])
            return 200, dict(positions={}, nextCursor=str(len(times)), eof=len(times) == 3)
        with mock.patch.object(rv, "signed", page):
            self.assertEqual(self.p.positions(), {})
        self.assertEqual(len(times), 3)
        self.assertGreaterEqual(times[-1] - times[0], 2 * rv.PACE_S - 1e-9)

    def test_game_request_shares_hold(self):
        import urllib.error
        games = rv.live_games
        url = games.PMUS + "/test"
        err = urllib.error.HTTPError(url, 429, "busy", {}, None)
        with mock.patch.object(games, "before", lambda url: self.p.pace()), mock.patch.object(games, "refused", self.p.refused), \
                mock.patch.object(games.urllib.request, "urlopen", side_effect=err) as send:
            self.assertRaises(urllib.error.HTTPError, games.get, url)
            self.assertRaises(lr.Busy, games.get, url)
            self.assertEqual(send.call_count, 1)
            self.assertRaises(lr.Busy, self.p.open_orders)

    def test_settlement_respects_shared_hold(self):
        import urllib.error
        with mock.patch.object(lr, "public_get", side_effect=urllib.error.HTTPError("x", 429, "busy", {}, None)) as get:
            self.assertIsNone(rv.pmus_settlement("m", self.p))
            self.assertTrue(self.p.busy())
            self.assertIsNone(rv.pmus_settlement("m", self.p))
            self.assertEqual(get.call_count, 1)

    def test_cancel_all_refusal_starts_hold(self):
        self.answer = "HTTP 429"
        self.assertRaises(lr.Busy, self.p.cancel_all)
        self.assertTrue(self.p.busy())

    def test_other_errors_pass_through(self):
        self.answer = "polymarket_us POST /v1/orders: timed out"
        with self.assertRaises(lr.ApiError) as c:
            self.p.place({"quantity": 5})
        self.assertNotIsInstance(c.exception, lr.Busy)  # may have arrived: the runner's "no answer" handling
        self.assertFalse(self.p.busy())


class EntryPoint(unittest.TestCase):
    def test_the_script_as_the_server_runs_it(self):
        """Run as __main__, the module live_reverse imports must be the same one (2026-12-27: it wasn't, and no order could go out)."""
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, HOME=d, TRADING_ENABLED="true", KALSHI_KEY_ID="x", KALSHI_PRIVATE_KEY="x", POLYMARKET_KEY_ID="x",
                       POLYMARKET_SECRET_KEY="x")
            root = Path(__file__).resolve().parent.parent
            out = subprocess.run([sys.executable, "scripts/live_runner.py", "--data-dir", d, "--check"], cwd=root, env=env,
                                 capture_output=True, text=True, timeout=60)
            self.assertIn("ReverseRunner with KalshiHedge and PmusRest", out.stdout, out.stderr)
            probe = ("import sys; sys.path.insert(0,'scripts'); sys.argv=['x','--data-dir',%r,'--check']; src=open('scripts/live_runner.py').read(); "
                     "g=globals(); g['__file__']='scripts/live_runner.py'; exec(compile(src,'scripts/live_runner.py','exec'),g); "
                     "import live_reverse as r; assert r.ApiError is ApiError and issubclass(r.ReverseRunner, Runner); print('same')" % d)
            out = subprocess.run([sys.executable, "-c", probe], cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.assertIn("same", out.stdout, out.stderr)


class Switching(Base):
    def test_unhedged_fill_of_the_other_direction_stops_the_bot(self):
        x = dict(o=dict(key="M", ticker="KXTEST-0", hedge_slug="asc-nba-a-b-2027-01-15", raw_side="yes", px=0.4, count=5, hedge_raw="no",
                        hedge_limit=0.6, event_time=""), fill=dict(fill_id="f", order_id="k", ts=RUN, raw_side="yes", px=0.4, qty=5, fee=0),
                 left=5, got=0, spend=0, pfee=0, fill_px=0.4, first=T0, seen=T0)
        (Path(self.tmp.name) / "live_state.json").write_text(json.dumps(dict(mode="live", pending=[x], orders={"k9": dict(ticker="KXTEST-1", placed=T0)})))
        r = self.make()
        self.assertIn("other direction", r.killed["reason"])
        self.assertEqual((r.pending, r.gone, len(r.unlogged)), ([], {}, 1))


if __name__ == "__main__":
    unittest.main()
