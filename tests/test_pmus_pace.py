"""The practice programs' slow lane to Polymarket US. No network."""
import io
import json
import sys
import tempfile
import threading
import time as real_time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import find_arbs  # noqa: E402
import gap_scanner  # noqa: E402
import hedger  # noqa: E402
import maker_sim  # noqa: E402
import pmus_pace  # noqa: E402

PM, KA = "https://gateway.polymarket.us/v1/markets/x/book", "https://api.elections.kalshi.com/trade-api/v2/markets"


class Pace(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        clock = mock.Mock(monotonic=lambda: self.now[0], sleep=lambda s: self.now.__setitem__(0, self.now[0] + s))
        for p in (mock.patch.object(pmus_pace, "time", clock), mock.patch.object(pmus_pace, "_next", 0.0),
                  mock.patch.object(pmus_pace, "_hold_until", 0.0), mock.patch.object(pmus_pace, "_on", True)):
            p.start()
            self.addCleanup(p.stop)

    def test_spacing_and_waiting_after_a_refusal(self):
        for _ in range(11):
            pmus_pace.pace(PM)
        self.assertAlmostEqual(self.now[0], 100 + 10 * pmus_pace.PACE_S)
        pmus_pace.pace(KA)
        t = self.now[0]
        pmus_pace.refused(KA, urllib.error.HTTPError(KA, 429, "", {}, None))
        pmus_pace.refused(PM, TimeoutError())
        pmus_pace.pace(PM)
        self.assertLess(self.now[0] - t, 1)
        pmus_pace.refused(PM, urllib.error.HTTPError(PM, 429, "", {}, None))
        t = self.now[0]
        pmus_pace.pace(PM)
        self.assertAlmostEqual(self.now[0] - t, pmus_pace.HOLD_S)

    def test_normal_pacing_backlog_is_not_holding(self):
        pmus_pace._next = self.now[0] + 5 * pmus_pace.PACE_S + 1.0
        self.assertFalse(pmus_pace.holding())

    def test_lock_not_held_while_sleeping_and_429_prevents_dispatch(self):
        pmus_pace.pace(PM)  # takes slot 100.0, sets _next = 100.2
        sleeps = []

        def fake_sleep(s):
            # Lock must not be held while sleeping so refused() can run immediately.
            acquired = pmus_pace._lock.acquire(blocking=False)
            self.assertTrue(acquired, "_lock was held during time.sleep")
            pmus_pace._lock.release()
            sleeps.append(s)
            if len(sleeps) == 1:
                pmus_pace.refused(PM, urllib.error.HTTPError(PM, 429, "", {}, None))
            self.now[0] += s

        with mock.patch.object(pmus_pace.time, "sleep", fake_sleep):
            self.assertTrue(pmus_pace.pace(PM))
        self.assertAlmostEqual(sleeps[0], pmus_pace.PACE_S)
        self.assertGreaterEqual(self.now[0], 100.0 + pmus_pace.HOLD_S)

    def test_queued_optional_skips_during_hold_instead_of_blocking(self):
        pmus_pace.pace(PM)  # takes slot 100.0, sets _next = 100.2
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            pmus_pace.refused(PM, urllib.error.HTTPError(PM, 429, "", {}, None))
            self.now[0] += s

        with mock.patch.object(pmus_pace.time, "sleep", fake_sleep):
            self.assertFalse(pmus_pace.pace(PM, skip_if_holding=True))
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], pmus_pace.PACE_S)
        self.assertLess(self.now[0] - 100.0, 1.0)  # skipped instead of waiting HOLD_S

    def test_real_threads_429_during_sleep_and_optional_skip(self):
        with mock.patch.object(pmus_pace, "time", real_time), \
             mock.patch.object(pmus_pace, "PACE_S", 0.08), \
             mock.patch.object(pmus_pace, "HOLD_S", 0.35), \
             mock.patch.object(pmus_pace, "_next", 0.0), \
             mock.patch.object(pmus_pace, "_hold_until", 0.0):
            self.assertTrue(pmus_pace.pace(PM))  # reserves slot 0
            results = {}
            refused_at = []

            def required_worker():
                results["req_ok"] = pmus_pace.pace(PM)
                results["req_end"] = real_time.monotonic()

            def optional_worker():
                results["opt_ok"] = pmus_pace.pace(PM, skip_if_holding=True)
                results["opt_end"] = real_time.monotonic()

            def required_worker_2():
                results["req2_ok"] = pmus_pace.pace(PM)
                results["req2_end"] = real_time.monotonic()

            t_req = threading.Thread(target=required_worker)
            t_req2 = threading.Thread(target=required_worker_2)
            t_opt = threading.Thread(target=optional_worker)
            t_req.start()
            t_req2.start()
            t_opt.start()
            real_time.sleep(0.02)
            # Must not block on _lock while workers are sleeping.
            t0 = real_time.monotonic()
            pmus_pace.refused(PM, urllib.error.HTTPError(PM, 429, "", {}, None))
            refused_at.append(real_time.monotonic())
            self.assertLess(refused_at[0] - t0, 0.05)

            t_req.join(timeout=2)
            t_req2.join(timeout=2)
            t_opt.join(timeout=2)

            self.assertTrue(results["req_ok"])
            self.assertTrue(results["req2_ok"])
            self.assertFalse(results["opt_ok"])
            # Optional skipped promptly without waiting HOLD_S.
            self.assertLess(results["opt_end"] - refused_at[0], 0.3)
            # Required workers did not dispatch until hold expired and remained spaced.
            self.assertGreaterEqual(results["req_end"], refused_at[0] + 0.33)
            self.assertGreaterEqual(results["req2_end"], refused_at[0] + 0.33)
            self.assertGreaterEqual(abs(results["req2_end"] - results["req_end"]), 0.06)

    def test_through_the_real_readers(self):
        """maker_sim.get, find_arbs._get and gap_scanner._get with only the network faked."""
        calls = []

        def urlopen(req, timeout=0):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 429, "", {}, None)
        o = dict(hedge_id="x", hedge_norm_side="yes")
        with mock.patch("urllib.request.urlopen", urlopen), mock.patch("sys.stderr"):
            self.assertEqual(hedger.quick_levels(o), [])
            self.assertTrue(pmus_pace.holding())
            self.assertEqual((hedger.quick_levels(o), gap_scanner._get(PM), find_arbs._get(PM)), ([], None, None))
            self.assertEqual(len(calls), 1)  # nothing more was sent
            self.now[0] += pmus_pace.HOLD_S
            self.assertFalse(pmus_pace.holding())
            find_arbs._get(PM)
            self.now[0] += pmus_pace.HOLD_S
            gap_scanner._get(PM)
        self.assertEqual(len(calls), 3)

    def test_queued_readers_skip_when_429_fires_during_sleep(self):
        calls = []
        o = dict(hedge_id="x", hedge_norm_side="yes")

        def urlopen(req, timeout=0):
            calls.append(req.full_url)
            return io.StringIO("{}")

        for fn, expected in ((lambda: hedger.quick_levels(o), []),
                             (lambda: gap_scanner._get(PM), None),
                             (lambda: find_arbs._get(PM), None),
                             (lambda: maker_sim.get(PM, {}, tries=4, skip_if_holding=True), None)):
            pmus_pace._next = self.now[0] + pmus_pace.PACE_S
            pmus_pace._hold_until = 0.0
            t0 = self.now[0]

            def fire_429_during_sleep(s):
                pmus_pace.refused(PM, urllib.error.HTTPError(PM, 429, "", {}, None))
                self.now[0] += s

            with mock.patch.object(pmus_pace.time, "sleep", fire_429_during_sleep), \
                 mock.patch("urllib.request.urlopen", urlopen), mock.patch("sys.stderr"):
                self.assertEqual(fn(), expected)
            self.assertLess(self.now[0] - t0, 1.0)
        self.assertEqual(calls, [])

    def test_a_refused_scan_closes_no_gap(self):
        g = gap_scanner.GapScanner("/nonexistent")
        g.watch, g.open = [dict(a_id="a", b_id="b")], {"a|b": {}}
        g.quotes = lambda: pmus_pace.refused(PM, urllib.error.HTTPError(PM, 429, "", {}, None))
        g.poll()
        self.assertEqual(g.open, {"a|b": {}})

    def test_depth_errors_do_not_record_fake_zero_gaps(self):
        # find_arbs.depth returns None on unread books, 0.0 on valid empty books.
        with mock.patch.object(find_arbs, "_get", return_value=None):
            self.assertIsNone(find_arbs.depth("kalshi", "K", True, 0, 0.4))
            self.assertIsNone(find_arbs.depth("polymarket_us", "P", False, 0, 0.5))
        with mock.patch.object(find_arbs, "_get", return_value={"orderbook_fp": {"no_dollars": []}}):
            self.assertEqual(find_arbs.depth("kalshi", "K", True, 0, 0.4), 0.0)
        with mock.patch.object(find_arbs, "_get", return_value={"marketData": {"offers": []}}):
            self.assertEqual(find_arbs.depth("polymarket_us", "P", True, 0, 0.4), 0.0)

        # size_up leaves contracts/fees/net_total as None when either depth is None.
        opp = dict(a_venue="kalshi", a_id="K", a_flipped=0, a_price=0.4, a_fee_coef=0.07,
                   b_venue="polymarket_us", b_id="P", b_flipped=0, b_price=0.5, b_fee_coef=0.0695,
                   cost=0.9, contracts=10, fees=0.5, net_per_contract=0.05, net_total=0.5)
        with mock.patch.object(find_arbs, "depth", side_effect=[10.0, None]):
            sized = find_arbs.size_up(dict(opp), 50.0)
        self.assertEqual((sized["a_depth"], sized["b_depth"]), (10.0, None))
        self.assertIsNone(sized["contracts"])
        self.assertIsNone(sized["net_total"])

        # detect_and_log writes neither taker_candidates.csv nor opportunities.csv on depth errors.
        with tempfile.TemporaryDirectory() as td:
            cands, opps = Path(td) / "cands.csv", Path(td) / "opps.csv"
            with mock.patch.object(find_arbs, "CANDS", cands), \
                 mock.patch.object(find_arbs, "hedges", return_value=[dict(opp)]), \
                 mock.patch.object(find_arbs, "depth", return_value=None):
                res = find_arbs.detect_and_log([], "2026-12-29T00:00:00Z", fetch_depth=True, log=opps)
            self.assertEqual(res, [])
            self.assertFalse(cands.exists())
            self.assertFalse(opps.exists())

        # GapScanner.poll does not open a fake zero-contract gap on depth error or 429 hold.
        row = dict(sport="nba", market_type="spread", player="", teams="aa|bb", event_time="2099-01-01T00:00:00Z",
                   a_venue="kalshi", a_id="a", a_flipped=0, a_fee_coef=0.0,
                   b_venue="polymarket_us", b_id="b", b_flipped=0, b_fee_coef=0.0)
        with tempfile.TemporaryDirectory() as td:
            g = gap_scanner.GapScanner(td)
            g.watch = [row]
            g.quotes = lambda: {"a": (0.4, 0.7), "b": (0.7, 0.5)}
            with mock.patch.object(gap_scanner, "depth", side_effect=[10.0, None]):
                g.poll()
            self.assertEqual(g.open, {})
            self.assertFalse(g.log.exists())

            # Control: real depth opens the gap normally.
            with mock.patch.object(gap_scanner, "depth", side_effect=[10.0, 12.0]):
                g.poll()
            self.assertIn("a|b", g.open)
            self.assertEqual(g.open["a|b"]["contracts"], 10)

    def test_depth_429_does_not_close_other_open_gap_on_missing_quote(self):
        row1 = dict(sport="nba", market_type="spread", player="", teams="aa|bb", event_time="2099-01-01T00:00:00Z",
                    a_venue="kalshi", a_id="a1", a_flipped=0, a_fee_coef=0.0,
                    b_venue="polymarket_us", b_id="b1", b_flipped=0, b_fee_coef=0.0)
        row2 = dict(sport="nba", market_type="spread", player="", teams="cc|dd", event_time="2099-01-01T00:00:00Z",
                    a_venue="kalshi", a_id="a2", a_flipped=0, a_fee_coef=0.0,
                    b_venue="polymarket_us", b_id="b2", b_flipped=0, b_fee_coef=0.0)
        with tempfile.TemporaryDirectory() as td:
            g = gap_scanner.GapScanner(td)
            g.watch = [row1, row2]
            g.open = {"a2|b2": dict(row2, open_t=gap_scanner.now_utc(), last_t=gap_scanner.now_utc(), cycles=1,
                                    a_price_open=0.4, b_price_open=0.5, net_open=0.1, net_best=0.1,
                                    depth_a=5.0, depth_b=5.0, contracts=5, plausible=1)}
            g.quotes = lambda: {"a1": (0.4, 0.7), "b1": (0.7, 0.5)}  # a2/b2 missing

            def depth_hits_429(*args):
                pmus_pace.refused(PM, urllib.error.HTTPError(PM, 429, "", {}, None))
                return None

            with mock.patch.object(gap_scanner, "depth", side_effect=depth_hits_429):
                g.poll()
            self.assertNotIn("a1|b1", g.open)
            self.assertIn("a2|b2", g.open)

    def test_off_elsewhere(self):
        pmus_pace._on = False
        for _ in range(50):
            pmus_pace.pace(PM)
        self.assertEqual(self.now[0], 100.0)

    def test_scanner_reads_few_markets(self):
        g = gap_scanner.GapScanner("/nonexistent")
        g.sync(lambda _: [dict(a_id=f"a{i}", b_id=f"b{i}", event_time="2099-01-01T00:00:00Z") for i in range(40)])
        self.assertEqual([r["a_id"] for r in g.watch], [f"a{i}" for i in range(gap_scanner.SERVER_N)])


if __name__ == "__main__":
    unittest.main()
