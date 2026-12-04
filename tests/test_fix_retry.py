"""A fix turn that ran out of steps is retried once; its ``failed`` notice names ``unstick`` (#2789).

On 2026-11-28 #2773's fix turn reached the step-cap nudge, pushed nothing and ended. The change
request stood, so no review was owed, and nothing re-ran the fix: the PR waited 6.5 hours for a
maintainer. Part 1 (#2853) let such a turn leave a note; this is part 2: the sweep queues one
retry of it at the head, and the notice of a fix turn that wrote nothing says what moves it on.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import sqlite3
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fix_rescue as tfr  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import config, explain_next, fix_retry, gate, observer, pacing  # noqa: E402
from diaktoros import prompts, run_supervisor, trusted_turn  # noqa: E402
from diaktoros.run_supervisor import turns  # noqa: E402

# The error of #2773's turn: it asked for a review the broker refused, then exited.
WRITELESS = ("isolated turn failed: TurnDenied: agent exited without a confirmed scoped write "
             "(last refused: fixer must publish a confirmed push first)")
RETRY = f"{fix_retry.RETRY_KEY}r1"


class Ledger(tfr.Ledger):
    def ran_out(self, error=WRITELESS, nudged=3, **kw):
        """The fix turn at ``fg.HEAD`` under the gate's key, failed after ``nudged`` nudges."""
        run_id = self.turn("failed", error, head=fg.HEAD, **kw)
        self.set(run_id, nudged=nudged)
        return run_id

    def set(self, run_id, **columns):
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            for column, value in columns.items():
                con.execute(f"UPDATE runs SET {column}=? WHERE id=?", (value, run_id))


class Owed(Ledger):
    def owed(self, review=None):
        return fix_retry.owed(self.loop, self.db, 7, fg.HEAD, review or fg.verdict())

    def test_a_fix_turn_that_ran_out_of_steps_without_a_write_is_owed_its_retry(self):
        # #2773's turn, and one whose exit was not clean: neither wrote anything.
        for error in (WRITELESS, "isolated turn failed: TurnDenied: agent exited with status 1 "
                                 "without a confirmed scoped write"):
            with self.subTest(error=error):
                self.setUp()
                run_id = self.ran_out(error)
                self.assertEqual(self.owed(), run_id)

    def test_a_turn_that_was_never_nudged_is_not_retried(self):
        # A deliberate end: it stopped before the step cap came near.
        for nudged in (0, None):
            with self.subTest(nudged=nudged):
                self.setUp()
                self.ran_out(nudged=nudged)
                self.assertEqual(self.owed(), "")

    def test_a_turn_that_wrote_or_failed_otherwise_is_not_retried(self):
        # A push it began, answers it posted (a dispute, a comment instead), or a timeout.
        for case in ("push", "answers", "timeout"):
            with self.subTest(case=case):
                self.setUp()
                run_id = self.ran_out(tfr.TIMEOUT if case == "timeout" else WRITELESS)
                if case == "push":
                    self.set(run_id, push_intent=time.time())
                elif case == "answers":
                    with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                        con.execute("INSERT INTO fixer_answers (run_id, repo, pr, base, head, "
                                    "body, state, created, updated) VALUES (?, ?, 7, 'b', ?, "
                                    "'answers', 'posted', 0, 0)", (run_id, fg.REPO, fg.HEAD))
                self.assertEqual(self.owed(), "")

    def test_once_per_head(self):
        # A retry of any state at the head is that head's one retry.
        for state in ("pending", "running", "failed", "succeeded"):
            with self.subTest(state=state):
                self.setUp()
                first = self.ran_out()
                self.turn(state, WRITELESS, head=fg.HEAD, key=f"{fix_retry.RETRY_KEY}{first}")
                self.assertEqual(self.owed(), "")

    def test_nothing_beside_a_fix_turn_out_at_the_head(self):
        self.ran_out()
        self.turn("running", head=fg.HEAD, key="cifix:")
        self.assertEqual(self.owed(), "")

    def test_a_turn_that_answered_an_earlier_verdict_or_another_head_is_not_this_ones(self):
        self.ran_out(created=time.time() - 3600)
        self.assertEqual(self.owed({**fg.verdict(), "submitted_at": run_supervisor.util.iso_at(
            time.time() - 60)}), "", "the change request standing now came after it")
        self.setUp()
        self.set(self.turn("failed", WRITELESS, head=tfr.OLD), nudged=3)
        self.assertEqual(self.owed(), "", "the head moved since")

    def test_an_unreadable_ledger_or_an_undated_verdict_decides_nothing(self):
        self.ran_out()
        self.assertEqual(self.owed({**fg.verdict(), "submitted_at": None}), "")
        self.db.unlink()
        self.assertIsNone(self.owed())


class SweepRetriesIt(Ledger):
    """The watchdog's sweep, driven as ``test_fix_rescue.SweepQueuesIt`` drives it."""

    sweep = tfr.SweepQueuesIt.sweep
    arm = tfr.SweepQueuesIt.arm

    def setUp(self):
        super().setUp()
        self.kicks, self.moved, self.queued = [], None, []

    def sweep_fix(self, reviews=None, cap=None, today=0):
        def queue(loop, number, head, run_id):
            self.queued.append((number, head, run_id))
            self.retry = self.turn("pending", head=head, key=f"{fix_retry.RETRY_KEY}{run_id}")
            return "enqueued"
        with mock.patch.object(fix_retry, "queue", side_effect=queue), \
                mock.patch.object(config, "seat_daily_turns", return_value=cap), \
                mock.patch.object(pacing, "turns_today", return_value=today):
            return self.sweep([fg.verdict()] if reviews is None else reviews)

    def test_the_turn_is_retried_once_and_a_second_writeless_end_is_the_operators(self):
        self.arm()
        first = self.ran_out()
        self.sweep_fix()
        self.assertEqual(self.queued, [(7, fg.HEAD, first)])
        self.sweep_fix()
        self.assertEqual(len(self.queued), 1, "the retry at the head is out")
        self.set(self.retry, state="failed", error=WRITELESS, nudged=2)
        out = self.sweep_fix()
        self.assertEqual(len(self.queued), 1, "once per head")
        self.assertIn("fixer never pushed", out)

    def test_not_past_the_fixers_daily_turn_cap(self):
        self.arm()
        self.ran_out()
        self.sweep_fix(cap=5, today=5)
        self.assertEqual(self.queued, [])
        self.sweep_fix(cap=5, today=4)
        self.assertEqual(len(self.queued), 1)

    def test_not_once_the_change_request_no_longer_stands(self):
        self.arm()
        self.ran_out()
        self.sweep_fix([fg.verdict(), fg.verdict(6, "APPROVED")])
        self.assertEqual(self.queued, [])

    def test_a_turn_that_was_never_nudged_is_left_to_the_operator(self):
        self.arm()
        self.ran_out(nudged=0)
        self.assertIn("fixer never pushed", self.sweep_fix())
        self.assertEqual(self.queued, [])

    def test_the_retry_is_queued_under_its_own_key(self):
        # ``submit`` re-arms a failed row under the same key; the retry's key is its own.
        with mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as enqueue:
            self.assertEqual(fix_retry.queue(self.loop, 7, fg.HEAD, "r1"), "enqueued")
        enqueue.assert_called_once_with(self.loop, "fixer", 7, fg.HEAD, turn_key=RETRY)


class Unstick(Ledger):
    unstick = tfr.Unstick.unstick

    def test_after_the_retry_ended_the_same_way_unstick_re_arms_the_fix_turn(self):
        first = self.ran_out()
        retry = self.turn("failed", WRITELESS, head=fg.HEAD, key=f"{fix_retry.RETRY_KEY}{first}")
        out = self.unstick([fg.verdict()])
        self.assertEqual(out["code"], 0, out["lines"])
        self.assertEqual((self.state(first), self.state(retry)), ("pending", "failed"))


class Notice(Ledger):
    def notice(self, run_id):
        with mock.patch.object(observer, "notify") as notify:
            run_supervisor.Supervisor(self.db).failure_notice(run_id, "failed")
        notify.assert_called_once()
        return notify.call_args.kwargs["outcome"]

    UNSTICK = "`hermes dk unstick --loop one --pr 7`"

    def test_a_turn_that_ran_out_of_steps_says_its_retry_and_then_unstick(self):
        outcome = self.notice(self.ran_out())
        self.assertIn("the sweep queues one retry at this head", outcome)
        self.assertIn(self.UNSTICK, outcome)
        self.assertTrue(observer.is_urgent("failed"))

    def test_a_writeless_retry_or_a_turn_never_nudged_names_unstick(self):
        first = self.ran_out(nudged=0)
        retry = self.turn("failed", WRITELESS, head=fg.HEAD, key=f"{fix_retry.RETRY_KEY}{first}")
        for run_id in (first, retry):
            outcome = self.notice(run_id)
            self.assertIn(f"pushed nothing; if the change request still stands, nobody else will "
                          f"move it: {self.UNSTICK}", outcome)
            self.assertNotIn("one retry", outcome)

    def test_the_next_step_survives_a_long_error(self):
        outcome = self.notice(self.ran_out(WRITELESS + " " + "x" * 600))
        self.assertTrue(outcome.endswith("re-arms the fix turn"), outcome[-80:])

    def test_no_next_step_for_a_turn_that_wrote_or_answers_no_verdict(self):
        wrote = self.ran_out()
        self.set(wrote, push_intent=time.time())
        cifix = self.turn("failed", WRITELESS, head=fg.HEAD, key="cifix:")
        review = self.turn("failed", WRITELESS, head=fg.HEAD, seat="reviewer")
        timeout = self.turn("failed", tfr.TIMEOUT, head=fg.HEAD, key="conflict:b")
        for run_id in (wrote, cifix, review, timeout):
            self.assertNotIn("unstick", self.notice(run_id))


class Recorded(Ledger):
    def test_the_nudged_count_is_recorded_with_the_turns_usage(self):
        observed = trusted_turn.usage_of(types.SimpleNamespace(tokens_in=10, tokens_out=2,
                                                               nudged=4))
        self.assertEqual(observed["nudged"], 4)
        run_id = self.turn("running", head=fg.HEAD)
        self.set(run_id, owner="worker")
        run_supervisor.Supervisor(self.db).record_usage(run_id, "worker", observed)
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT nudged FROM runs WHERE id=?",
                                         (run_id,)).fetchone()[0], 4)


class Prompt(unittest.TestCase):
    PROMPT = "# Fix\n\nintro\n\n## This round\n\nthe findings"

    def test_the_retry_is_told_it_is_one_before_this_round(self):
        row = {"seat": "fixer", "turn_key": RETRY, "error": ""}
        prompt = turns._nudged(row, self.PROMPT)
        self.assertEqual(prompt, prompts.before_this_round(self.PROMPT, fix_retry.RETRY_NUDGE))
        self.assertLess(prompt.index("ran out of steps"), prompt.index("## This round"))

    def test_no_other_turn_is(self):
        for row in ({"seat": "fixer", "turn_key": "", "error": ""},
                    {"seat": "fixer", "turn_key": "cifix:", "error": ""},
                    {"seat": "reviewer", "turn_key": RETRY, "error": ""}):
            with self.subTest(row=row):
                self.assertEqual(turns._nudged(row, self.PROMPT), self.PROMPT)

    def test_explain_names_the_retry(self):
        self.assertIn("ran out of steps", explain_next.turn_name(RETRY))


if __name__ == "__main__":
    unittest.main()
