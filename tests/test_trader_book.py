"""Once the rules say live, practice-only taker trades must not use up the real resting orders' caps or money. No network."""
import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import trader  # noqa: E402

TS = "2026-12-18T07:00:00Z"
GAME = dict(sport="nba", game_date="2026-12-18", teams="lal|min", event_time="2026-12-18T20:00:00Z")


def ledger_row(i):
    return dict(ts_utc="2026-12-18T06:35:57Z", hedge_key=f"T|KXA-{i}|KXB-{i}", market_type="margin", player="",
                a_venue="kalshi", a_id=f"KXNBASPREAD-26DEC18LALMIN-LAL{i}", a_flipped=1, a_price=0.64,
                b_venue="kalshi", b_id=f"KXNBAGAME-26DEC18LALMIN-MIN{i}", b_flipped=1, b_price=0.24,
                contracts=15, cost=0.88, fees=0.45, net_per_contract=0.09, net_total=1.35, **GAME)


def plan(i):
    return dict(market_type="totals", rest_line=220.5 + i, hedge_line=220.5 + i, rest_id=f"KXNBATOTAL-26DEC18LALMIN-{220 + i}",
                rest_norm_side="yes", rest_raw_side="yes", hedge_id=f"tsc-nba-lal-min-2026-12-18-{220 + i}pt5",
                hedge_norm_side="no", hedge_flipped=0, rest_px=0.45, hedge_px_at_plan=0.50, edge_at_plan=0.04,
                contracts=100, hedge_fee_coef=0.02, **dict(GAME, teams=f"t{i}"))


class LiveBook(unittest.TestCase):
    def run_cycle(self, mode):
        rules = trader.load_rules()
        rules.update(mode=mode, approved=mode == "live")
        rules["learning"] = dict(rules.get("learning") or {}, enabled=False)
        rules["allowed"]["enter_only_if_game_starts_within_hours"] = 48
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            led = d / "trader_ledger.csv"
            with led.open("w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=trader.LEDGER_FIELDS)
                w.writeheader()
                w.writerows([ledger_row(1), ledger_row(2)])
            paths = dict(ORDERS=d / "o.csv", LEDGER=led, RUNS=d / "r.csv", LATEST=d / "l.csv",
                         MAKER_OUTCOMES=d / "mo.csv", MAKER_BAGS=d / "mb.csv")
            with mock.patch("find_arbs._get", return_value=None), mock.patch.multiple(trader, **paths), mock.patch.object(trader, "live_allowed", lambda r: True), \
                    mock.patch.object(trader, "grade_ledger", lambda now: None):
                _, m = trader.cycle([], [plan(i) for i in range(6)], TS, rules)
                with paths["RUNS"].open() as fh:
                    runs = list(csv.DictReader(fh))
        return m, runs[-1]

    def test_practice_trades_dont_block_real_orders(self):
        live, run = self.run_cycle("live")
        paper, _ = self.run_cycle("paper")
        self.assertEqual(run["open_hedges"], "0")  # the two practice trades aren't counted
        self.assertGreater(len(live), len(paper))  # in paper they still take their share of the budget

    def test_empty_book(self):
        b = trader.Book(trader.load_rules(), trader._ts(TS), practice=False)
        self.assertEqual((b.open, sum(b.deployed.values())), ([], 0))


if __name__ == "__main__":
    unittest.main()
