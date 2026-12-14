"""The sweep's delivery of a change request runs the real fixer gate, and the gate says when it
has decided (#2966, slice 1; review of #3084).

tests/test_sweep_wakes_fixer.py stands a gateway in for the gate. Here the gateway runs
``gate_fixer.main`` on the event the sweep sent, with GitHub stubbed. The gate's decisions are
its own (a fix turn, an operator's pending escalation, a finding that names the PR's own
work), and the delivery stops being owed only when the gate got as far as deciding.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_sweep_wakes_fixer as delivery  # noqa: E402
from diaktoros import app_ingress, escalate_pending, fix_retry, gate, gh  # noqa: E402
from diaktoros import verdict_delivery  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import gate_fixer  # noqa: E402

verdict = delivery.verdict


class TheGateDecides(delivery.Base):
    def setUp(self):
        super().setUp()
        self.enqueue = mock.Mock(return_value="enqueued")
        self.breach = mock.Mock(return_value="new")
        self.fetch = mock.Mock(side_effect=lambda *a, **k: self.reviews)
        self.said, self.woken, self.reads, self.receipts = "", False, [], None

    def fire(self, route, event, payload, tag, host=None, **_):
        super().fire(route, event, payload, tag)
        with mock.patch.object(gate_fixer.sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.object(app_ingress, "woken_by_repo_hook", return_value=self.woken), \
                mock.patch.object(gh, "failed_calls", return_value=self.reads), \
                mock.patch.object(gate_fixer.gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gate_fixer.gate, "fetch_reviews", self.fetch), \
                mock.patch.object(gate_fixer.gate, "drain_seat"), \
                mock.patch.object(gate_fixer.transition, "effective_reviews",
                                  self.receipts or gate_fixer.transition.effective_reviews), \
                mock.patch.object(gate, "enqueue_isolated", self.enqueue), \
                mock.patch.object(gate, "breach", self.breach), \
                mock.patch.object(gate_fixer.observer, "notify"), \
                mock.patch.object(gate_fixer.observer, "verified_base_sha",
                                  side_effect=lambda loop, pr: (pr.get("base") or {}).get("sha")), \
                mock.patch.object(gate_fixer.observer, "base_tip", return_value=""):
            try:
                gate_fixer.main()
            except SystemExit:
                pass
            except RuntimeError:                    # the gate crashed: its runner records it
                pass
        self.said += err.getvalue()
        return True

    def decided(self, review: dict, owed: bool = False, **how):
        self.reviews = [review]
        self.swept(self.reviews, **(how or {"grace_s": 36000}))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.queued, [], "the sweep queued a turn around the gate")
        self.assertIs(verdict_delivery.owed(self.loop, 7, review["id"], fg.HEAD), owed)

    def test_an_ordinary_change_request_is_queued_for_the_fixer_by_the_gate(self):
        self.decided(verdict())
        self.enqueue.assert_called_once()
        self.assertEqual(self.enqueue.call_args.args[1:4], ("fixer", 7, fg.HEAD))
        self.breach.assert_not_called()
        self.swept(self.reviews, grace_s=36000)     # decided: not delivered a second time
        self.assertEqual(len(self.sent), 1)

    def test_an_operators_pending_escalation_is_taken_and_no_fix_is_queued(self):
        escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
        self.decided(verdict())
        self.enqueue.assert_not_called()
        self.assertEqual(self.breach.call_args.args[3:6], (fg.HEAD, 1, "escalated: stuck on scope"))
        self.assertIsNone(escalate_pending.get(self.st, 7))
        self.assertIn("pending escalation taken", self.said)

    def test_a_finding_that_names_the_prs_own_work_goes_for_a_ruling(self):
        self.decided(verdict("F1: needs a PR first: #7 must land before this can\n"))
        self.enqueue.assert_not_called()
        self.assertIn("a blocking finding names #7", self.breach.call_args.args[5])

    def test_a_gate_that_finds_the_loop_paused_decides_nothing_and_is_asked_again(self):
        """It drops the event (``app_ingress.redrive_held``). TEST mode: the sweep reads every
        loop as armed at its start, as it would have before this pause."""
        self.woken = True
        app_ingress.set_paused(self.st, True)
        with mock.patch("diaktoros.watch_sweep_ingress.snapshot", return_value=(False, None)):
            self.decided(verdict(), owed=True, grace_s=None)
        self.enqueue.assert_not_called()
        self.breach.assert_not_called()
        self.assertIn("is paused", self.said)
        app_ingress.set_paused(self.st, False)
        self.swept(self.reviews)
        self.assertEqual((len(self.sent), self.enqueue.call_count), (2, 1))
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_a_gate_whose_github_read_failed_has_not_decided(self):
        """Its runner records that event as failed whatever the gate printed."""
        self.reads = [("GET", "/repos/acme/widgets/pulls/7", "HTTP 502 Bad Gateway")]
        self.decided(verdict(), owed=True)
        self.reads = [("GET", "/repos/acme/widgets/issues/9", "HTTP 404 Not Found")]   # a fact
        self.swept(self.reviews, grace_s=36000)
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_a_gate_that_could_not_tell_has_not_decided(self):
        """Review of #3084, F6: the host's review receipts were unreadable, so the gate
        silenced before it looked at the operator's pending escalation. No GitHub read
        failed. Had that counted as a decision, the sweep's own enqueue would wake the fixer
        around the escalation once the receipts could be read again."""
        escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
        self.receipts = mock.Mock(return_value=None)
        self.decided(verdict(), owed=True)
        self.assertIn("host review receipts unreadable", self.said)
        self.assertIsNotNone(escalate_pending.get(self.st, 7))
        self.receipts = None                        # they can be read again
        self.swept(self.reviews)                    # TEST mode: no wait on the backstop
        self.assertEqual((len(self.sent), self.queued), (2, []))
        self.enqueue.assert_not_called()            # the escalation came first
        self.assertEqual(self.breach.call_args.args[5], "escalated: stuck on scope")
        self.assertIsNone(escalate_pending.get(self.st, 7))
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_a_verdict_the_gate_finds_superseded_is_not_called_decided_either(self):
        """A silence before the verdict is established as the live one settles nothing."""
        stale = {**verdict(), "commit_id": "c" * 40}
        self.reviews = [verdict()]
        real = self.fire

        def older_head(route, event, payload, tag, host=None, **_):
            return real(route, event, {**payload, "review": stale}, tag)
        self.fire = older_head
        self.swept(self.reviews)
        self.assertIn("older head", self.said)
        self.assertTrue(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def unparked_then_parked(self, review: dict, why: str):
        """Review of #3084, F8: the gate chose a ruling and its breach parked nothing (the PR
        was stale under the breach's lock for a moment). Not decided: delivered again, the
        ruling is parked then, and at no point does the sweep queue a fix around it."""
        self.breach.return_value = "stale"
        self.decided(review, owed=True)
        self.assertIn(why, self.said)
        self.breach.return_value = "new"            # the PR is eligible again
        self.swept(self.reviews)                    # TEST mode: no wait on the backstop
        self.assertEqual((len(self.sent), self.queued, self.breach.call_count), (2, [], 2))
        self.enqueue.assert_not_called()
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_a_pending_escalation_whose_breach_parked_nothing_is_tried_again(self):
        escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
        self.unparked_then_parked(verdict(), "pending escalation not taken: the breach was stale")
        self.assertIsNone(escalate_pending.get(self.st, 7))

    def test_an_own_work_ruling_whose_breach_parked_nothing_is_tried_again(self):
        self.unparked_then_parked(verdict("F1: needs a PR first: #7 must land before this can\n"),
                                  "finding cites the PR's own work, but the breach was stale")

    def test_a_cap_whose_breach_parked_nothing_is_tried_again(self):
        with mock.patch.object(gate_fixer.ruled_round, "cap", return_value=1):
            self.unparked_then_parked(verdict(), "cap reached on #7 — but the breach was stale")

    def test_a_fix_already_out_is_the_gates_answer_and_not_a_stall(self):
        """Review of #3084, F9: a long-running fix at this head. The gate establishes the
        verdict and finds the fix out; that is decided, not a gate that is failing."""
        self.st.inflight(f"fix:7:{fg.HEAD}", record=True)
        self.decided(verdict())
        self.assertIn(f"a fix run for head {fg.HEAD[:7]} is already out", self.said)
        self.enqueue.assert_not_called()
        for _sweep in range(2):
            said = self.swept(self.reviews, grace_s=36000)
            self.assertNotIn("not decided after", said)
        self.assertEqual(len(self.sent), 1)         # and not delivered again

    def test_a_fix_already_out_does_not_let_an_escalation_be_retried_around(self):
        """The escalation was asked for while that fix ran, and waits for the gate. If the fix
        ends with no push, the sweep's retry is not what answers the verdict: the gate is."""
        key = f"fix:7:{fg.HEAD}"
        self.st.inflight(key, record=True)
        escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
        self.reviews = [verdict()]
        with mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                mock.patch.object(fix_retry, "cap_room", return_value=True), \
                mock.patch.object(fix_retry, "queue", return_value="enqueued") as retry:
            self.swept(self.reviews)                # TEST mode: no wait on either backstop
            self.swept(self.reviews)
            self.assertEqual((len(self.sent), self.queued, retry.call_count), (2, [], 0))
            self.assertIsNotNone(escalate_pending.get(self.st, 7))
            self.st.inflight_clear(key)             # the fix ended without a push
            self.swept(self.reviews)
            self.assertEqual((self.queued, retry.call_count), ([], 0))
        self.enqueue.assert_not_called()
        self.assertEqual(self.breach.call_args.args[5], "escalated: stuck on scope")
        self.assertIsNone(escalate_pending.get(self.st, 7))

    def test_a_gate_that_crashed_has_not_decided(self):
        self.fetch.side_effect = RuntimeError("boom")       # before it decided anything
        self.decided(verdict(), owed=True)
        self.swept(self.reviews)                    # TEST mode, no wait: still nothing queued
        self.assertEqual((len(self.sent), self.queued), (2, []))
        self.enqueue.assert_not_called()


for _name in dir(delivery.Base):                           # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(TheGateDecides):
        setattr(TheGateDecides, _name, None)

if __name__ == "__main__":
    unittest.main()
