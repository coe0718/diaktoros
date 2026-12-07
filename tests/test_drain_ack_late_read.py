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

from diaktoros import config, drain, gate, gh, merge_check, routes  # noqa: E402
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
        self.assertEqual(self.acks(), {}, "the drain took the gate's answer")

    def test_the_re_driven_delivery_starts_the_run_the_drain_called_uncertain(self):
        result, [payload] = self.drain(fail_after_silence=True)
        self.assertEqual(result["outcomes"][0]["outcome"], "uncertain")
        self.st.human_hold_set(7, t.HEAD_B, "a later head")      # head A's hold is gone
        self.webhook(payload, fail_after_silence=False)     # the re-drive, GitHub back up
        self.assertTrue(self.run_id(), "the same request started a run after the drain returned")
        self.assertEqual(self.st.queue_items("reviewer"), {})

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
