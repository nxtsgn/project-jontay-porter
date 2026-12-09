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
