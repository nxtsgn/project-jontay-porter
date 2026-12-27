"""Email the owner when the live bot stops. Runs as a GitHub Action in the PRIVATE live-logs repo (deploy/live-logs/alerts.yml);
hedger.push_private copies this file and the workflow there next to live_status.json.

GitHub emails whoever an issue mentions, so no mail password or key is needed: the Action's own built-in token opens the issue. One
issue per problem: nothing new while the same problem is open, a comment if the reason changes, and it closes itself once the
bot is fine again.

Two triggers: the server pushes the `alert` branch when the bot's state changes (see hedger.py), and an hourly run on `main`, started
by cron-job.org, notices when the status file has gone quiet, which is the only way to hear about a dead server."""
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

QUIET_MIN = 30  # the server copies the status every 10 min
ARIZONA = timezone(timedelta(hours=-7))
MARK = "<!-- jontay-alert "
FUNDS_MARK = "<!-- jontay-funds -->"
DOC = "https://github.com/nxtsgn/project-jontay-porter/blob/main/docs/trading-rules.md#changing-or-restarting-the-live-bot"


def _t(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def az(s):
    return _t(s).astimezone(ARIZONA).strftime("%b %-d, %-I:%M %p Arizona time")


def problem(s, now=None):
    """(key, title, text) if the owner should hear about it, else None. The key is the same for as long as the problem is.
    now=None skips the quiet check."""
    if s.get("test"):
        return f"test {s['test']}", "Test: this is what a stop alert looks like", "Nothing is wrong. This checks that the email arrives."
    k, quiet = s.get("killed"), now is not None and now - _t(s["at"]) > timedelta(minutes=QUIET_MIN)
    if k:
        n = s.get("resting")
        orders = "It has no orders waiting" if n == 0 else f"**It still shows {n} order(s) waiting: cancel them on Kalshi**"
        return (f"killed {k['at']} {k['reason']}" + (" quiet" if quiet else ""), "The bot has stopped",
                f"**Why:** {k['reason']}\n\n**When:** {az(k['at'])}\n\n"
                f"{orders}, and it places nothing new until you reset it. "
                f"Contracts without a hedge: **{s.get('unhedged_contracts', 'unknown')}**.\n\n"
                + (f"**Its status also stopped updating** ({az(s['at'])}), so it may no longer be hedging those.\n\n" if quiet else "") +
                f"**Before a reset:** check Kalshi and Polymarket US for a position without its hedge. [Steps]({DOC})")
    if s.get("mode") != "live":
        return (f"mode {s.get('mode')}", "The bot is not trading live",
                f"It is running in **{s.get('mode')}** mode, so it sends no real orders. One of its live checks is closed: {s.get('gate')}")
    if s.get("results_error") and not quiet:
        return ("results", "The bot can't read its own results",
                f"**Why:** {s['results_error']}\n\nIts loss limits can't be trusted until that is sorted out, so it places nothing new. It starts again by itself once "
                "its records on the server are repaired (ask Claude; a reset doesn't do it). Positions it already has stay open.")
    r = s.get("real") or {}  # not the note: another reason to wait (a stalled collector) replaces it while the stop still holds
    if r.get("daily_loss_stop") and -r.get("today", 0) >= r["daily_loss_stop"] and not quiet:
        return (f"daily {_t(s['at']).astimezone(ARIZONA).date()}", "The bot has paused for the day",
                f"**Why:** it lost ${-r['today']:.2f} today (limit ${r['daily_loss_stop']:.2f}).\n\nIt starts again by itself tomorrow (Arizona time). Nothing to do.")
    if quiet:
        return (f"quiet {s['at']}", "No news from the bot",
                f"Its last status is from **{az(s['at'])}**. The bot, its server or the copy to GitHub is down, so it may or may not "
                "still be trading. Its waiting orders expire by themselves within 15 minutes.")
    return None


def funds(f):
    """(title, text) of the one email that says the agreed test for adding money has passed (funds_ready.py)."""
    where = "\n".join(f"- {k}: {n} markets" for k, n in f["short"].items())
    return ("The bot has met the test for adding money",
            f"All three things we agreed on are now true ({az(f['at'])}):\n\n"
            f"1. **{f['fills']} orders really filled** for one contract or more, in {f['games']} different games, and the last 10 were all hedged.\n"
            f"2. Everything filled while resting on Polymarket US (since Dec 27) adds up to **+${f['total']:.2f}** after fees and losses. "
            "Earlier trades aren't in that number.\n"
            f"3. It is still skipping orders for lack of cash. In the last day:\n{where}\n\n"
            + (f"More cash won't help another {f['full']} markets, last skipped because the bot already had its maximum number of orders "
               "waiting.\n\n" if f["full"] else "") +
            "The plan was to start small, with about $10 where the most markets are skipped. On Kalshi it only counts on the right exchange. "
            "Good results so far don't promise more, and nothing changes unless you decide to add money.")


def tell_funds(f, issues, api, owner):
    """Once: any earlier issue about it, open or closed, means it was sent."""
    if f and not any(FUNDS_MARK in (i.get("body") or "") for i in issues):
        title, text = funds(f)
        api("POST", "/issues", {"title": title, "body": f"@{owner} {text}\n\n{FUNDS_MARK}"})


def all_issues(api):
    out, page = [], 1
    while True:
        got = api("GET", f"/issues?state=all&per_page=100&page={page}")
        out += got
        if len(got) < 100:
            return out
        page += 1


def act(p, issues, api, owner):
    """Bring the open alert issue in line with the problem (or with none)."""
    mine = [i for i in issues if MARK in (i.get("body") or "")]
    if not p:
        for i in mine:
            # one call, so one email: a comment and a close would be two
            api("PATCH", f"/issues/{i['number']}", {"state": "closed", "title": f"Over: {i['title']}"})
        return
    key, title, text = p
    body = f"{text}\n\n{MARK}{json.dumps(key)} -->"
    if not mine:
        # a mention, not an assignment: the email for an assignment says only "Assigned", without the text
        api("POST", "/issues", {"title": title, "body": f"@{owner} {body}"})
    elif f"{MARK}{json.dumps(key)} -->" not in mine[0]["body"]:
        api("PATCH", f"/issues/{mine[0]['number']}", {"title": title, "body": body})
        api("POST", f"/issues/{mine[0]['number']}/comments", {"body": f"**{title}**\n\n{text}"})


def main():
    base = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}"

    def api(method, path, body=None):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body else None, method=method, headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or "null")
    f = None
    try:
        with open("live_status.json") as fh:
            s = json.load(fh)
        p, f = problem(s, datetime.now(timezone.utc)), s.get("funds")
    except Exception as e:  # noqa: BLE001  (not being able to tell is worth an email too)
        p = ("unreadable", "Can't read the bot's status", f"live_status.json is missing or damaged: {e!r}")
    print(p and p[:2])
    act(p, api("GET", "/issues?state=open&per_page=100"), api, os.environ["GITHUB_REPOSITORY_OWNER"])
    if f and not p:  # never next to a problem
        tell_funds(f, all_issues(api), api, os.environ["GITHUB_REPOSITORY_OWNER"])


if __name__ == "__main__":
    sys.exit(main())
