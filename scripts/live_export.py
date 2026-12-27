"""Export the LIVE (real money) results as small CSV tables for the private live dashboard on claude.ai.

Reads the Oracle server's live logs from --hedger DIR (copied over ssh; they are never published, this repo is public),
plus the paper data for names and the trader's own numbers. Only rows with mode=live count; dry-run rows in the same files are ignored.

Conservative: a contract left unhedged counts as a total loss of what it cost. The logs don't record how leftovers
settle, so it stays counted as lost here even if it later wins. Kalshi's and Polymarket US's own statements are the
final word on real profit.

    scp 'ubuntu@SERVER:~/hedger-data/live_*' /tmp/live-logs/
    git fetch --depth 1 --filter=blob:none origin +price-data:refs/remotes/origin/price-data
    mkdir -p /tmp/pd/data/paper && git archive origin/price-data:data/paper | tar -x -C /tmp/pd/data/paper
    python scripts/live_export.py --data /tmp/pd/data --hedger /tmp/live-logs --out /tmp/live
"""
import argparse
import csv
import io
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dashboard_export as de  # noqa: E402
import live_results  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WENT_LIVE = "2026-12-17T17:26:56Z"
ORDER_LIFE = timedelta(minutes=15)  # live_runner.ORDER_LIFE_S: Kalshi expires a resting order by itself after this
_f = de._f


def _t(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def _iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def read_hedger(name, folder):
    p = Path(folder) / name
    return p.read_text() if p.exists() else ""


def live_rows(text):
    return [r for r in csv.DictReader(io.StringIO(text)) if r.get("mode") == "live"]


LEAGUES = [("KXNCAAWB", "women's college basketball"), ("KXNCAAMB", "men's college basketball"),
           ("KXNCAAF", "college football"), ("KXNBA", "NBA"), ("KXNFL", "NFL"), ("KXNHL", "NHL")]
PROPS = {"PTS": "points", "REB": "rebounds", "AST": "assists", "BLK": "blocks", "STL": "steals", "3PT": "threes",
         "PRA": "points + rebounds + assists", "GOAL": "goals", "REC": "receptions", "RECYDS": "receiving yards",
         "RSHYDS": "rushing yards", "PASSYDS": "passing yards", "PASSTDS": "passing touchdowns"}


def describe(ticker):
    """("Jacksonville vs Georgia", "UGA wins by over 42.5 (women's college basketball)"), worded like Kalshi's own app:
    a ticker's 43 is Kalshi's "over 42.5", and a moneyline names the team that wins."""
    parts = ticker.split("-")
    series, event, last = parts[0], parts[1] if len(parts) > 1 else "", "-".join(parts[2:])
    prefix, league = next(((p, n) for p, n in LEAGUES if series.startswith(p)), ("", ""))
    m = re.fullmatch(r"([A-Z]+?)(\d+)", last)
    if series.endswith("SPREAD") and m:
        text = f"{m[1]} wins by over {int(m[2]) - 0.5:g}"
    elif series.endswith("TOTAL") and last.isdigit():
        text = f"Total over {int(last) - 0.5:g}"
    elif series.endswith("GAME"):
        text = f"{last} wins"
    elif prefix and series[len(prefix):] in PROPS and len(parts) == 4:
        player = re.sub(r"\d+$", "", parts[2])
        teams = re.sub(r"^\d\d[A-Z]{3}\d\d", "", event)
        team = next((player[:n] for n in (3, 2) if teams.startswith(player[:n]) or teams.endswith(player[:n])), "")
        name = player[len(team):]
        text = f"{name[:1]}. {name[1:].title()} {parts[3]}+ {PROPS[series[len(prefix):]]}"
    else:
        text = f"{series} {last}".strip()
    return de.game_names(ticker)[0] or ticker, f"{text} ({league})" if league else text


def opposite(side):
    return {"yes": "no", "no": "yes"}.get(side, side)


def on_kalshi_terms(r):
    """(Kalshi ticker, side) that describe an order-log row. An order resting on Polymarket US is worded by the Kalshi market that
    hedges it: we are on the other side of the hedge. (The venues' own yes/no can point opposite ways, so its own side won't do.)"""
    m = re.search(r"hedge (KX\S+) (yes|no) (?:<=|no answer)", r.get("detail") or "")
    return (m[1], opposite(m[2])) if r.get("venue") == "polymarket_us" and m else (r["market"], r["side"])


def fill_table(rows):
    """One row per Kalshi fill, counted conservatively (live_results.per_fill adds up retries)."""
    out = []
    for x in live_results.per_fill(rows):
        a, left, locked = x["first"], round(x["left"], 2), x["locked"]
        who, market = describe(live_results.pair(x["ticker"], a["hedge_market"])[0])
        side = x["side"] if live_results.on_kalshi(x["ticker"]) else opposite(a["hedge_side"])
        out.append(dict(
            fill_time=_iso(x["filled_at"]), who=who, market=market, ticker=x["ticker"], side=side, fill_price=x["px"],
            filled=round(x["qty"], 2), hedge_market=a["hedge_market"], hedge_side=a["hedge_side"],
            hedge_price=round(x["spend"] / x["hedged"], 4) if x["hedged"] else "", hedged=round(x["hedged"], 2), unhedged=left,
            seconds_to_hedge=x["rows"][-1]["seconds_to_hedge"] if not left and len(x["rows"]) == 1 else "",
            fees=round(x["fees"], 4), locked=round(locked, 2), open_risk=round(left * x["px"], 2),
            counted_as=round(locked - left * x["px"], 2),
            status="Hedged" if not left else ("Partly hedged" if x["hedged"] else "Unhedged"), game_start=x["event_time"],
            order_id=a["kalshi_order_id"], fill_id=x["fill_id"]))
    return sorted(out, key=lambda r: r["fill_time"], reverse=True)


def order_table(rows, fills, as_of):
    """One row per resting order sent (to Kalshi, or since 2026-12-27 to Polymarket US), with what became of it as of the bot's last heartbeat."""
    got = defaultdict(float)
    for f in fills:
        got[f["order_id"]] += f["filled"]
    cancels = {r["order_id"]: r for r in rows if r["action"] == "cancel" and r["ok"] == "1"}
    sweeps = [r for r in rows if r["action"] == "cancel_all" and r["ok"] == "1"]
    out = []
    for r in rows:
        if r["action"] != "place":
            continue
        kalshi, side = on_kalshi_terms(r)
        who, market = describe(kalshi)
        qty, filled = _f(r["qty"]), round(got.get(r["order_id"], 0.0), 2) if r["order_id"] else 0.0
        ends = _iso(_t(r["ts"]) + ORDER_LIFE)
        sweep = next((s for s in sweeps if r["ts"] <= s["ts"] <= ends), None)
        why = ""
        if r["ok"] != "1":
            state, why = "Refused", r["detail"]
        elif filled >= qty - 0.005:
            state = "Filled"
        elif r["order_id"] in cancels:
            state, why = "Cancelled", cancels[r["order_id"]]["detail"]
        elif sweep:
            state, why = "Cancelled", sweep["detail"]
        elif as_of > ends:
            state = "Expired"
        else:
            state = "Resting"
        if filled and state != "Filled":
            state += ", part filled"
        out.append(dict(sent_at=r["ts"], who=who, market=market, ticker=r["market"], side=side, price=r["price"],
                        contracts=qty, cost=round(qty * _f(r["price"]), 2), filled=filled, state=state, why=why,
                        order_id=r["order_id"] or f"none-{r['ts']}"))
    return sorted(out, key=lambda r: r["sent_at"], reverse=True)


def skip_table(rows):
    """Orders the trader picked but the live runner didn't send, by reason."""
    def short(d):
        if "no edge" in d or "over its limit" in d:
            return "The hedge price had moved, no profit left"
        if "buying power" in d:
            return "Not enough Polymarket US cash"
        if "hedge book" in d:
            return "Couldn't read the hedge's order book"
        if "(limit" in d:
            return "At the limit for open hedges on one game" if "this game" in d else \
                "At the limit for player props" if "props" in d else "At the limit for open hedges"
        if d.startswith("game "):
            return "The game is off or has started" if d.startswith(("game off", "game started")) else "Couldn't confirm the game is still on"
        return "Not enough Kalshi cash on that exchange" if re.search(r"exchange|shard|cash", d, re.I) else d[:80] or "Other"
    n, last = Counter(), {}
    for r in rows:
        if r["action"] == "skip":
            k = short(r["detail"])
            n[k] += 1
            last[k] = max(last.get(k, ""), r["ts"])
    return [dict(reason=k, count=v, last=last[k]) for k, v in n.most_common()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="the data/ folder from the price-data branch")
    ap.add_argument("--hedger", required=True, help="folder with a copy of the server's live_* logs")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    d, out = Path(a.data), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    de.load_names(d / "paper")
    raw = read_hedger("live_status.json", a.hedger)
    if not raw:
        sys.exit("no live_status.json in --hedger")
    st = json.loads(raw)
    rows = live_rows(read_hedger("live_orders.csv", a.hedger))
    if st.get("results_error"):  # better an old dashboard than one that hides a loss
        sys.exit(f"not exported, the bot says its results can't be trusted: {st['results_error']}")
    fills = fill_table([r for r in live_results.parse(read_hedger("live_fills.csv", a.hedger)) if r["mode"] == "live"])
    orders = order_table(rows, fills, st["at"])
    resting = [o for o in orders if o["state"].startswith("Resting")]
    rules = json.loads((ROOT / "config" / "trading_rules.json").read_text())
    runs = [r for r in de._read(d, "trader_runs.csv") if r["ts_utc"] >= WENT_LIVE]
    last = runs[-1] if runs else {}
    real = st.get("real") or {}  # written by the runner once its limits use real results
    k = _f(real.get("bet_size") or last.get("scale")) or 1.0
    secs = [_f(f["seconds_to_hedge"]) for f in fills if f["seconds_to_hedge"] != ""]
    killed = st.get("killed")
    sent = [o for o in orders if o["state"] != "Refused"]
    summary = dict(
        bot_at=st["at"], mode=st["mode"], state="stopped" if killed else ("live" if st["mode"] == "live" else "dry run"),
        killed_reason=(killed or {}).get("reason", "") if isinstance(killed, dict) else (killed or ""), went_live=WENT_LIVE,
        resting=st["resting"], resting_cost=round(sum((o["contracts"] - o["filled"]) * _f(o["price"]) for o in resting), 2),
        waiting_for_hedge=st["unhedged_contracts"], orders_sent=len(sent), orders_refused=len(orders) - len(sent),
        fills=len(fills), contracts_filled=round(sum(f["filled"] for f in fills), 2),
        fills_hedged=sum(f["status"] == "Hedged" for f in fills), locked=round(sum(f["locked"] for f in fills), 2),
        unhedged_contracts=round(sum(f["unhedged"] for f in fills), 2),
        open_risk=round(sum(f["open_risk"] for f in fills), 2), fees=round(sum(f["fees"] for f in fills), 2),
        result=round(sum(f["counted_as"] for f in fills), 2),
        median_seconds_to_hedge=round(statistics.median(secs), 1) if secs else "",
        trader_last_run=last.get("ts_utc", ""), trader_status=last.get("status", ""), trader_runs=len(runs),
        trader_looked_at=int(sum(_f(r["maker_candidates"]) for r in runs)), trader_picked=int(sum(_f(r["maker_accepted"]) for r in runs)),
        bet_scale=k, paper_equity=last.get("equity", ""), max_per_side=round(rules["per_hedge"]["max_cost_per_leg"] * k, 2),
        max_unhedged=real.get("max_unhedged", round(rules["portfolio"]["max_unhedged_exposure"], 2)),
        daily_loss_stop=round(rules["loss_limits"]["daily_loss_stop"] * k, 2),
        drawdown_kill=round(rules["loss_limits"]["total_drawdown_kill"] * k, 2),
        limits_from="real" if real else "paper", today=real.get("today", ""), below_high=real.get("below_high", ""),
        max_unhedged_seconds=rules["portfolio"].get("max_unhedged_seconds", "") if real else 120,
        slowest_hedge=max(secs) if secs else "", fill_feed={True: "on", False: "off"}.get(st.get("fill_feed"), ""))
    de._write(out, "live_summary.csv", [summary], list(summary))
    de._write(out, "live_orders.csv", orders, ["sent_at", "who", "market", "ticker", "side", "price", "contracts", "cost", "filled",
                                               "state", "why", "order_id"])
    de._write(out, "live_fills.csv", fills, ["fill_time", "who", "market", "ticker", "side", "fill_price", "filled", "hedge_market",
                                             "hedge_side", "hedge_price", "hedged", "unhedged", "seconds_to_hedge", "fees", "locked",
                                             "open_risk", "counted_as", "status", "game_start", "order_id", "fill_id"])
    de._write(out, "live_skips.csv", skip_table(rows), ["reason", "count", "last"])
    cum, curve = 0.0, [dict(time=WENT_LIVE, result=0.0)]
    for f in reversed(fills):
        cum += f["counted_as"]
        curve.append(dict(time=f["fill_time"], result=round(cum, 2)))
    curve.append(dict(time=st["at"], result=round(cum, 2)))
    de._write(out, "live_equity.csv", curve, ["time", "result"])
    rej = Counter()
    for r in runs:
        rej.update(json.loads(r.get("rejections") or "{}"))
    de._write(out, "live_rejections.csv", [dict(reason=r, count=n) for r, n in rej.most_common()], ["reason", "count"])
    print(f"live: {summary['state']} at {st['at']}, {len(sent)} orders sent, {len(fills)} fills, result ${summary['result']:+.2f}")


if __name__ == "__main__":
    main()
