"""#3025: a model provider's refusal of a turn is named, and retried at most once.

On #3016 the reviewer's turn drew its provider's safety filter, and the host reported only
``turn exited with status 1`` and retried it like a crash. Here the real ``_production_finish``
ends turns on a real ledger: a refusal in the turn's output names the run's ``error`` and the
first-failure notice, is retried once, then fails with its reason and a next step; an ordinary
exit 1 keeps today's error and retries; a shadow whose verdict was recorded still succeeds.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import config, observer, provider_refusal  # noqa: E402
from diaktoros.run_supervisor import MAX_RETRIES, Supervisor, claims, turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

REPO = "acme/widgets"
HEAD = "a" * 40
# Hermes's content-policy failure (agent/turn_failure_copy.py ``content_policy_copy``), as the
# turn on #3016 printed it.
REFUSED = ("custom's safety filter refused this request, so the model didn't answer. That message "
           "has been left out of this conversation, so you're not stuck.\n\n"
           "Provider said: This content was flagged for possible cybersecurity risk.\n")
REASON = "safety filter: This content was flagged for possible cybersecurity risk."


class Classify(unittest.TestCase):
    def test_a_refusal_is_read_from_the_turns_output_with_the_providers_words(self):
        self.assertEqual(provider_refusal.classify("", REFUSED), REASON)
        self.assertEqual(provider_refusal.classify(REFUSED, None), REASON)
        self.assertEqual(provider_refusal.classify("x's safety filter refused this request."),
                         "safety filter")
        long = REFUSED.replace("This content", "x" * 300)
        self.assertLessEqual(len(provider_refusal.classify(long)), len("safety filter: ") + 120)

    def test_other_output_is_no_refusal(self):
        for text in ("", "Traceback: boom", "Provider said: rate limited",
                     "the reviewer refused this request"):
            with self.subTest(text=text):
                self.assertIsNone(provider_refusal.classify(text, text))


class Finish(unittest.TestCase):
    """The real ``_production_finish`` on a real ledger."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.loop = config.normalize({
            "id": "widgets", "repo": REPO, "base": "main", "cap": 3, "fixers": ["fixer"],
            "reviewers": ["reviewer"], "read_token": "reader", "clone": str(root),
            "state_dir": str(root / "state"),
            "seats": {"reviewer": {"profile": "rev", "route": "r", "login": "reviewer"},
                      "fixer": {"profile": "fix", "route": "f", "login": "fixer"}}})
        self.db = root / "runs.sqlite"
        self.sup = Supervisor(self.db)
        self.notices = []

    def row(self, seat="reviewer", retries=0):
        self.rows = getattr(self, "rows", 0) + 1            # each row its own head: no dedupe
        delivery, head = f"d-{seat}-{self.rows}", f"{self.rows:x}".rjust(40, "a")
        self.sup.enqueue(delivery, REPO, 8, head, seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='running', owner='w', launch_intent=1, retries=? "
                        "WHERE delivery=?", (retries, delivery))
        return self.sup.get(delivery)

    def finish(self, row, *, rc=1, out="", err="", retry=True, recorded=False):
        turn = turns._Turn(row["id"], "w", 60, rc=rc, retry=retry, row=row, loop=self.loop,
                           observed={"stdout": out, "stderr": err})
        with mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(observer, "notify",
                                  side_effect=lambda *a, **k: self.notices.append(k["outcome"])), \
                mock.patch.object(self.sup, "_refresh_check"), \
                mock.patch.object(self.sup, "recover"), \
                mock.patch.object(self.sup, "_shadow_verdict_recorded", return_value=recorded), \
                mock.patch.object(claims, "release_seat"):
            self.sup._production_finish(turn)
        return self.sup.get(row["delivery"])

    def test_a_refused_turn_is_named_and_retried_once(self):
        got = self.finish(self.row(), err=REFUSED)
        self.assertEqual(got["state"], "waiting")
        self.assertEqual(got["error"], f"the model provider refused the turn ({REASON})")
        self.assertEqual(got["retries"], 1)
        self.assertEqual(len(self.notices), 1)
        self.assertIn("reviewer attempt 1 failed: the model provider refused the turn", self.notices[0])
        self.assertIn("up to 2 attempts", self.notices[0])

    def test_a_refused_retry_fails_with_the_reason_and_a_next_step(self):
        got = self.finish(self.row(retries=provider_refusal.RETRIES), out=REFUSED)
        self.assertEqual(got["state"], "failed")
        self.assertTrue(got["error"].startswith(f"the model provider refused the turn ({REASON})"))
        self.assertIn("hermes dk retry --loop widgets --pr 8 --seat reviewer", got["error"])
        self.assertIn("another model", got["error"])
        self.assertIn("the model provider refused the turn", self.notices[-1])

    def test_an_ordinary_exit_1_keeps_its_error_and_its_retries(self):
        for retries in (0, provider_refusal.RETRIES, MAX_RETRIES - 2):
            with self.subTest(retries=retries):
                got = self.finish(self.row(retries=retries), err="Traceback: boom")
                self.assertEqual(got["state"], "waiting")
                self.assertEqual(got["error"], "turn exited with status 1")
        self.assertIn(f"up to {MAX_RETRIES} attempts", self.notices[0])

    def test_a_refusal_after_a_recorded_verdict_still_succeeds(self):
        # #1361: the shadow's verdict was written before the refusal ended the turn.
        got = self.finish(self.row(seat="shadow"), err=REFUSED, retry=False, recorded=True)
        self.assertEqual(got["state"], "succeeded")
        self.assertIn("verdict recorded, then the turn exited with status 1", got["error"])

    def test_a_turn_with_an_error_of_its_own_or_a_clean_exit_is_left_alone(self):
        turn = turns._Turn("x", "w", 60, rc=1, error="child timeout", row=self.row(),
                           loop=self.loop, observed={"stderr": REFUSED})
        provider_refusal.settle(self.sup, turn)
        self.assertEqual(turn.error, "child timeout")
        clean = turns._Turn("x", "w", 60, rc=0, row=self.row("fixer"), loop=self.loop,
                            observed={"stderr": REFUSED})
        provider_refusal.settle(self.sup, clean)
        self.assertIsNone(clean.error)


if __name__ == "__main__":
    unittest.main()
