"""#2769 review round 1: the broker wait on an ACCEPT, through the merge check and the dismissal.

``test_ruled_unchecked``'s fixture (the real ``broker.authorize_adjudicator``, the App's mint
failing) drives the real sweep, then:

- F1: the real ``ready.assess_kinds`` → ``merge_check.decide`` → ``merge_check.post``, GitHub's
  write captured. A PAT reviewer's commit status shows one line: it names the wait's cause, and
  later the denial's, not the reviewer's change request the ACCEPT overrules. An App reviewer's
  check run lists it first too.
- F2: a wait no longer shown once acting on the ACCEPT is switched off, or once the step is
  denied for another reason (a human_paths file) before the broker is asked again.
- F3: the dismissal's own wait: it waits, then dismisses once GitHub mints again, and is denied
  with the reason once the failure lasts past the bound; a PAT status names both before the
  change request still to dismiss (round 2's F1).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ruled_unchecked as unchecked_tests  # noqa: E402
from diaktoros import config, gh, merge_check, ruled_unchecked  # noqa: E402

sweep_tests = unchecked_tests.sweep_tests
ready, fg = sweep_tests.ready, sweep_tests.fg
CAUSE = "could not mint a token for reader (HTTP 502)"   # with GitHub's answer (#1655)


class Through(unchecked_tests.Unchecked):
    def posted(self, app=False):
        """The merge check's write for #7, from the PR's real reasons."""
        kinds = ready.assess_kinds(self.loop, self.st, sweep_tests.PR, list(self.reviews), self.ci,
                                   {**sweep_tests.PR, "mergeable_state": "clean"})
        state, summary = merge_check.decide(kinds)
        sent = []
        with mock.patch.object(config, "reviewer_is_app", return_value=app), \
                mock.patch.object(gh, "api", side_effect=lambda *a, **kw: sent.append(kw["body"]) or (
                    {"id": 1} if app else {"context": merge_check.NAME})):
            merge_check.post(self.loop, 7, fg.HEAD, state, summary)
        [body] = sent
        return body

    def waits(self):
        return [line for line in self.merge_check_lines() if "has waited" in line]


class Status(Through):
    def test_a_pat_status_names_the_wait_then_the_denial_not_the_overruled_request(self):
        with self.mint_fails():
            self.sweep()
            status = self.posted()
            self.assertEqual(status["state"], "failure")
            self.assertTrue(status["description"].startswith(
                "Not mergeable: the approval on the adjudicator's ACCEPT has wait"), status)
            self.assertTrue(status["description"].endswith(CAUSE), status)
            self.entry(since=time.time() - ruled_unchecked.WAIT_MAX_S - 1, last=time.time() - 60)
            self.sweep()
        self.assertEqual(self.row()["approve"], "denied")
        status = self.posted()["description"]
        self.assertTrue(status.startswith("Not mergeable: the approval on the adjudicator's ACCEPT was not"))
        self.assertIn(CAUSE, status)
        self.assertNotIn("changes requested", status)

    def test_an_app_check_run_lists_the_wait_first(self):
        with self.mint_fails():
            self.sweep()
        summary = self.posted(app=True)["output"]["summary"]
        first = [line for line in summary.splitlines() if line.startswith("- ")][0]
        self.assertIn("has waited", first)
        self.assertIn(CAUSE, first)

    def test_a_wait_whose_sweeps_stopped_stays_shown(self):
        stale = time.time() - 3 * ruled_unchecked.WAIT_MAX_S
        with self.mint_fails():
            self.sweep()
        self.entry(since=stale, last=stale)
        [line] = self.waits()
        self.assertIn("last tried 180 minutes ago", line)
        self.assertTrue(line.endswith(CAUSE))


class Stale(Through):
    def test_no_wait_is_shown_once_acting_on_an_accept_is_off(self):
        with self.mint_fails():
            self.sweep()
        self.assertEqual(len(self.waits()), 1)
        self.loop = {**self.loop, "adjudicator_approves": False}
        self.assertEqual(self.waits(), [])

    def test_no_wait_is_shown_once_the_step_is_denied_for_another_reason(self):
        with self.mint_fails():
            self.sweep()
            self.paths = ("", "it touches sensitive.py")    # refused before the broker is asked
            self.sweep()
        self.assertEqual(self.row()["approve"], "denied")
        self.assertIsNotNone(self.entry())                  # the old wait is still stored...
        lines = self.merge_check_lines()
        self.assertEqual(self.waits(), [], lines)           # ...but no longer shown
        self.assertTrue(any("human_paths" in line for line in lines), lines)


class Dismissal(Through):
    def test_a_failed_mint_on_the_dismissal_waits_then_dismisses(self):
        self.assertEqual(self.sweep(), [7])                 # approved
        with self.mint_fails(times=1):
            self.sweep()
            self.assertEqual((self.row()["approve"], self.row()["dismiss"]), ("posted", "pending"))
            self.dismiss.assert_not_called()
            [line] = self.waits()
            self.assertIn("the dismissal on the adjudicator's ACCEPT has waited", line)
            self.sweep()
        self.dismiss.assert_called_once()
        self.assertEqual(self.row()["dismiss"], "posted")
        self.assertIsNone(self.entry())

    def test_a_dismissal_failing_past_the_bound_is_denied_with_its_reason(self):
        self.sweep()
        with self.mint_fails():
            self.sweep()
            self.entry(since=time.time() - ruled_unchecked.WAIT_MAX_S - 1, last=time.time() - 60)
            self.sweep()
        self.dismiss.assert_not_called()
        row = self.row()
        self.assertEqual(row["dismiss"], "denied")
        self.assertIn("could not be made for 60 minutes or more", row["error"])
        self.assertIn(CAUSE, row["error"])
        self.assertEqual(self.waits(), [])

    def test_a_pat_status_names_the_dismissals_wait_then_its_denial(self):
        # #2769 F1 (round 2): once the approval is visible, the unlifted request follows the
        # dismissal's own wait and denial, so a PAT status's one line names their cause.
        self.sweep()
        with self.mint_fails():
            self.sweep()
            status = self.posted()["description"]
            self.assertTrue(status.startswith(
                "Not mergeable: the dismissal on the adjudicator's ACCEPT has wai"), status)
            self.assertTrue(status.endswith(CAUSE), status)
            self.entry(since=time.time() - ruled_unchecked.WAIT_MAX_S - 1, last=time.time() - 60)
            self.sweep()
        self.assertEqual(self.row()["dismiss"], "denied")
        status = self.posted()["description"]
        self.assertTrue(status.startswith("Not mergeable: the dismissal on the adjudicator's ACCEPT was not"))
        self.assertIn(CAUSE, status)
        self.assertNotIn("still blocks GitHub's merge", status)
        bullets = [line for line in self.posted(app=True)["output"]["summary"].splitlines()
                   if line.startswith("- ")]
        self.assertIn("dismissal on the adjudicator's ACCEPT was not made", bullets[0])
        self.assertTrue(any("still blocks GitHub's merge" in line for line in bullets[1:]), bullets)


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the borrowed classes run in their own modules."""
    suite = unittest.TestSuite()
    for cls in (Status, Stale, Dismissal):
        for name in sorted(vars(cls)):
            if name.startswith("test_"):
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
