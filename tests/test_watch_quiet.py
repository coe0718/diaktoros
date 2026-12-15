"""The watchdog's quiet pass for a loop on the sweep (#2991 step 2).

A sweep loop's job runs every couple of minutes. A run that finds the listing as the last full
sweep left it stops there and reads no pull request. Anything that could give a sweep
something to do, or that cannot be told, makes the run a full one; and a full one still runs
at least every ``FULL_EVERY_S``.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_ingress_sweep as tis  # noqa: E402
from diaktoros import app_ingress, gh, review_kick, watch_quiet  # noqa: E402
from scripts import watchdog  # noqa: E402

NEW_HEAD = tis.NEW_HEAD
READS = types.SimpleNamespace(data={"login": "reader"}, error="", status=200, headers={})


def pr(number=7, at="2026-12-10T10:00:00Z", **more):
    """A listed pull request as GitHub gives it once it has worked out that it merges."""
    return tis.pr(number, updated_at=at, **{"mergeable": True, "mergeable_state": "clean", **more})


class Quiet(tis.Sweep):
    ARMED = None                          # the loop's own flag; a subclass on hooks says True

    def run_once(self, prs, probe=READS):
        """One watchdog run over ``prs`` with GitHub answering; whether it was a full sweep."""
        # The fixture's seats have no token, so a sweep's own reads fail. A test module earlier
        # in the process may have left gate-failure recording on, and a recorded failure is an
        # alert the next run rightly makes a full sweep for; these tests are not about that.
        with mock.patch.object(gh, "auth_probe", return_value=probe), \
                mock.patch.object(gh, "_RECORD_FAILURES", False), \
                mock.patch.object(watchdog, "_recover", wraps=watchdog._recover) as full:
            self.out = self.sweep(prs, armed=self.ARMED)
        return bool(full.call_count)

    def full_then(self, prs, after=None):
        """A full sweep over ``prs``; then, after ``after()``, whether the next run is full."""
        self.assertTrue(self.run_once(prs))
        self.assertTrue(self.run_once(prs) is False, "the fixture's baseline: unchanged is quiet")
        return self.run_once(after() if after else prs)

    def test_a_run_that_finds_the_listing_unchanged_reads_no_pull_request(self):
        prs = [pr(7, requested=True), pr(8, head=NEW_HEAD)]
        self.assertTrue(self.run_once(prs), "the first armed sweep is a full one")
        self.assertEqual(self.kicks, [(7, fg.HEAD)])
        stamped = self.st.watch()
        self.st.watch_save({**stamped, "last_run": "2000-01-01T00:00:00Z",
                            "open_prs": {"at": 1.0, "numbers": [7, 8]}})
        with mock.patch.object(gh, "pr", side_effect=AssertionError("a quiet pass reads none")), \
                mock.patch.object(gh, "reviews", side_effect=AssertionError("nor its reviews")), \
                mock.patch.object(gh, "auth_probe", return_value=READS), \
                mock.patch.object(gh, "open_prs", return_value=prs), \
                mock.patch.object(watchdog.route_intent, "heal", return_value=[]):
            lines = watchdog.sweep_loop(self.loop, self.st)
        self.assertEqual(lines, [])
        after = self.st.watch()
        self.assertGreater(after["last_run"], "2026", "it ran, and says so (doctor reads this)")
        self.assertGreater(after["open_prs"]["at"], 1.0)
        self.assertEqual(after["open_prs"]["numbers"], [7, 8])
        self.assertEqual(after[watch_quiet.KEY], stamped[watch_quiet.KEY], "measured from the full one")
        self.assertEqual(after["review_kicks"], stamped["review_kicks"])

    def test_whatever_a_sweep_acts_on_changing_makes_the_run_full(self):
        base = [pr(7), pr(8, head=NEW_HEAD)]
        later = "2026-12-10T10:05:00Z"
        for what, changed in (
                ("a push", [pr(7, at=later, head="c" * 40), base[1]]),
                ("a review or a comment", [pr(7, at=later), base[1]]),
                ("a request", [pr(7, requested=True), base[1]]),
                ("a team request", [pr(7, requested_teams=[{"slug": "core"}]), base[1]]),
                ("a draft made ready", [pr(7, draft=True), base[1]]),
                ("one opened", base + [pr(9, head="d" * 40)]),
                ("one closed", base[:1])):
            with self.subTest(what=what):
                self.assertTrue(self.full_then(base, lambda changed=changed: changed))

    def test_a_request_is_delivered_by_the_very_next_run(self):
        self.assertFalse(self.full_then([pr(7)]))
        self.assertEqual(self.kicks, [])
        asked = [pr(7, at="2026-12-10T10:05:00Z", requested=True)]
        self.assertTrue(self.run_once(asked))
        self.assertEqual(self.kicks, [(7, fg.HEAD)])
        self.assertFalse(self.run_once(asked))

    def test_a_full_sweep_still_runs_once_the_last_one_is_old(self):
        def age(seconds):
            def back():
                watch = self.st.watch()
                watch[watch_quiet.KEY]["at"] -= seconds
                self.st.watch_save(watch)
                return [pr(7)]
            return back
        self.assertFalse(self.full_then([pr(7)], age(watch_quiet.FULL_EVERY_S - 60)))
        self.assertTrue(self.run_once(age(120)()), "past it now")
        self.assertLess(watch_quiet.FULL_EVERY_S, 15 * 60, "a 15-minute job's every run is full")

    def test_what_is_waiting_on_this_host_makes_the_run_full(self):
        def owed():
            review_kick.owe(self.loop, 7, fg.HEAD)
            return [pr(7)]

        def queued():
            review_kick._owed_path(self.loop, 7).unlink()
            self.st.queue_add("fixer", "owner/one#7", fg.HEAD, "https://example.invalid/7", "busy")
            return [pr(7)]

        def rearmed():
            self.st.queue_pop("fixer", "owner/one#7")
            app_ingress.set_paused(self.st, True)
            self.assertFalse(self.run_once([pr(7)]), "paused: no sweep at all")
            from diaktoros import watch_sweep_ingress
            watch_sweep_ingress.arm(self.st)
            return [pr(7)]
        self.assertTrue(self.full_then([pr(7)], owed), "a delivery still owed a decision")
        for name, change in (("queued", queued), ("armed again", rearmed)):
            with self.subTest(what=name):
                self.assertTrue(self.run_once(change()))

    def test_what_cannot_be_told_is_not_called_unchanged(self):
        bare = [tis.pr(7)]                                # no updated_at
        self.assertTrue(self.run_once(bare))
        self.assertTrue(self.run_once(bare))
        self.assertNotIn(watch_quiet.KEY, self.st.watch())
        for entry in ("not a pull request", {**pr(7), "number": "7"}, {**pr(7), "head": {}},
                      {**pr(7), "updated_at": None}):
            self.assertIsNone(watch_quiet.fingerprint(self.st, [pr(8, head=NEW_HEAD), entry]))
        self.assertNotEqual(watch_quiet.fingerprint(self.st, [pr(7)]),       # a force-push in
                            watch_quiet.fingerprint(self.st, [pr(7, head=NEW_HEAD)]))  # one second
        self.assertEqual(watch_quiet.fingerprint(self.st, [pr(7), pr(8, head=NEW_HEAD)]),
                         watch_quiet.fingerprint(self.st, [pr(8, head=NEW_HEAD), pr(7)]))

    def test_a_run_whose_reads_are_failing_is_a_full_one(self):
        blind = types.SimpleNamespace(data=None, error="HTTP 401 bad credentials", status=401,
                                      headers={})
        self.assertFalse(self.full_then([pr(7)]))
        self.assertTrue(self.run_once([pr(7)], probe=blind))
        self.assertIn("401", self.out)

    def test_a_failing_read_that_has_not_alerted_yet_is_a_full_one_too(self):
        flaky = types.SimpleNamespace(data=None, error="HTTP 502 bad gateway", status=502,
                                      headers={})
        self.assertFalse(self.full_then([pr(7)]))
        self.assertTrue(self.run_once([pr(7)], probe=flaky))
        self.assertEqual(self.out.strip(), "", "one failure in a row is not said yet")

    def test_a_run_that_has_something_to_say_is_a_full_one(self):
        self.assertFalse(self.full_then([pr(7)]))
        with mock.patch.object(watchdog.gate_shims, "heal", return_value=["healed a gate shim"]):
            self.assertTrue(self.run_once([pr(7)]))
        self.assertIn("healed a gate shim", self.out)

    def test_a_full_sweep_that_could_not_read_everything_is_not_measured_from(self):
        for field in ("pr_failures", "unjudged", "unknown"):
            sweep = types.SimpleNamespace(watch={watch_quiet.KEY: {"at": 1, "print": "x"}}, now=5.0,
                                          listing_print="abc", pr_failures=[], unjudged=set(),
                                          unknown=[])
            watch_quiet.remember(sweep)
            self.assertEqual(sweep.watch, {watch_quiet.KEY: {"at": 5.0, "print": "abc"}})
            setattr(sweep, field, [(7, "refused")])
            watch_quiet.remember(sweep)
            self.assertEqual(sweep.watch, {}, field)

    def test_mergeability_github_had_not_worked_out_is_read_again_by_the_next_run(self):
        unsure = [pr(7, mergeable=None, mergeable_state="unknown")]
        with mock.patch.object(watchdog.watch_conflicts.time, "sleep"):
            self.assertTrue(self.run_once(unsure))
            self.assertTrue(self.run_once(unsure))
        self.assertNotIn(watch_quiet.KEY, self.st.watch())

    def test_a_quiet_pass_reads_nothing_for_the_ready_notice_or_the_merge_check(self):
        # #3034: both on, the full sweep reads for them (once, shared); a quiet pass not at all.
        import json
        from diaktoros import config, merge_check, observer, ready
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "merge_check": "on",
                                    "observer": {"route": "r", "deliver": "telegram",
                                                 "profile": "p"}}))
        self.loop = config.load_id("one")
        self.assertTrue(config.merge_check_on(self.loop))
        self.assertEqual(observer.configured(self.loop), "")
        from diaktoros import ci
        read = mock.Mock(side_effect=lambda _loop, prs: {p["number"]: {
            "reviews": [], "detail": {}, "files": [], "ci": ci.CIState(passed=["tests"])}
            for p in prs})
        live = mock.Mock(return_value={"detail": {}, "ci": ci.CIState(passed=["tests"])})
        with mock.patch.object(ready, "_reads", read), mock.patch.object(ready, "_live", live), \
                mock.patch.object(merge_check, "post", return_value=(None, "")), \
                mock.patch.object(gh, "open_prs_read", return_value=([pr(7)], "")):
            self.assertTrue(self.run_once([pr(7)]))
            self.assertEqual([len(c.args[1]) for c in read.call_args_list], [1, 0],
                             "the full sweep: #7 read once, for both")
            self.assertEqual(live.call_count, 1, "its CI and detail read again for the check")
            read.reset_mock(), live.reset_mock()
            self.assertFalse(self.run_once([pr(7)]))
        read.assert_not_called()
        live.assert_not_called()

for _name in dir(tis.Sweep):              # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Quiet):
        setattr(Quiet, _name, None)

if __name__ == "__main__":
    unittest.main()
