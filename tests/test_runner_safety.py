"""When an exchange answers badly, slowly or not at all: no order is forgotten or doubled, and hedges come before cancels.
Fake venues only; nothing is sent anywhere."""
import http.client
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import live_reverse as rv  # noqa: E402
import live_runner as lr  # noqa: E402
import test_live_reverse as tr  # noqa: E402
import test_live_runner as tl  # noqa: E402

ORDERS = lr.KPATH + "/portfolio/events/orders"


def busy(*a):
    raise lr.Busy("HTTP 429")


class Reply:
    """What urlopen returns; `raw` may be an exception raised while the body is read."""

    def __init__(self, raw, status=200):
        self.raw, self.status = raw, status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        if isinstance(self.raw, Exception):
            raise self.raw
        return self.raw


def answering(answer, sent=None):
    """No network: every write gets this answer."""
    def urlopen(req, timeout=None):
        if sent is not None:
            sent.append((req.get_method(), req.full_url, timeout))
        if isinstance(answer, Exception):
            raise answer
        return answer
    return mock.patch.multiple(lr.urllib.request, urlopen=urlopen)


def http_error(code, body=b""):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))


class Replies(unittest.TestCase):
    def setUp(self):
        for name in ("_kalshi_headers", "_pmus_headers"):
            m = mock.patch.object(lr.venues, name, lambda *a: {})
            m.start()
            self.addCleanup(m.stop)

    BAD = (http.client.IncompleteRead(b'{"id":'), http.client.BadStatusLine("x"), ConnectionResetError(), TimeoutError(),
           b'{"id": "a', b"<html>", b"\xff\xfe\xff", b"", b"{}", b"null", b"[]", b'"ok"')

    def test_an_order_reply_without_an_id_is_no_answer(self):
        for raw in self.BAD:
            with self.subTest(raw=raw), answering(Reply(raw)):
                with self.assertRaises(lr.ApiError):
                    lr.signed("polymarket_us", "POST", "https://x", lr.venues.PMUS_ORDER_PATH, body={})
                with self.assertRaises(lr.ApiError):
                    lr.KalshiLive().place({})

    def test_kalshi_order_without_its_remaining_count_is_no_answer(self):
        for d in ({"order_id": "a"}, {"order_id": "a", "remaining_count": None}, {"order_id": "a", "remaining_count": "x"}):
            with answering(Reply(json.dumps(d).encode(), 201)), self.assertRaises(lr.ApiError):
                lr.KalshiLive().place({})
        with answering(Reply(b'{"order_id": "a", "remaining_count": "3.00"}', 201)):
            self.assertEqual(lr.KalshiLive().place({}), ("a", 3.0, ""))

    def test_a_refusal_stays_a_refusal(self):
        for body in (b'{"error": "post only cross"}', b""):
            with answering(http_error(400, body)):
                oid, _, err = lr.KalshiLive().place({})
            self.assertIsNone(oid)
            self.assertTrue(err)  # never empty: Runner.place takes "no id, no reason" for no answer

    def test_429_is_recognised_even_if_its_body_is_cut_off(self):
        e = http_error(429)
        e.read = mock.Mock(side_effect=http.client.IncompleteRead(b""))
        with answering(e), self.assertRaisesRegex(lr.ApiError, "HTTP 429"):
            lr.signed("polymarket_us", "POST", "https://x", "/v1/orders/open/cancel", body={})

    def test_empty_replies_to_cancels_are_fine_and_cancels_are_short(self):
        sent = []
        with answering(Reply(b"", 204), sent):
            self.assertTrue(lr.KalshiLive().cancel_all()[0])
            lr.KalshiLive().cancel("a", "T")
        with answering(Reply(b"{}"), sent):
            self.assertTrue(lr.PmusLive().cancel_all()[0])
            lr.signed("polymarket_us", "POST", "https://x", lr.venues.PMUS_ORDER_PATH + "/a/cancel", body={})
        with answering(Reply(b'{"order_id": "a", "remaining_count": "1"}'), sent):
            lr.KalshiLive().place({})
        self.assertEqual([t for *_, t in sent], [lr.CANCEL_TIMEOUT_S] * 4 + [10])


class LostOrder(tl.Base):
    def test_every_odd_answer_cancels_all_and_sends_nothing_twice(self):
        for answer in ((None, 0.0, ""), (None, 0.0, None), None, ValueError("x"), KeyError("order_id"), lr.ApiError("cut off")):
            with self.subTest(answer=answer):
                self.setUp()
                tries = []

                def place(body):
                    tries.append(body)
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
                self.k.place = place
                self.k.cancel_all = mock.Mock(side_effect=lr.ApiError("HTTP 503"))
                for _ in range(4):
                    self.r.guarded(self.r.sync)
                    self.t[0] += 20
                self.assertEqual(len(tries), 1)
                self.assertGreaterEqual(self.k.cancel_all.call_count, 4)
                self.assertIn("no answer", self.r.blocked())
                self.assertIn("KXTEST-0", self.make().ours)  # the log still says we may hold it

    def test_filled_before_the_cancel_all_is_caught_before_a_second_order(self):
        """The cancel-all works, but the lost order had filled and the positions are slow to show it."""
        real, self.src = self.k.place, tl.plan_rows(n=2)

        def lost(body):
            self.k.place = real
            raise lr.ApiError("cut off")
        self.k.place = lost
        self.r.guarded(self.r.sync)
        self.assertEqual(self.r.lost_until, 0)
        for i in range(8):
            self.t[0] += 20
            self.k.pos = {"KXTEST-0": 10} if i >= 2 else {}
            self.r.step()
        self.assertEqual([b["ticker"] for b in self.k.orders.values()], [])
        self.assertIn("positions differ", self.r.killed["reason"])
        self.assertEqual(self.k.n, 1)  # only the other market was ordered

    def test_the_market_opens_again_if_nothing_filled(self):
        real = self.k.place

        def lost(body):
            self.k.place = real
            raise lr.ApiError("cut off")
        self.k.place = lost
        self.r.guarded(self.r.sync)
        self.r = self.make()  # a restart must not clear the duplicate-order guard
        self.t[0] += lr.UNSURE_S - 1
        self.r.sync()
        self.assertEqual(self.k.n, 0)
        self.t[0] += 1
        self.r.sync()
        self.assertEqual(self.k.n, 0)  # elapsed alone is not evidence
        self.r.reconcile()
        self.r.sync()
        self.assertEqual(self.k.n, 0)
        self.r = self.make()  # even a saved, expired timer needs fresh reconciliation
        self.r.reconcile()
        self.r.sync()
        self.assertEqual(self.k.n, 0)
        self.r.reconcile()
        self.r.sync()
        self.assertEqual(self.k.n, 1)

    def test_third_placement_error_only_cancels_once(self):
        self.r.sync()
        self.src = tl.plan_rows(n=2)
        self.k.cancel_all = mock.Mock(side_effect=lr.ApiError("down"))
        self.k.cancel = mock.Mock(side_effect=lr.ApiError("down"))

        def fail(*a):
            raise lr.ApiError("cut off")

        self.k.place = fail
        self.r.errors["kalshi"] = 2
        # Position reads during sync reset venue errors, so call place directly.
        w = list(self.r.desired(self.src, self.t[0])[0].values())[1]
        self.r.guarded(lambda: self.r.place(w, self.t[0]))
        self.assertIsNotNone(self.r.killed)
        self.assertGreater(self.r.lost_until, self.t[0])
        self.assertEqual(self.k.cancel_all.call_count, 1)

    def test_a_refusal_is_not_lost(self):
        self.k.place = lambda body: (None, 0.0, "post only cross")
        self.r.sync()
        self.assertEqual((self.r.lost_until, self.k.cancel_alls), (0, 0))

    def test_accepted_but_nothing_left_resting(self):
        real = self.k.place
        self.k.place = lambda body: (real(body)[0], 0.0, "")
        self.r.sync()
        self.assertEqual(self.r.resting, {})
        self.assertIn("KXTEST-0", self.r.load_ours())
        self.fill("k1", 10)
        self.r.poll_fills()
        self.assertEqual(len(self.p.calls), 1)


class ReverseLost(tr.Base):
    def test_reply_cut_off_on_the_way_in(self):
        sent = []
        self.p.place = rv.PmusRest().place
        self.p.cancel_all = mock.Mock(side_effect=lr.ApiError("HTTP 503"))
        with mock.patch.object(rv.PmusRest, "ask", lambda s, fn, *a, **kw: fn(*a, **kw)), \
                mock.patch.object(lr.venues, "_pmus_headers", lambda *a: {}), \
                answering(Reply(http.client.IncompleteRead(b'{"id":')), sent):
            for _ in range(3):
                self.r.guarded(self.r.sync)
                self.t[0] += 20
        self.assertEqual(len(sent), 1)
        self.assertGreater(self.r.lost_until, self.t[0])


class Cancels(tr.Base):
    def setUp(self):
        super().setUp()
        rl = tl.rules()
        rl["portfolio"].update(max_open_hedges=1000, max_open_per_game=1000, reverse_max_resting=30)
        self.r.rules = self.r.limits = rl
        self.plans = [tr.plan(i) for i in range(30)]
        self.k.shard_cash = lambda: {0: 1e6, 3: 1e6}
        self.r.sync()
        self.assertEqual(len(self.r.resting), 30)
        self.oids = list(self.r.resting)
        self.log = []

    def hang(self, what, s=4):
        def f(*a):
            self.t[0] += s
            self.log.append((what, *a[:1]))
            raise lr.ApiError("timed out")
        return f

    def test_hanging_cancels_do_not_hold_up_a_hedge(self):
        self.p.cancel_all, self.p.cancel = self.hang("all"), self.hang("one")
        self.p.fill(self.oids[0], 9)
        t = self.t[0]
        self.r.kill("x")
        self.assertLessEqual(self.t[0] - t, 8)  # it was 310 s
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)

    def test_no_single_cancels_while_a_fill_waits(self):
        self.p.cancel_all, self.p.cancel = self.hang("all"), self.hang("one")
        self.r.bell.set()
        self.r.kill("x")
        self.assertEqual(self.log, [("all",)])

    def test_kill_found_while_hedging_cancels_after_the_hedges(self):
        self.p.cancel_all, real = self.hang("all"), self.k.buy_ioc
        self.p.cancel = self.hang("one")

        def buy(*a):
            self.log.append("hedge")
            got, _, cost, d = real(*a)
            return got, 0.99, cost, d  # above its limit: kills
        self.k.buy_ioc = buy
        for oid in self.oids[:3]:
            self.p.fill(oid, 4)  # visible together on the open list
        self.r.poll_fills()
        self.assertIsNotNone(self.r.killed)
        self.assertEqual(self.log[:4], ["hedge"] * 3 + [("all",)])

    def test_if_hedging_fails_the_orders_come_down_before_the_next_try(self):
        def buy(*a):
            self.log.append("hedge")
            raise lr.ApiError("down")
        self.k.buy_ioc, self.k.find = buy, lambda *a: None
        real = self.p.cancel_all
        self.p.cancel_all = lambda: (self.log.append("all"), real())[1]
        for oid in self.oids[:6]:
            self.p.fill(oid, 4)  # visible together on the open list
        self.r.poll_fills()
        self.assertEqual(self.log[:4], ["hedge"] * 3 + ["all"])
        self.assertEqual(self.r.resting, {})

    def test_the_rest_is_cancelled_later_and_a_stuck_one_does_not_block_it(self):
        self.p.cancel_all, real = self.hang("all"), self.p.cancel

        def cancel(oid, slug):
            self.t[0] += 0.5
            if oid in self.oids[:3]:
                return self.hang("one")(oid)
            return real(oid, slug)
        self.p.cancel = cancel
        self.r.last["sync"] = self.t[0]
        self.r.kill("x")
        self.assertGreaterEqual(self.r.last["sync"] + lr.SYNC_S, self.t[0])
        self.assertLessEqual(self.r.last["sync"] + lr.SYNC_S, self.t[0] + lr.CANCEL_AGAIN_S)
        for _ in range(12):
            self.t[0] += lr.CANCEL_AGAIN_S
            self.r.sync()
        self.assertEqual(set(self.r.resting), set(self.oids[:3]))

    def test_too_many_requests_skips_individual_cancels(self):
        for e in (lr.Busy("wait"), lr.ApiError("polymarket_us POST x: HTTP 429 slow down")):
            with self.subTest(e=e):
                self.p.cancel_all = mock.Mock(side_effect=e)
                self.p.cancel = mock.Mock()
                self.assertFalse(self.r.cancel_everything("x", force=True))
                self.p.cancel.assert_not_called()
                self.assertEqual(len(self.r.resting), 30)

    def test_cancel_retry_does_not_depend_on_plan_source(self):
        self.r.source = mock.Mock(side_effect=ValueError("bad plan"))
        self.p.cancel_all = mock.Mock(side_effect=[lr.ApiError("down"), (True, {})])
        self.p.cancel = mock.Mock(side_effect=lr.ApiError("down"))
        self.r.kill("stop")
        self.t[0] += lr.CANCEL_AGAIN_S
        self.r.sync()
        self.r.source.assert_not_called()
        self.assertEqual(self.p.cancel_all.call_count, 2)
        self.assertEqual((self.r.resting, self.r.cancel_failed_at), ({}, 0))

    def test_cancel_unknown_order_even_without_any_tracked_order(self):
        self.r.resting.clear()
        self.r.lost()
        self.r.kill("unknown")
        self.assertEqual(self.p.cancel_alls, 1)
        self.assertEqual(self.r.lost_until, 0)

    def test_single_cancels_stop_at_the_first_429(self):
        self.p.cancel_all = mock.Mock(side_effect=lr.ApiError("HTTP 503"))
        self.p.cancel = mock.Mock(side_effect=busy)
        self.r.cancel_everything("x")
        self.assertEqual(self.p.cancel.call_count, 1)

    def test_a_dead_exchange_is_not_asked_once_per_order(self):
        self.p.cancel_all, self.p.cancel = self.hang("all"), self.hang("one")
        t = self.t[0]
        for g in {lr.live_games.watch_key(o["ticker"], o["hedge_slug"]) for o in self.r.resting.values()}:
            self.g.states[g] = ("started", "")
        self.r.check_games()
        self.r.reprice()
        self.assertIsNotNone(self.r.killed)
        self.assertLess(self.t[0] - t, 40)


class Unseen(tr.Base):
    """A fill nobody could read for a long time."""

    def blind_fill(self):
        self.r.sync()
        self.oid = next(iter(self.r.resting))
        self.slug, self.ticker = self.plans[0]["rest_id"], self.plans[0]["hedge_id"]
        self.real = self.p.open_orders, self.p.order
        self.p.open_orders = self.p.order = busy
        self.p.fill(self.oid, 9)
        for _ in range(45):
            self.t[0] += 1.5
            self.r.guarded(self.r.poll_fills)
        self.assertIsNotNone(self.r.killed)

    def test_hedged_after_more_than_30_minutes(self):
        self.blind_fill()
        for _ in range(35):
            self.t[0] += 60
            self.r.guarded(self.r.poll_fills)
        self.assertIn(self.oid, self.r.gone)
        self.p.open_orders, self.p.order = self.real
        for _ in range(3):
            self.t[0] += 2
            self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)
        self.t[0] += lr.GONE_KEEP_S
        self.r.poll_fills()
        self.assertEqual(self.r.gone, {})  # final state known: forgotten like any other

    def test_an_order_the_exchange_does_not_know_is_let_go(self):
        self.blind_fill()
        self.p.open_orders = lambda: {}
        self.p.order = lambda oid: None
        self.t[0] += lr.GONE_KEEP_S
        for _ in range(2):
            self.r.poll_fills()
            self.assertIn(self.oid, self.r.gone)
            self.t[0] += 2
        self.r.poll_fills()
        self.assertEqual(self.r.gone, {})

    def reset(self, *extra):
        with mock.patch.object(sys, "argv", ["x", "--data-dir", self.tmp.name, "--reset", *extra]), \
                mock.patch.object(lr, "load_env_files", lambda **k: None):
            lr.main()
        self.r = self.make()

    def test_dry_run_cannot_overwrite_unresolved_live_order(self):
        self.blind_fill()
        self.r.save()
        for _ in range(2):
            dry = lr.Runner(self.tmp.name, lr.KalshiDry(), lr.PmusDry(cash=50), "dry_run",
                            tl.rules(), clock=lambda: self.t[0], games=self.g)
            self.assertFalse(dry.gone)
            dry.save()
        self.p.open_orders, self.p.order = self.real
        self.r = self.make()
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)

    def test_reset_still_hedges_it(self):
        self.blind_fill()
        self.reset()
        self.assertIsNone(self.r.killed)
        self.p.open_orders, self.p.order = self.real
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)
        self.t[0] += 5
        self.r = self.make()
        self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)  # and only once

    def test_reset_keeps_the_position_record_unless_told(self):
        self.r.sync()
        self.p.fill(next(iter(self.r.resting)), 9)
        self.r.poll_fills()
        book, touched = dict(self.r.book), set(self.r.touched)
        self.assertEqual(len(book), 2)
        self.r.lost()
        lost = self.r.lost_until
        self.reset()
        self.assertEqual((self.r.book, self.r.touched, self.r.lost_until), (book, touched, lost))
        with self.assertRaises(SystemExit):
            self.reset("--accept-positions")  # outstanding cancellation
        self.r.cancel_everything("checked", force=True)
        self.reset("--accept-positions")
        self.assertEqual((self.r.book, self.r.touched), ({}, set()))
        self.assertTrue(self.r.gone)  # what may still fill is never dropped

    def test_manual_reset_refuses_unread_order_pending_hedge_and_uncertainty(self):
        self.blind_fill()
        state = self.r.state_file
        original = json.loads(state.read_text())
        for changes in ({}, {"orders": {}, "pending": [{"left": 9}]},
                        {"orders": {}, "unsure": {"test": self.t[0]}}):
            raw = json.dumps(dict(original, **changes))
            state.write_text(raw)
            with self.assertRaises(SystemExit):
                self.reset("--accept-positions")
            self.assertEqual(state.read_text(), raw)
            self.assertFalse(self.k.hedges)

    def test_simulation_kill_never_replaces_live_stop_state(self):
        for killed in (None, {"reason": "live stop"}):
            for reset in (False, True):
                with self.subTest(killed=killed, reset=reset):
                    self.r.state_file.write_text(json.dumps(dict(mode="live", killed=killed, off_killed=["live"])))
                    dry = lr.Runner(self.tmp.name, lr.KalshiDry(), lr.PmusDry(cash=50), "dry_run",
                                    tl.rules(), clock=lambda: self.t[0], games=self.g)
                    self.assertFalse(dry.killed or dry.off_killed)
                    dry.off_killed.add("dry")
                    dry.kill("simulation")
                    if reset:
                        self.reset()
                    else:
                        self.r = self.make()
                    self.assertEqual(self.r.killed, None if reset else killed)
                    self.assertEqual(self.r.off_killed, {"live"})

    def test_simulation_only_reset_keeps_its_stop_history_out_of_live(self):
        self.r.state_file.write_text(json.dumps(dict(mode="dry_run", off_killed=["demo"])))
        self.reset()
        self.assertFalse(self.r.off_killed)

    def test_sparse_live_snapshot_never_inherits_simulation_fields(self):
        state = Path(self.tmp.name) / "live_state.json"
        for reset in (False, True):
            with self.subTest(reset=reset):
                state.write_text(json.dumps(dict(mode="live", book={"kalshi|KX": 5}, touched=["KX"])))
                dry = lr.Runner(self.tmp.name, lr.KalshiDry(), lr.PmusDry(cash=50), "dry_run",
                                tl.rules(), clock=lambda: self.t[0], games=self.g)
                dry.peak, dry.lost_until = 999, self.t[0] + 500
                dry.unsure, dry.seen_fills = {"dry": dry.lost_until}, {"dry"}
                dry.settled = {"dry": 1}
                dry.resting = {"fake": {"placed": self.t[0], "rest": "polymarket_us"}}
                dry.save()
                if reset:
                    self.reset()
                else:
                    self.r = self.make()
                self.assertEqual(self.r.book, {("kalshi", "KX"): 5})
                self.assertEqual((self.r.peak, self.r.lost_until, self.r.unsure, self.r.seen_fills,
                                  self.r.settled, self.r.gone), (None, 0, {}, set(), {}, {}))

    def test_urgent_not_found_stays_queued_when_listing_fails(self):
        self.blind_fill()
        self.r.unread = [self.oid]
        self.t[0] += rv.UNREAD_S + 1
        self.p.order = lambda oid: None
        self.p.open_orders = mock.Mock(side_effect=lr.Busy("HTTP 429"))
        self.r.poll_fills()
        self.assertIn(self.oid, self.r.unread)

    def test_edge_boundary_tolerates_roundoff_only(self):
        self.assertTrue(self.r.valid_edge(1 - 0.35 - 0.50))
        self.assertFalse(self.r.valid_edge(0.150001))

    def test_damaged_state_is_kept_aside(self):
        p = Path(self.tmp.name)
        (p / "live_state.json").write_text('{"mode": "li')
        self.reset()
        self.assertEqual((p / "live_state.damaged.json").read_text(), '{"mode": "li')

        (p / "live_state.json").write_text("second")
        self.reset()
        self.assertEqual({f.read_text() for f in p.glob("live_state.damaged*.json")}, {'{"mode": "li', "second"})

    def test_mismatch_is_reported_when_already_killed(self):
        self.r.sync()
        self.r.kill("first reason")
        self.p.positions, self.k.positions = lambda: {self.plans[0]["rest_id"]: 9.0}, lambda: {}
        for _ in range(5):
            self.r.reconcile()
        why = lr.json.loads((Path(self.tmp.name) / "live_state.json").read_text())["killed"]["reason"]
        self.assertTrue(why.startswith("first reason"))
        self.assertEqual(why.count("positions differ"), 1)
        self.assertIn("venue 9 vs ours 0", why)

    def test_known_fills_are_hedged_while_the_resting_exchange_is_down(self):
        self.r.sync()
        self.k.ratio = 0.0
        self.p.fill(next(iter(self.r.resting)), 9)
        self.r.poll_fills()
        self.k.ratio, n = 1.0, len(self.k.hedges)
        self.r.new_fills = mock.Mock(side_effect=lr.ApiError("down"))
        self.t[0] += 1
        with self.assertRaises(lr.ApiError):
            self.r.poll_fills()
        self.assertEqual((len(self.k.hedges), self.r.pending), (n + 1, []))


class KalshiLate(tl.Base):
    def test_old_fill_is_booked_before_old_orders_are_forgotten(self):
        self.r.sync()
        oid = next(iter(self.r.resting))
        self.fill(oid, 10)
        self.r.drop(oid)
        self.t[0] += lr.GONE_KEEP_S + 60  # no answer from Kalshi all this time
        self.r.poll_fills()
        self.assertEqual(len(self.p.calls), 1)
        self.assertEqual(self.r.gone, {})


if __name__ == "__main__":
    unittest.main()
