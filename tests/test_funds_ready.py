"""The one email that says the agreed test for adding money has passed. No network."""
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import funds_ready as fr  # noqa: E402
import hedger  # noqa: E402
import live_runner as lr  # noqa: E402
import stop_alert as sa  # noqa: E402
from test_stop_alert import Github  # noqa: E402

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def fill(i, qty=5.0, hedged=None, locked_px=0.55, ticker=None, order=None):
    h = qty if hedged is None else hedged
    return dict(mode="live", hedge_key="R", kalshi_order_id=order or f"p{i}", fill_id=f"f{i}", fill_ts=f"2026-12-28T0{i % 10}:00:00Z", seen_ts="", hedged_ts="",
                seconds_to_hedge=0.4, ticker=ticker or f"asc-nba-a{i}-b-2026-12-28-pos-3pt5", raw_side="yes", fill_px=0.4, fill_qty=qty, kalshi_fee=0.02,
                hedge_market=f"KX-{i}", hedge_side="no", hedge_limit=0.58, hedged_qty=h, hedge_avg_px=locked_px if h else "", pmus_fee=0.0,
                unhedged_qty=qty - h, locked_pnl=0, status="hedged", event_time="2026-12-28T12:00:00Z")


OK = dict(at="2026-12-29T23:59:00Z", mode="live", killed=None)


class Paged(Github):
    """The fake GitHub, with lists (newest first, in pages) and reachable through urlopen."""
    def __call__(self, method, path, body=None):
        if method != "GET":
            return super().__call__(method, path, body)
        q = dict(p.split("=") for p in path.split("?")[1].split("&"))
        found = [i for i in reversed(self.issues.values()) if q["state"] in ("all", i["state"])]
        n = (int(q.get("page", 1)) - 1) * 100
        return found[n:n + 100]

    def urlopen(self, req, timeout):
        out = self(req.get_method(), req.full_url.split("/repos/o/r")[1], json.loads(req.data) if req.data else None)
        return io.BytesIO(json.dumps(out).encode())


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

    def test_pieces_of_one_order_count_once(self):
        self.put([fill(i, qty=1.0, order="p0", ticker="asc-nba-a-b-2026-12-28-pos-3pt5") for i in range(10)])
        c = fr.check(self.d, NOW)
        self.assertEqual((c["ready"], c["fills"], c["games"]), (False, 1, 1))
        self.put([fill(i, qty=0.6, order=f"p{i // 2}") for i in range(20)])  # small pieces that add up
        self.assertEqual(fr.check(self.d, NOW)["fills"], 10)

    def test_placed_after_all_is_not_short(self):
        self.put([fill(i) for i in range(10)])
        with (self.d / "live_orders.csv").open("a", newline="") as fh:
            csv.DictWriter(fh, lr.ORDER_FIELDS).writerows(
                [dict(ts="2026-12-29T12:05:00Z", mode="live", action="place", venue="polymarket_us", market="m0", ok=1, detail="hedge"),
                 dict(ts="2026-12-29T12:05:00Z", mode="live", action="skip", venue="polymarket_us", market="m1", detail="30 orders waiting (limit 30)")])
        c = fr.check(self.d, NOW)
        self.assertEqual((c["ready"], sum(c["short"].values()), c["full"]), (False, 4, 1))

    def git(self, *a, cwd):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout

    def test_through_the_private_repo(self):
        """push_private -> what GitHub sees -> main(): never while stopped, never from an old yes, one email in all."""
        top = Path(self.t.name)
        self.d = top / "data"
        self.d.mkdir()
        self.git("init", "-q", "--bare", str(top / "remote"), cwd=top)
        self.git("init", "-q", str(top / "repo"), cwd=top)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            self.git("config", k, v, cwd=top / "repo")
        self.git("remote", "add", "origin", str(top / "remote"), cwd=top / "repo")
        g, starts = Paged(), set()

        def step(fills, **status):
            self.put(fills, ts=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            (self.d / "live_status.json").write_text(json.dumps(dict(dict(at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                                          mode="live", killed=None), **status)))
            hedger.push_private(self.d, top / "repo")
            starts.add(subprocess.run(["git", "rev-parse", "-q", "--verify", "alert"], cwd=top / "remote", capture_output=True, text=True).stdout)
            r = subprocess.run(["git", "show", "main:live_status.json"], cwd=top / "remote", capture_output=True, text=True, check=True)
            run = top / "run"
            run.mkdir(exist_ok=True)
            (run / "live_status.json").write_text(r.stdout)
            here = os.getcwd()
            os.chdir(run)
            try:
                with mock.patch.dict(os.environ, GITHUB_REPOSITORY="o/r", GITHUB_REPOSITORY_OWNER="o", GITHUB_TOKEN="x"), \
                        mock.patch.object(sa.urllib.request, "urlopen", g.urlopen), mock.patch("builtins.print"):
                    sa.main()
            finally:
                os.chdir(here)
        good = [fill(i) for i in range(10)]
        with mock.patch.object(fr.live_results, "game_over", lambda x, now: True):
            step(good, killed=dict(at="2026-12-29T10:00:00Z", reason="unhedged"))
            stops = len(g.emails)
            self.assertEqual(stops, 1)
            step(good[:9] + [fill(9, hedged=0.0)])  # running again, but the test is no longer true
            self.assertEqual(len(g.emails), stops + 1)  # only "Over"
            self.assertNotIn("The bot has met the test for adding money", g.emails)
            step(good)
            step(good[:9])
            step(good)
            for _ in range(3):
                step(good[:9])
                step(good)
        self.assertEqual(g.emails[stops + 1:], ["The bot has met the test for adding money"])
        self.assertEqual(len(starts), 2)  # the stop and the restart: this email never starts the workflow, which has limited free minutes

    def test_said_once(self):
        self.put([fill(i) for i in range(10)])
        f = fr.notice(self.d, OK, NOW)
        self.assertIsNone(fr.notice(self.d, dict(OK, killed=dict(at="2026-12-29T10:00:00Z", reason="x")), NOW))
        g = Paged()
        for _ in range(3):
            sa.tell_funds(f, sa.all_issues(g), g, "me")
            sa.act(None, g.open(), g, "me")  # a healthy bot must not close it as if a problem were over
            for _ in range(120):  # many later issues don't bring it back
                g.issues[len(g.issues) + 1] = dict(body="other", state="closed", number=len(g.issues) + 1)
            for i in g.issues.values():
                i["state"] = "closed"  # nor does closing it
        self.assertEqual(g.emails, ["The bot has met the test for adding money"])
        self.assertIn("football, hockey and soccer: 6 markets", g.issues[1]["body"])
        self.assertIn("in 10 different games", g.issues[1]["body"])

    def test_not_a_problem(self):
        self.assertIsNone(sa.problem(dict(at="2026-12-29T23:59:00Z", mode="live", killed=None, funds=dict(at="x")), NOW))


if __name__ == "__main__":
    unittest.main()
