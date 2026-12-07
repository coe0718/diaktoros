"""#2937 review, round 4 (F6): a GitHub read that fails after the gate's decline unsettles it.

The reviewer gate still reads GitHub after it declines an event: ``refresh_declined`` posts the
merge check for the head (``merge_check.refresh_new_head``). A read that fails there makes the
delivery ``incomplete`` (``gate.failures.run``), which the watchdog re-drives, claim and all, so
the same request may still start a run. The gate's answer is written only once all its work is
done (``drain_ack.settle``), so the drain reports it ``uncertain`` and never hands the claim back.

The route POST runs the real webhook wrapper (``gate.failures.run``) around the real reviewer
gate, merge-check refresh and failed-read ledger; only the gate's isolated enqueue is the
run-ledger stand-in (``test_drain_ack.submit``).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import signal
import sys
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from test_drain_ack import Fixture, submit  # noqa: E402

from diaktoros import config, drain, drain_ack, gate, gh, merge_check, routes  # noqa: E402
from diaktoros import one_shot_action as actions  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.gate import failures as gate_failures  # noqa: E402


class LateRead(Fixture):
    def setUp(self):
        super().setUp()
        path = t.LOOPS_DIR / "widgets.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "merge_check": "on"}))
        self.loop = config.load_id("widgets")
        self.st = state_mod.state_for(self.loop)
        self.st.human_hold_set(7, t.HEAD_A, "protected workflow")      # the gate declines
        for sig in (signal.SIGALRM, signal.SIGTERM):   # the wrapper's handlers stay its own
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

    def webhook(self, payload, fail_after_silence):
        """``gate_reviewer.py`` as the gateway runs it: ``gate.failures.run`` over its ``main``,
        the payload on stdin. With ``fail_after_silence``, every GitHub read the merge-check
        refresh makes after the decline gets a 503."""
        real_request, real_refresh, late = gh._request, merge_check.refresh_new_head, []

        def request(loop, path, method, body, login, timeout):
            if any(late) and method == "GET":
                return gh.Response(None, "HTTP 503: Service Unavailable", 503, {})
            return real_request(loop, path, method, body, login, timeout)

        def refresh(*args):
            late.append(fail_after_silence)
            real_refresh(*args)
        script = actions._script("gate_reviewer")
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(gate, "enqueue_isolated", side_effect=submit), \
                mock.patch.object(gh, "_request", request), \
                mock.patch.object(merge_check, "refresh_new_head", refresh):
            with self.assertRaises(SystemExit) as end:
                gate_failures.run("gate_reviewer", script.main)
        self.assertEqual(end.exception.code, 0)
        return [x for x in late if x]

    def drain(self, fail_after_silence):
        sent, late = [], []
        self.sent = sent

        def fire(route, event, payload, tag, host, on_attempt=None, on_unsent=None):
            on_attempt and on_attempt()
            sent.append(payload)
            late.extend(self.webhook(payload, fail_after_silence))
            return True
        shown = actions.drain_snapshot(self.loop, "reviewer")
        with mock.patch.object(routes, "fire", side_effect=fire):
            result = actions.drain_confirmed(self.loop, "reviewer", shown)
        self.assertTrue(late or not fail_after_silence, "the refresh read after the decline")
        return result, sent

    def failures(self):
        entries = gate_failures.loop_ledger(self.loop).entries()
        return [e["kind"] for e in entries.values() if isinstance(e, dict) and not e.get("resolved")]

    def test_a_read_failing_after_the_decline_is_uncertain_and_not_handed_back(self):
        result, _ = self.drain(fail_after_silence=True)
        answered, left = result["outcomes"]
        self.assertEqual((answered["outcome"], left["outcome"]), ("uncertain", "left"))
        self.assertIn("waits for a person's approval", answered["why"])
        self.assertIn("its delivery did not complete (GET ", answered["why"])
        self.assertIn("HTTP 503", answered["why"])
        self.assertIn("manual reconciliation required until the re-drive settles it", left["why"])
        self.assertEqual(self.st.queue_items("reviewer")[self.key]["reason"],
                         drain.ROUTE_UNCERTAIN)
        self.assertEqual((result["started"], result["status"]), (0, "unknown"))
        self.assertEqual(self.failures(), ["incomplete"], "the watchdog re-drives it")
        [(claim, waiting)] = self.acks().items()    # the drain took the answer; the mark waits
        self.assertEqual(set(waiting), {"redrive", "at"})
        self.assertEqual(waiting["redrive"]["marker"], self.st.queue_items("reviewer")[self.key])

    def test_the_re_driven_delivery_starts_the_run_the_drain_called_uncertain(self):
        result, [payload] = self.drain(fail_after_silence=True)
        self.assertEqual(result["outcomes"][0]["outcome"], "uncertain")
        self.st.human_hold_set(7, t.HEAD_B, "a later head")      # head A's hold is gone
        self.webhook(payload, fail_after_silence=False)     # the re-drive, GitHub back up
        self.assertTrue(self.run_id(), "the same request started a run after the drain returned")
        self.assertEqual(self.st.queue_items("reviewer"), {})

    def test_a_re_driven_decline_puts_the_entry_back_as_it_was_before_the_claim(self):
        before = self.st.queue_items("reviewer")[self.key]
        _, [payload] = self.drain(fail_after_silence=True)
        self.webhook(payload, fail_after_silence=False)    # the re-drive; the hold still stands
        self.assertEqual(self.st.queue_items("reviewer")[self.key], before)
        self.assertEqual(self.failures(), [], "the re-drive settled the failure")
        self.assertEqual(self.acks(), {})

    def test_a_late_re_drive_settles_the_mark_and_a_failed_one_keeps_it(self):
        before = self.st.queue_items("reviewer")[self.key]
        _, [payload] = self.drain(fail_after_silence=True)
        self.webhook(payload, fail_after_silence=True)     # the first re-drive fails again
        self.assertEqual(self.st.queue_items("reviewer")[self.key]["reason"],
                         drain.ROUTE_UNCERTAIN, "still for manual reconciliation")
        self.assertEqual(len(self.acks()), 1, "still awaiting a re-drive that settles")
        self.webhook(payload, fail_after_silence=False)    # a later one completes
        self.assertEqual(self.st.queue_items("reviewer")[self.key], before)

    def test_a_newer_request_is_never_undone_by_the_re_drive(self):
        _, [payload] = self.drain(fail_after_silence=True)
        self.st.queue_add("reviewer", self.key, t.HEAD_A, "url", "a newer request")
        newer = self.st.queue_items("reviewer")[self.key]
        self.webhook(payload, fail_after_silence=False)
        self.assertEqual(self.st.queue_items("reviewer")[self.key], newer)
        self.assertEqual(self.acks(), {})

    def test_a_re_drive_that_finds_a_turn_scheduled_drops_the_mark_without_giving_back(self):
        self.drain(fail_after_silence=True)
        [claim] = self.acks()
        drain_ack.decline(self.st, claim, "another event armed the turn", "accepted")
        drain_ack.settle([])                       # as the re-drive's gate ends, a turn scheduled
        self.assertEqual(self.st.queue_items("reviewer"), {}, "the turn is the work; no re-queue")
        self.assertEqual(self.acks(), {})

    def test_a_re_drive_that_settles_before_the_drain_registers_still_clears_the_mark(self):
        before, real = self.st.queue_items("reviewer")[self.key], drain_ack.await_redrive

        def watchdog_first(st, claim, **waiting):     # round 6, F7: the re-drive wins the race
            self.webhook(self.sent[0], fail_after_silence=False)
            real(st, claim, **waiting)
        with mock.patch.object(drain_ack, "await_redrive", watchdog_first):
            self.drain(fail_after_silence=True)
        self.assertEqual(self.st.queue_items("reviewer")[self.key], before)
        self.assertEqual((self.failures(), self.acks()), ([], {}))

    def test_a_re_drive_whose_queue_write_fails_stays_owed_and_the_next_one_settles(self):
        before = self.st.queue_items("reviewer")[self.key]
        _, [payload] = self.drain(fail_after_silence=True)
        with mock.patch.object(state_mod.LoopState, "queue_swap_if",       # round 6, F8
                               side_effect=OSError("simulated queue write failure")):
            self.webhook(payload, fail_after_silence=False)
        self.assertEqual(self.st.queue_items("reviewer")[self.key]["reason"],
                         drain.ROUTE_UNCERTAIN)
        self.assertEqual(self.failures(), ["incomplete"], "still owed a re-drive")
        self.assertEqual(len(self.acks()), 1, "the mark still waits for it")
        self.webhook(payload, fail_after_silence=False)
        self.assertEqual(self.st.queue_items("reviewer")[self.key], before)
        self.assertEqual((self.failures(), self.acks()), ([], {}))

    def test_a_decline_whose_delivery_completed_is_settled_and_given_back(self):
        before = self.st.queue_items("reviewer")[self.key]
        result, _ = self.drain(fail_after_silence=False)
        answered, left = result["outcomes"]
        self.assertEqual((answered["outcome"], left["outcome"]), ("not started", "left"))
        self.assertIn("waits for a person's approval", answered["why"])
        self.assertIn("back in the queue, no longer claimed", left["why"])
        self.assertEqual(self.st.queue_items("reviewer")[self.key], before)
        self.assertEqual(self.failures(), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
