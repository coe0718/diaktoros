"""When a sweep loop counts as armed, and what its first sweep does (#2991, review of #2992).

"Opened after arming" is measured from the moment the operator armed the loop (``arm``,
``init``, a ``set`` onto the sweep), which the loop's state records. It is not the first sweep:
a pull request opened between ``arm`` and the watchdog's next run, or its next run that could
list the repository, is new, and its author cannot request a review of it themselves. And the
first armed sweep delivers, as every later one does.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_ingress_sweep as tis  # noqa: E402
from diaktoros import arm_action, watch_sweep_ingress  # noqa: E402

pr, NEW_HEAD = tis.pr, tis.NEW_HEAD


def ago(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))


class Arming(tis.Sweep):
    def record(self):
        path = self.st.dir / watch_sweep_ingress.ARMED
        return json.loads(path.read_text())["at"] if path.exists() else None

    def test_a_pull_request_opened_after_arm_and_before_the_first_sweep_is_reviewed(self):
        """Vex's F1: armed ten minutes ago, a pull request opened five minutes ago, and only
        now the watchdog's first sweep. One opened before the arming stays old."""
        watch_sweep_ingress.mark_armed(self.loop, time.time() - 600)
        prs = [pr(7, opened=ago(300)), pr(8, head=NEW_HEAD, opened=ago(900))]
        self.sweep(prs)
        self.assertEqual(self.kicks, [(7, fg.HEAD)], "at the first sweep, and not the old one")
        for _sweep in range(2):
            self.sweep(prs)
        self.assertEqual(len(self.kicks), 1, "once")

    def test_a_first_listing_that_fails_does_not_make_the_pull_request_old(self):
        """The sweep that could not list the repository arms nothing; a pull request opened
        before the first listing that works is still one opened after ``arm``."""
        watch_sweep_ingress.mark_armed(self.loop, time.time() - 600)
        self.sweep(None)                                  # GitHub refused the listing
        self.assertEqual(self.kicks, [])
        self.assertIsNone(self.st.watch().get("armed_since"), "that sweep saw nothing")
        self.sweep([pr(7, opened=ago(300))])
        self.assertEqual(self.kicks, [(7, fg.HEAD)])

    def test_without_the_record_the_first_sweep_is_the_boundary(self):
        """A loop whose config was edited by hand has no record: what the first sweep found
        open is old, as before; nothing is guessed new."""
        self.assertIsNone(self.record())
        self.sweep([pr(7, opened=ago(300))])
        self.sweep([pr(7, opened=ago(300))])
        self.assertEqual(self.kicks, [])
        for bad in ("{not json", json.dumps([1]), json.dumps({"at": time.time() + 9e6}),
                    json.dumps({"at": "noon"})):
            (self.st.dir / watch_sweep_ingress.ARMED).write_text(bad)
            self.sweep([pr(7, opened=ago(300))])
            self.assertEqual(self.kicks, [], bad)
        # A record that is no time is no record: the first sweep's clock still stands.
        self.sweep([pr(7, opened=ago(300)), pr(9, head=NEW_HEAD, opened=tis.LATER)])
        self.assertEqual(self.kicks, [(9, NEW_HEAD)])

    def test_the_first_sweep_delivers_what_is_asked_for_already(self):
        """Vex's F2: the reviewer is requested on an old pull request before the loop's first
        sweep. That sweep delivers it; it does not spend an interval only looking."""
        out = self.sweep([pr(7, requested=True), pr(8, head=NEW_HEAD)])
        self.assertEqual(self.kicks, [(7, fg.HEAD)])
        self.assertNotIn("stall", out.lower())
        self.assertNotIn("never posted", out)
        self.assertIsNotNone(self.st.watch().get("armed_since"))
        self.sweep([pr(7, requested=True), pr(8, head=NEW_HEAD)])
        self.assertEqual(len(self.kicks), 1)

    def test_a_webhook_loops_first_sweep_still_only_looks(self):
        self.ingress("repo-hooks")
        watch = self.st.watch()
        self.sweep([pr(7, requested=True)])
        self.assertEqual(self.kicks, [])
        self.assertNotEqual(self.st.watch(), watch)

    def test_arm_records_the_moment_and_a_pause_does_not(self):
        _lines, ok = arm_action.perform(self.loop, False)
        self.assertEqual((ok, self.record()), (True, None), "pausing arms nothing")
        before = time.time()
        _lines, ok = arm_action.perform(self.loop, True)
        first = self.record()
        self.assertTrue(ok and before <= first <= time.time())
        # A second `arm` of an armed loop keeps the boundary: a pull request opened since the
        # first one, and not swept yet, must not become an old one.
        watch_sweep_ingress.mark_armed(self.loop, first - 600)
        _lines, ok = arm_action.perform(self.loop, True)
        self.assertEqual((ok, self.record()), (True, first - 600))
        first = self.record()
        _lines, ok = arm_action.perform(self.loop, False)
        self.assertTrue(ok)
        self.assertEqual(self.record(), first, "pausing arms nothing")
        # Armed again: what was opened while it was paused was announced to nobody, as a
        # webhook loop's paused hooks drop it. The boundary is the new arming.
        watch_sweep_ingress.mark_armed(self.loop, first - 600)
        _lines, ok = arm_action.perform(self.loop, True)
        self.assertGreaterEqual(self.record(), first)
        self.sweep([pr(7, opened=ago(300))], armed=None)
        self.assertEqual(self.kicks, [])

    def test_an_arming_that_could_not_be_written_is_not_called_armed_at_a_new_time(self):
        from unittest import mock
        from diaktoros import app_ingress
        with mock.patch.object(app_ingress, "pause_flag", return_value=None):
            _lines, ok = arm_action.perform(self.loop, True)
        self.assertFalse(ok)
        self.assertIsNone(self.record())
        # Armed out of a flag nobody could read: the boundary is now, whatever was on record.
        watch_sweep_ingress.mark_armed(self.loop, time.time() - 600)
        (self.st.dir / app_ingress.FILE).write_text("{not json")
        _lines, ok = arm_action.perform(self.loop, True)
        self.assertTrue(ok)
        self.assertLessEqual(time.time() - self.record(), 60)


for _name in dir(tis.Sweep):              # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Arming):
        setattr(Arming, _name, None)

if __name__ == "__main__":
    unittest.main()
