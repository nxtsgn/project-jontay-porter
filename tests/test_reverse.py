import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from reverse_sim import matches  # noqa: E402


class ReverseFillRule(unittest.TestCase):
    def test_yes_bid_fills_on_taker_sell_at_or_below(self):
        o = dict(rest_raw_side="yes", rest_px=0.40)
        self.assertTrue(matches(o, dict(taker_side="ORDER_SIDE_SELL", px=0.40)))
        self.assertTrue(matches(o, dict(taker_side="ORDER_SIDE_SELL", px=0.35)))
        self.assertFalse(matches(o, dict(taker_side="ORDER_SIDE_SELL", px=0.41)))
        self.assertFalse(matches(o, dict(taker_side="ORDER_SIDE_BUY", px=0.30)))

    def test_no_bid_is_a_yes_offer(self):
        o = dict(rest_raw_side="no", rest_px=0.40)  # = YES offer at 0.60
        self.assertTrue(matches(o, dict(taker_side="ORDER_SIDE_BUY", px=0.60)))
        self.assertFalse(matches(o, dict(taker_side="ORDER_SIDE_BUY", px=0.59)))
        self.assertFalse(matches(o, dict(taker_side="ORDER_SIDE_SELL", px=0.90)))


if __name__ == "__main__":
    unittest.main()


class DustBatching(unittest.TestCase):
    def setUp(self):
        import tempfile
        from reverse_sim import Watcher
        self.w = Watcher(tempfile.mkdtemp())
        self.hedged = []
        self.w.record = lambda o, tr, qty: self.hedged.append((tr["id"], round(qty, 2)))
        self.w.orders = {"k": dict(rest_id="m", rest_raw_side="yes", rest_px=0.40, live_from=0, until=4e9,
                                   order_qty=10.0, filled=0.0)}

    def trade(self, i, qty):
        self.w.on_trade(dict(id=i, slug="m", px=0.40, qty=qty, taker_side="ORDER_SIDE_SELL", ts="2026-12-10T00:00:00Z"))

    def test_small_fills_wait_until_one_contract(self):
        for i in range(5):
            self.trade(f"t{i}", 0.3)  # 0.3, 0.6, 0.9 wait; 1.2 hedges; then 0.3 waits
        self.assertEqual(self.hedged, [("t0", 1.2)])
        self.w.orders["k"]["until"] = 1
        self.w.flush(2)  # order ended: the leftover is hedged
        self.assertEqual(self.hedged, [("t0", 1.2), ("t4", 0.3)])

    def test_big_fill_hedges_at_once(self):
        self.trade("a", 3)
        self.assertEqual(self.hedged, [("a", 3.0)])
