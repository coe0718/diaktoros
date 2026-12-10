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
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_ingress_sweep as tis  # noqa: E402
from diaktoros import app_ingress, arm_action, watch_sweep_ingress  # noqa: E402

pr, NEW_HEAD = tis.pr, tis.NEW_HEAD


def ago(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))


class Arming(tis.Sweep):
    def record(self):
        return watch_sweep_ingress.snapshot(self.st)[1]

    def flag_file(self) -> dict:
        return json.loads((self.st.dir / app_ingress.FILE).read_text())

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
        for bad in (None, time.time() + 9e6, [1], "noon"):
            (self.st.dir / app_ingress.FILE).write_text(
                json.dumps({"paused": False, watch_sweep_ingress.KEY: bad}))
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

    def test_an_arming_out_of_a_flag_nobody_can_read_starts_now(self):
        watch_sweep_ingress.mark_armed(self.loop, time.time() - 600)
        (self.st.dir / app_ingress.FILE).write_text("{not json")
        self.assertFalse(watch_sweep_ingress.mark_armed(self.loop), "init and set leave it be")
        self.assertEqual((self.st.dir / app_ingress.FILE).read_text(), "{not json")
        _lines, ok = arm_action.perform(self.loop, True)
        self.assertTrue(ok)
        self.assertLessEqual(time.time() - self.record(), 60)

    # -- Vex's F1, round 2: GitHub's second against the arming's fraction ---------------------------

    def test_one_opened_in_the_second_of_the_arming_is_reviewed_and_the_second_before_is_not(self):
        """Armed at .9 of a second; GitHub stamps a pull request opened at .95 with that second's
        :00, which reads as earlier. Which side of the arming it was cannot be told, its author
        cannot ask, so it is reviewed, once. The second before is old."""
        second = int(time.time()) - 600
        watch_sweep_ingress.mark_armed(self.loop, second + 0.9)
        stamp = lambda at: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))   # noqa: E731
        prs = [pr(7, opened=stamp(second)), pr(8, head=NEW_HEAD, opened=stamp(second - 1))]
        for _sweep in range(3):
            self.sweep(prs)
        self.assertEqual(self.kicks, [(7, fg.HEAD)])
        for armed, opened, since in ((second + 0.1, second, True), (second + 0.999, second, True),
                                     (second, second, True), (second + 0.0, second - 1, False),
                                     (second + 0.9, second + 1, True)):
            self.assertIs(watch_sweep_ingress.opened_since({"created_at": stamp(opened)}, armed),
                          since, (armed - second, opened - second))

    # -- Vex's F7: the flag and the boundary are one write -------------------------------------------

    def paused_with_an_old_boundary(self) -> float:
        old = time.time() - 600
        watch_sweep_ingress.mark_armed(self.loop, old)
        app_ingress.set_paused(self.st, True)
        return old

    def test_a_resume_whose_write_fails_leaves_the_loop_paused_with_nothing_delivered(self):
        old = self.paused_with_an_old_boundary()
        before = self.flag_file()
        with mock.patch.object(type(self.st), "kv_set_strict", side_effect=OSError("disk full")):
            lines, ok = arm_action.perform(self.loop, True)
        self.assertEqual((ok, lines), (False, [
            "the pause flag could not be written (disk full): nothing changed"]))
        self.assertEqual(self.flag_file(), before)
        self.assertEqual(watch_sweep_ingress.snapshot(self.st), (True, old))
        self.sweep([pr(7, opened=ago(300)), pr(8, head=NEW_HEAD, requested=True)], armed=None)
        self.assertEqual(self.kicks, [], "still paused: the old boundary reviews nothing")

    def test_no_reader_ever_sees_the_loop_armed_with_the_boundary_of_before_its_pause(self):
        """Every publish of the flag's file during a resume, as a sweep would read it at that
        moment: paused, or armed with the new boundary. Never armed with the old one."""
        old = self.paused_with_an_old_boundary()
        seen, real = [], type(self.st).kv_set_strict

        def publish(st, path, data):
            seen.append(watch_sweep_ingress.snapshot(self.st))        # just before this write
            real(st, path, data)
            seen.append(watch_sweep_ingress.snapshot(self.st))
        started = time.time()
        with mock.patch.object(type(self.st), "kv_set_strict", publish):
            _lines, ok = arm_action.perform(self.loop, True)
        self.assertTrue(ok)
        self.assertEqual(len(seen), 2, "one publish: the flag and the time together")
        self.assertEqual(seen[0], (True, old))
        self.assertIs(seen[1][0], False)
        self.assertGreaterEqual(seen[1][1], started)
        # What was opened during the pause stays old once armed.
        self.sweep([pr(7, opened=ago(300))], armed=None)
        self.assertEqual(self.kicks, [])

    def test_a_pause_that_lands_while_a_sweep_runs_stops_its_deliveries(self):
        """The sweep read the loop armed, then ``arm --pause`` landed: at each decision it reads
        the flag again, with the boundary, and delivers nothing."""
        app_ingress.set_paused(self.st, True)
        self.sweep([pr(7, requested=True), pr(8, head=NEW_HEAD, opened=tis.LATER)], armed=True)
        self.assertEqual(self.kicks, [])
        (self.st.dir / app_ingress.FILE).write_text("{not json")
        self.sweep([pr(7, requested=True)], armed=True)
        self.assertEqual(self.kicks, [], "a flag nobody can read starts nothing either")
        app_ingress.set_paused(self.st, False)
        self.sweep([pr(7, requested=True)], armed=True)
        self.assertEqual(self.kicks, [(7, fg.HEAD)])

    def test_a_pause_that_races_the_record_of_an_arming_is_not_undone(self):
        """Vex's F8: ``init``/``set`` read the flag to write it back beside the time. An
        ``arm --pause`` that starts right after that read must wait for the write and then stand:
        it is never reported done and then cleared. The same for ``arm``'s own read and write."""
        import threading
        real = watch_sweep_ingress.snapshot
        for name, write in (("init/set", lambda: watch_sweep_ingress.mark_armed(self.loop)),
                            ("arm", lambda: watch_sweep_ingress.arm(self.st))):
            with self.subTest(writer=name):
                app_ingress.set_paused(self.st, False)
                pauses, waited = [], []

                def read(st, real=real, pauses=pauses, waited=waited):
                    seen = real(st)
                    if not pauses:        # the writer has read the flag: now someone pauses
                        pauses.append(threading.Thread(
                            target=lambda: arm_action.perform(self.loop, False)))
                        pauses[0].start()
                        pauses[0].join(0.5)
                        waited.append(pauses[0].is_alive())
                    return seen
                with mock.patch.object(watch_sweep_ingress, "snapshot", read):
                    write()
                pauses[0].join(10)
                self.assertEqual(waited, [True], "the pause waited for the write it raced")
                self.assertIs(real(self.st)[0], True, "and it stands")
                self.sweep([pr(7, requested=True)], armed=None)
                self.assertEqual(self.kicks, [])

    def test_init_and_set_say_so_when_the_arming_cannot_be_recorded(self):
        with mock.patch.object(type(self.st), "kv_set_strict", side_effect=OSError("disk full")):
            self.assertFalse(watch_sweep_ingress.mark_armed(self.loop))
            lines = watch_sweep_ingress.switched({**self.loop, "ingress": "repo-hooks"}, self.loop)
        self.assertEqual(lines[0], "  ⚠️ [one] the arming time could not be recorded: pull requests "
                         "open at the first sweep count as old (`hermes dk arm --loop one` "
                         "records it)")
        self.assertIsNone(self.record())


for _name in dir(tis.Sweep):              # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Arming):
        setattr(Arming, _name, None)

if __name__ == "__main__":
    unittest.main()
