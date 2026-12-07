"""#2937 review, round 3 (F6): a gate that answers a confirmed drain's claim after a failed
GitHub read is not settled.

The gateway records that delivery as ``incomplete`` (``gate.failures.run``) and the watchdog
re-drives its saved payload, claim and all, so the same request may still start a run. The gate's
answer is recorded unsettled (``drain_ack.settle`` with the failed reads), and the drain reports
it ``uncertain`` and marks the claim an unverified POST, never ``not started`` with the entry
handed back as if nothing had been sent.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_drain_ack import Fixture, submit  # noqa: E402

from diaktoros import drain, drain_ack, gate, gh, routes  # noqa: E402
from diaktoros import one_shot_action as actions  # noqa: E402

REVIEWS = "/pulls/7/reviews"


class FailedRead(Fixture):
    def drain_with_a_failed_read(self):
        """A confirmed drain whose POST reaches a gate that gets a 503 on its review read."""
        real, sent = gh._request, []

        def flaky(loop, path, method, body, login, timeout):
            if method == "GET" and REVIEWS in path:
                return gh.Response(None, "HTTP 503: Service Unavailable", 503, {})
            return real(loop, path, method, body, login, timeout)

        def fire(route, event, payload, tag, host, on_attempt=None, on_unsent=None):
            on_attempt and on_attempt()
            sent.append(payload)
            with mock.patch.object(gate, "enqueue_isolated", side_effect=submit), \
                    mock.patch.object(gh, "_request", flaky):
                actions._run_reviewer(payload)
            return True
        shown = actions.drain_snapshot(self.loop, "reviewer")
        with mock.patch.object(routes, "fire", side_effect=fire):
            return actions.drain_confirmed(self.loop, "reviewer", shown), sent

    def test_the_answer_is_uncertain_and_the_claim_is_not_handed_back(self):
        before = self.st.queue_items("reviewer")[self.key]
        result, _ = self.drain_with_a_failed_read()
        answered, left = result["outcomes"]
        self.assertEqual((answered["outcome"], left["outcome"]), ("uncertain", "left"))
        self.assertIn("its delivery did not complete (GET /repos/acme/widgets/pulls/7/reviews",
                      answered["why"])
        self.assertIn("that re-drive may still start this request", answered["why"])
        self.assertIn("manual reconciliation required until the re-drive settles it", left["why"])
        now = self.st.queue_items("reviewer")[self.key]
        self.assertEqual(now["reason"], drain.ROUTE_UNCERTAIN)
        self.assertNotEqual(now, before, "the pre-claim entry is not valid again")
        self.assertEqual((result["started"], result["status"]), (0, "unknown"))
        [waiting] = self.acks().values()    # the drain took the answer; only the mark's waits
        self.assertEqual(waiting["redrive"]["marker"], now)

    def test_the_re_driven_delivery_starts_the_run_the_drain_called_uncertain(self):
        result, [payload] = self.drain_with_a_failed_read()
        self.assertEqual(result["outcomes"][0]["outcome"], "uncertain")
        with mock.patch.object(gate, "enqueue_isolated", side_effect=submit):
            actions._run_reviewer(payload)            # the watchdog's re-drive, GitHub back up
        self.assertTrue(self.run_id(), "the same request started a run after the drain returned")
        self.assertEqual(self.st.queue_items("reviewer"), {})


class Reads(unittest.TestCase):
    def test_only_failures_that_make_a_delivery_incomplete_count(self):
        with gh.gate_scope(time.monotonic() + 60) as scope:
            self.assertEqual(drain_ack.incomplete_reads(), [])
            scope["errors"] += [("GET", "/a", "HTTP 404: Not Found"),
                                ("GET", "/b", "HTTP 422: Unprocessable"),
                                ("GET", "/c", "HTTP 502: Bad Gateway")]
            self.assertEqual(drain_ack.incomplete_reads(), ["GET /c: HTTP 502: Bad Gateway"])
            self.assertEqual(len(gh.failed_calls()), 3, "left in place for the gateway")


if __name__ == "__main__":
    unittest.main()
