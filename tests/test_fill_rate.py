import sys
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import trader  # noqa: E402

NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


def out(sport, mtype, px, filled, ts="2026-12-01T00:00:00Z"):
    return dict(sport=sport, market_type=mtype, rest_px=px, rest_line="", hedge_line="", filled=filled, placed_ts=ts)


class FillRate(unittest.TestCase):
    def setUp(self):
        hist = [out("nba", "totals", 0.45, 0) for _ in range(5000)]
        hist += [out("nba", "points", 0.30, 1 if i < 20 else 0) for i in range(2000)]
        hist += [out("nba", "points", 0.30, 1, ts="2026-12-10T06:00:00Z") for _ in range(500)]  # too recent: ignored
        self.rates = trader.fill_rates(hist, NOW)

    def test_recent_outcomes_ignored(self):
        self.assertEqual(self.rates[trader.fill_group(out("nba", "points", 0.30, 0))], [2000, 20])

    def test_never_filling_kind_ranks_below_filling_one(self):
        rules = {"learning": {"enabled": False, "fill_rate_tilt": True}}
        total = dict(out("nba", "totals", 0.45, 0), edge_at_plan=0.06)
        prop = dict(out("nba", "points", 0.30, 0), edge_at_plan=0.04)
        self.assertEqual(trader.ranked(rules, [total, prop], None, Counter(), self.rates)[0], prop)
        # switched off, or for instant hedges (no rates): edge order as before
        self.assertEqual(trader.ranked(dict(learning={"enabled": False}), [total, prop], None, Counter(), self.rates)[0], total)
        self.assertEqual(trader.ranked(rules, [total, prop], None, Counter())[0], total)

    def test_unknown_kind_gets_prior(self):
        self.assertAlmostEqual(trader.fill_chance(self.rates, out("nhl", "totals", 0.5, 0)), trader.FILL_RATE_PRIOR)


if __name__ == "__main__":
    unittest.main()
