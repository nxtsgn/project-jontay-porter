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
            was = self.issues[int(parts[1])]["state"]
            self.issues[int(parts[1])].update(body)
            if body.get("state", was) != was:  # GitHub emails about a close too
                self.emails.append(self.issues[int(parts[1])]["title"])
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
        lost = dict(OK, real=dict(today=-5.1, daily_loss_stop=5.0))
        for note in ("daily loss stop: $5.10 lost today", "no trader run found", ""):  # a stalled collector replaces the note
            key, title, text = sa.problem(dict(lost, note=note), NOW)
            self.assertEqual((key, title), ("daily 2026-12-18", "The bot has paused for the day"))
        self.assertIn("$5.10", text)
        self.assertIsNone(sa.problem(dict(OK, real=dict(today=-4.99, daily_loss_stop=5.0)), NOW))
        self.assertIsNone(sa.problem(dict(OK, real=dict(today=5.5, daily_loss_stop=5.0)), NOW))
        self.assertIsNone(sa.problem(dict(OK, real={}), NOW))
        self.assertIn("not trading live", sa.problem(dict(OK, mode="dry_run", gate="x"), NOW)[1])
        old = dict(OK, at="2026-12-18T19:59:00Z")
        self.assertIn("No news", sa.problem(old, NOW)[1])
        self.assertIsNone(sa.problem(old))  # the server asking about itself

    def test_unreadable_results(self):
        bad = dict(OK, results_error="can't work out real results: ValueError('x')", real=dict(today=-9, daily_loss_stop=5.0))
        self.assertIn("can't read its own results", sa.problem(bad, NOW)[1])
        self.assertIsNone(sa.problem(dict(OK, results_error=None), NOW))

    def test_server_dies_after_a_stop(self):
        was, dead = sa.problem(KILL, NOW), sa.problem(dict(KILL, at="2026-12-18T10:00:00Z"), NOW)
        self.assertEqual(dead[1], "The bot has stopped")
        self.assertNotEqual(dead[0], was[0])  # worth a second email: nothing is hedging any more
        self.assertIn("stopped updating", dead[2])

    def test_orders_that_could_not_be_cancelled_are_named(self):
        self.assertIn("no orders waiting", sa.problem(dict(KILL, resting=0), NOW)[2])
        self.assertIn("still shows 2", sa.problem(dict(KILL, resting=2), NOW)[2])


class Emails(unittest.TestCase):
    def setUp(self):
        self.gh = Github()

    def run_with(self, status, now=NOW):
        sa.act(sa.problem(status, now), self.gh.open(), self.gh, "me")

    def test_one_email_per_problem_and_one_when_it_is_over(self):
        for _ in range(3):
            self.run_with(KILL)
        self.assertEqual(self.gh.emails, ["The bot has stopped"])
        self.assertTrue(self.gh.open()[0]["body"].startswith("@me "))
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
