"""The live dashboard's numbers: only real orders count, retries don't double count, leftovers count as lost."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import dashboard_export as de  # noqa: E402
import live_export as le  # noqa: E402

de._EVENTS["KXNBASPREAD-X"] = ("A vs B", "A|B")  # no network for names
TK = "KXNBASPREAD-X-A5"


def fill(**kw):
    return dict(dict(mode="live", fill_id="f1", kalshi_order_id="o1", fill_ts="2026-12-18T01:00:00.5Z", ticker=TK, raw_side="no",
                     fill_px="0.80", fill_qty="10", kalshi_fee="0.1", hedge_market="s", hedge_side="no", hedged_qty="10",
                     hedge_avg_px="0.15", pmus_fee="0.05", seconds_to_hedge="2", event_time="", unhedged_qty="0"), **kw)


def order(action, ts, oid="o1", ok="1", detail=""):
    return dict(action=action, ts=ts, order_id=oid, ok=ok, detail=detail, market=TK, side="no", price="0.80", qty="10")


class LiveExport(unittest.TestCase):
    def test_dry_run_rows_are_ignored(self):
        self.assertEqual([r["x"] for r in le.live_rows("mode,x\ndry_run,1\nlive,2\n")], ["2"])

    def test_never_exports_results_that_hide_a_loss(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            for status, log in (({"results_error": "the fill log is damaged"}, ""), ({}, "mode,fill_id\nliv,a\n")):
                (Path(d) / "live_status.json").write_text(json.dumps(dict(status, at="2026-12-18T01:00:00Z", mode="live")))
                (Path(d) / "live_fills.csv").write_text(log)
                argv, sys.argv = sys.argv, ["x", "--data", d, "--hedger", d, "--out", d + "/out"]
                try:
                    with self.assertRaises((SystemExit, ValueError)) as e:
                        le.main()
                    self.assertRegex(str(e.exception), "can't be trusted|unreadable row")
                finally:
                    sys.argv = argv

    def test_hedged_fill(self):
        r = le.fill_table([fill()])[0]
        self.assertEqual((r["status"], r["locked"], r["counted_as"]), ("Hedged", 0.35, 0.35))

    def test_retry_adds_up_and_charges_the_kalshi_fee_once(self):
        rows = le.fill_table([fill(hedged_qty="0", hedge_avg_px="", pmus_fee="0"), fill(hedged_qty="4", pmus_fee="0.02")])
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["hedged"], r["unhedged"], r["status"]), (4, 6, "Partly hedged"))
        self.assertAlmostEqual(r["locked"], 0.08)  # 4 x (0.20 - 0.15) - 0.02 - 0.10
        self.assertAlmostEqual(r["counted_as"], 0.08 - 4.80)

    def test_order_states(self):
        rows = [order("place", "2026-12-18T01:00:00Z", "a"), order("cancel", "2026-12-18T01:02:00Z", "a", detail="hedge moved"),
                order("place", "2026-12-18T01:05:00Z", "b"), order("cancel_all", "2026-12-18T01:06:00Z", ""),
                order("place", "2026-12-18T01:07:00Z", "c"), order("place", "2026-12-18T01:20:00Z", "d"),
                order("place", "2026-12-18T01:21:00Z", "", ok="0", detail="no cash")]
        fills = [dict(order_id="d", filled=3)]
        got = {r["order_id"][:1]: r["state"] for r in le.order_table(rows, fills, "2026-12-18T01:25:00Z")}
        self.assertEqual(got, {"a": "Cancelled", "b": "Cancelled", "c": "Expired", "d": "Resting, part filled", "n": "Refused"})

    def test_markets_read_like_the_kalshi_app(self):
        for ticker, want in (("KXNCAAWBSPREAD-26DEC17JACUGA-UGA43", "UGA wins by over 42.5 (women's college basketball)"),
                             ("KXNBATOTAL-26DEC11SASBOS-206", "Total over 205.5 (NBA)"),
                             ("KXNHLPTS-26DEC10BOSTB-TBBPOINT21-1", "B. Point 1+ points (NHL)")):
            de._EVENTS[ticker.rsplit("-", 2 if "PTS" in ticker else 1)[0]] = ("A vs B", "A|B")
            self.assertEqual(le.describe(ticker)[1], want)


if __name__ == "__main__":
    unittest.main()
