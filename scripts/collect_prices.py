"""Read-only snapshot of prices on the two venues the user can trade from Arizona: Kalshi and Polymarket US.

Sports: NBA, NFL, college football (Power 4 + Notre Dame), men's college basketball (Power 4 + Notre Dame + Big East + WCC + Gonzaga),\nwomen's college basketball (same minus Gonzaga); see teams.py.
A college game is kept when at least one team is in those conferences.
No accounts, API keys or trading: only public market-data endpoints are called.
  Kalshi:         https://api.elections.kalshi.com/trade-api/v2
  Polymarket US:  https://gateway.polymarket.us   (public gateway; NOT the international polymarket.com)

Every market is normalized to one question with a YES side, so the two venues can be compared directly:
  props   YES = player's stat > line    (NBA: points, rebounds, assists, threes, steals, blocks, PRA;
                                         NFL: passing/rushing/receiving yards, receptions, touchdowns, passing TDs/attempts)
  totals  YES = combined score > line
  margin  YES = (canonical team's score - opponent's score) > line. Moneylines (line 0) and every spread share this axis.
          Canonical team: alphabetically first team (pros); the conference team, alphabetically first if both (college).

Appends one row per market per run to data/prices/prices_us_<YYYY-MM-DD>.csv.gz (UTC date), then runs the gap detector
(find_arbs.py, sized with live depth and logged to data/paper/opportunities.csv) and the resting-order test (maker_sim.py).

    python scripts/collect_prices.py                     # all sports
    python scripts/collect_prices.py --sports nba,nfl --dry-run
"""
import argparse
import csv
import gzip
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import teams as T  # noqa: E402

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
PMUS = "https://gateway.polymarket.us"
ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "data" / "prices"
SNAP_STATE = ROOT / "data" / "paper" / "last_price_snapshot.txt"
SAVE_SNAPSHOT_EVERY = timedelta(minutes=4, seconds=30)
UA = {"User-Agent": "project-jontay-porter/0.3 (read-only research)"}

KALSHI_FEE = 0.07  # taker coefficient, fee rounds up to the cent per order
PMUS_FEE_DEFAULT = 0.095  # Polymarket US base-tier taker coefficient since 2026-11-06; markets report their own
# The bot trades through the API, and API taker trades pay a flat coefficient of 0.0695 at any volume
# (docs.polymarket.us/fees, read 2026-12-08). The market's own feeCoefficient (0.11 since Nov 26) is the app/web
# tier-1 rate. The extra 70% API taker rebate runs only through Dec 31, 2026 and is NOT counted (conservative).
PMUS_API_FEE = 0.0695
MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}

# Per sport: Kalshi series (game / spread / total / props) and Polymarket US league code + prop slug codes.
SPORTS = {
    "nba": dict(college=False, pm="nba", game="KXNBAGAME", spread="KXNBASPREAD", total="KXNBATOTAL",
                props={"KXNBAPTS": "points", "KXNBAREB": "rebounds", "KXNBAAST": "assists", "KXNBA3PT": "threes",
                       "KXNBASTL": "steals", "KXNBABLK": "blocks", "KXNBAPRA": "pra"},
                pm_props={"pts": "points", "reb": "rebounds", "ast": "assists", "3pm": "threes", "stl": "steals",
                          "blk": "blocks", "pra": "pra"}),
    "nfl": dict(college=False, pm="nfl", game="KXNFLGAME", spread="KXNFLSPREAD", total="KXNFLTOTAL",
                props={"KXNFLPASSYDS": "pass_yds", "KXNFLRSHYDS": "rush_yds", "KXNFLRECYDS": "rec_yds",
                       "KXNFLREC": "receptions", "KXNFLTD": "touchdowns", "KXNFLPASSTDS": "pass_tds",
                       "KXNFLPASSATT": "pass_att"},
                pm_props={"pyd": "pass_yds", "ryd": "rush_yds", "recyd": "rec_yds", "rec": "receptions",
                          "td": "touchdowns", "ptd": "pass_tds", "patt": "pass_att"}),
    # NHL (added 2026-12-08). Settlement checked on both venues: OT counts, a shootout counts as one goal for the
    # winner (totals and spreads), postponed > 48 h settles to fair price, props of an active player who never plays
    # settle to the last fair price. No ties, so the moneyline maps to margin > 0 like the other sports.
    "nhl": dict(college=False, pm="nhl", game="KXNHLGAME", spread="KXNHLSPREAD", total="KXNHLTOTAL",
                props={"KXNHLGOAL": "goals", "KXNHLPTS": "points", "KXNHLAST": "assists"},
                pm_props={"goals": "goals", "pts": "points", "ast": "assists"}),
    "cfb": dict(college=True, conf=T.FOOTBALL_SET, pm="cfb", game="KXNCAAFGAME", spread="KXNCAAFSPREAD",
                total="KXNCAAFTOTAL", props={}, pm_props={}),
    "cbb": dict(college=True, conf=T.MENS_BASKETBALL_SET, pm="cbb", game="KXNCAAMBGAME", spread="KXNCAAMBSPREAD",
                total="KXNCAAMBTOTAL", props={}, pm_props={}),
    "wcbb": dict(college=True, conf=T.BASKETBALL_SET, pm="wcbb", game="KXNCAAWBGAME", spread="KXNCAAWBSPREAD",
                 total="KXNCAAWBTOTAL", props={}, pm_props={}),
}
# EuroLeague basketball (added 2026-12-22). Settlement checked on both venues 2026-12-22: overtime counts (Polymarket US
# says so; Kalshi settles on the winner, and basketball has no ties); a game not played within 48 h of its scheduled
# start settles to a fair price on both. Team CODES clash between venues (Kalshi PAR = Paris, Polymarket US par =
# Partizan), so teams are matched by their full names, which were identical on both venues for all 10 games listed.
SPORTS["eurolg"] = dict(college=False, named=True, pm="eurolg", game="KXEUROLEAGUEGAME", spread="KXEUROLEAGUESPREAD",
                        total="KXEUROLEAGUETOTAL", props={}, pm_props={})
# MLB (added 2026-12-22, off-season: nothing listed until spring training). Both venues use the same team codes (az,
# ath, wsh, tb...; checked on Jul/Aug/Sep 2026 games). Game lines only for now (Polymarket US props: later). Settlement
# read 2026-12-22: Polymarket US lines include extra innings and wait up to two WEEKS for a postponed game, then settle
# at the last-traded price; Kalshi waits 2 days, then a fair price. So a postponement can break the hedge (the two
# settlement prices needn't add to $1); live_games stops on a moved game anyway. Doubleheaders: two
# Kalshi games on one date key, so game_guard drops both (safe; start-time matching would recover them).
SPORTS["mlb"] = dict(college=False, pm="mlb", game="KXMLBGAME", spread="KXMLBSPREAD", total="KXMLBTOTAL",
                     props={}, pm_props={})
# Tennis and UFC (added 2026-12-22): moneyline only, matched by both players' full names (named=True). Settlement read
# 2026-12-22. Tennis: a walkover or cancellation before the first point settles to a fair price on both, a retirement to
# the official winner on both; Polymarket US waits two weeks for a postponed match. UFC: a draw or no contest pays
# $0.50 on both (so the two sides still add up to $1); a fight cancelled or not held in time settles to a fair price.
# Start times of tennis matches are estimates (order of play), so live_games' one-hour start check needs a look before
# tennis is ever traded for real.
SPORTS["atp"] = dict(college=False, named=True, pm="atp", game=("KXATPMATCH", "KXATPCHALLENGERMATCH"), spread=None,
                     total=None, props={}, pm_props={})
SPORTS["wta"] = dict(college=False, named=True, pm="wta", game=("KXWTAMATCH", "KXWTACHALLENGERMATCH"), spread=None,
                     total=None, props={}, pm_props={})
SPORTS["ufc"] = dict(college=False, named=True, pm="ufc", game="KXUFCFIGHT", spread=None, total=None, props={},
                     pm_props={})
# Soccer (added 2026-12-08): full-match spreads and totals only. Both venues settle on 90 minutes plus stoppage time
# (no extra time or penalties); a match postponed > 48 h settles to fair price on both. Moneylines are 3-way (a draw
# is possible), so they are NOT mapped: "team wins" is not the complement of "opponent wins". Team codes differ
# between venues (Kalshi LFC vs Polymarket US liv), so games are matched by date + team-name similarity instead.
SOCCER_LEAGUES = {"epl": "EPL", "ucl": "UCL", "uel": "UEL", "uecl": "UECL", "lal": "LALIGA", "bun": "BUNDESLIGA",
                  "sea": "SERIEA", "eflch": "EFLCHAMPIONSHIP"}
for _pm, _k in SOCCER_LEAGUES.items():
    SPORTS[_pm] = dict(college=False, soccer=True, pm=_pm, game=f"KX{_k}GAME", spread=f"KX{_k}SPREAD",
                       total=f"KX{_k}TOTAL", props={}, pm_props={})
SOCCER_STOP = {"fc", "afc", "cf", "ac", "sc", "sv", "ssc", "calcio", "club", "de", "la", "the", "fk", "sk", "nk", "cd",
               "rcd", "vfb", "vfl", "tsg", "us", "as", "real", "sl", "cs", "1907", "04", "05", "1899", "1846", "1913"}
# Polymarket US games for each soccer league, filled by pmus_rows before kalshi_rows runs: {sport: {date: [(code, name)...]}}
SOCCER_PM_GAMES = {}
# Kickoff per Polymarket US game. Kalshi's soccer occurrence_datetime is about 4 h AFTER kickoff (checked 2026-12-08),
# which would let the bot enter after the match started, so Kalshi soccer rows take this kickoff instead.
SOCCER_KICKOFF = {}


# Kalshi short names that share no word with Polymarket US's full club name. Extend when the collector reports
# a soccer game listed on only one venue.
SOCCER_ALIAS = {"santander": "racing", "bilbao": "athletic", "eindhoven": "psv", "enschede": "twente"}


def soccer_tokens(name):
    import unicodedata
    n = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    n = SOCCER_ALIAS.get(n.strip(), n)
    toks = [t for t in re.split(r"[^a-z0-9]+", n) if t]
    core = [t for t in toks if t not in SOCCER_STOP]
    return core or toks


def soccer_sim(a, b):
    """0..1 similarity of two club names (token containment, then string ratio)."""
    import difflib
    ta, tb = soccer_tokens(a), soccer_tokens(b)
    if not ta or not tb:
        return 0.0
    sa, sb = set(ta), set(tb)
    if sa <= sb or sb <= sa:
        return 1.0
    pref = any(x.startswith(y) or y.startswith(x) for x in sa for y in sb if min(len(x), len(y)) >= 4)
    r = difflib.SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()
    return max(r, 0.85 if pref else 0.0)


def soccer_match(sport, date, kcodes):
    """Map Kalshi {code: name} for one game to Polymarket US slug codes, or None. A pairing counts when one team
    matches strongly (>= 0.85, or identical codes) and the other at least weakly (>= 0.3), or both >= 0.6."""
    best, best_sc = None, 0.0
    (c1, n1), (c2, n2) = kcodes.items()
    for (pa, na), (pb, nb) in SOCCER_PM_GAMES.get(sport, {}).get(date, []):
        for (x, nx), (y, ny) in (((pa, na), (pb, nb)), ((pb, nb), (pa, na))):
            s1 = 1.0 if c1.lower() == x else soccer_sim(n1, nx)
            s2 = 1.0 if c2.lower() == y else soccer_sim(n2, ny)
            ok = (max(s1, s2) >= 0.85 and min(s1, s2) >= 0.3) or min(s1, s2) >= 0.6
            if ok and s1 + s2 > best_sc:
                best, best_sc = {c1: x, c2: y}, s1 + s2
    return best


# Named sports (EuroLeague, tennis, UFC): Polymarket US games per date with the competitors' names, filled by pmus_rows
# before kalshi_rows runs: {sport: {date: [((code, name), (code, name)), ...]}}
NAMED_PM_GAMES = {}


def same_person(a, b):
    """Two normalized names for the same competitor. Kalshi often uses full legal names ('alex sandro silva pereira' vs
    'alex pereira', 'roque conceicao moreira junior' vs 'roque conceicao') and longer first names ('christopher' vs
    'chris'). Accepted: equal; one name's words all inside the other's (2+ words, first words equal); or same last word
    and one first name starting with the other (3+ letters)."""
    ta, tb = a.split(), b.split()
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    short, long_ = sorted((ta, tb), key=len)
    if len(short) >= 2 and short[0] == long_[0] and set(short) <= set(long_):
        return True
    fa, fb = ta[0], tb[0]
    return ta[-1] == tb[-1] and min(len(fa), len(fb)) >= 3 and (fa.startswith(fb) or fb.startswith(fa))


def named_match(sport, date, kcodes):
    """(Polymarket US date, {Kalshi code: Polymarket US competitor key}) for one Kalshi game of a named sport, or None.
    BOTH competitors must match one Polymarket US game, on the same date or a day either side (the venues date some
    tennis matches a day apart); more than one candidate game means it can't be told apart, so None."""
    from datetime import date as D, timedelta as TD
    (c1, n1), (c2, n2) = kcodes.items()
    k1, k2 = T.norm(n1), T.norm(n2)
    d0 = D.fromisoformat(date)
    found = []
    for dd in (d0, d0 - TD(days=1), d0 + TD(days=1)):
        for (pa, na), (pb, nb) in NAMED_PM_GAMES.get(sport, {}).get(dd.isoformat(), []):
            a, b = T.norm(na), T.norm(nb)
            for x, y in ((a, b), (b, a)):
                if same_person(k1, x) and same_person(k2, y):
                    found.append((dd.isoformat(), {c1: x, c2: y}))
    if len({(d, tuple(sorted(m.items()))) for d, m in found}) != 1:
        return None  # no match, two games, or both ways round in one game (same surname, prefix first names): unclear
    return found[0]


# Pro team codes normalized to Kalshi's (lowercase). Extend if the summary reports games on only one venue.
PRO_ALIAS = {"nba": {"ny": "nyk", "sa": "sas", "gs": "gsw", "no": "nop", "pho": "phx", "bk": "bkn", "uth": "uta", "wsh": "was"},
             "nfl": {"jax": "jac", "lar": "la", "wsh": "was", "lvr": "lv"},
             "nhl": {"mon": "mtl", "nas": "nsh", "veg": "vgk", "was": "wsh"}}

FIELDS = ["ts_utc", "venue", "sport", "market_id", "game_date", "teams", "market_type", "player", "line",
          "yes_bid", "yes_ask", "no_bid", "no_ask", "volume", "fee_coef", "event_time", "title", "flipped"]
# flipped=1: the row's YES is the venue's own NO side (needed to place orders and read settlements correctly)


def get(url, params=None, retries=4):
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    for i in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001 - network errors vary; retry then give up
            if i == retries - 1:
                print(f"WARN {url[:140]}: {e}", file=sys.stderr)
                return None
            time.sleep(min(30, 3 * 2 ** i))


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def flip(r):
    """Turn a row into its complement: YES <-> NO."""
    r["yes_bid"], r["yes_ask"], r["no_bid"], r["no_ask"] = r["no_bid"], r["no_ask"], r["yes_bid"], r["yes_ask"]
    r["flipped"] = 1 - int(r.get("flipped") or 0)
    return r


def set_margin(r, canon, subject, wins_by_more_than):
    """Express 'subject wins by more than X' on the canonical team's margin axis."""
    if subject == canon:
        r["line"] = wins_by_more_than
        return r
    # opponent wins by > X  <=>  canonical margin < -X  <=>  NOT(canonical margin > -X)   (lines are .5 or 0: no pushes)
    r["line"] = -wins_by_more_than
    return flip(r)


class Game:
    """Identity of one game on one venue: date, the two team keys, and the canonical team (None = filtered out)."""

    def __init__(self, sport, date, keys):
        cfg = SPORTS[sport]
        self.sport, self.date, self.keys = sport, date, keys
        if cfg["college"]:
            inconf = sorted(k for k in keys if k in cfg["conf"])
            self.canon = inconf[0] if inconf else None
            self.teams = self.canon  # opponents' names differ across venues; the conference team identifies the game
            self.opp = "|".join(sorted(set(keys) - {self.canon})) or (self.canon or "")
        else:
            self.canon = sorted(keys)[0]
            self.teams = "|".join(sorted(keys))


# Rows are paired by (sport, date, teams). College games are keyed by the conference team + date only, and soccer by
# name similarity, so two different games could get one key and be hedged against each other. It happened: San
# Francisco women's two games on 2026-12-19 (Ball State, Idaho State) were mixed on both venues, and in soccer Kalshi's
# events STKWBA and WHUBRC (2026-12-12), and ATMVCF and RMAOSA (2026-12-13), each pair got one key.
# Every game seen is recorded here per venue, and game_guard() drops any key that is more than one game on a venue,
# or (college) whose opponent differs between the venues.
GAMES_SEEN = {}  # (sport, date, teams) -> {venue: {(game_id, opponent)}}


def note_game(sport, venue, g, game_id):
    if g.canon:
        GAMES_SEEN.setdefault((sport, g.date, g.teams), {}).setdefault(venue, set()).add((game_id, getattr(g, "opp", "")))


def same_opponent(a, b):
    """True when two normalized opponent names are surely the same team. Strict on purpose: 'idaho' is NOT
    'idaho state', 'miami' is NOT 'miami oh'. Allowed: identical, or an abbreviation of the initials with an optional
    'u' for university ('nau' = northern arizona). Other spellings go in teams.ALIASES."""
    if a == b:
        return True
    ta, tb = a.split(), b.split()
    short, long_ = sorted((ta, tb), key=len)
    if len(short) == 1 and len(long_) >= 2:
        ini = "".join(t[0] for t in long_ if t != "the")
        return short[0] in (ini, ini + "u")
    return False


def game_guard(rows):
    """Drop rows whose game can't be confirmed as the same single game on both venues."""
    bad = set()
    for key, by in GAMES_SEEN.items():
        k, p = by.get("kalshi", set()), by.get("polymarket_us", set())
        if len(k) > 1 or len(p) > 1:
            bad.add(key)
            print(f"WARN games: {key[2]} has more than one game on {key[1]} ({key[0]}): Kalshi "
                  f"{sorted(o for _, o in k)}, Polymarket US {sorted(o for _, o in p)}; not trading it", file=sys.stderr)
        elif SPORTS[key[0]]["college"] and k and p and not same_opponent(next(iter(k))[1], next(iter(p))[1]):
            bad.add(key)
            print(f"WARN college: {key[2]} on {key[1]} ({key[0]}) plays {next(iter(k))[1]!r} on Kalshi but "
                  f"{next(iter(p))[1]!r} on Polymarket US; not trading it (add an alias in teams.py if it is the same "
                  f"team)", file=sys.stderr)
    return [r for r in rows if (r["sport"], r["game_date"], r["teams"]) not in bad]


def player_id(r):
    """The venue's own id for a prop row's player: Kalshi KXNHLGOAL-26DEC14VANSJ-VANEPETTERSSON25-1 -> VANEPETTERSSON25,
    Polymarket US astatc-nhl-van-sj-2026-12-14-goals-elipet-gte1 -> elipet."""
    if r["venue"] == "kalshi":
        parts = r["market_id"].split("-")
        return parts[2] if len(parts) > 3 else r["market_id"]
    m = re.match(r".*-([a-z0-9]+)-gte\d+$", r["market_id"])
    return m[1] if m else r["market_id"]


def player_guard(rows):
    """Drop props whose player can't be told apart. Props are paired by game + find_arbs.player_key (name, plus the
    jersey number when a venue gives one). Before 2026-12-22 the number was dropped, so Kalshi's Elias Pettersson #25
    was paired with Polymarket US's #40 (Vancouver, Dec 14 and 16). If one pairing name still covers more than one
    player id on a venue (two namesakes and no numbers), that name's props in that game are dropped on both venues."""
    import find_arbs
    ids = {}
    for r in rows:
        if r.get("player"):
            k = (r["sport"], r["game_date"], r["teams"], find_arbs.player_key(r["player"]))
            ids.setdefault(k, {}).setdefault(r["venue"], set()).add(player_id(r))
    bad = {k for k, by in ids.items() if any(len(v) > 1 for v in by.values())}
    for k in sorted(bad):
        print(f"WARN players: {k[3]!r} is more than one player in {k[2]} on {k[1]} ({k[0]}): ids {ids.get(k)}; "
              f"not trading their props", file=sys.stderr)
    return [r for r in rows if not (r.get("player") and (r["sport"], r["game_date"], r["teams"],
                                                         find_arbs.player_key(r["player"])) in bad)]


def team_key(sport, code=None, name=None):
    if SPORTS[sport].get("soccer"):
        return (code or "").lower()
    if SPORTS[sport]["college"] or SPORTS[sport].get("named"):
        return T.norm(name)
    c = (code or "").lower()
    return PRO_ALIAS.get(sport, {}).get(c, c)


# ---------------------------------------------------------------- Kalshi
def kalshi_markets(series):
    out, cursor = [], None
    while True:
        params = {"series_ticker": series, "status": "open", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        d = get(f"{KALSHI}/markets", params)
        if not d:
            break
        out += d.get("markets", [])
        cursor = d.get("cursor")
        if not cursor:
            break
        time.sleep(0.15)
    return out


def kalshi_rows(sport, ts):
    cfg = SPORTS[sport]
    series = cfg["game"] if isinstance(cfg["game"], (list, tuple)) else [cfg["game"]]
    games, mk, kickoff = {}, [m for s in series for m in kalshi_markets(s)], {}
    # game markets name both teams: KXNCAAFGAME-26NOV21LSUTENN-TENN (yes_sub_title "Tennessee")
    by_event = {}
    for m in mk:
        seg, code = m["ticker"].split("-")[1], m["ticker"].split("-")[-1]
        by_event.setdefault(seg, {})[code] = m.get("yes_sub_title") or ""
    for seg, codes in by_event.items():
        d = re.match(r"(\d\d)([A-Z]{3})(\d\d)", seg)
        if cfg.get("soccer"):
            codes = {c: n for c, n in codes.items() if c != "TIE"}
        if len(codes) != 2 or not d:
            continue
        date = f"20{d[1]}-{MONTHS[d[2]]:02d}-{d[3]}"
        if cfg.get("named"):
            hit = named_match(sport, date, codes)
            if not hit:
                continue  # not surely the same game on Polymarket US: skip
            date, keys = hit
        elif cfg.get("soccer"):
            keys = soccer_match(sport, date, codes)
            if not keys:
                continue
            pa, pb = keys.values()
            ko = SOCCER_KICKOFF.get((sport, date, pa, pb)) or SOCCER_KICKOFF.get((sport, date, pb, pa))
            if not ko:
                continue  # no trusted kickoff time: skip rather than risk trading after the start
            kickoff[seg] = ko
        else:
            keys = {c: team_key(sport, c, n) for c, n in codes.items()}
        g = Game(sport, date, set(keys.values()))
        if g.canon:
            games[seg] = (g, keys)
            note_game(sport, "kalshi", g, seg)

    def base(m, g, mtype):
        return {"venue": "kalshi", "sport": sport, "market_id": m["ticker"], "game_date": g.date, "teams": g.teams,
                "market_type": mtype, "player": "", "line": num(m.get("floor_strike")),
                "yes_bid": num(m.get("yes_bid_dollars")), "yes_ask": num(m.get("yes_ask_dollars")),
                "no_bid": num(m.get("no_bid_dollars")), "no_ask": num(m.get("no_ask_dollars")),
                "volume": num(m.get("volume_fp")), "fee_coef": KALSHI_FEE, "event_time": m.get("occurrence_datetime"),
                "title": m.get("yes_sub_title") or m.get("title") or "", "flipped": 0, "ts_utc": ts,
                **({"event_time": kickoff[m["ticker"].split("-")[1]]} if m["ticker"].split("-")[1] in kickoff else {})}

    rows = []
    for m in ([] if cfg.get("soccer") else mk):  # soccer moneylines are 3-way: not mapped
        seg, code = m["ticker"].split("-")[1], m["ticker"].split("-")[-1]
        if seg in games:
            g, keys = games[seg]
            rows.append(set_margin(base(m, g, "margin"), g.canon, keys[code], 0.0))
    for series, mtype in [(cfg["spread"], "margin"), (cfg["total"], "totals")] + list(cfg["props"].items()):
        if not series:
            continue  # tennis and UFC: moneyline only
        for m in kalshi_markets(series):
            parts = m["ticker"].split("-")
            if len(parts) < 3 or parts[1] not in games:
                continue
            g, keys = games[parts[1]]
            r = base(m, g, mtype)
            if series == cfg["spread"]:
                code = re.match(r"[A-Z]+", parts[-1])
                if not code or code[0] not in keys or r["line"] is None:
                    continue
                r = set_margin(r, g.canon, keys[code[0]], r["line"])
            elif mtype not in ("totals",):
                r["player"] = r["title"].split(":")[0].strip()
            rows.append(r)
    return rows


# ---------------------------------------------------------------- Polymarket US
def pmus_all(now, end_min=None, end_max=None):
    """Open sports markets that end within 3 weeks (game markets end ~2 weeks after the game; excludes season futures),
    or only those ending between end_min and end_max."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    out, off = [], 0
    while True:
        d = get(f"{PMUS}/v1/markets", {"closed": "false", "categories": "sports",
                                       "endDateMin": (end_min or now).strftime(fmt),
                                       "endDateMax": (end_max or now + timedelta(days=21)).strftime(fmt),
                                       "limit": 500, "offset": off})
        ms = (d or {}).get("markets", [])
        out += ms
        if len(ms) < 500:
            break
        off += 500
    return out


PM_CLOSE_AFTER_GAME = timedelta(days=14)  # Polymarket US game markets close exactly 14 days after the game starts
PM_STATE = ROOT / "data" / "paper" / "pmus_window.json"
PM_FULL_EVERY = timedelta(hours=1)


def pmus_markets(now, horizon_hours):
    """Polymarket US markets for games starting within horizon_hours, the fast way: ask only for markets closing
    14 days (+ the horizon) from now, ~9k instead of ~43k (the API ignores league/game-time filters; checked 2026-11-19).
    Once an hour it downloads everything instead and checks the shortcut missed none of our markets; if it did, it uses
    the full download for the next 6 hours and logs a warning (state in data/paper/pmus_window.json)."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    try:
        st = json.loads(PM_STATE.read_text())
    except Exception:  # noqa: BLE001
        st = {}
    lo = now + PM_CLOSE_AFTER_GAME - timedelta(hours=1)
    hi = now + PM_CLOSE_AFTER_GAME + timedelta(hours=horizon_hours + 1)
    if st.get("fallback_until", "") > now.strftime(fmt):
        print("Polymarket US: full download (shortcut missed markets recently)")
        return pmus_all(now)
    if st.get("last_full", "") > (now - PM_FULL_EVERY).strftime(fmt):
        ms = pmus_all(now, lo, hi)
        print(f"Polymarket US: {len(ms)} markets via the 14-day shortcut")
        return ms
    full = pmus_all(now)
    ours = {c["pm"] for c in SPORTS.values()}
    soon = (now + timedelta(hours=horizon_hours)).strftime(fmt)

    def in_window(m):
        e = (m.get("endDate") or "")[:19] + "Z"
        return lo.strftime(fmt) <= e <= hi.strftime(fmt)
    needed = [m for m in full if (SLUG.match(m.get("slug", "")) or [None, None, None])[2] in ours
              and now.strftime(fmt) <= (m.get("gameStartTime") or "")[:19] + "Z" <= soon]
    missed = [m["slug"] for m in needed if not in_window(m)]
    st = {"last_full": now.strftime(fmt), "full": len(full), "window": sum(map(in_window, full)),
          "ours_next_hours": len(needed), "missed": len(missed), "missed_examples": missed[:5]}
    if missed:
        st["fallback_until"] = (now + timedelta(hours=6)).strftime(fmt)
        print(f"WARN Polymarket US 14-day shortcut missed {len(missed)} of {len(needed)} markets (e.g. {missed[:3]}); "
              f"using the full download for 6 hours", file=sys.stderr)
    print(f"Polymarket US: full check, {len(full)} markets; shortcut would get {st['window']} and miss {len(missed)}")
    PM_STATE.parent.mkdir(parents=True, exist_ok=True)
    PM_STATE.write_text(json.dumps(st, indent=1))
    return full


def pmus_quotes(m):
    """(yes_bid, yes_ask, no_bid, no_ask) from the listing's long/short quotes (each is that side's best ask)."""
    sides = m.get("marketSides") or []
    if len(sides) != 2:
        return None
    ya = num((sides[0].get("quote") or {}).get("value"))
    na = num((sides[1].get("quote") or {}).get("value"))
    if ya is None or na is None:
        return None
    return round(1 - na, 4), ya, round(1 - ya, 4), na


SLUG = re.compile(r"([a-z]+)-([a-z]+)-([a-z0-9]+)-([a-z0-9]+)-(\d{4}-\d{2}-\d{2})(?:-(.*))?$")


def pmus_rows(sport, ts, markets):
    cfg = SPORTS[sport]
    mine = []
    for m in markets:
        s = SLUG.match(m.get("slug", ""))
        if s and s[2] == cfg["pm"]:
            mine.append((m, s))
    # team names per slug code, from the moneyline markets' team objects (college needs names; pros use codes)
    names = {}
    for m, s in mine:
        if s[1] == "aec" and not s[6]:
            for code, side in zip((s[3], s[4]), m.get("marketSides") or []):
                names[code] = (side.get("team") or {}).get("name") or side.get("description") or code
    if cfg.get("soccer"):  # names from the 3-way result markets (atc-...-<code>)
        for m, s in mine:
            if s[1] == "atc" and s[6] in (s[3], s[4]):
                for side in m.get("marketSides") or []:
                    t = side.get("team") or {}
                    if t.get("name"):
                        names[s[6]] = t["name"]
        games = {}
        for m, s in mine:
            if s[3] in names and s[4] in names:
                games.setdefault(s[5], set()).add(((s[3], names[s[3]]), (s[4], names[s[4]])))
                if m.get("gameStartTime"):
                    SOCCER_KICKOFF[(sport, s[5], s[3], s[4])] = m["gameStartTime"]
        SOCCER_PM_GAMES[sport] = {d: sorted(v) for d, v in games.items()}
    if cfg["college"] or cfg.get("named"):
        # moneylines listed before the listing window: fetch them by slug once per game for the team names
        missing = {(s[3], s[4], s[5]) for m, s in mine if s[3] not in names or s[4] not in names}
        for a, h, date in missing:
            d = get(f"{PMUS}/v1/market/slug/aec-{cfg['pm']}-{a}-{h}-{date}", retries=1) or {}
            for code, side in zip((a, h), (d.get("market") or d).get("marketSides") or []):
                names[code] = (side.get("team") or {}).get("name") or code
    if cfg.get("named"):
        games = {}
        for m, s in mine:
            if s[3] in names and s[4] in names:
                games.setdefault(s[5], set()).add(((s[3], names[s[3]]), (s[4], names[s[4]])))
        NAMED_PM_GAMES[sport] = {d: sorted(v) for d, v in games.items()}
    rows = []
    for m, s in mine:
        kind, a, h, date, rest = s[1], s[3], s[4], s[5], s[6] or ""
        if (cfg["college"] or cfg.get("soccer") or cfg.get("named")) and (a not in names or h not in names):
            continue
        if cfg.get("soccer") and kind not in ("asc", "tsc"):
            continue
        ka, kh = team_key(sport, a, names.get(a)), team_key(sport, h, names.get(h))
        g = Game(sport, date, {ka, kh})
        if not g.canon:
            continue
        note_game(sport, "polymarket_us", g, (a, h))
        quotes = pmus_quotes(m)
        if not quotes:
            continue
        q = m.get("question", "")
        r = {"ts_utc": ts, "venue": "polymarket_us", "sport": sport, "market_id": m["slug"], "game_date": date,
             "teams": g.teams, "market_type": "", "player": "", "line": None,
             "yes_bid": quotes[0], "yes_ask": quotes[1], "no_bid": quotes[2], "no_ask": quotes[3],
             "volume": "", "fee_coef": min(num(m.get("feeCoefficient")) or PMUS_FEE_DEFAULT, PMUS_API_FEE),
             "event_time": m.get("gameStartTime"), "title": q, "flipped": 0}
        if kind == "astatc" and cfg["pm_props"]:  # ...-pts-jaybro-gte10  ("at least 10" == "> 9.5")
            p = re.match(r"([a-z0-9]+)-[a-z0-9]+-gte(\d+)$", rest)
            name = re.match(r"Will (.+?) (?:record|throw|score) ", q)
            if not p or p[1] not in cfg["pm_props"] or not name:
                continue
            r.update(market_type=cfg["pm_props"][p[1]], player=name[1], line=int(p[2]) - 0.5)
        elif kind == "tsc":  # full-game total only: ...-216pt5
            t = re.match(r"(\d+)pt(\d)$", rest)
            if not t:
                continue
            r.update(market_type="totals", line=float(f"{t[1]}.{t[2]}"))
        elif kind == "aec" and rest == "":  # moneyline; side 0 = first team in the slug
            r["market_type"] = "margin"
            r = set_margin(r, g.canon, ka, 0.0)
        elif kind == "asc":  # full-game spread: ...-neg-5pt5 / ...-pos-1pt5; subject = first team in the slug
            t = re.match(r"(neg|pos)-(\d+)pt(\d)$", rest)
            if not t:
                continue
            x = float(f"{t[2]}.{t[3]}")
            r["market_type"] = "margin"
            if t[1] == "neg":  # subject -X: subject wins by > X
                r = set_margin(r, g.canon, ka, x)
            else:  # subject +X covers  <=>  NOT(opponent wins by > X)
                r = flip(set_margin(r, g.canon, kh, x))
        else:
            continue
        rows.append(r)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sports", default=",".join(SPORTS), help="comma list from: " + ",".join(SPORTS))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--horizon-hours", type=float, default=48, help="keep markets whose game starts within this many hours")
    ap.add_argument("--no-detect", action="store_true", help="skip the gap detector / depth / opportunity log")
    a = ap.parse_args()
    sports = [s for s in a.sports.split(",") if s in SPORTS]
    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    pm_all = pmus_markets(now, a.horizon_hours)
    rows = []
    GAMES_SEEN.clear()
    for sp in sports:
        pm_rows = pmus_rows(sp, ts, pm_all)  # first: soccer matching needs the Polymarket US games
        rows += kalshi_rows(sp, ts) + pm_rows
    rows = player_guard(game_guard(rows))
    cutoff = now + timedelta(hours=a.horizon_hours)

    def soon(r):
        try:
            return datetime.fromisoformat(re.sub(r"\.\d+", "", r["event_time"]).replace("Z", "+00:00")) <= cutoff
        except Exception:  # noqa: BLE001
            return False
    rows = [r for r in rows if soon(r)]

    for sp in sports:
        sr = [r for r in rows if r["sport"] == sp]
        g = {v: {(r["game_date"], r["teams"]) for r in sr if r["venue"] == v} for v in ("kalshi", "polymarket_us")}
        both = g["kalshi"] & g["polymarket_us"]
        types = sorted({r["market_type"] for r in sr})
        print(f"{sp:<5} rows K {sum(r['venue'] == 'kalshi' for r in sr):>5} / PM-US {sum(r['venue'] == 'polymarket_us' for r in sr):>5}"
              f" | games both {len(both)}, only K {len(g['kalshi'] - both)}, only PM-US {len(g['polymarket_us'] - both)} | {','.join(types)}")
        if g["kalshi"] - both or g["polymarket_us"] - both:
            print(f"      only K: {sorted(g['kalshi'] - both)[:6]}  only PM-US: {sorted(g['polymarket_us'] - both)[:6]}")
    print(f"total rows: {len(rows)}")
    if a.dry_run or not rows:
        return
    # The trader runs every ~2 min, but the full price snapshot is saved only every ~5 min: the research doesn't need
    # finer detail, and each saved snapshot (~110 KB) grows the repo (it was ~65 MB/day at one per 5 min).
    try:
        last_saved = datetime.fromisoformat(SNAP_STATE.read_text().strip().replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        last_saved = None
    if last_saved is None or now - last_saved >= SAVE_SNAPSHOT_EVERY or last_saved.date() != now.date():
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / f"prices_us_{now:%Y-%m-%d}.csv.gz"  # Kalshi + Polymarket US (older prices_<date> files are Kalshi + international)
        n = 1
        while path.exists() and gzip.open(path, "rt").readline().strip() != ",".join(FIELDS):
            n += 1  # columns changed since this file was started: begin a new file rather than mixing layouts
            path = OUT_DIR / f"prices_us_{now:%Y-%m-%d}_{n}.csv.gz"
        new = not path.exists()
        with gzip.open(path, "at", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerows(rows)
        SNAP_STATE.parent.mkdir(parents=True, exist_ok=True)
        SNAP_STATE.write_text(ts)
        print(f"appended to {path}")
    else:
        print(f"price snapshot not saved this run (last saved {last_saved:%H:%M:%S}Z; saved every ~5 min)")
    if not a.no_detect:
        import find_arbs
        import maker_sim
        # min_net=-0.01: near-misses get depth-checked too, so the learner sees what didn't work, not just what did
        opps = find_arbs.detect_and_log(rows, ts, fetch_depth=True, min_net=-0.01)
        plans = maker_sim.step(rows, ts)  # paper test of resting Kalshi orders hedged on Polymarket US
        try:
            import reverse_sim
            reverse_sim.step(rows, ts)  # reverse direction: rest on Polymarket US, hedge on Kalshi (watched on the server)
        except Exception as e:  # noqa: BLE001
            print(f"WARN reverse plans: {e}", file=sys.stderr)
        try:
            import gap_scanner
            gap_scanner.write_watchlist(rows, ts)  # closest pairs, re-priced every few seconds by the Oracle server
        except Exception as e:  # noqa: BLE001
            print(f"WARN gap watch list: {e}", file=sys.stderr)
        try:
            import learn
            learn.update(ts)  # re-learn from every outcome so far, before the trader decides
        except Exception as e:  # noqa: BLE001
            print(f"WARN learn: {e}", file=sys.stderr)
        try:
            maker_sim.record_order_delay(ts, (datetime.now(timezone.utc) - now).total_seconds())  # when orders would go out
        except Exception as e:  # noqa: BLE001
            print(f"WARN order delay: {e}", file=sys.stderr)
        try:
            import trader
            trader.cycle(opps, plans, ts)  # practice mode: applies config/trading_rules.json, builds orders, sends nothing
        except Exception as e:  # noqa: BLE001  (the trader must never break price collection)
            print(f"WARN trader: {e}", file=sys.stderr)
        try:
            import dashboard_export
            dashboard_export.remember_names(ROOT / "data" / "paper")  # game/player names for the dashboard
        except Exception as e:  # noqa: BLE001
            print(f"WARN names: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
