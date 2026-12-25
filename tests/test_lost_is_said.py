"""A best-effort step that fails says what was lost, and changes nothing else (#3131, slice 3).

Nineteen ``except`` clauses swallowed an error with ``pass``: a seat's claim not released, a
breach not handed back, a ledger status not written, a turn not queued. Each was silent, and
what it lost showed up later as something else. Each now calls ``util.lost``: one log line
with what was lost and the error's type. The error is still swallowed.

For every one of the nineteen: the step is made to fail, the line is said, the error's text is
not in it, and the function still ends as it did.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import bounce, gh, open_behind, ruling_lands, run_supervisor, util  # noqa: E402
from diaktoros.broker import ipc  # noqa: E402
from diaktoros.run_supervisor import claims, retry_terms, shadow_turns, turns, workers  # noqa: E402

SECRET = "ghp_text_of_the_error_that_must_not_be_logged"
HEAD = "a" * 40


class Boom(RuntimeError):
    """What each step is made to raise: its text stands for whatever an error may carry."""

    def __init__(self):
        super().__init__(SECRET)


class Said(unittest.TestCase):
    def setUp(self):
        self.said, self.noted = [], []
        self.enterContext(mock.patch.object(util, "log", side_effect=self.said.append))
        # The loop's state, every step of it failing; its ``note`` is the loop's own log.
        self.state = mock.MagicMock()
        for step in ("locked", "release_if", "breach_resume", "github_failure_record"):
            getattr(self.state, step).side_effect = Boom()
        self.state.note.side_effect = self.note
        self.enterContext(mock.patch("diaktoros.state.state_for", return_value=self.state))

    def note(self, message, *, wait_s):
        """The loop's log, as ``lost`` must call it: with the bound on its wait (#3159 F2)."""
        self.assertEqual(wait_s, util.LOST_NOTE_WAIT_S)
        self.noted.append(message)

    def lost(self, what: str) -> None:
        """Exactly that one line, with the error's type and none of its text: in the log, and
        in the loop's own log, which a gate's discarded stderr does not take with it."""
        self.assertEqual(self.said, [f"{what}: Boom"])
        self.assertEqual(self.noted, [f"lost: {what}: Boom"])
        self.said.clear()
        self.noted.clear()

    def failing_state(self):
        return self.state


class TheHelper(Said):
    def test_it_says_what_and_the_type_and_never_the_errors_text(self):
        util.lost("a thing was not written", Boom(), {"id": "one"})       # a loop: its state's log
        self.lost("a thing was not written")
        util.lost("a thing was not written", Boom(), self.state)          # or the state itself
        self.lost("a thing was not written")
        util.lost("x", KeyError(SECRET))                                  # no loop known: the log
        self.assertEqual((self.said, self.noted), (["x: KeyError"], []))

    def test_a_loops_log_that_cannot_be_written_changes_nothing(self):
        self.state.note.side_effect = OSError("disk full")
        self.assertIsNone(util.lost("a thing was not written", Boom(), self.state))
        with mock.patch("diaktoros.state.state_for", side_effect=KeyError("state_dir")):
            self.assertIsNone(util.lost("a thing was not written", Boom(), {"id": "one"}))
        self.assertEqual(self.said, ["a thing was not written: Boom"] * 2)

    def test_the_loops_log_is_still_told_when_the_log_fails(self):
        with mock.patch.object(util, "log", side_effect=OSError("stderr is gone")):
            util.lost("a thing was not written", Boom(), self.state)
        self.assertEqual(self.noted, ["lost: a thing was not written: Boom"])

    def test_it_never_raises_even_when_the_log_does(self):
        with mock.patch.object(util, "log", side_effect=OSError("stderr is gone")):
            self.assertIsNone(util.lost("a thing was not written", Boom()))


class StateAndLedger(Said):
    def test_a_handoff_that_cannot_be_confirmed_or_forgotten(self):
        with mock.patch("diaktoros.state.state_for", return_value=self.failing_state()):
            self.assertIsNone(bounce.confirm_handoff({"id": "one"}, "pr", HEAD))
            self.lost("a handoff's pending time was not restored")
            self.assertIsNone(bounce.forget_handoff({"id": "one"}, "pr", HEAD))
            self.lost("a handoff's record was not cleared")

    def test_a_github_failure_that_cannot_be_recorded(self):
        loop = {"id": "one", "state_dir": "/nowhere"}
        with mock.patch("diaktoros.state.state_for", return_value=self.failing_state()), \
                mock.patch.object(gh, "_RECORD_FAILURES", True):
            self.assertIsNone(gh.record_failure(loop, "GET", "/repos/x?y=1", "HTTP 500", "bot"))
        self.lost("a GitHub failure was not recorded")

    def test_a_merge_of_the_base_that_cannot_be_kept(self):
        self.assertIsNone(open_behind._keep(self.failing_state(), 7, {}, HEAD, "b" * 40))
        self.lost("a merge of the base was not recorded")

    def test_a_conflict_left_for_a_person_that_cannot_be_recorded(self):
        with mock.patch("diaktoros.conflict_person.record", side_effect=Boom()), \
                mock.patch("diaktoros.state.state_for", return_value=self.state):
            self.assertIsNone(run_supervisor._needs_person({"id": "one"}, {"pr": 7, "head": HEAD}, "why"))
        self.lost("a conflict left for a person was not recorded")

    def test_a_shadow_notice_that_cannot_be_recorded_as_owed(self):
        con = mock.Mock()
        con.execute.side_effect = Boom()
        first = {"seat": run_supervisor.SHADOW, "pr": 7, "head": HEAD}
        self.assertIsNone(retry_terms.owe_shadow_notice(mock.Mock(), con, self.state, {"id": "one"},
                                                        first, "run-1"))
        self.lost("a shadow notice was not recorded as owed")

    def test_the_turn_a_ruling_asks_for_that_cannot_be_queued(self):
        with mock.patch.object(ruling_lands, "_current", return_value=None), \
                mock.patch("diaktoros.merge_check.refresh_quietly"), \
                mock.patch("diaktoros.ruled_round.queue", side_effect=Boom()):
            self.assertIsNone(ruling_lands.act({"id": "one"}, 7, HEAD, "REJECT", "unfinished"))
        self.lost("the turn a ruling asks for was not queued here (the sweep queues it)")


class Seats(Said):
    def test_a_claim_that_cannot_be_released_when_the_run_ends(self):
        st = self.failing_state()
        self.assertIsNone(claims.release_seat((st, "fixer", "k", HEAD, None, "run-1", 1), "failed"))
        self.lost("a seat's claim was not released")
        claims.release_seat((st, "fixer", "k", HEAD, None, "run-1", 1), "uncertain")
        self.assertEqual((self.said, self.noted, st.release_if.call_count), ([], [], 1))   # kept on purpose

    def row(self, **over) -> dict:
        return {"id": "run-1", "repo": "acme/widgets", "pr": 7, "head": HEAD, "seat": "adjudicator",
                "turn_key": "breach:3", "launch_intent": "x", **over}

    def test_a_claim_that_cannot_be_released_after_a_reconcile(self):
        with mock.patch("diaktoros.config.by_repo", return_value={"id": "one"}), \
                mock.patch("diaktoros.state.state_for", return_value=self.failing_state()), \
                mock.patch("diaktoros.gate.seat_key", return_value="k"), \
                mock.patch.object(claims, "attempt_of", return_value=1), \
                mock.patch.object(claims, "inflight_mark", return_value=None):
            self.assertIsNone(workers._release_claim(self.row(), "run-1"))
        self.lost("a seat's claim was not released")

    def test_a_breach_that_cannot_be_handed_back_after_a_lost_cancel(self):
        released = []
        with mock.patch("diaktoros.config.by_repo", return_value={"id": "one"}), \
                mock.patch("diaktoros.state.state_for", return_value=self.failing_state()), \
                mock.patch("diaktoros.run_supervisor.pr_facts.breach_rounds", return_value=3), \
                mock.patch.object(claims, "attempt_of", return_value=1), \
                mock.patch.object(workers, "_release_claim", side_effect=lambda *a: released.append(a)):
            self.assertIsNone(workers._end_lost_cancel(self.row()))
        self.lost("a breach was not handed back")
        self.assertEqual(len(released), 1)          # and the claim is still freed after it


class Broker(Said):
    def me(self, **over):
        scope = types.SimpleNamespace(ledger_db="/nowhere/ledger", run_id="run-1", repo="acme/widgets",
                                      number=7, head=HEAD, branch="b", merge=None)
        return mock.Mock(scope=scope, _loop={"id": "one"}, _statuses={}, **over)

    def test_findings_that_cannot_be_recorded_leave_the_review_as_written(self):
        with mock.patch("diaktoros.findings.record", side_effect=Boom()):
            self.assertIsNone(ipc.RunBroker._record_findings(self.me(), "body", {"id": 5}))
        self.lost("a review's findings were not recorded")

    def answers(self, *, authorize=None, post=None, **ledger):
        """``_publish_answers`` with the ledger's named calls failing: what it answered."""
        supervisor = mock.Mock()
        for name, effect in ledger.items():
            getattr(supervisor, name).side_effect = effect
        with mock.patch("diaktoros.run_supervisor.Supervisor", return_value=supervisor), \
                mock.patch.object(ipc.broker, "authorize", side_effect=authorize, return_value="fix-bot"), \
                mock.patch.object(ipc.broker, "post_fixer_answers", side_effect=post, return_value=99), \
                mock.patch.object(ipc.fixer_answers, "answers_comment_body", return_value="text"), \
                mock.patch.object(ipc.finding_status, "with_line", return_value="text"):
            me = self.me()
            return ipc.RunBroker._publish_answers(me, HEAD, "text"), me

    def test_each_answers_outcome_is_still_returned_when_the_ledger_cannot_take_it(self):
        outcome, me = self.answers(authorize=ipc.broker.BrokerDenied("not yours"), begin_answers=Boom())
        self.assertEqual((outcome, me._answers_error), ("denied", "not yours"))
        self.lost("a denied answers comment was not recorded")

        outcome, _ = self.answers(post=OSError("reset"), answers_status=Boom())
        self.assertEqual(outcome, "uncertain")
        self.lost("an answers comment of unknown outcome was not recorded")

        outcome, me = self.answers(answers_status=Boom())
        self.assertEqual((outcome, me._answers_comment_id), ("posted", 99))
        self.lost("a posted answers comment was not recorded")

    def test_a_rulings_failed_delivery_that_cannot_be_recorded_still_reaches_the_feed(self):
        supervisor, loop = mock.Mock(), {"id": "one", "state_dir": "/s"}
        supervisor.ruling_status.side_effect = Boom()
        scope = types.SimpleNamespace(repo="acme/widgets", run_id="run-1")
        with mock.patch.object(ipc.config, "by_repo", return_value=loop), \
                mock.patch.object(ipc, "_post_ruling", side_effect=OSError("reset")):
            self.assertIsNone(ipc._deliver_ruling(loop, scope, supervisor, "breach:3", "ACCEPT", "body"))
        self.lost("a ruling's failed delivery was not recorded")
        supervisor.ruling_feed.assert_called_once_with(loop, "run-1")


class Turns(Said):
    def test_a_shadow_review_that_cannot_be_recorded_is_not_a_recorded_verdict(self):
        me = mock.Mock()
        me.record_shadow.side_effect = Boom()
        turn = types.SimpleNamespace(recorded=None, observed={"submissions": [{"x": 1}]},
                                     run_id="run-1", owner="o", loop={"id": "one"})
        with mock.patch.object(shadow_turns, "_verdict_in", return_value=True):
            self.assertFalse(shadow_turns.ShadowTurns._shadow_verdict_recorded(me, turn))
        self.lost("a shadow review was not recorded")
        me._shadow_escalation.assert_not_called()

    def finished(self, me, *, breach=None, state="failed"):
        """``_production_finish`` for a fixer turn that ended ``state``: what was released."""
        released = []
        me.complete_uncertain.return_value = state
        turn = mock.Mock(                           # whatever else it reads: not this test's
            run_id="run-1", owner="o", observed={}, loop={"id": "one"}, rc=1, error="exit 1",
            row={"seat": "fixer", "pr": 7, "head": HEAD, "repo": "acme/widgets"}, stopped=False,
            retry=False, paced_until=None, cancel=None, breach=breach, claim=("the claim",),
            launched=False, began=time.time())     # no login was refused during it, whatever ran before
        with mock.patch("diaktoros.fix_retry.settle"), mock.patch("diaktoros.provider_refusal.settle"), \
                mock.patch.object(turns.waits, "note"), \
                mock.patch.object(turns.claims, "release_seat",
                                  side_effect=lambda claim, ended: released.append((claim, ended))):
            turns.ClaimAndLaunch._production_finish(me, turn)
        return released

    def test_notes_and_usage_that_cannot_be_recorded_do_not_change_how_the_turn_ends(self):
        me = mock.MagicMock()
        me.record_thinking.side_effect = Boom()
        me.record_usage.side_effect = Boom()
        released = self.finished(me)
        self.assertEqual(self.said, ["a turn's notes were not recorded: Boom",
                                     "a turn's usage was not recorded: Boom"])
        self.assertEqual(self.noted, [f"lost: {line}" for line in self.said])
        self.assertEqual(released, [(("the claim",), "failed")])
        me.complete_uncertain.assert_called_once()

    def test_a_breach_that_cannot_be_handed_back_still_releases_the_seat(self):
        me, st = mock.MagicMock(), self.failing_state()
        with mock.patch.object(run_supervisor, "write_records", return_value=None):
            released = self.finished(me, breach=(st, 3, 1))
        self.lost("a breach was not handed back")
        st.breach_resume.assert_called_once()
        self.assertEqual(released, [(("the claim",), "failed")])


if __name__ == "__main__":
    unittest.main()
