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
        n = C.T.norm
        for a, b in (("Ball State", "Ball State"), ("St. Thomas", "St. Thomas (MN)"), ("NAU", "Northern Arizona"),
                     ("FDU", "Fairleigh Dickinson")):
            self.assertTrue(C.same_opponent(n(a), n(b)), (a, b))
        for a, b in (("Ball State", "Idaho State"), ("Idaho", "Idaho St."), ("Miami", "Miami (OH)"), ("Loyola", "Loyola (MD)"),
                     ("St. Francis", "St. Francis (PA)"), ("USC", "USC Upstate"), ("St. Thomas", "St. Thomas Aquinas")):
            self.assertFalse(C.same_opponent(n(a), n(b)), (a, b, n(a), n(b)))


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


class Players(unittest.TestCase):
    """Two players with one name on one game must not be paired (Vancouver's Elias Petterssons, 2026-12-14)."""

    def prop(self, venue, mid, player, teams="sj|van"):
        return {"venue": venue, "sport": "nhl", "game_date": "2026-12-14", "teams": teams, "market_id": mid,
                "player": player, "market_type": "goals"}

    def test_namesakes_dropped_others_kept(self):
        rows = [self.prop("kalshi", "KXNHLGOAL-26DEC14VANSJ-VANEPETTERSSON25-1", "Elias Pettersson"),
                self.prop("kalshi", "KXNHLGOAL-26DEC14VANSJ-VANEPETTERSSON40-1", "Elias Pettersson"),
                self.prop("polymarket_us", "astatc-nhl-van-sj-2026-12-14-goals-elipet-gte1", "Elias Pettersson"),
                self.prop("kalshi", "KXNHLGOAL-26DEC14VANSJ-VANQHUGHES43-1", "Quinn Hughes"),
                self.prop("kalshi", "KXNHLPTS-26DEC14VANSJ-VANQHUGHES43-1", "Quinn Hughes"),
                self.prop("polymarket_us", "astatc-nhl-van-sj-2026-12-14-pts-quihug-gte1", "Quinn Hughes"),
                dict(self.prop("kalshi", "KXNHLTOTAL-26DEC14VANSJ-6", ""), market_type="totals")]
        out = C.player_guard(rows)
        self.assertEqual([r["player"] for r in out], ["Quinn Hughes"] * 3 + [""])

    def test_jersey_numbers_pair_like_with_like(self):
        import find_arbs
        rows = [self.prop("kalshi", "KXNHLGOAL-26DEC14VANSJ-VANEPETTERSSON25-1", "Elias Pettersson (#25)"),
                self.prop("kalshi", "KXNHLGOAL-26DEC14VANSJ-VANEPETTERSSON40-1", "Elias Pettersson (#40)"),
                self.prop("polymarket_us", "astatc-nhl-van-sj-2026-12-14-goals-elipet-gte1", "Elias Pettersson (#40)")]
        self.assertEqual(len(C.player_guard(rows)), 3)  # told apart by number: nothing dropped
        keys = {find_arbs.player_key(r["player"]) for r in rows}
        self.assertEqual(keys, {"eliaspettersson#25", "eliaspettersson#40"})
        self.assertEqual(find_arbs.player_key("Elias Pettersson"), "eliaspettersson")  # unnumbered never meets #40
        self.assertEqual(find_arbs.player_key("LeBron James Jr."), find_arbs.norm_name("LeBron James Jr."))

    def test_same_name_other_game_is_separate(self):
        rows = [self.prop("kalshi", "KXNBAPTS-26DEC14AAABBB-AAAJSMITH1-5", "John Smith", teams="aaa|bbb"),
                self.prop("kalshi", "KXNBAPTS-26DEC14CCCDDD-CCCJSMITH2-5", "John Smith", teams="ccc|ddd")]
        self.assertEqual(len(C.player_guard(rows)), 2)


class EuroLeague(unittest.TestCase):
    def test_matched_by_name_not_code(self):
        # Kalshi PAR is Paris, Polymarket US par is Partizan: codes must not decide the game
        k = C.Game("eurolg", "2026-12-23", {C.team_key("eurolg", "PAR", "Paris Basketball"),
                                             C.team_key("eurolg", "OLM", "Olimpia Milano")})
        p = C.Game("eurolg", "2026-12-23", {C.team_key("eurolg", "prs", "Paris Basketball"),
                                             C.team_key("eurolg", "olm", "Olimpia Milano")})
        q = C.Game("eurolg", "2026-12-22", {C.team_key("eurolg", "par", "KK Partizan Belgrade"),
                                             C.team_key("eurolg", "hta", "Hapoel Tel-Aviv")})
        self.assertEqual(k.teams, p.teams)
        self.assertNotIn("paris", q.teams)


class PaperOnlySports(unittest.TestCase):
    def test_tradeable_sports_rank_first(self):
        import find_arbs
        find_arbs._LIVE_SPORTS = {"nba"}
        try:
            cands = [{"sport": "eurolg", "e": 0.09}, {"sport": "nba", "e": 0.02}, {"sport": "nba", "e": 0.05}]
            out = sorted(cands, key=lambda o: find_arbs.rank(o, o["e"]))
            self.assertEqual([(o["sport"], o["e"]) for o in out], [("nba", 0.05), ("nba", 0.02), ("eurolg", 0.09)])
        finally:
            find_arbs._LIVE_SPORTS = None
        self.assertTrue(find_arbs.live_sport("nba"))
        self.assertFalse(find_arbs.live_sport("eurolg"))


class NamedSports(unittest.TestCase):
    """Tennis / UFC / EuroLeague: both competitors must match one Polymarket US game (real names, Dec 2026)."""

    def setUp(self):
        C.NAMED_PM_GAMES["ufc"] = {"2026-12-12": [(("alexper", "Alex Pereira"), ("serpav", "Sergei Pavlovich")),
                                                  (("juntaf", "Junior Tafa"), ("quepas", "Quentin Pasley")),
                                                  (("chahoo", "Chase Hooper"), ("chrpad", "Chris Padilla"))]}

    def test_people(self):
        for a, b in (("alex sandro silva pereira", "alex pereira"), ("roque conceicao moreira junior", "roque conceicao"),
                     ("christopher nicolas padilla", "chris padilla"), ("brandon carrillo moreno", "brandon moreno")):
            self.assertTrue(C.same_person(a, b), (a, b))
        for a, b in (("junior tafa", "pascall saumani milo"), ("alex pereira", "alex perez"), ("ali", "ali khan"),
                     ("mark smith", "mary smith")):
            self.assertFalse(C.same_person(a, b), (a, b))

    def test_both_must_match(self):
        hit = C.named_match("ufc", "2026-12-12", {"PER": "Alex Sandro Silva Pereira", "PAV": "Sergei Pavlovich"})
        self.assertEqual(hit, ("2026-12-12", {"PER": "alex pereira", "PAV": "sergei pavlovich"}))
        # Kalshi's replacement opponent: Pasley matches, Milo doesn't -> not paired
        self.assertIsNone(C.named_match("ufc", "2026-12-12", {"MIL": "Pascall Saumani Milo", "PAS": "Quentin Pasley"}))

    def test_a_day_apart_and_ambiguity(self):
        self.assertEqual(C.named_match("ufc", "2026-12-13", {"HOO": "Chase Hooper", "PAD": "Christopher Nicolas Padilla"})[0],
                         "2026-12-12")
        C.NAMED_PM_GAMES["ufc"]["2026-12-13"] = [(("chahoo", "Chase Hooper"), ("chrpad", "Chris Padilla"))]
        self.assertIsNone(C.named_match("ufc", "2026-12-13", {"HOO": "Chase Hooper", "PAD": "Chris Padilla"}))
        # both ways round fit (same surname, one first name a prefix of the other): never guess the orientation
        C.NAMED_PM_GAMES["ufc"]["2026-12-20"] = [(("alesmi", "Alexander Smith"), ("alxsmi", "Alex Smith"))]
        self.assertIsNone(C.named_match("ufc", "2026-12-20", {"ASM": "Alex Smith", "ALS": "Alexander Smith"}))


if __name__ == "__main__":
    unittest.main()
