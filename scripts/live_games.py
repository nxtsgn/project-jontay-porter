"""Is a game still on? Used by live_runner.py before it places an order and while it holds a position.

Both venues' public data say so: Polymarket US's event has a `period` (NS not started, POST postponed, CAN cancelled, SUS
suspended, ...) and Kalshi's milestone a `status` (scheduled / not_started, postponed, cancelled, ...). A postponed game can
also go back to "scheduled" with a new date, so a start that has left the date in the market's own name counts as postponed
too (checked 2026-12-17 on 875 games since November: none falls outside the window without being moved).

state(game) is one of
    pre      both venues say it hasn't started and is on: orders are allowed
    started  running or over: no new orders
    off      either venue says postponed, cancelled or abandoned, or it moved to another day, or the two venues' start
             times differ by more than an hour (then they may not be the same game: added 2026-12-21 after a college
             team's two games on one date were paired; 171 of 171 games on both venues that day had identical starts)
    unknown  not read yet, not readable, or a word we don't know: no new orders
"""
import gzip
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
PMUS = "https://gateway.polymarket.us"
REFRESH_S, RETRY_S, FRESH_S = 60, 15, 5 * 60  # re-read a game every minute; an answer older than 5 min is no answer
PRE = {"scheduled", "not_started"}
STARTED = {"live", "inprogress", "in_progress", "complete", "completed", "closed", "finished", "ended"}
OFF = {"postponed", "cancelled", "canceled", "abandoned"}
PM_OFF = {"POST", "PPD", "CAN", "CANC", "ABD"}
PM_HOLD = {"", "SUS", "INT", "DEL", "NONE"}  # suspended or unclear: neither on nor off
PM_SLUG = re.compile(r"^([a-z0-9]+)-(.+?-(\d{4}-\d\d-\d\d))(?:-|$)")
GAME_LINES = {"aec", "asc", "tsc"}  # moneyline, spread, total; everything else (astatc) is a player prop


def game_of(slug):
    """'asc-cbb-gcan-fl-2026-12-18-pos-33pt5' -> 'cbb-gcan-fl-2026-12-18' (Polymarket US's event), or None."""
    m = PM_SLUG.match(slug or "")
    return m.group(2) if m else None


def is_prop(slug):
    """Anything not known to be a game line counts as a prop (the tighter cap)."""
    return (slug or "").split("-")[0] not in GAME_LINES


def kalshi_event(ticker):
    return "-".join(ticker.split("-")[:2])


def watch_key(ticker, slug):
    """'<Polymarket US game>|<Kalshi event>': what GameWatch reads, one per pairing of the two venues' games."""
    return f"{game_of(slug)}|{kalshi_event(ticker)}"


def moved(game, start):
    """True if a start time has left the game's own (US) date: before that day, or after noon UTC the day after."""
    day = datetime.strptime(game[-10:], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    t = datetime.strptime(start[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    return not day <= t <= day + 36 * 3600


def kalshi_state(game, milestones):
    """(state, why) from Kalshi's milestones for one event."""
    out = []
    for m in milestones:
        word, start = str((m.get("details") or {}).get("status")).lower(), m.get("start_date") or ""
        if word in OFF:
            return "off", f"Kalshi says {word}"
        if len(start) >= 19 and moved(game, start):
            return "off", f"Kalshi moved it to {start}"
        out.append("pre" if word in PRE and len(start) >= 19 else "started" if word in STARTED else "unknown")
    if not out:
        return "unknown", "Kalshi lists no game for it"
    worst = "unknown" if "unknown" in out else "started" if "started" in out else "pre"
    return worst, "" if worst == "pre" else f"Kalshi: {worst}"


def pmus_state(game, event):
    """(state, why) from Polymarket US's event."""
    word, start = str(event.get("period")).upper(), event.get("startTime") or ""
    if word in PM_OFF:
        return "off", f"Polymarket US says {word}"
    if len(start) >= 19 and moved(game, start):
        return "off", f"Polymarket US moved it to {start}"
    if word in PM_HOLD or len(start) < 19:
        return "unknown", f"Polymarket US: {word}"
    if word != "NS" or event.get("closed") or event.get("live") or event.get("ended"):
        return "started", f"Polymarket US: {word}"
    return "pre", ""


def combine(a, b):
    """Off beats everything, then unknown, then started: an order needs both venues to say the game is on."""
    for s in ("off", "unknown", "started"):
        for st, why in (a, b):
            if st == s:
                return st, why
    return "pre", ""


def refused():
    """The reverse runner installs its rate-limit handler here."""


def before(url):
    """Called before every request. live_runner makes it wait its turn when the bot rests orders on Polymarket US."""


def get(url, timeout=8):
    """Compressed: a Polymarket US event with every market in it is 550 kB, 23 kB gzipped."""
    before(url)
    req = urllib.request.Request(url, headers={"User-Agent": "jontay-live-runner", "Accept": "application/json",
                                               "Accept-Encoding": "gzip"})
    try:
        response = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 429 and url.startswith(PMUS):
            refused()
        raise
    with response as r:
        raw = r.read()
        return json.loads(gzip.decompress(raw) if r.headers.get("Content-Encoding") == "gzip" else raw)


SAME_GAME_S = 60 * 60  # the venues' start times for one game agree to the minute; further apart is another game


def different_games(milestones, event):
    """Why the Kalshi event and the Polymarket US game look like two different games (or "")."""
    def t(x):
        return datetime.strptime(x[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    ps = event.get("startTime") or ""
    ks = [m.get("start_date") or "" for m in milestones]
    ks = [k for k in ks if len(k) >= 19]
    if len(ps) < 19 or not ks:
        return ""
    if any(abs(t(k) - t(ps)) > SAME_GAME_S for k in ks):
        return f"start times differ (Kalshi {', '.join(ks)}, Polymarket US {ps}): may not be the same game"
    return ""


def read(game, event, get=get):
    """One game from both venues. A venue that can't be read is 'unknown'; the other may still say 'off'."""
    raw = {}

    def one(fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            return "unknown", f"can't read its status: {e!r}"[:160]

    def kal():
        raw["k"] = get(f"{KALSHI}/milestones?{q}")["milestones"]
        return kalshi_state(game, raw["k"])

    def pm():
        raw["p"] = get(f"{PMUS}/v1/events/slug/{game}")["event"]
        return pmus_state(game, raw["p"])
    q = urllib.parse.urlencode({"limit": 20, "related_event_ticker": event})
    state = combine(one(kal), one(pm))
    if state[0] != "off" and "k" in raw and "p" in raw:
        try:
            why = different_games(raw["k"], raw["p"])
        except Exception as e:  # noqa: BLE001  (unparseable time: don't call it on)
            return "unknown", f"can't compare start times: {e!r}"[:160]
        if why:
            return "off", why
    return state


class GameWatch(threading.Thread):
    """Keeps the status of the games it is asked about fresh, on its own thread so a slow answer never delays a hedge."""

    def __init__(self, read=read, clock=time.time):
        super().__init__(daemon=True, name="game-watch")
        self._read, self.clock = read, clock
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.want, self.seen = {}, {}  # game -> Kalshi event ticker; game -> (read at, state, why)

    def watch(self, games):
        with self.lock:
            new = set(games) - set(self.want)
            self.want = dict(games)
            self.seen = {g: v for g, v in self.seen.items() if g in games}
        if new:
            self.wake.set()

    def state(self, game):
        with self.lock:
            t, s, why = self.seen.get(game, (None, "unknown", "game status not read yet"))
        if t is not None and self.clock() - t > FRESH_S:
            return "unknown", "game status is over 5 min old"
        return s, why

    def refresh(self):
        """Read every game that is due."""
        with self.lock:
            due = [(g, ev) for g, ev in self.want.items()
                   if g not in self.seen or self.clock() - self.seen[g][0] >= (RETRY_S if self.seen[g][1] == "unknown" else REFRESH_S)]
        for g, ev in due:
            s, why = self._read(g.split("|")[0], ev)  # a watch_key, or a bare game name
            with self.lock:
                if g in self.want:
                    self.seen[g] = (self.clock(), s, why)

    def run(self):
        while True:
            self.wake.wait(5)
            self.wake.clear()
            try:
                self.refresh()
            except Exception as e:  # noqa: BLE001  (answers go stale, which stops new orders)
                print(f"game watch: {e!r}", file=sys.stderr)
                time.sleep(5)
