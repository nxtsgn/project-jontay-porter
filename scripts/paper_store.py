"""Keeps the big append-only practice logs under GitHub's 100 MB per-file limit.

Rows older than KEEP_DAYS move out of data/paper/<name>.csv into one gzipped file per UTC day,
data/paper/archive/<stem>/<YYYY-MM-DD>.csv.gz (written once; a late row for an archived day is merged in).
read_rows() gives archive + live rows in order, so readers see the full history exactly as before.

Why (2026-12-12): taker_candidates.csv hit 100 MB, GitHub refused every price-data push and the collector was down ~13 h.

    python scripts/paper_store.py rotate   # run by the collector before it commits
    python scripts/paper_store.py check    # exit 1 if any data file is too close to the limit
"""
import csv
import gzip
import io
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PAPER = Path(__file__).resolve().parent.parent / "data" / "paper"
ARCHIVE = PAPER / "archive"
# file -> (timestamp column, days kept in the live file)
ROTATED = {
    "taker_candidates.csv": ("ts_utc", 3),  # ~4 MB/day
    "trader_orders.csv": ("ts_utc", 7),  # ~2 MB/day, up to 6; trader reads it for practice P&L
    "maker_outcomes.csv": ("placed_ts", 7),  # ~2 MB/day; maker_sim rewrites recent rows when the hedger log disagrees
}
LIMIT_BYTES = 90 * 1024 * 1024  # GitHub rejects files over 100 MiB; stop well short of it

csv.field_size_limit(sys.maxsize)


def _read_gz(p):
    with gzip.open(p, "rt", newline="") as fh:
        return list(csv.DictReader(fh))


# Rows that pair two DIFFERENT games are false results and are left out of every reader (learner, fill-rate ranking,
# trader, dashboards, post-mortems). The files themselves are not edited. Until 2026-12-21 the collector keyed college
# games by one team + date, so a team with two games on one date had them mixed (collect_prices.college_guard now
# prevents it). Each group below lists one team's games on that date; each inner list holds the ids of ONE game on
# both venues. A row naming more than one game of a group is mixed.
MIXED_GAMES = [
    # San Francisco women, 2026-12-19: Ball State and Idaho State. $1,374 of $1,379 paper profit on unpicked orders
    # since going live came from mixing them; the real bot placed 10 such orders (none filled).
    [["-26DEC19BALLSF", "wcbb-sf-ballst-2026-12-19"], ["-26DEC19IDSTSF", "wcbb-sf-idhst-2026-12-19"]],
    # Soccer, matched by name similarity: a second Kalshi game got the same key as a real pairing (found 2026-12-21).
    [["-26DEC12STKWBA", "eflch-sto-wba-2026-12-12"], ["-26DEC12WHUBRC"]],
    [["-26DEC13ATMVCF", "lal-atm-val-2026-12-13"], ["-26DEC13RMAOSA"]],
    [["-26DEC13INTTOR", "sea-int-tor-2026-12-13"], ["-26DEC13NAPACM"]],
]
KALSHI_EVENT = re.compile(r"\bKX[A-Z0-9]+-(\d\d[A-Z]{3}\d\d[A-Z0-9]+)")


# Two players with one name on one team, paired with each other before the jersey number was kept in the pairing name
# (2026-12-22): Kalshi's Vancouver Elias Pettersson #25 (VANEPETTERSSON25) was paired with Polymarket US's #40
# ('elipet', the only Pettersson Polymarket US listed) and with Kalshi's #40, Dec 14 and 16. Rows naming #25 are left
# out; #40-with-#40 rows were correct and stay.
MIXED_PLAYERS = ["-VANEPETTERSSON25"]


def mixed_game(row):
    """True if the row pairs two different games (two Kalshi events, or two games of a MIXED_GAMES group) or names a
    player in MIXED_PLAYERS."""
    text = "|".join(str(v) for v in row.values() if v)
    if len(set(KALSHI_EVENT.findall(text))) > 1 or any(x in text for x in MIXED_PLAYERS):
        return True
    return any(sum(any(x in text for x in ids) for ids in group) > 1 for group in MIXED_GAMES)


def clean(rows):
    return [r for r in rows if not mixed_game(r)]


# Not filtered: trader_ledger.csv records practice trades the trader actually took (7 on mixed games: two SF losses,
# five soccer wins, about -$16 net); dropping them would hide losses, and the trader rewrites that file from what it reads.
KEEP_MIXED = {"trader_ledger.csv"}


def read_rows(path, keep_mixed=False):
    """All rows of a data/paper CSV, archived days first, then the live file, without rows that mix two games (see
    MIXED_GAMES; keep_mixed=True, or a KEEP_MIXED file, keeps them: use it before rewriting a file). [] if neither exists."""
    path = Path(path)
    rows = []
    if path.name in ROTATED:
        d = path.parent / "archive" / path.stem
        for p in (sorted(d.glob("*.csv.gz")) if d.exists() else []):
            rows.extend(_read_gz(p))
    if path.exists():
        with path.open(newline="") as fh:
            rows.extend(csv.DictReader(fh))
    return rows if keep_mixed or path.name in KEEP_MIXED else clean(rows)


def _write_gz(p, fields, rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    tmp = p.with_suffix(".tmp")
    with gzip.GzipFile(tmp, "wb", mtime=0) as fh:  # mtime=0: same rows give the same bytes, so git sees no change
        fh.write(buf.getvalue().encode())
    tmp.replace(p)


def rotate(now=None, paper=None):
    """Move rows older than each file's KEEP days into per-day archives. Returns {name: rows moved}."""
    global PAPER, ARCHIVE
    if paper is not None:
        PAPER, ARCHIVE = Path(paper), Path(paper) / "archive"
    now = now or datetime.now(timezone.utc)
    moved = {}
    for name, (col, keep) in ROTATED.items():
        live = PAPER / name
        if not live.exists():
            continue
        cutoff = (now - timedelta(days=keep)).strftime("%Y-%m-%d")
        with live.open(newline="") as fh:  # rows are appended in time order: if the oldest is recent, nothing to do
            first = next(csv.DictReader(fh), None)
        if first is None or (first.get(col) or "")[:10] >= cutoff:
            continue
        with live.open(newline="") as fh:
            rd = csv.DictReader(fh)
            fields, rows = rd.fieldnames, list(rd)
        old = {}
        keep_rows = []
        for r in rows:
            day = (r.get(col) or "")[:10]
            if len(day) == 10 and day < cutoff:
                old.setdefault(day, []).append(r)
            else:
                keep_rows.append(r)
        if not old:
            continue
        d = ARCHIVE / live.stem
        d.mkdir(parents=True, exist_ok=True)
        for day, rs in sorted(old.items()):
            p = d / f"{day}.csv.gz"
            _write_gz(p, fields, (_read_gz(p) if p.exists() else []) + rs)
        tmp = live.with_suffix(".tmp")
        with tmp.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(keep_rows)
        tmp.replace(live)
        moved[name] = sum(len(v) for v in old.values())
    return moved


def too_big(root=None):
    root = Path(root or PAPER.parent)
    return [(p, p.stat().st_size) for p in root.rglob("*") if p.is_file() and p.stat().st_size > LIMIT_BYTES]


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "rotate"
    if cmd == "rotate":
        for n, k in rotate().items():
            print(f"paper_store: archived {k} rows of {n}")
    elif cmd == "check":
        big = too_big()
        for p, s in big:
            print(f"ERROR {p} is {s / 2**20:.1f} MiB (GitHub refuses files over 100 MiB)", file=sys.stderr)
        sys.exit(1 if big else 0)
