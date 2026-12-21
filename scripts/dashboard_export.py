"""Export the paper data as small CSV tables for the private claude.ai dashboard (refreshed by Claude on request).
Conservative, same rules as progress_report.py: open unhedged contracts are a total loss until they settle, locked profit
on hedged-but-unsettled contracts is "unrealized" until both markets settle.

    git fetch --depth 1 --filter=blob:none origin +price-data:refs/remotes/origin/price-data && mkdir -p /tmp/pd && git archive origin/price-data data/paper | tar -x -C /tmp/pd
    python scripts/dashboard_export.py --data /tmp/pd/data --out /tmp/dash
"""
import argparse
import csv
import json
import re
import sys
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paper_store  # noqa: E402


START = {"kalshi": 50.0, "polymarket_us": 50.0}
try:  # money held back per venue, from the rules ($1 on Kalshi for fees, $0 on Polymarket US since 2026-11-17)
    _B = json.loads((Path(__file__).resolve().parent.parent / "config" / "trading_rules.json").read_text())["bankroll"]
    RESERVE = {v: float(_B.get(f"reserve_{v}", _B["reserve_per_venue"])) for v in ("kalshi", "polymarket_us")}
except Exception:  # noqa: BLE001
    RESERVE = {"kalshi": 0.0, "polymarket_us": 0.0}


_EVENTS = {}
NAMES_FILE = "event_names.csv"  # event -> names, saved by the collector (GitHub Actions can reach Kalshi; the cloud
                                # job that refreshes the dashboard may not), so the dashboard never has to look them up


def _event(ticker):
    return "-".join((ticker or "").split("-")[:2])


def load_names(paper_dir):
    p = Path(paper_dir) / NAMES_FILE
    if p.exists():
        for r in csv.DictReader(p.open()):
            if r["full"] or r["short"]:
                _EVENTS[r["event"]] = (r["full"], r["short"])


def remember_names(paper_dir, max_new=40):
    """Called by the collector every run: look up names for any filled or resting market not yet in event_names.csv."""
    paper_dir = Path(paper_dir)
    load_names(paper_dir)
    tickers = set()
    for name in ("maker_outcomes.csv", "maker_fills.csv"):
        f = paper_dir / name
        if f.exists():
            tickers |= {r["rest_id"] for r in csv.DictReader(f.open()) if _f(r.get("filled")) > 0}
    f = paper_dir / "trader_latest.csv"
    if f.exists():
        tickers |= {r["hedge_key"].split("|")[1] for r in csv.DictReader(f.open())
                    if r.get("strategy") == "maker" and r.get("hedge_key", "").count("|") == 3}
    new = []
    for ev in sorted({_event(t) for t in tickers} - set(_EVENTS))[:max_new]:
        full, short = game_names(ev + "-x")
        if full or short:
            new.append(dict(event=ev, full=full, short=short))
    if new:
        out = paper_dir / NAMES_FILE
        first = not out.exists()
        with out.open("a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["event", "full", "short"])
            if first:
                w.writeheader()
            w.writerows(new)
    return len(new)


def game_names(ticker):
    """(full game name, short "AAA|BBB") for a Kalshi market, from its event, e.g. ("Northwestern vs West Virginia",
    "NW|WVU"). The paper files don't keep team names for every row, so game lines would otherwise show no name."""
    ev = _event(ticker)  # series-date+teams, e.g. KXNBAPTS-26NOV13NYKIND
    if ev and ev not in _EVENTS:
        try:
            req = urllib.request.Request(f"https://api.elections.kalshi.com/trade-api/v2/events/{ev}",
                                         headers={"User-Agent": "project-jontay-porter/0.2 (read-only research)"})
            with urllib.request.urlopen(req, timeout=15) as r:
                e = json.load(r)["event"]
            short = re.sub(r"\s*\(.*\)\s*$", "", e.get("sub_title") or "")
            _EVENTS[ev] = (e.get("title", "").split(":")[0].strip(), "|".join(t.strip() for t in short.split(" vs ")))
        except Exception:  # noqa: BLE001
            _EVENTS[ev] = ("", "")
    return _EVENTS.get(ev, ("", ""))


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _read(d, name):
    return paper_store.read_rows(d / "paper" / name)  # live file + archived days


def _write(out, name, rows, fields):
    with (out / name).open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="the data/ folder from the price-data branch")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    d, out = Path(a.data), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    load_names(d / "paper")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # every collector run, from the paper log. (This used to unzip every saved price file, ~720 MB, only for their times,
    # which is why each refresh had to download the whole price-data branch.)
    stamps = {r["ts_utc"] for r in _read(d, "maker_runs.csv") if r.get("ts_utc")}

    outcomes, fills = _read(d, "maker_outcomes.csv"), _read(d, "maker_fills.csv")
    bags = {(b["placed_ts"], b["rest_id"]): _f(b["bag_pnl"]) for b in _read(d, "maker_bags.csv")}
    plans_now = {(p["rest_id"], p["rest_norm_side"], p["hedge_id"]): p for p in _read(d, "maker_plans.csv")}
    orders, runs = _read(d, "trader_orders.csv"), _read(d, "trader_runs.csv")

    chosen = {}
    for r in orders:
        if r["strategy"] == "maker" and r["leg"] == "rest":
            _, rid, side, hid = r["hedge_key"].split("|")
            chosen[(r["ts_utc"], rid, side, hid)] = _f(json.loads(r["payload"])["count"])

    # one row per filled plan, valued conservatively, at full size and at the size the practice trader chose
    tracked = {(o["placed_ts"], o["rest_id"]) for o in outcomes}
    filled = [dict(o, era="tracked") for o in outcomes if _f(o["filled"]) > 0]
    filled += [dict(r, era="before trader") for r in fills if (r["placed_ts"], r["rest_id"]) not in tracked]
    pos = []
    for o in filled:
        c = max(_f(o["contracts"]), 1)
        k = (o["placed_ts"], o["rest_id"], o["rest_norm_side"], o["hedge_id"])
        share = chosen[k] / c if k in chosen else 0.0
        q, locked = _f(o["unhedged_qty"]), _f(o["locked_pnl"])
        bag_key = (o["placed_ts"], o["rest_id"])
        settled_bag = bags.get(bag_key)
        game_over = o.get("event_time", "9999") < now
        full, short = game_names(o["rest_id"])
        open_risk = q * _f(o["rest_px"]) if q > 0 and settled_bag is None else 0.0
        # hedged contracts are locked in, but stay "unrealized" until the game is over and both sides have settled
        realized = (locked if game_over else 0.0) + (settled_bag or 0.0)
        unrealized = 0.0 if game_over else locked
        pos.append(dict(
            fill_time=o.get("first_fill_ts", "")[:19] + "Z" if o.get("first_fill_ts") else o.get("resolved_ts", ""),
            sport=o["sport"], market=o["market_type"], who=o.get("player") or full or o.get("teams", ""), teams=short or o.get("teams", ""),
            line=o.get("rest_line", ""), side=o.get("rest_norm_side", ""), game_start=o.get("event_time", ""), rest_price=_f(o["rest_px"]), filled=round(_f(o["filled"]), 2),
            hedged=round(_f(o["hedged_qty"]), 2), unhedged=round(q, 2), status=o["hedge_status"],
            locked=round(locked, 2), open_risk=round(open_risk, 2), realized=round(realized, 2),
            unrealized=round(unrealized, 2), conservative=round(realized + unrealized - open_risk, 2),
            in_rules="yes" if share else "no", rules_conservative=round((realized + unrealized - open_risk) * share, 2),
            state="open" if (open_risk or unrealized) else "settled", era=o["era"],
            _share=share, _realized=realized, _unrealized=unrealized, _open_risk=open_risk))
    _write(out, "positions.csv", pos, [c for c in pos[0] if not c.startswith("_")] if pos else
           ["fill_time", "sport", "market", "who", "teams", "line", "side", "game_start", "rest_price", "filled", "hedged", "unhedged", "status",
            "locked", "open_risk", "realized", "unrealized", "conservative", "in_rules", "rules_conservative", "state", "era"])

    # cumulative conservative P&L by fill time
    cum_full = cum_rules = 0.0
    curve = [dict(time=min(stamps) if stamps else now, full_size=0.0, within_rules=0.0)]
    for p in sorted(pos, key=lambda p: p["fill_time"]):
        cum_full += p["conservative"]
        cum_rules += p["rules_conservative"]
        curve.append(dict(time=p["fill_time"], full_size=round(cum_full, 2), within_rules=round(cum_rules, 2)))
    curve.append(dict(time=now, full_size=round(cum_full, 2), within_rules=round(cum_rules, 2)))
    _write(out, "equity.csv", curve, ["time", "full_size", "within_rules"])

    last = runs[-1] if runs else {}
    k = _f(last.get("scale")) or 1.0  # the trader's bet-size multiplier (grows with settled profit)
    in_use = {"kalshi": _f(last.get("deployed_kalshi")), "polymarket_us": _f(last.get("deployed_pmus"))}
    led = _read(d, "trader_ledger.csv")
    # instant hedges priced off an obviously bad quote (edge > 15c) aren't counted: see trading_rules.json max_plausible_edge_cents
    taker_real = sum(_f(h["pnl"]) for h in led if h.get("pnl") not in ("", None) and _f(h.get("net_per_contract")) <= 0.15)
    # within rules = only what the practice trader chose, at the size it chose (share of the full-size fill)
    rules = dict(realized=sum(p["_realized"] * p["_share"] for p in pos) + taker_real,
                 unrealized=sum(p["_unrealized"] * p["_share"] for p in pos),
                 open_risk=sum(p["_open_risk"] * p["_share"] for p in pos))
    full = dict(realized=sum(p["realized"] for p in pos) + taker_real, unrealized=sum(p["unrealized"] for p in pos),
                open_risk=sum(p["open_risk"] for p in pos))
    span_days = ((datetime.strptime(max(stamps)[:19], "%Y-%m-%dT%H:%M:%S") - datetime.strptime(min(stamps)[:19], "%Y-%m-%dT%H:%M:%S"))
                 .total_seconds() / 86400) if stamps else 0
    # Return over the last 30 days and the 30 before (by fill time), so the dashboard shows month-to-month results
    # instead of the total since Nov 10. "locked" is the hedged part only (no leftover luck).
    t_now = datetime.strptime(now[:19], "%Y-%m-%dT%H:%M:%S")
    cut1 = (t_now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
    cut2 = (t_now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S")

    def window(view, lo, hi):
        ps = [p for p in pos if lo <= p["fill_time"][:19] < hi and (view == "full_size" or p["_share"])]
        share = (lambda p: 1.0) if view == "full_size" else (lambda p: p["_share"])
        taker = sum(_f(h["pnl"]) for h in led if h.get("pnl") not in ("", None) and _f(h.get("net_per_contract")) <= 0.15
                    and lo <= h["ts_utc"][:19] < hi)
        return dict(ret=round(sum(p["conservative"] * share(p) for p in ps) + taker, 2),
                    locked=round(sum(p["locked"] * share(p) for p in ps) + taker, 2), fills=len(ps))

    summary = []
    for view, m in (("within_rules", rules), ("full_size", full)):
        total = m["realized"] + m["unrealized"] - m["open_risk"]
        w30, wprev = window(view, cut1, "9999"), window(view, cut2, cut1)
        summary.append(dict(
            view=view, as_of=now, data_from=min(stamps) if stamps else "", data_to=max(stamps) if stamps else "",
            days=round(span_days, 2), snapshots=len(stamps), runs=len(runs), start_bankroll=100.0,
            balance=round(100 + m["realized"], 2), equity=round(100 + total, 2), realized=round(m["realized"], 2),
            unrealized=round(m["unrealized"], 2), open_risk=round(m["open_risk"], 2), conservative_total=round(total, 2),
            return_pct=round(total, 2), plans_checked=len(outcomes), fills=sum(1 for p in pos if (p["in_rules"] == "yes") or view == "full_size"),
            kalshi_in_use=round(in_use["kalshi"], 2), pmus_in_use=round(in_use["polymarket_us"], 2),
            kalshi_free=round(max(0, (START["kalshi"] - RESERVE["kalshi"]) * k - in_use["kalshi"]), 2),
            pmus_free=round(max(0, (START["polymarket_us"] - RESERVE["polymarket_us"]) * k - in_use["polymarket_us"]), 2),
            kalshi_start=round(START["kalshi"] * k, 2), kalshi_reserve=round(RESERVE["kalshi"] * k, 2),
            pmus_start=round(START["polymarket_us"] * k, 2), pmus_reserve=round(RESERVE["polymarket_us"] * k, 2),
            last_run=last.get("ts_utc", ""), trader_status=last.get("status", ""), mode=last.get("mode", ""), bet_scale=k,
            window_start=cut1 + "Z", ret_30d=w30["ret"], locked_30d=w30["locked"], fills_30d=w30["fills"],
            prev_window_start=cut2 + "Z", ret_prev_30d=wprev["ret"], locked_prev_30d=wprev["locked"], fills_prev_30d=wprev["fills"],
            prev_days_covered=round(max(0.0, min(30.0, span_days - 30)), 1)))
    _write(out, "summary.csv", summary, list(summary[0]))

    # resting orders the practice trader would have on the book right now (latest run)
    latest = max((r["ts_utc"] for r in orders), default="")
    rest = []
    by_key = defaultdict(dict)
    for r in orders:
        if r["ts_utc"] == latest and r["strategy"] == "maker":
            by_key[r["hedge_key"]][r["leg"]] = json.loads(r["payload"])
    for key, legs in by_key.items():
        _, rid, side, hid = key.split("|")
        p = plans_now.get((rid, side, hid), {})
        full, short = game_names(rid)
        rb, hb = legs.get("rest", {}), legs.get("hedge_on_fill", {})
        c = _f(rb.get("count"))
        yes_px = _f(rb.get("price"))
        rest.append(dict(placed=latest, sport=p.get("sport", ""), market=p.get("market_type", ""),
                         who=p.get("player") or full or p.get("teams", ""), teams=short or p.get("teams", ""), line=p.get("rest_line", ""),
                         game_start=p.get("event_time", ""), kalshi_market=rid, side=side, price=_f(p.get("rest_px")) or (yes_px if rb.get("side") == "bid" else round(1 - yes_px, 4)),
                         contracts=c, cost=round(c * _f(p.get("rest_px")), 2), hedge_market=hid,
                         hedge_limit=_f(hb.get("price", {}).get("value")), edge_cents=round(_f(p.get("edge_at_plan")) * 100, 2)))
    rest.sort(key=lambda r: -r["edge_cents"])
    _write(out, "resting.csv", rest, ["placed", "sport", "market", "who", "teams", "line", "game_start", "kalshi_market", "side", "price",
                                      "contracts", "cost", "hedge_market", "hedge_limit", "edge_cents"])

    _write(out, "runs.csv", [dict(time=r["ts_utc"], status=r["status"], resting_checked=r["maker_candidates"],
                                  resting_placed=r["maker_accepted"], instant_checked=r["taker_candidates"],
                                  instant_taken=r["taker_accepted"], kalshi_in_use=r["deployed_kalshi"],
                                  pmus_in_use=r["deployed_pmus"]) for r in runs],
           ["time", "status", "resting_checked", "resting_placed", "instant_checked", "instant_taken", "kalshi_in_use", "pmus_in_use"])

    rej = Counter()
    for r in runs:
        rej.update(json.loads(r.get("rejections") or "{}"))
    _write(out, "rejections.csv", [dict(reason=k, count=v) for k, v in rej.most_common()], ["reason", "count"])

    mp = d / "paper" / "learning" / "model.json"
    model = json.loads(mp.read_text()).get("groups", {}) if mp.exists() else {}
    lrows = [dict(group=g, strategy=g.split("|")[0], level=g.count("|"), n=m["n"], hit_rate=m["hit_rate"],
                  raw_cents=round(m["raw_value_per_contract"] * 100, 3), learned_cents=round(m["value_per_contract"] * 100, 3),
                  low_cents=round(m["low"] * 100, 3), high_cents=round(m["high"] * 100, 3), action=m["action"])
             for g, m in model.items() if g.count("|") <= 2]
    lrows.sort(key=lambda r: (r["level"], -r["n"]))
    _write(out, "learning.csv", lrows, ["group", "strategy", "level", "n", "hit_rate", "raw_cents", "learned_cents",
                                        "low_cents", "high_cents", "action"])

    cands = _read(d, "taker_candidates.csv")
    per = defaultdict(lambda: [0, 0])
    for c in cands:
        per[c["ts_utc"]][0] += 1
        per[c["ts_utc"]][1] += _f(c["contracts"]) >= 1 and 0 < _f(c["net_per_contract"]) <= 0.15
    _write(out, "instant.csv", [dict(time=t, gaps_checked=v[0], tradable=v[1]) for t, v in sorted(per.items())],
           ["time", "gaps_checked", "tradable"])
    # daily post-mortems (main branch, data/postmortem/postmortems.jsonl, written by the post-mortem routine)
    pm_rows = []
    pmj = Path(__file__).resolve().parent.parent / "data" / "postmortem" / "postmortems.jsonl"
    for line in (pmj.read_text().splitlines() if pmj.exists() else []):
        if not line.strip():
            continue
        r = json.loads(line)
        n = r.get("numbers", {})
        pm_rows.append(dict(day=r["day"], taken_usd=n.get("taken_usd"), taken_fills=n.get("taken_fills"),
                            skipped_usd=n.get("skipped_usd"), full_size_usd=n.get("full_size_usd"),
                            best_ranking=n.get("best_ranking"), best_ranking_usd=n.get("best_ranking_usd"),
                            hindsight_usd=n.get("hindsight_usd"), hedger_fills=n.get("hedger_fills"),
                            hedger_median_s=n.get("hedger_median_s"), catchable_gaps=n.get("catchable_gaps"),
                            learner_predicted_c=n.get("learner_predicted_c"), learner_actual_c=n.get("learner_actual_c"),
                            learner_rank_corr=n.get("learner_rank_corr"), reverse_fills=n.get("reverse_fills"),
                            reverse_usd=n.get("reverse_usd"), summary=r.get("summary", ""),
                            lesson=r.get("lesson", ""),
                            hypotheses=" | ".join(h.get("statement", "") for h in r.get("hypotheses", []))))
    _write(out, "postmortem.csv", sorted(pm_rows, key=lambda r: r["day"], reverse=True),
           ["day", "taken_usd", "taken_fills", "skipped_usd", "full_size_usd", "best_ranking", "best_ranking_usd",
            "hindsight_usd", "hedger_fills", "hedger_median_s", "catchable_gaps", "learner_predicted_c",
            "learner_actual_c", "learner_rank_corr", "reverse_fills", "reverse_usd", "summary", "lesson", "hypotheses"])
    reverse_tables(d, out)
    print(f"wrote {', '.join(sorted(p.name for p in out.glob('*.csv')))} to {out}")


def reverse_tables(d, out):
    """Reverse direction (rest on Polymarket US, hedge on Kalshi; since 2026-12-09). Fills come from the Oracle server's
    log on the hedger-data branch: <data>/hedger/reverse_hedges.csv if present, else `git show origin/hedger-data:...`.
    Conservative like the rest: contracts left unhedged count as a total loss of what they cost."""
    import subprocess
    p = d / "hedger" / "reverse_hedges.csv"
    if p.exists():
        fills = list(csv.DictReader(p.open()))
    else:
        r = subprocess.run(["git", "show", "origin/hedger-data:reverse_hedges.csv"], capture_output=True, text=True,
                           cwd=Path(__file__).resolve().parent.parent)
        fills = list(csv.DictReader(r.stdout.splitlines())) if r.returncode == 0 else []
    fills = paper_store.clean(fills)  # without fills that paired two different games
    runs = _read(d, "reverse_runs.csv")
    rows = []
    for r in sorted(fills, key=lambda r: r["fill_ts"], reverse=True):
        lost = _f(r["unhedged_qty"]) * _f(r["rest_px"])
        rows.append(dict(fill_time=r["fill_ts"][:19] + "Z", sport=r["sport"], market=r["market_type"],
                         who=r.get("player") or game_names(r["hedge_id"])[0] or r["rest_id"], pmus_market=r["rest_id"],
                         side=r["rest_raw_side"], price=r["rest_px"], filled=r["fill_qty"], hedged=r["hedged_qty"],
                         hedge_price=r["hedge_avg_px"], unhedged=r["unhedged_qty"], status=r["status"],
                         seconds_to_hedge=r["seconds_fill_to_hedge"], locked=r["locked_pnl"],
                         conservative=round(_f(r["locked_pnl"]) - lost, 2)))
    _write(out, "reverse.csv", rows, ["fill_time", "sport", "market", "who", "pmus_market", "side", "price", "filled",
                                      "hedged", "hedge_price", "unhedged", "status", "seconds_to_hedge", "locked",
                                      "conservative"])
    plans = [r for r in runs if r.get("ts_utc")]
    summ = dict(since=min((r["ts_utc"] for r in plans), default=""), runs=len(plans),
                plans=int(sum(_f(r["plans"]) for r in plans)), latest_plans=int(_f(plans[-1]["plans"])) if plans else 0,
                fills=len(rows), contracts=round(sum(_f(r["filled"]) for r in rows), 2),
                locked=round(sum(_f(r["locked"]) for r in rows), 2),
                unhedged_contracts=round(sum(_f(r["unhedged"]) for r in rows), 2),
                conservative=round(sum(r["conservative"] for r in rows), 2))
    _write(out, "reverse_summary.csv", [summ], list(summ))


if __name__ == "__main__":
    main()
