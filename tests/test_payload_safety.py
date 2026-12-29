"""Incomplete exchange responses must not create a second hedge or erase an unseen fill."""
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
            self.assertEqual(buy.call_args.args[-1], saved_id)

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
