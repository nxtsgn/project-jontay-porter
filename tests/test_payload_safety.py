"""Incomplete exchange responses must not create a second hedge or erase an unseen fill."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_live_reverse as tr  # noqa: E402

rv, lr = tr.rv, tr.lr


class PayloadSafety(tr.Base):
    def setUp(self):
        super().setUp()
        self.r.sync()

    def test_unknown_fill_count_waits_for_confirmed_lookup_even_across_restart(self):
        self.p.fill("p1", 5)
        sent = []
        lookup = []

        def signed(venue, method, base, path, query=None, body=None, **kwargs):
            if method == "POST":
                sent.append(body["client_order_id"])
                return 201, {"order_id": "accepted"}
            if path.endswith("/fills"):
                return 200, {"fills": [{"count_fp": "5", "no_price_dollars": "0.55"}]}
            return 200, {"orders": lookup}

        self.r.k = rv.KalshiHedge()
        with mock.patch.object(rv, "signed", signed):
            self.r.poll_fills()
            self.assertTrue(self.r.pending[0]["accepted"])
            self.r = self.make()
            self.r.k = rv.KalshiHedge()
            self.t[0] += 3
            self.r.hedge_pending()  # still absent from lookup
            lookup.append(dict(order_id="accepted", client_order_id=sent[0], status="executed"))
            self.r.hedge_pending()  # listed, but the fill count is missing
            self.assertEqual(self.r.pending[0]["sent_id"], sent[0])
            lookup[0]["fill_count_fp"] = "5"
            self.r.hedge_pending()
        self.assertEqual((len(sent), self.r.pending), (1, []))
        self.assertEqual(float(self.rows("live_fills.csv")[-1]["hedged_qty"]), 5)

    def test_ambiguous_network_retry_reuses_client_id(self):
        self.p.fill("p1", 5)
        self.k.lose_reply = True
        self.r.poll_fills()
        client_id = self.r.pending[0]["sent_id"]
        self.k.known.clear()
        self.t[0] += 3
        self.r.hedge_pending()
        self.assertEqual(list(self.k.known), [client_id])

    def test_invalid_final_reply_keeps_partial_until_readable(self):
        self.p.fill("p1", 0.4)
        self.r.poll_fills()
        self.p.o["p1"] = dict(id="p1", state="ORDER_STATE_FILLED")
        self.r.poll_fills()
        self.assertEqual(self.r.resting["p1"]["waiting"], 0.4)
        self.assertFalse(self.k.hedges)
        self.p.o["p1"].update(state="ORDER_STATE_CANCELED", cumQuantity=0.4)
        self.r.poll_fills()
        self.assertEqual([leg[3] for leg in self.k.hedges], [0.4])

    def test_malformed_open_row_does_not_hide_other_fill(self):
        self.plans = [tr.plan(), tr.plan(1)]
        self.r.sync()
        self.p.o["p1"].pop("cumQuantity")
        self.p.fill("p2", 4)
        self.r.poll_fills()
        self.assertEqual([leg[3] for leg in self.k.hedges], [4])
        self.assertEqual(self.r.resting["p1"]["read_errors"], 1)

    def test_busy_does_not_clear_previous_errors(self):
        self.r.errors["polymarket_us"] = 2
        order = self.r.resting["p1"]
        order["read_errors"] = 2
        self.p.order = mock.Mock(side_effect=lr.ApiError("HTTP 429"))
        self.assertEqual(self.r.read_tracked("p1", order), "busy")
        self.assertEqual((order["read_errors"], self.r.errors["polymarket_us"]), (2, 2))

    def test_invalid_or_regressing_cumulative_quantity_is_not_a_fill(self):
        o = self.r.resting["p1"]
        o.update(filled=1, waiting=0.4)
        for v in (None, "", "NaN", "inf", True, -1, 1, 10):
            with self.subTest(value=v), self.assertRaises(lr.ApiError):
                rv.validate_order(dict(state="ORDER_STATE_CANCELED", cumQuantity=v), o)
        with self.assertRaises(lr.ApiError):
            rv.validate_order(dict(cumQuantity=2), o)



    def test_slow_list_is_not_repeated_between_simultaneous_fills(self):
        self.plans = [tr.plan(i) for i in range(5)]
        self.r.sync()
        for oid in list(self.r.resting):
            self.p.fill(oid, 9)
        original = self.p.open_orders
        def slow():
            self.t[0] += 3.9
            return original()
        self.p.open_orders = mock.Mock(side_effect=slow)
        for _ in range(5):
            self.r.bell.clear()
            self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 5)
        self.assertEqual(self.p.open_orders.call_count, 1)

    def test_slow_open_list_does_not_starve_ended_order_read(self):
        self.p.fill("p1", 9)
        original = self.p.open_orders
        def slow():
            self.t[0] += 3.9
            return original()
        self.p.open_orders = slow
        self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [9])

    def test_disk_full_blocks_entries_but_never_a_hedge(self):
        self.p.fill("p1", 9)
        with mock.patch.object(lr, "write_whole", side_effect=OSError("disk full")):
            self.r.poll_fills()
            self.assertIn("disk full", self.r.blocked())
            self.assertEqual(len(self.k.hedges), 1)
            saved_id = next(iter(self.k.known))
        self.r = self.make()
        with mock.patch.object(self.k, "buy_ioc", wraps=self.k.buy_ioc) as buy:
            self.r.poll_fills()
            buy.assert_not_called()
            self.assertEqual(list(self.k.known), [saved_id])

    def test_regrouped_fills_after_disk_failure_recover_each_prior_hedge(self):
        with mock.patch.object(lr, "write_whole", side_effect=OSError("disk full")):
            self.p.fill("p1", 3)
            self.r.poll_fills()
            self.p.fill("p1", 8)
            self.r.poll_fills()
        self.r = self.make()
        self.p.cancel_all()
        for _ in range(4):
            self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [3, 5])
        self.assertFalse(self.r.pending)

    def restart_and_check_eight(self):
        self.r = self.make()
        self.p.cancel_all()
        for _ in range(12):
            self.t[0] += 1.5
            self.r.poll_fills()
        self.assertFalse(self.r.pending)
        self.assertEqual(sum(v[0] for v in self.k.known.values()), 8)

    def check_gap(self, first):
        buy = self.k.buy_ioc
        fills = iter([first, 0])

        def send(*args):
            self.k.ratio = next(fills, 1)
            if self.k.ratio is None:
                raise lr.ApiError("timeout")
            return buy(*args)

        with mock.patch.object(lr, "write_whole", side_effect=OSError("disk full")), \
                mock.patch.object(self.k, "buy_ioc", side_effect=send):
            for cum in (3, 8):
                self.p.fill("p1", cum)
                self.t[0] += 1.5
                self.r.poll_fills()
            self.assertNotIn(5, [h[3] for h in self.k.hedges])
        self.k.ratio = 1
        self.restart_and_check_eight()

    def test_zero_before_regrouped_fill(self):
        self.check_gap(0)

    def test_partial_before_regrouped_fill(self):
        self.check_gap(1 / 3)

    def test_cent_before_regrouped_fill(self):
        self.check_gap(2.99 / 3)

    def test_subcent_before_regrouped_fill(self):
        with mock.patch.object(lr, "write_whole", side_effect=OSError("disk full")):
            for cum in (3.005, 8):
                self.p.fill("p1", cum)
                self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [3])
        self.restart_and_check_eight()

    def test_timeout_before_regrouped_fill(self):
        self.check_gap(None)

    def test_refused_attempt_leaves_no_history_gap(self):
        self.p.fill("p1", 8)
        with mock.patch.object(lr, "write_whole", side_effect=OSError("disk full")):
            with mock.patch.object(self.k, "buy_ioc", return_value=(0, None, 0, "refused: transient")):
                self.r.poll_fills()
            self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)
        self.restart_and_check_eight()
        self.assertEqual(len(self.k.hedges), 1)

    def test_legacy_pending_fills_keep_distinct_attempts(self):
        self.k.ratio = 0
        for cum in (3, 8):
            self.p.fill("p1", cum)
            self.r.poll_fills()
        path = Path(self.tmp.name) / "live_state.json"
        state = json.loads(path.read_text())
        for x in state["pending"]:
            del x["fill"]["start_qty"]
            x.pop("hedge_attempt", None)
        path.write_text(json.dumps(state))
        self.k.known.clear()
        self.k.ratio = 1
        self.restart_and_check_eight()

    def test_incomplete_history_does_not_authorize_another_post(self):
        self.p.fill("p1", 8)
        self.k.lose_reply = True
        self.r.poll_fills()
        cid = next(iter(self.k.known))
        h = rv.KalshiHedge()
        self.k.find = h.find
        self.t[0] += 10
        pages = [(200, dict(orders=[], cursor="a")), (200, dict(orders=[], cursor="b")),
                 (200, dict(orders=[dict(client_order_id=cid, order_id="x", status="executed", fill_count_fp="8")]))]
        with mock.patch.object(rv, "signed", side_effect=pages), mock.patch.object(h, "price", return_value=.56):
            self.r.poll_fills()
            self.assertTrue(self.r.pending)
            self.r.poll_fills()
        self.assertEqual(len(self.k.hedges), 1)
        self.assertFalse(self.r.pending)

    def test_invalid_cursor_restarts_search_without_claiming_absence(self):
        h = rv.KalshiHedge()
        pages = [(200, dict(orders=[], cursor="a")), (200, dict(orders=[], cursor="b")),
                 (400, {}), (200, dict(orders=[], cursor="c")), (200, dict(orders=[], cursor="c"))]
        with mock.patch.object(rv, "signed", side_effect=pages) as send:
            self.assertRaises(rv.HistoryPending, h.find, "K", "yes", "cid", .5)
            self.assertRaises(lr.ApiError, h.find, "K", "yes", "cid", .5)
            self.assertRaises(lr.ApiError, h.find, "K", "yes", "cid", .5)
            self.assertNotIn("cursor", send.call_args_list[3].args[4])

    def test_fill_grows_during_crash_after_unpersisted_hedge(self):
        self.p.fill("p1", 4)
        with mock.patch.object(lr, "write_whole", side_effect=OSError("disk full")), \
                mock.patch.object(self.r, "log_order", side_effect=SystemExit):
            self.assertRaises(SystemExit, self.r.poll_fills)
        self.p.fill("p1", 9)
        self.r = self.make()
        for _ in range(3):
            self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [4, 5])

    def test_late_fill_retry_and_stop_survive_crash_before_log_flush(self):
        self.p.fill("p1", 9)
        self.k.ratio = 0
        self.r.poll_fills()
        self.t[0] += 30
        with mock.patch.object(self.r, "write_unlogged", side_effect=SystemExit):
            self.assertRaises(SystemExit, self.r.poll_fills)
        self.r = self.make()
        self.assertTrue(self.r.killed)
        self.assertTrue(self.r.pending[0]["retry"])
        self.k.ratio = 1
        self.t[0] += lr.LATE_RETRY_S
        self.r.poll_fills()
        self.assertFalse(self.r.pending)
        self.assertEqual(self.k.hedges[-1][3], 9)

    def test_bad_open_order_cannot_hide_an_ended_fill(self):
        self.plans = [tr.plan(), tr.plan(1)]
        self.r.sync()
        self.p.o["p1"].pop("cumQuantity")
        self.p.fill("p2", 9)
        self.r.poll_fills()
        self.assertEqual([leg[3] for leg in self.k.hedges], [9])

    def test_failed_urgent_retry_does_not_starve_another_ended_fill(self):
        self.plans = [tr.plan(), tr.plan(1)]
        self.r.sync()
        self.p.cancel("p1", "")
        self.r.unread = ["p1"]
        self.r.resting["p1"]["left_by_itself"] = True
        self.p.fill("p2", 9)
        real = self.p.order
        def order(oid):
            if oid == "p1":
                raise lr.ApiError("HTTP 500")
            return real(oid)
        self.p.order = order
        self.r.poll_fills()
        self.assertEqual([leg[3] for leg in self.k.hedges], [9])

    def test_lookup_checks_second_page(self):
        h = rv.KalshiHedge()
        pages = [(200, dict(orders=[], cursor="next")),
                 (200, dict(orders=[dict(order_id="id", client_order_id="cid", status="canceled", fill_count_fp="0")]))]
        with mock.patch.object(rv, "signed", side_effect=pages) as send:
            self.assertEqual(h.find("K", "yes", "cid", .5)[0], 0)
            self.assertEqual(send.call_args.args[4]["cursor"], "next")

    def test_bad_accounting_data_stops_entries_but_not_confirmed_hedge(self):
        self.p.fill("p1", 9)
        self.p.o["p1"]["avgPx"] = {"value": "bad"}
        self.r.poll_fills()
        self.assertEqual([h[3] for h in self.k.hedges], [9])
        self.assertIn("price or fee", self.r.killed["reason"])

    def test_crash_in_placement_leaves_both_markets_blocked(self):
        self.plans = [tr.plan(), tr.plan(1)]
        self.p.place = mock.Mock(side_effect=SystemExit)
        self.assertRaises(SystemExit, self.r.sync)
        recovered = self.make()
        self.assertEqual(set(recovered.unsure), {self.plans[1]["rest_id"], self.plans[1]["hedge_id"]})

    def test_failed_check_breaks_clean_streak(self):
        self.r.unsure = {"S": self.t[0] - 1}
        self.r.reconcile()
        with mock.patch.object(self.p, "open_orders", side_effect=lr.Busy("HTTP 429")):
            self.r.reconcile()
        self.r.reconcile()
        self.assertIn("S", self.r.unsure)
        self.r.reconcile()
        self.assertFalse(self.r.unsure)

    def test_invalid_id_never_releases_second_placement(self):
        self.plans = [tr.plan(), tr.plan(1)]
        self.p.place = mock.Mock(return_value=(["bad"], 9, ""))
        self.r.guarded(self.r.sync)
        self.r.guarded(self.r.sync)
        self.assertEqual(self.p.place.call_count, 1)
        self.assertEqual(self.p.cancel_alls, 1)
        self.assertIn(self.plans[1]["rest_id"], self.r.unsure)

    def test_incomplete_position_reads_never_clear_guard(self):
        self.r.unsure = {"S": self.t[0] - 1}
        for packet in ({}, {"positions": None}, {"positions": {"S": {}}},
                       {"positions": {"S": {"netPosition": "NaN"}}}, {"positions": {}, "eof": False}):
            self.p.positions = lambda: lr.PmusLive().positions(request=lambda *a, **kw: (200, packet))
            self.r.reconcile()
            self.r.reconcile()
            self.assertIn("S", self.r.unsure)

    def test_202_never_treated_as_explicit_refusal(self):
        with mock.patch.object(rv, "signed", return_value=(202, {"id": "x"})), \
                mock.patch.object(lr, "signed", return_value=(202, {"order_id": "x"})):
            self.assertRaises(lr.ApiError, rv.PmusRest().place, {"quantity": 9})
            self.assertRaises(lr.ApiError, lr.KalshiLive().place, {})
            self.assertRaises(rv.AcceptedUnknown, rv.KalshiHedge().buy_ioc, "KX", "yes", 0.5, 9, "cid")

    def test_unknown_pmus_ioc_quantity_blocks_retries(self):
        x = dict(o=dict(hedge_slug="s", hedge_raw="yes", hedge_limit=0.55), left=5)
        self.r.p = lr.PmusLive()
        self.r.resting.clear()  # isolate the hedge from emergency cancellation
        with mock.patch.object(lr, "signed", side_effect=[(200, {"id": "x"}), (200, {"order": {}})]) as send:
            with self.assertRaises((lr.ApiError, KeyError)):
                lr.Runner.buy_hedge(self.r, x)
            self.assertTrue(x["pmus_unconfirmed"])
            self.assertRaises(lr.ApiError, lr.Runner.buy_hedge, self.r, x)
            self.assertEqual(sum(c.args[1] == "POST" and c.args[3] == lr.venues.PMUS_ORDER_PATH
                                 for c in send.call_args_list), 1)


if __name__ == "__main__":
    unittest.main()
