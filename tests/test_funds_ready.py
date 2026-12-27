"""The one email that says the agreed test for adding money has passed. No network."""
import csv
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import funds_ready as fr  # noqa: E402
import live_runner as lr  # noqa: E402
import stop_alert as sa  # noqa: E402
from test_stop_alert import Github  # noqa: E402

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def fill(i, qty=5.0, hedged=None, locked_px=0.55, ticker=None):
    h = qty if hedged is None else hedged
    return dict(mode="live", hedge_key="R", kalshi_order_id=f"p{i}", fill_id=f"f{i}", fill_ts=f"2026-12-28T0{i % 10}:00:00Z", seen_ts="", hedged_ts="",
                seconds_to_hedge=0.4, ticker=ticker or f"asc-nba-a{i}-b-2026-12-28-pos-3pt5", raw_side="yes", fill_px=0.4, fill_qty=qty, kalshi_fee=0.02,
                hedge_market=f"KX-{i}", hedge_side="no", hedge_limit=0.58, hedged_qty=h, hedge_avg_px=locked_px if h else "", pmus_fee=0.0,
                unhedged_qty=qty - h, locked_pnl=0, status="hedged", event_time="2026-12-28T12:00:00Z")


class Funds(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.d = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def put(self, fills, skips=6, ts="2026-12-29T12:00:00Z"):
        (self.d / "live_state.json").write_text("{}")
        with (self.d / "live_fills.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, lr.FILL_FIELDS); w.writeheader(); w.writerows(fills)  # noqa: E702
        with (self.d / "live_orders.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, lr.ORDER_FIELDS); w.writeheader()  # noqa: E702
            w.writerows(dict(ts=ts, mode="live", action="skip", venue="polymarket_us", market=f"m{i}",
                             detail="Kalshi cash on exchange 0 $5.00 < $9.00 needed + $1.00 reserve") for i in range(skips))

    def ready(self):
        return fr.check(self.d, NOW)["ready"]

    def test_all_three_needed(self):
        ten = [fill(i) for i in range(10)]
        self.put(ten)
        self.assertTrue(self.ready())
        for fills, kw in ((ten[:9], {}), (ten[:9] + [fill(9, qty=0.5)], {}), (ten[:9] + [fill(9, hedged=2.0)], {}),
                          ([fill(i, locked_px=0.60) for i in range(10)], {}), (ten, dict(skips=4)), (ten, dict(ts="2026-12-28T12:00:00Z")),
                          (ten[:9] + [fill(9, ticker="KXTEST-1")], {})):
            self.put(fills, **kw)
            self.assertFalse(self.ready())

    def test_said_once(self):
        self.put([fill(i) for i in range(10)])
        first = fr.latched(self.d, NOW)
        self.put([])
        self.assertEqual(fr.latched(self.d, NOW), first)
        g = Github()
        for _ in range(3):
            sa.tell_funds(first, list(g.issues.values()), g, "me")
            sa.act(None, g.open(), g, "me")  # a healthy bot must not close it as if a problem were over
            for i in g.issues.values():
                i["state"] = "closed"  # nor does closing it bring it back
        self.assertEqual(g.emails, ["The bot has met the test for adding money"])
        self.assertIn("football, hockey and soccer: 6 markets", g.issues[1]["body"])

    def test_not_a_problem(self):
        self.assertIsNone(sa.problem(dict(at="2026-12-29T23:59:00Z", mode="live", killed=None, funds=dict(at="x")), NOW))


if __name__ == "__main__":
    unittest.main()
