"""A fix turn that ran out of steps is retried once; its ``failed`` notice names ``unstick`` (#2789).

On 2026-11-28 #2773's fix turn reached the step-cap nudge, pushed nothing and ended. The change
request stood, so no review was owed, and nothing re-ran the fix: the PR waited 6.5 hours for a
maintainer. Part 1 (#2853) let such a turn leave a note; this is part 2: the sweep queues one
retry of it at the head, pinned to the change request it answered, and the notice of a fix turn
that wrote nothing says what moves it on.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import http.server
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fix_rescue as tfr  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
import test_seat_models as tsm  # noqa: E402
from diaktoros import config, explain_next, fix_retry, gate, gh, inference_proxy  # noqa: E402
from diaktoros import observer, pacing  # noqa: E402
from diaktoros import prompts, run_supervisor, trusted_turn  # noqa: E402
from diaktoros.run_supervisor import pr_facts, turn_prompts, turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

# The error of #2773's turn: it asked for a review the broker refused, then exited.
WRITELESS = ("isolated turn failed: TurnDenied: agent exited without a confirmed scoped write "
             "(last refused: fixer must publish a confirmed push first)")
# A non-zero exit with no refusal, once the worker's own retries are spent.
EXITED = f"retry limit ({run_supervisor.MAX_RETRIES} attempts): turn exited with status 1"
RETRY = f"{fix_retry.RETRY_KEY}5"          # pinned to ``fg.verdict()``, review 5


class Ledger(tfr.Ledger):
    def ran_out(self, error=WRITELESS, nudged=3, verdict=5, **kw):
        """The gate's fix turn at ``fg.HEAD`` answering review ``verdict``, failed after
        ``nudged`` nudges."""
        run_id = self.turn("failed", error, head=fg.HEAD, **kw)
        self.set(run_id, nudged=nudged, verdict_id=verdict)
        return run_id

    def set(self, run_id, **columns):
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            for column, value in columns.items():
                con.execute(f"UPDATE runs SET {column}=? WHERE id=?", (value, run_id))


class Owed(Ledger):
    def owed(self, review=None):
        return fix_retry.owed(self.loop, self.db, 7, fg.HEAD, review or fg.verdict())

    def test_a_fix_turn_that_ran_out_of_steps_without_a_write_is_owed_its_retry(self):
        # #2773's refused exit, a clean exit that never called the broker, and a non-zero exit
        # with no refusal after the worker's retries (review of #2867, F1): none wrote anything.
        for error in (WRITELESS, "isolated turn failed: TurnUnpublished: agent exited without a "
                                 "confirmed scoped write (it never called the broker)", EXITED):
            with self.subTest(error=error):
                self.setUp()
                run_id = self.ran_out(error)
                self.assertEqual(self.owed(), run_id)

    def test_a_turn_never_nudged_or_killed_by_its_budget_is_not_retried(self):
        # Never nudged: it stopped before the step cap came near. Killed by the budget: out of
        # time, not steps, and the same budget would run out again.
        for error, nudged in ((WRITELESS, 0), (WRITELESS, None), (tfr.TIMEOUT, 3)):
            with self.subTest(error=error, nudged=nudged):
                self.setUp()
                self.ran_out(error, nudged=nudged)
                self.assertEqual(self.owed(), "")

    def test_a_turn_that_wrote_or_only_lost_its_head_is_not_retried(self):
        # A push it began, answers it posted (a dispute, a comment instead), or a stale staging
        # (``fix_rescue``'s to queue).
        for case in ("push", "answers", "moved"):
            with self.subTest(case=case):
                self.setUp()
                run_id = self.ran_out(tfr.STALE if case == "moved" else WRITELESS)
                if case == "push":
                    self.set(run_id, push_intent=time.time())
                elif case == "answers":
                    with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                        con.execute("INSERT INTO fixer_answers (run_id, repo, pr, base, head, "
                                    "body, state, created, updated) VALUES (?, ?, 7, 'b', ?, "
                                    "'answers', 'posted', 0, 0)", (run_id, fg.REPO, fg.HEAD))
                self.assertEqual(self.owed(), "")

    def test_only_the_change_request_the_turn_answered_is_owed_it(self):
        # Review of #2867, F2: a change request submitted after the turn launched on another one
        # (within any clock slack) is not that turn's; nor is one a turn recorded nothing for.
        for verdict in (4, None):
            with self.subTest(verdict=verdict):
                self.setUp()
                self.ran_out(verdict=verdict)
                self.assertEqual(self.owed(), "")
        self.setUp()
        run_id = self.ran_out(verdict=4)
        self.assertEqual(self.owed(fg.verdict(4)), run_id)

    def test_not_a_turn_whose_row_already_had_144s_re_run(self):
        # Review of #2867 round 2: that re-run was the fix turn's one.
        run_id = self.ran_out()
        self.set(run_id, reran=1)
        self.assertEqual(self.owed(), "")
        self.set(run_id, reran=None)
        self.assertEqual(self.owed(), run_id)

    def test_once_per_head(self):
        # A retry of any state at the head is that head's one retry.
        for state in ("pending", "running", "failed", "succeeded"):
            with self.subTest(state=state):
                self.setUp()
                self.ran_out()
                self.turn(state, WRITELESS, head=fg.HEAD, key=RETRY)
                self.assertEqual(self.owed(), "")

    def test_nothing_beside_a_fix_turn_out_at_the_head_or_after_the_head_moved(self):
        self.ran_out()
        self.turn("running", head=fg.HEAD, key="cifix:")
        self.assertEqual(self.owed(), "")
        self.setUp()
        self.set(self.turn("failed", WRITELESS, head=tfr.OLD), nudged=3, verdict_id=5)
        self.assertEqual(self.owed(), "", "the head moved since")

    def test_an_unreadable_ledger_or_an_unnamed_verdict_decides_nothing(self):
        self.ran_out()
        self.assertEqual(self.owed({**fg.verdict(), "id": None}), "")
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
        def queue(loop, number, head, latest):
            self.queued.append((number, head, latest["id"]))
            self.retry = self.turn("pending", head=head,
                                   key=f"{fix_retry.RETRY_KEY}{latest['id']}")
            return "enqueued"
        with mock.patch.object(fix_retry, "queue", side_effect=queue), \
                mock.patch.object(config, "seat_daily_turns", return_value=cap), \
                mock.patch.object(pacing, "turns_today", return_value=today):
            return self.sweep([fg.verdict()] if reviews is None else reviews)

    def test_the_turn_is_retried_once_and_a_second_writeless_end_is_the_operators(self):
        self.arm()
        self.ran_out()
        self.sweep_fix()
        self.assertEqual(self.queued, [(7, fg.HEAD, 5)])
        self.sweep_fix()
        self.assertEqual(len(self.queued), 1, "the retry at the head is out")
        self.set(self.retry, state="failed", error=WRITELESS, nudged=2, verdict_id=5)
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
        self.sweep_fix([fg.verdict(), fg.verdict(6)])        # another change request since
        self.assertEqual(self.queued, [])

    def test_a_turn_that_was_never_nudged_is_left_to_the_operator(self):
        self.arm()
        self.ran_out(nudged=0)
        self.assertIn("fixer never pushed", self.sweep_fix())
        self.assertEqual(self.queued, [])

    def test_the_retry_is_queued_under_its_own_key_pinned_to_its_verdict(self):
        # ``submit`` re-arms a failed row under the same key; the retry's key is its own.
        with mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as enqueue:
            self.assertEqual(fix_retry.queue(self.loop, 7, fg.HEAD, fg.verdict()), "enqueued")
        enqueue.assert_called_once_with(self.loop, "fixer", 7, fg.HEAD, turn_key=RETRY)


class Unstick(Ledger):
    unstick = tfr.Unstick.unstick

    def test_after_the_retry_ended_the_same_way_unstick_re_arms_the_fix_turn(self):
        first = self.ran_out()
        retry = self.turn("failed", WRITELESS, head=fg.HEAD, key=RETRY)
        out = self.unstick([fg.verdict()])
        self.assertEqual(out["code"], 0, out["lines"])
        self.assertEqual((self.state(first), self.state(retry)), ("pending", "failed"))


class Notice(Ledger):
    UNSTICK = "`hermes dk unstick --loop one --pr 7`"

    def notice(self, run_id):
        with mock.patch.object(observer, "notify") as notify:
            run_supervisor.Supervisor(self.db).failure_notice(run_id, "failed")
        notify.assert_called_once()
        return notify.call_args.kwargs["outcome"]

    def test_a_turn_that_ran_out_of_steps_says_its_retry_and_then_unstick(self):
        for error in (WRITELESS, EXITED):
            with self.subTest(error=error):
                self.setUp()
                outcome = self.notice(self.ran_out(error))
                self.assertIn("the sweep queues one retry at this head", outcome)
                self.assertIn(self.UNSTICK, outcome)
        self.assertTrue(observer.is_urgent("failed"))

    def test_on_a_sweep_loop_it_says_the_gate_makes_the_retry_and_names_unstick(self):
        # #3106 said no retry was made on a loop that hears of PRs only through the sweep.
        # #3101: one is, queued by the fixer's gate once the sweep hands the verdict back.
        for error in (WRITELESS, EXITED):
            with self.subTest(error=error):
                self.setUp()
                path = config.config_dir() / "one.json"
                path.write_text(json.dumps({**json.loads(path.read_text()), "ingress": "sweep"}))
                self.assertTrue(config.sweep_ingress(config.load_id("one")))
                outcome = self.notice(self.ran_out(error))
                self.assertNotIn("the sweep queues one retry", outcome)   # it queues none there
                self.assertIn("ran out of steps and pushed nothing. While the change request "
                              "stands and the fixer's daily cap has room, the sweep hands it to "
                              "the fixer's gate once more for one retry at this head", outcome)
                self.assertIn(f"{self.UNSTICK} re-arms the fix turn", outcome)

    def test_every_other_writeless_verdict_turn_names_unstick(self):
        # A retry; a turn never nudged; one its budget killed (review of #2867, F1); one whose
        # row already had #144's re-run (round 2).
        never = self.ran_out(nudged=0)
        retry = self.turn("failed", WRITELESS, head=fg.HEAD, key=RETRY)
        killed = self.turn("failed", tfr.TIMEOUT, head=fg.HEAD, key=f"{fix_retry.RETRY_KEY}9")
        for run_id in (never, retry, killed):
            outcome = self.notice(run_id)
            self.assertIn(f"pushed nothing; if the change request still stands, nobody else will "
                          f"move it: {self.UNSTICK}", outcome)
            self.assertNotIn("one retry", outcome)
        for error, reran in ((tfr.TIMEOUT, None), (WRITELESS, 1)):
            self.setUp()
            run_id = self.ran_out(error)
            self.set(run_id, reran=reran)
            outcome = self.notice(run_id)
            self.assertIn(self.UNSTICK, outcome)
            self.assertNotIn("one retry", outcome)

    def test_the_next_step_survives_a_long_error(self):
        outcome = self.notice(self.ran_out(WRITELESS + " " + "x" * 600))
        self.assertTrue(outcome.endswith("re-arms the fix turn"), outcome[-80:])

    def test_no_next_step_for_a_turn_that_wrote_lost_its_head_or_answers_no_verdict(self):
        wrote = self.ran_out()
        self.set(wrote, push_intent=time.time())
        moved = self.turn("failed", tfr.STALE, head=fg.HEAD, key=f"{fix_retry.RETRY_KEY}8")
        cifix = self.turn("failed", WRITELESS, head=fg.HEAD, key="cifix:")
        review = self.turn("failed", WRITELESS, head=fg.HEAD, seat="reviewer")
        conflict = self.turn("failed", tfr.TIMEOUT, head=fg.HEAD, key="conflict:b")
        for run_id in (wrote, moved, cifix, review, conflict):
            self.assertNotIn("unstick", self.notice(run_id))


class Worker(tsm.Base):
    """The production worker's own completion (review of #2867, F1, F2, F3): ``run_turn`` is
    faked as ``test_seat_models.Worker.run_seat`` fakes it; everything after it is real."""

    LATEST = {**fg.verdict(), "commit_id": tsm.HEAD}

    ANSWERED = {"tokens_in": 10, "tokens_out": 2, "nudged": 3, "answered": 4}

    def run_fix(self, turn, key="", latest=None, retries=None, again=None, observed=None,
                unreadable=False):
        """The worker's production turn for a fixer row under ``key`` (or the next attempt of
        row ``again``), with ``latest`` the verdict at the head, ``observed`` what the proxy
        counted, and with ``unreadable`` the launch's review read failing: the run's (state,
        error, nudged, verdict_id), and its id. ``self.prompt``: what the turn was given."""
        runtime = self.root / "runtime.json"
        runtime.write_text(json.dumps(self.settings))
        runtime.chmod(0o600)
        self.sup = run_supervisor.Supervisor(self.root / "ledger.sqlite",
                                             production_config=runtime, hermes_home=self.home)
        delivery = f"d-{key or 'plain'}"
        if again is None:
            with mock.patch.object(self.sup, "_spawn"):
                self.sup.enqueue(delivery, "acme/widgets", 7, tsm.HEAD, "fixer", turn_key=key)
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET state='launching', owner='w', generation='g', "
                        "push_admitted=1, retries=COALESCE(?, retries) WHERE delivery=? OR id=?",
                        (retries, delivery if again is None else None, again))
            run_id = again or con.execute("SELECT id FROM runs WHERE delivery=?",
                                          (delivery,)).fetchone()[0]
        self.launched, self.prompt = False, None

        def run_turn(_loop, scope, **kw):
            self.launched, self.prompt = True, kw["prompt"]
            kw["observed"].update(self.ANSWERED if observed is None else observed)
            return turn()
        with mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(gh, "api", return_value={"number": 7, "head": {
                    "sha": tsm.HEAD, "ref": "fix-7"}}), \
                mock.patch.object(gh, "reviews", return_value=[]), \
                mock.patch("diaktoros.gate.latest_effective_review_at_head",
                           return_value=latest or self.LATEST), \
                mock.patch.object(turn_prompts, "isolated_prompt", return_value="PROMPT"), \
                mock.patch.object(pr_facts, "pr_change",
                                  return_value=pr_facts.PRChange("CHANGE", "DIFF")), \
                mock.patch.object(trusted_turn, "run_turn", side_effect=run_turn), \
                (mock.patch.object(pr_facts, "effective_reviews", return_value=None)
                 if unreadable else contextlib.nullcontext()), \
                mock.patch.object(self.sup, "recover"), \
                mock.patch.object(observer, "notify") as notify:
            self.sup._run_production(run_id, "w")
        self.notified = [c.kwargs.get("outcome", "") for c in notify.call_args_list]
        with ledger.connect(self.sup.db) as con:
            row = con.execute("SELECT state, error, nudged, verdict_id FROM runs WHERE id=?",
                              (run_id,)).fetchone()
        return tuple(row), run_id

    def owed(self):
        return fix_retry.owed(self.loop, self.sup.db, 7, tsm.HEAD, self.LATEST)

    def test_a_non_zero_exit_once_its_retries_are_spent_is_owed_the_retry(self):
        # F1: no refusal, so no TurnDenied: the worker's own "turn exited with status 1".
        row, run_id = self.run_fix(lambda: 1, retries=run_supervisor.MAX_RETRIES - 1)
        self.assertEqual(row, ("failed", EXITED, 3, 5))
        self.assertEqual(self.owed(), run_id)
        self.assertTrue(any("the sweep queues one retry" in o for o in self.notified),
                        self.notified)

    def test_a_turn_its_budget_killed_is_not_retried_and_names_unstick(self):
        def killed():
            raise trusted_turn.TurnBudgetExceeded(["bwrap"], 1800, 30)
        row, _ = self.run_fix(killed)
        self.assertEqual((row[0], row[2]), ("failed", 3))
        self.assertIn(fix_retry.BUDGET_KILL, row[1])
        self.assertEqual(self.owed(), "")
        self.assertTrue(any("unstick --loop demo --pr 7" in o and "one retry" not in o
                            for o in self.notified), self.notified)

    def test_the_retry_that_never_called_the_broker_ends_there(self):
        # F3: #144's re-run is a first attempt's; the retry is already the one re-run.
        row, _ = self.run_fix(self.unpublished)
        self.assertEqual(row[0], "waiting", "a first attempt still gets #144's re-run")
        row, _ = self.run_fix(self.unpublished, key=RETRY, observed={})
        self.assertEqual(row[0], "failed")
        self.assertTrue(any("unstick --loop demo --pr 7" in o for o in self.notified),
                        self.notified)

    def unpublished(self):
        raise trusted_turn.TurnUnpublished(run_supervisor.UNPUBLISHED
                                           + " (it never called the broker)")

    def test_after_144s_re_run_of_the_row_no_retry_is_owed(self):
        # Review of #2867 rounds 2 and 3: #144's re-run is the fix turn's one re-run, and it ends
        # at once, however it ends, with the row's own retry count (round 3: not one injected).
        exited = lambda: 1  # noqa: E731
        for end in (self.unpublished, exited):
            with self.subTest(end=end):
                self.setUp()
                row, run_id = self.run_fix(self.unpublished)
                self.assertEqual(row[0], "waiting", "#144's re-run")
                row, _ = self.run_fix(end, again=run_id)
                self.assertEqual((row[0], row[2], row[3]), ("failed", 3, 5))
                self.assertEqual(self.owed(), "")
                self.assertTrue(any("unstick --loop demo --pr 7" in o and "one retry" not in o
                                    for o in self.notified), self.notified)
        # Without the re-run, the same end is owed the retry.
        self.setUp()
        _, run_id = self.run_fix(exited, retries=run_supervisor.MAX_RETRIES - 1)
        self.assertEqual(self.owed(), run_id)

    def test_a_retry_whose_model_answered_ends_with_that_attempt(self):
        # Review of #2867 round 2: no backed-off retry after a non-zero exit, and no wait for a
        # held account, where the gate's own turn gets both; the notice names unstick at once.
        held = {**self.ANSWERED, "rate_limited_until": time.time() + 600}
        for observed in (None, held):
            with self.subTest(held=observed is not None):
                self.setUp()     # each from a fresh ledger: a held account holds the next launch
                row, _ = self.run_fix(lambda: 1, observed=observed)
                self.assertEqual(row[0], "waiting", "the gate's own fix turn")
                self.setUp()
                row, _ = self.run_fix(lambda: 1, key=RETRY, observed=observed)
                self.assertEqual(row[0], "failed")
                self.assertTrue(any("unstick --loop demo --pr 7" in o for o in self.notified),
                                self.notified)

    def test_after_144s_re_run_an_attempt_whose_model_answered_is_its_last(self):
        # Review of #2867 round 3, F3: nor does it wait out a held account. An attempt that never
        # reached the model keeps its retries, and the next one that did is still the last.
        held = {**self.ANSWERED, "rate_limited_until": time.time() + 600}
        _, run_id = self.run_fix(self.unpublished)
        row, _ = self.run_fix(lambda: 1, again=run_id, observed=held)
        self.assertEqual(row[0], "failed")
        self.assertTrue(any("unstick --loop demo --pr 7" in o for o in self.notified),
                        self.notified)
        self.setUp()
        _, run_id = self.run_fix(self.unpublished)
        row, _ = self.run_fix(lambda: 1, again=run_id, observed={"answered": 0})
        self.assertEqual(row[:2], ("waiting", "turn exited with status 1"))
        row, _ = self.run_fix(lambda: 1, again=run_id)
        self.assertEqual(row[:2], ("failed", "turn exited with status 1"))

    def test_a_re_run_that_failed_before_its_launch_is_still_the_re_run(self):
        # The adjudicator's ruling at 9e271e5 (shadow F3): the re-run's launch read fails, which
        # overwrites the row's error; the grant is kept (``reran``), so the next attempt still
        # gets the publish nudge, and once its model answered it ends with no retry owed.
        _, run_id = self.run_fix(self.unpublished)
        row, _ = self.run_fix(lambda: 1, again=run_id, unreadable=True)
        self.assertEqual(row[:2], ("waiting", "isolated turn failed: RetryableError: reviews or "
                                              "receipts unreadable before launch"))
        self.assertFalse(self.launched)
        row, _ = self.run_fix(lambda: 1, again=run_id)
        self.assertIn(run_supervisor.PUBLISH_NUDGE.strip(), self.prompt)
        self.assertEqual(row[:2], ("failed", "turn exited with status 1"))
        self.assertEqual(self.owed(), "")
        self.assertTrue(any("unstick --loop demo --pr 7" in o and "one retry" not in o
                            for o in self.notified), self.notified)

    def test_a_wait_for_anything_else_grants_no_re_run(self):
        # Only an exit that never called the broker is #144's: the gate's own turn keeps its
        # provider retries (F1), unnudged, and is still owed the retry once they are spent.
        _, run_id = self.run_fix(lambda: 1)
        row, _ = self.run_fix(lambda: 1, again=run_id)
        self.assertEqual(row[:2], ("waiting", "turn exited with status 1"))
        self.assertNotIn(run_supervisor.PUBLISH_NUDGE.strip(), self.prompt)
        row, _ = self.run_fix(lambda: 1, again=run_id, retries=run_supervisor.MAX_RETRIES - 1)
        self.assertEqual(row[0], "failed")
        self.assertEqual(self.owed(), run_id)

    def test_an_operators_retry_starts_the_row_afresh(self):
        # Review of #2867 round 5, F6: ``hermes dk retry`` and ``unstick`` reset the row's retries,
        # and the record of #144's re-run with them, however the re-run ended. The automatic
        # re-arms (a pre-launch failure, above) keep it.
        for end in (lambda: 1, self.unpublished):
            with self.subTest(re_run_ended=end):
                self.setUp()
                _, run_id = self.run_fix(self.unpublished)
                row, _ = self.run_fix(end, again=run_id)
                self.assertEqual(row[0], "failed", "the re-run was the row's one")
                with mock.patch.object(config, "by_repo", return_value=self.loop):
                    self.assertEqual(self.sup.retry(run_id), "pending")
                row, _ = self.run_fix(lambda: 1, again=run_id)
                self.assertEqual(row[:2], ("waiting", "turn exited with status 1"))
        # A redelivered event re-arms the row automatically: it keeps the record.
        self.setUp()
        _, run_id = self.run_fix(self.unpublished)
        self.run_fix(lambda: 1, again=run_id)
        self.assertEqual(self.sup.submit("d-plain", "acme/widgets", 7, tsm.HEAD, "fixer"),
                         "rearmed")
        row, _ = self.run_fix(lambda: 1, again=run_id)
        self.assertEqual(row[:2], ("failed", "turn exited with status 1"))

    def test_a_reply_with_no_usage_is_still_an_answer(self):
        # Review of #2867 round 3, F5: the provider reported no usage, so no output tokens.
        row, _ = self.run_fix(lambda: 1, key=RETRY, observed={"tokens_out": 0, "answered": 1})
        self.assertEqual(row[0], "failed")

    def test_a_retry_that_never_reached_the_model_keeps_its_retries(self):
        row, _ = self.run_fix(lambda: 1, key=RETRY,
                              observed={"tokens_in": 0, "tokens_out": 0, "answered": 0})
        self.assertEqual(row[:2], ("waiting", "turn exited with status 1"))

    def test_a_retry_launches_only_on_the_change_request_it_was_pinned_to(self):
        # F2: another change request is latest now; the retry does not launch.
        row, _ = self.run_fix(lambda: 0, key=RETRY, latest={**self.LATEST, "id": 6})
        self.assertEqual(row[:2], ("failed", "isolated turn failed: ValueError: fixer verdict "
                                             "no longer current"))
        self.assertFalse(self.launched)
        row, _ = self.run_fix(lambda: 0, key=f"{fix_retry.RETRY_KEY}6",
                              latest={**self.LATEST, "id": 6})
        self.assertEqual(row[0], "succeeded")
        self.assertEqual(row[3], 6, "the verdict it answered is recorded at launch")
        # Any fix turn, the gate's own too, still needs a change request standing (``current``).
        row, _ = self.run_fix(lambda: 0, latest={**self.LATEST, "state": "APPROVED"})
        self.assertEqual(row[1], "isolated turn failed: ValueError: fixer verdict no longer current")

    def test_the_claim_supersedes_a_fix_turn_whose_change_request_is_not_current(self):
        row = {"repo": "acme/widgets", "pr": 7, "head": tsm.HEAD, "push_admitted": 1,
               "turn_key": RETRY}
        superseded = run_supervisor.FIX_VERDICT_SUPERSEDED
        for key, review, state, superseded in (
                (RETRY, 5, "CHANGES_REQUESTED", None), (RETRY, 6, "CHANGES_REQUESTED", superseded),
                ("", 6, "CHANGES_REQUESTED", None), ("", 5, "APPROVED", superseded)):
            row["turn_key"] = key
            with self.subTest(key=key, review=review, state=state):
                read = turns._ClaimRead()
                with mock.patch.object(config, "by_repo", return_value=self.loop), \
                        mock.patch.object(gh, "api", return_value={
                            "state": "open", "draft": False, "head": {"sha": tsm.HEAD}}), \
                        mock.patch.object(gh, "reviews", return_value=[]), \
                        mock.patch.object(pr_facts, "effective_reviews", return_value=[]), \
                        mock.patch("diaktoros.gate.latest_effective_review_at_head",
                                   return_value={**self.LATEST, "id": review, "state": state}):
                    run_supervisor.Supervisor(self.root / "claim.sqlite")._claim_read_fixer(
                        row, read)
                self.assertEqual((read.superseded, read.read_error), (superseded, ""))


class Answered(unittest.TestCase):
    """What tells a turn its model answered (review of #2867 round 3, F5): a reply the proxy
    relayed below 400, whether or not it reported usage; not a provider's error."""

    def test_a_reply_without_usage_counts_and_an_error_does_not(self):
        text = json.dumps({"choices": [{"message": {"content": "fixed it"}}]}).encode()
        stream = b'data: {"choices": [{"delta": {"content": "fixed"}}]}\n\n'
        replies = [(200, "application/json", text), (500, "application/json", b'{"error": "x"}'),
                   (200, "text/event-stream", stream)]
        served = []

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                status, label, data = replies[len(served)]
                served.append(1)
                self.send_response(status)
                self.send_header("Content-Type", label)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d, \
                    inference_proxy.InferenceCapability(
                        Path(d) / "cap", f"http://127.0.0.1:{upstream.server_port}"
                        f"{inference_proxy.PATH}", "DUMMY_KEY", model="m", quota=3) as cap:
                for _ in replies:
                    conn = inference_proxy._UnixHTTP(str(cap.socket_path))
                    conn.request("POST", inference_proxy.PATH, body=b'{"messages": []}')
                    conn.getresponse().read()
                    conn.close()
                for _ in range(100):                      # the handler records after relaying
                    if cap.answered == 2:
                        break
                    threading.Event().wait(0.02)
                usage = trusted_turn.usage_of(cap)
                self.assertEqual((usage["answered"], usage["tokens_out"]), (2, 0))
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join()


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

    def test_the_retry_is_never_asked_for_a_partial_push(self):
        # Review of #2867, F4: a partial push spends a verdict on unfinished work. As the
        # fixer's nudge does, it pushes only finished, tested fixes, and leaves a note otherwise.
        text = " ".join(fix_retry.RETRY_NUDGE.split())
        for asked in ("as soon as", "each fix", "rather than all at the end"):
            self.assertNotIn(asked, text)
        self.assertIn("Push once the fixes are done and tested", text)
        self.assertIn("do not push unfinished work: leave a note", text)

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
