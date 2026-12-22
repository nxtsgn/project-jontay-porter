import csv
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import paper_store  # noqa: E402


class PaperStoreTest(unittest.TestCase):
    def test_rotate_keeps_every_row_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            paper = Path(d) / "paper"
            paper.mkdir()
            rows = [dict(ts_utc=f"2026-12-{day:02d}T01:00:00Z", payload='{"a": 1, "b": "x,y"}') for day in (1, 1, 2, 9, 12)]
            with (paper / "trader_orders.csv").open("w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["ts_utc", "payload"])
                w.writeheader()
                w.writerows(rows)
            now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
            self.assertEqual(paper_store.rotate(now, paper=paper), {"trader_orders.csv": 3})
            self.assertEqual(sorted(p.name for p in (paper / "archive" / "trader_orders").iterdir()),
                             ["2026-12-01.csv.gz", "2026-12-02.csv.gz"])
            self.assertEqual(paper_store.read_rows(paper / "trader_orders.csv"), rows)
            self.assertEqual(paper_store.rotate(now, paper=paper), {})
            # a late row for an archived day is merged into that day's archive
            with (paper / "trader_orders.csv").open() as fh:
                live = list(csv.DictReader(fh))
            late = dict(ts_utc="2026-12-01T05:00:00Z", payload="{}")
            with (paper / "trader_orders.csv").open("w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["ts_utc", "payload"])
                w.writeheader()
                w.writerows([late] + live)
            paper_store.rotate(now, paper=paper)
            self.assertEqual(paper_store.read_rows(paper / "trader_orders.csv"), rows[:2] + [late] + rows[2:])

    def test_unrotated_files_read_as_before(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "other.csv"
            self.assertEqual(paper_store.read_rows(p), [])
            p.write_text("a,b\n1,2\n")
            self.assertEqual(paper_store.read_rows(p), [{"a": "1", "b": "2"}])


class MixedGames(unittest.TestCase):
    """Rows that pair two different games are left out of every reader (2026-12-21)."""

    def test_rows(self):
        import paper_store as ps
        sf_false = {"rest_id": "KXNCAAWBGAME-26DEC19BALLSF-SF", "hedge_id": "aec-wcbb-sf-idhst-2026-12-19"}
        sf_true = {"rest_id": "KXNCAAWBSPREAD-26DEC19BALLSF-SF2", "hedge_id": "aec-wcbb-sf-ballst-2026-12-19"}
        rev_false = {"rest_id": "tsc-wcbb-sf-ballst-2026-12-19-149pt5", "hedge_id": "KXNCAAWBTOTAL-26DEC19IDSTSF-150"}
        two_kalshi = {"a_id": "KXEFLCHAMPIONSHIPTOTAL-26DEC12STKWBA-3", "b_id": "KXEFLCHAMPIONSHIPTOTAL-26DEC12WHUBRC-3"}
        one_kalshi = {"a_id": "KXNBAGAME-26DEC21LALMIN-LAL", "b_id": "KXNBASPREAD-26DEC21LALMIN-LAL5", "x": ""}
        nba = {"rest_id": "KXNBAPTS-26DEC21LALMIN-LALLJAMES23-25", "hedge_id": "astatc-nba-lal-min-2026-12-21-pts-x"}
        self.assertEqual([ps.mixed_game(r) for r in (sf_false, sf_true, rev_false, two_kalshi, one_kalshi, nba)],
                         [True, False, True, True, False, False])
        self.assertEqual(ps.clean([sf_false, sf_true, nba]), [sf_true, nba])
        soccer = {"rest_id": "KXLALIGATOTAL-26DEC13RMAOSA-3", "hedge_id": "tsc-lal-atm-val-2026-12-13-2pt5"}
        soccer_ok = {"rest_id": "KXLALIGATOTAL-26DEC13ATMVCF-3", "hedge_id": "tsc-lal-atm-val-2026-12-13-2pt5"}
        self.assertEqual([ps.mixed_game(soccer), ps.mixed_game(soccer_ok)], [True, False])
        wrong = {"rest_id": "KXNHLGOAL-26DEC16VANANA-VANEPETTERSSON25-1",
                 "hedge_id": "astatc-nhl-van-ana-2026-12-16-goals-elipet-gte1"}  # #25 with Polymarket US's #40
        right = {"rest_id": "KXNHLGOAL-26DEC16VANANA-VANEPETTERSSON40-1",
                 "hedge_id": "astatc-nhl-van-ana-2026-12-16-goals-elipet-gte1"}
        self.assertEqual([ps.mixed_game(wrong), ps.mixed_game(right)], [True, False])

    def test_ledger_keeps_mixed_rows(self):
        """Practice trades really taken stay, losses included; the trader rewrites this file from what it reads."""
        import paper_store as ps
        with tempfile.TemporaryDirectory() as d:
            row = "a_id,b_id\nKXNCAAWBSPREAD-26DEC19BALLSF-BALL3,KXNCAAWBGAME-26DEC19IDSTSF-IDST\n"
            for name, n in (("trader_ledger.csv", 1), ("maker_outcomes.csv", 0)):
                p = Path(d) / name
                p.write_text(row)
                self.assertEqual(len(ps.read_rows(p)), n, name)
                self.assertEqual(len(ps.read_rows(p, keep_mixed=True)), 1, name)


if __name__ == "__main__":
    unittest.main()
