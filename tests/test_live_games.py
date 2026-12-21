"""Is a game still on? The answers below are the shapes the venues really gave on 2026-12-17. No network."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import live_games as lg  # noqa: E402

G = "nba-mia-chi-2026-01-08"


def ms(status, start="2026-01-09T01:00:00Z"):
    return [{"details": {"status": status}, "start_date": start}]


def ev(period, start="2026-01-09T01:00:00Z", **k):
    return dict(period=period, startTime=start, closed=False, **k)


class Words(unittest.TestCase):
    def test_game_of(self):
        self.assertEqual(lg.game_of("asc-cbb-gcan-fl-2026-12-18-pos-33pt5"), "cbb-gcan-fl-2026-12-18")
        self.assertEqual(lg.game_of("aec-nba-lal-min-2026-12-18"), "nba-lal-min-2026-12-18")
        self.assertIsNone(lg.game_of("epl-title-2027"))
        self.assertIsNone(lg.game_of(None))
        self.assertEqual(lg.kalshi_event("KXNHLPTS-26DEC17CGYTB-CGYSNEMEC71-1"), "KXNHLPTS-26DEC17CGYTB")

    def test_props(self):
        self.assertEqual([lg.is_prop(s) for s in ("aec-x", "asc-x", "tsc-x", "astatc-x", "new-x", None)],
                         [False, False, False, True, True, True])

    def test_kalshi(self):
        for word, want in (("scheduled", "pre"), ("not_started", "pre"), ("inprogress", "started"), ("postponed", "off"),
                           ("cancelled", "off"), ("None", "unknown"), ("time-tbd", "unknown"), ("delayed", "unknown")):
            self.assertEqual(lg.kalshi_state(G, ms(word))[0], want, word)
        self.assertEqual(lg.kalshi_state(G, [])[0], "unknown")
        self.assertEqual(lg.kalshi_state(G, ms("scheduled", ""))[0], "unknown")
        self.assertEqual(lg.kalshi_state(G, ms("scheduled") + ms("postponed"))[0], "off")

    def test_polymarket_us(self):
        for word, want in (("NS", "pre"), ("Q2", "started"), ("VFT", "started"), ("POST", "off"), ("CAN", "off"),
                           ("SUS", "unknown"), ("", "unknown"), (None, "unknown")):
            self.assertEqual(lg.pmus_state(G, ev(word))[0], want, word)
        self.assertEqual(lg.pmus_state(G, dict(ev("NS"), closed=True))[0], "started")

    def test_new_date_is_a_postponement(self):
        self.assertEqual(lg.kalshi_state(G, ms("scheduled", "2026-01-30T01:00:00Z"))[0], "off")
        self.assertEqual(lg.pmus_state(G, ev("NS", "2026-01-10T00:00:00Z"))[0], "off")  # same time next day
        self.assertEqual(lg.pmus_state(G, ev("NS", "2026-01-09T03:30:00Z"))[0], "pre")  # a late start isn't

    def test_both_venues_must_agree_it_is_on(self):
        def get(url):
            return {"milestones": ms("scheduled")} if "milestones" in url else {"event": ev(get.period)}
        for get.period, want in (("NS", "pre"), ("POST", "off"), ("SUS", "unknown")):
            self.assertEqual(lg.read(G, "E", get)[0], want)

    def test_different_start_times_mean_a_different_game(self):
        # 2026-12-19: San Francisco women played Ball State (Kalshi) and Idaho State (Polymarket US) on one date
        def get(url):
            return {"milestones": ms("scheduled", get.k)} if "milestones" in url else {"event": ev("NS", get.p)}
        for get.k, get.p, want in (("2026-01-09T01:00:00Z", "2026-01-09T01:00:00Z", "pre"),
                                   ("2026-01-09T01:00:00Z", "2026-01-09T01:45:00Z", "pre"),
                                   ("2026-01-09T01:00:00Z", "2026-01-09T03:30:00Z", "off"),
                                   ("2026-01-09T05:30:00Z", "2026-01-08T23:00:00Z", "off")):
            state, why = lg.read(G, "E", get)
            self.assertEqual(state, want, (get.k, get.p))
            if want == "off":
                self.assertIn("may not be the same game", why)

    def test_start_time_odd_shapes(self):
        def get(url):
            return {"milestones": get.k} if "milestones" in url else {"event": ev("NS", "2026-01-09T01:00:00Z")}
        get.k = ms("scheduled") + ms("scheduled", "2026-01-09T04:00:00Z")  # one of two milestones is another game
        self.assertEqual(lg.read(G, "E", get)[0], "off")
        get.k = ms("scheduled", "2026-01-09Tnonsense-time")  # 19+ chars but unparseable: not "on"
        self.assertNotEqual(lg.read(G, "E", get)[0], "pre")

    def test_watch_key(self):
        self.assertEqual(lg.watch_key("KXNCAAWBGAME-26DEC19IDSTSF-SF", "aec-wcbb-sf-ballst-2026-12-19"),
                         "wcbb-sf-ballst-2026-12-19|KXNCAAWBGAME-26DEC19IDSTSF")

    def test_one_venue_down(self):
        def get(url):
            if "milestones" not in url:
                raise OSError("down")
            return {"milestones": ms(get.word)}
        for get.word, want in (("scheduled", "unknown"), ("postponed", "off")):
            self.assertEqual(lg.read(G, "E", get)[0], want)


class Watch(unittest.TestCase):
    def setUp(self):
        self.t, self.answer, self.reads = [0.0], ("pre", ""), []
        self.w = lg.GameWatch(read=lambda g, e: (self.reads.append(g), self.answer)[1], clock=lambda: self.t[0])

    def test_unread_then_fresh_then_stale(self):
        self.w.watch({G: "E"})
        self.assertEqual(self.w.state(G)[0], "unknown")
        self.w.refresh()
        self.assertEqual(self.w.state(G)[0], "pre")
        self.t[0] = 301  # the thread died or the venues stopped answering
        self.assertEqual(self.w.state(G)[0], "unknown")

    def test_reads_once_a_minute_and_retries_sooner(self):
        self.w.watch({G: "E"})
        for self.t[0] in (0, 30, 61):
            self.w.refresh()
        self.assertEqual(len(self.reads), 2)
        self.answer = ("unknown", "x")
        for self.t[0] in (122, 130, 138):
            self.w.refresh()
        self.assertEqual(len(self.reads), 4)

    def test_forgets_games_nobody_asks_about(self):
        self.w.watch({G: "E"})
        self.w.refresh()
        self.w.watch({})
        self.assertEqual(self.w.state(G)[0], "unknown")


if __name__ == "__main__":
    unittest.main()
