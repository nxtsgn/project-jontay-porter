"""College games are keyed by one team + date; the collector must not pair two different games. No network."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import collect_prices as C  # noqa: E402


def row(venue, sport="wcbb", date="2026-12-19", teams="san francisco", mid="x"):
    return {"venue": venue, "sport": sport, "game_date": date, "teams": teams, "market_id": mid}


class SameOpponent(unittest.TestCase):
    def test_names(self):
        for a, b in (("ball state", "ball state"), ("st thomas", "st thomas mn"), ("nau", "northern arizona"),
                     ("fdu", "fairleigh dickinson")):
            self.assertTrue(C.same_opponent(a, b), (a, b))
        for a, b in (("ball state", "idaho state"), ("idaho", "idaho state"), ("miami", "miami ohio"),
                     ("usc", "usc upstate"), ("st thomas", "st thomas aquinas")):
            self.assertFalse(C.same_opponent(a, b), (a, b))


class Guard(unittest.TestCase):
    def setUp(self):
        C.GAMES_SEEN.clear()

    def see(self, venue, opp, gid, sport="wcbb", date="2026-12-19"):
        g = C.Game(sport, date, {"san francisco", opp})
        C.note_game(sport, venue, g, gid)

    def rows(self):
        return [row("kalshi"), row("polymarket_us"), row("kalshi", teams="duke"), row("polymarket_us", teams="duke")]

    def test_the_san_francisco_case_is_dropped(self):
        self.see("kalshi", "ball state", "SEG1")
        self.see("polymarket_us", "idaho state", ("sf", "idhst"))
        out = C.game_guard(self.rows())
        self.assertEqual([r["teams"] for r in out], ["duke", "duke"])

    def test_two_games_on_one_venue_are_dropped(self):
        self.see("kalshi", "ball state", "SEG1")
        self.see("polymarket_us", "ball state", ("sf", "ball"))
        self.see("polymarket_us", "idaho state", ("sf", "idhst"))
        self.assertEqual(len(C.game_guard(self.rows())), 2)

    def test_same_game_is_kept_and_market_count_doesnt_matter(self):
        self.see("kalshi", "ball state", "SEG1")
        for _ in range(3):  # one game, many markets
            self.see("polymarket_us", "ball state", ("sf", "ball"))
        self.assertEqual(len(C.game_guard(self.rows())), 4)

    def test_one_venue_only_is_kept_and_pros_are_untouched(self):
        self.see("kalshi", "ball state", "SEG1")
        nba = [row("kalshi", sport="nba", teams="lal|min"), row("polymarket_us", sport="nba", teams="lal|min")]
        self.assertEqual(len(C.game_guard(self.rows() + nba)), 6)

    def test_two_kalshi_soccer_games_with_one_key_are_dropped(self):
        # 2026-12-12: Kalshi STKWBA and WHUBRC were both matched to Polymarket US sto|wba
        g = C.Game("eflch", "2026-12-12", {"sto", "wba"})
        C.note_game("eflch", "kalshi", g, "26DEC12STKWBA")
        C.note_game("eflch", "kalshi", g, "26DEC12WHUBRC")
        C.note_game("eflch", "polymarket_us", g, ("sto", "wba"))
        rs = [row("kalshi", sport="eflch", date="2026-12-12", teams="sto|wba"),
              row("polymarket_us", sport="eflch", date="2026-12-12", teams="sto|wba")]
        self.assertEqual(C.game_guard(rs), [])

    def test_other_dates_are_separate(self):
        self.see("kalshi", "ball state", "SEG1")
        self.see("polymarket_us", "idaho state", ("sf", "idhst"), date="2026-12-21")
        self.assertEqual(len(C.game_guard(self.rows())), 4)


if __name__ == "__main__":
    unittest.main()
