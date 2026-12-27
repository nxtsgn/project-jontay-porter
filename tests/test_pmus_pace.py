"""The practice programs' slow lane to Polymarket US. No network."""
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import gap_scanner  # noqa: E402
import pmus_pace  # noqa: E402

PM, KA = "https://gateway.polymarket.us/v1/markets/x/book", "https://api.elections.kalshi.com/trade-api/v2/markets"


class Pace(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        clock = mock.Mock(monotonic=lambda: self.now[0], sleep=lambda s: self.now.__setitem__(0, self.now[0] + s))
        for p in (mock.patch.object(pmus_pace, "time", clock), mock.patch.object(pmus_pace, "_next", 0.0), mock.patch.object(pmus_pace, "_on", True)):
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
