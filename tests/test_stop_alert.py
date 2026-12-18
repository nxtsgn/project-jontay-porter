"""When the owner gets an email about the live bot, and when not. No network."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import stop_alert as sa  # noqa: E402

NOW = datetime(2026, 12, 18, 20, 30, tzinfo=timezone.utc)
OK = dict(at="2026-12-18T20:20:00Z", mode="live", killed=None, note="", unhedged_contracts=0, gate=True)
KILL = dict(OK, killed=dict(reason="3 API errors in a row on kalshi", at="2026-12-18T20:15:00Z"), unhedged_contracts=4)


class Github:
    def __init__(self):
        self.issues, self.emails = {}, []

    def __call__(self, method, path, body=None):
        parts = path.strip("/").split("/")
        if method == "POST" and path == "/issues":
            n = len(self.issues) + 1
            self.issues[n] = dict(body, number=n, state="open")
            self.emails.append(body["title"])
        elif method == "PATCH":
            self.issues[int(parts[1])].update(body)
        else:
            self.emails.append(body["body"])

    def open(self):
        return [i for i in self.issues.values() if i["state"] == "open"]


class Problem(unittest.TestCase):
    def test_fine(self):
        self.assertIsNone(sa.problem(OK, NOW))
        for note in ("trader's last run is over 8 min old (collector stalled?)", "unhedged exposure $9.00 over the limit"):
            self.assertIsNone(sa.problem(dict(OK, note=note), NOW))  # passes by itself

    def test_stopped(self):
        _, title, text = sa.problem(KILL, NOW)
        self.assertEqual(title, "The bot has stopped")
        self.assertIn("3 API errors", text)
        self.assertIn("Dec 18, 1:15 PM Arizona time", text)
        self.assertIn("**4**", text)

    def test_paused_not_live_quiet(self):
        self.assertIn("paused", sa.problem(dict(OK, note="daily loss stop: $5.10 lost today"), NOW)[1])
        self.assertIn("not trading live", sa.problem(dict(OK, mode="dry_run", gate="x"), NOW)[1])
        old = dict(OK, at="2026-12-18T19:59:00Z")
        self.assertIn("No news", sa.problem(old, NOW)[1])
        self.assertIsNone(sa.problem(old))  # the server asking about itself

    def test_a_stop_outranks_silence(self):
        self.assertEqual(sa.problem(dict(KILL, at="2026-12-18T10:00:00Z"), NOW)[1], "The bot has stopped")


class Emails(unittest.TestCase):
    def setUp(self):
        self.gh = Github()

    def run_with(self, status, now=NOW):
        sa.act(sa.problem(status, now), self.gh.open(), self.gh, "me")

    def test_one_email_per_problem_and_one_when_it_is_over(self):
        for _ in range(3):
            self.run_with(KILL)
        self.assertEqual(self.gh.emails, ["The bot has stopped"])
        self.assertEqual(self.gh.open()[0]["assignees"], ["me"])
        for _ in range(3):
            self.run_with(OK)
        self.assertEqual(len(self.gh.emails), 2)
        self.assertEqual(self.gh.open(), [])
        self.run_with(KILL)
        self.assertEqual(len(self.gh.open()), 1)

    def test_a_new_reason_is_a_new_email_on_the_same_issue(self):
        self.run_with(KILL)
        worse = dict(KILL, killed=dict(KILL["killed"], reason='3 API errors; also a game we hold is "off" --> x'))
        for _ in range(3):
            self.run_with(worse)
        self.assertEqual(len(self.gh.emails), 2)
        self.assertEqual(len(self.gh.issues), 1)

    def test_other_issues_are_left_alone(self):
        self.gh.issues[1] = dict(number=1, state="open", body="mine")
        self.gh.issues[2] = dict(number=2, state="open", body=None)
        self.run_with(OK)
        self.assertEqual(len(self.gh.open()), 2)


if __name__ == "__main__":
    unittest.main()
