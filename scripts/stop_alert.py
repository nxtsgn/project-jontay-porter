"""Email the owner when the live bot stops. Runs as a GitHub Action in the PRIVATE live-logs repo (deploy/live-logs/alerts.yml);
hedger.push_private copies this file and the workflow there next to live_status.json.

GitHub emails an issue's assignee, so no mail password or key is needed: the Action's own built-in token opens the issue. One
issue per problem: nothing new while the same problem is open, a comment if the reason changes, and it closes itself once the
bot is fine again.

Two triggers: the server pushes the `alert` branch when the bot's state changes (see hedger.py), and an hourly run on `main`
notices when the status file has gone quiet, which is the only way to hear about a dead server."""
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

QUIET_MIN = 30  # the server copies the status every 10 min
ARIZONA = timezone(timedelta(hours=-7))
MARK = "<!-- jontay-alert "
DOC = "https://github.com/nxtsgn/project-jontay-porter/blob/main/docs/trading-rules.md#changing-or-restarting-the-live-bot"


def _t(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def az(s):
    return _t(s).astimezone(ARIZONA).strftime("%b %-d, %-I:%M %p Arizona time")


def problem(s, now=None):
    """(key, title, text) if the owner should hear about it, else None. The key is the same for as long as the problem is.
    now=None skips the quiet check (the server asking about its own fresh status)."""
    if s.get("test"):
        return f"test {s['test']}", "Test: this is what a stop alert looks like", "Nothing is wrong. This checks that the email arrives."
    k = s.get("killed")
    if k:
        return (f"killed {k['at']} {k['reason']}", "The bot has stopped",
                f"**Why:** {k['reason']}\n\n**When:** {az(k['at'])}\n\n"
                f"It cancelled its waiting orders and places nothing new until you reset it. "
                f"Contracts without a hedge right now: **{s.get('unhedged_contracts', 'unknown')}** (it keeps trying to hedge them).\n\n"
                f"**Before a reset:** check Kalshi and Polymarket US for a position without its hedge. [Steps]({DOC})")
    if s.get("mode") != "live":
        return (f"mode {s.get('mode')}", "The bot is not trading live",
                f"It is running in **{s.get('mode')}** mode, so it sends no real orders. One of its live checks is closed: {s.get('gate')}")
    if str(s.get("note", "")).startswith("daily loss stop"):
        return (f"daily {_t(s['at']).astimezone(ARIZONA).date()}", "The bot has paused for the day",
                f"**Why:** {s['note']}\n\nIt starts again by itself tomorrow (Arizona time). Nothing to do.")
    if now is not None and now - _t(s["at"]) > timedelta(minutes=QUIET_MIN):
        return (f"quiet {s['at']}", "No news from the bot",
                f"Its last status is from **{az(s['at'])}**. The bot, its server or the copy to GitHub is down, so it may or may not "
                "still be trading. Its waiting orders expire by themselves within 15 minutes.")
    return None


def act(p, issues, api, owner):
    """Bring the open alert issue in line with the problem (or with none)."""
    mine = [i for i in issues if MARK in (i.get("body") or "")]
    if not p:
        for i in mine:
            api("POST", f"/issues/{i['number']}/comments", {"body": "The bot is running normally again."})
            api("PATCH", f"/issues/{i['number']}", {"state": "closed"})
        return
    key, title, text = p
    body = f"{text}\n\n{MARK}{json.dumps(key)} -->"
    if not mine:
        api("POST", "/issues", {"title": title, "body": body, "assignees": [owner]})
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
    try:
        with open("live_status.json") as fh:
            p = problem(json.load(fh), datetime.now(timezone.utc))
    except Exception as e:  # noqa: BLE001  (not being able to tell is worth an email too)
        p = ("unreadable", "Can't read the bot's status", f"live_status.json is missing or damaged: {e!r}")
    print(p and p[:2])
    act(p, api("GET", "/issues?state=open&per_page=100"), api, os.environ["GITHUB_REPOSITORY_OWNER"])


if __name__ == "__main__":
    sys.exit(main())
