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


if __name__ == "__main__":
    unittest.main()
