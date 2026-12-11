"""A watchdog job that will not run, or has stopped, promises a sweep loop nothing (#2991).

Review of #3000. The wait a sweep loop's readers state is the job's interval, and only while
the job runs. A job that is paused, disabled, completed or set up wrong, a shim that is gone,
and a scheduler this loop's own record proves has stopped firing it each bound nothing:
``init``, ``set`` and ``doctor`` say what is wrong instead, and ``init`` keeps its warning.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_sweep_wait as tsw  # noqa: E402
from diaktoros import config, doctor, state as state_mod, watch_sweep_ingress  # noqa: E402
from diaktoros.cli import install as cli_install  # noqa: E402
from diaktoros.doctor import hook_checks, sweep_wait  # noqa: E402


class Job(tsw.Wait):
    # What a job that will not run looks like, and what doctor's check says of it.
    WILL_NOT_RUN = (
        ({"enabled": False}, "cron:job: j1 (diaktoros watchdog) is paused or disabled"),
        ({"state": "paused"}, "cron:job: j1 (diaktoros watchdog) is paused or disabled"),
        ({"paused_at": "2026-12-01T00:00:00Z"}, "cron:job: j1 (diaktoros watchdog) is paused or disabled"),
        ({"state": "completed"}, "cron:job: j1 (diaktoros watchdog) is completed"),
        ({"script": "something-else.py"}, "cron:job: j1 runs 'something-else.py' (no_agent=True)"),
        ({"no_agent": False}, "(no_agent=False), expected"),
        ({"schedule": {"kind": "interval", "minutes": 0}}, "cron:job: j1 has no valid stored schedule"),
        ({"schedule": "every 2m"}, "cron:job: j1 has no valid stored schedule"),
        ({"next_run_at": None}, "cron:job: j1 has no valid next_run_at"))

    def test_a_job_that_will_not_run_bounds_nothing_and_every_reader_says_what_is_wrong(self):
        """Vex's F1. A paused, disabled, completed or misconfigured job is no promise of a wait:
        ``init`` keeps its warning, ``set`` and ``init --schedule`` say the job will not sweep,
        and ``doctor``'s hooks line claims nothing (its cron check has the rest)."""
        loop = self.sweep_loop()
        for broken, said in self.WILL_NOT_RUN:
            with self.subTest(job=broken):
                self.job(**{"schedule": {"kind": "interval", "minutes": 2}, **broken})
                self.assertEqual(sweep_wait.line(loop), "")
                self.assertIn(said, sweep_wait.trouble(loop))
                check, = hook_checks.check_hooks(loop, offline=True)
                self.assertNotIn("the watchdog job is set to run", check.detail)
                lines = watch_sweep_ingress.switched({**loop, "ingress": "repo-hooks"}, loop)
                self.assertIn(f"  ⚠️ [widgets] the watchdog job will not sweep this loop "
                              f"({sweep_wait.trouble(loop)})", lines)
                self.assertFalse([line for line in lines if "the watchdog job is set to run" in line])
                self.assertEqual(cli_install._sweep_job_lines(loop, True), [
                    f"⚠️ the watchdog job will not sweep this loop ({sweep_wait.trouble(loop)}): "
                    "`hermes dk doctor --loop widgets` has the rest"])
                self.assertEqual(cli_install._sweep_job_lines(loop, False), [])

    def test_init_keeps_its_warning_when_the_job_that_is_there_will_not_run(self):
        self.job({"kind": "interval", "minutes": 2}, enabled=False)
        rc, out = self.install("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        self.assertIn("⚠️ no --schedule was given: this loop hears nothing until a watchdog job "
                      "runs", out)
        self.assertIn("Found: the watchdog job will not sweep this loop (cron:job: j1 (diaktoros "
                      "watchdog) is paused or disabled)", out)
        self.assertNotIn("the watchdog job is set to run", out)

    def test_init_with_a_schedule_says_so_when_the_shared_job_it_found_will_not_run(self):
        self.job({"kind": "interval", "minutes": 2}, state="paused")
        with mock.patch.object(cli_install, "_install_schedule",
                               return_value=(["watchdog already scheduled"], True)):
            rc, out = self.install("--ingress", "sweep", "--schedule", "2m")
        self.assertEqual(rc, 0, out)
        self.assertIn("  watchdog already scheduled\n  ⚠️ the watchdog job will not sweep this "
                      "loop (cron:job: j1 (diaktoros watchdog) is paused or disabled): `hermes dk "
                      "doctor --loop widgets` has the rest", out)
        self.assertNotIn("the watchdog job is set to run", out)

    def test_a_shim_that_is_gone_or_changed_bounds_nothing_either(self):
        loop = self.sweep_loop()
        self.job({"kind": "interval", "minutes": 2})
        self.assertNotEqual(sweep_wait.line(loop), "")
        doctor.shim_path().write_text("# not the shim init writes\n")
        self.assertEqual(sweep_wait.line(loop), "")
        self.assertIn("cron:shim: ", sweep_wait.trouble(loop))
        doctor.shim_path().unlink()
        self.assertEqual(sweep_wait.line(loop), "")
        self.assertIn("cron:shim: no ", sweep_wait.trouble(loop))

    UNSURE = ("cron:job: j1 cron schedule could not be validated here (croniter unavailable); the "
              "stored job may be valid — check on the scheduler host")

    def test_a_job_doctor_is_only_unsure_of_is_not_promised_not_called_broken_and_not_passed_over(self):
        """Vex's F4. A cron expression with no parser here to validate it may never fire. It is
        not trouble and not a wait, and no reader may say nothing: silence reads as "it runs"."""
        loop = self.sweep_loop()
        self.job({"kind": "cron", "expr": "not a cron expression"})
        said = f"the watchdog job could not be verified to run ({self.UNSURE})"
        with mock.patch.dict(sys.modules, {"croniter": None}):       # not installed here
            self.assertEqual((sweep_wait.line(loop), sweep_wait.trouble(loop)), ("", ""))
            self.assertEqual(sweep_wait.doubt(loop), self.UNSURE)
            self.assertEqual(sweep_wait.caveat(loop), said)
            self.assertEqual(cli_install._sweep_job_lines(loop, True),
                             [f"⚠️ {said}: `hermes dk doctor --loop widgets` has the rest"])
            lines = watch_sweep_ingress.switched({**loop, "ingress": "repo-hooks"}, loop)
            self.assertIn(f"  ⚠️ [widgets] {said}", lines)
            check, = hook_checks.check_hooks(loop, offline=True)
            self.assertNotIn("is set to run", check.detail)
            (config.config_dir() / "widgets.json").unlink()
            rc, out = self.install("--ingress", "sweep")           # init, with no --schedule
        self.assertEqual(rc, 0, out)
        self.assertIn("⚠️ no --schedule was given: this loop hears nothing until a watchdog job "
                      "runs", out)
        self.assertIn(f"Found: {said}", out)
        self.assertNotIn("is set to run", out)

    def test_each_reader_says_exactly_one_of_the_wait_the_trouble_and_the_doubt(self):
        loop = self.sweep_loop()
        for name, job in (("runs", {}), ("broken", {"enabled": False}),
                          ("unsure", {"schedule": {"kind": "cron", "expr": "* * * * *"}})):
            with self.subTest(job=name), mock.patch.dict(sys.modules, {"croniter": None}):
                self.job(**{"schedule": {"kind": "interval", "minutes": 2}, **job})
                three = (sweep_wait.line(loop), sweep_wait.trouble(loop), sweep_wait.doubt(loop))
                self.assertEqual([bool(part) for part in three],
                                 [name == "runs", name == "broken", name == "unsure"], three)
                self.assertEqual(bool(sweep_wait.caveat(loop)), name != "runs")
        self.job({"kind": "interval", "minutes": 2})
        with mock.patch.object(sweep_wait, "watchdog_job", return_value=None):
            self.assertEqual(sweep_wait.line(loop), "")
            self.assertEqual(sweep_wait.doubt(loop),
                             "cron:job: its entry in the scheduler's store cannot be read")
        self.assertEqual(sweep_wait.doubt(config.load_id("widgets") | {"ingress": "repo-hooks"}), "")

    # -- Vex's F2: a job that is set to run and has stopped ---------------------------------------

    def last_ran(self, loop, stamp) -> None:
        st = state_mod.state_for(loop)
        st.watch_save({**st.watch(), "last_run": stamp})

    def test_a_watchdog_proven_to_have_stopped_bounds_nothing_and_every_reader_says_so(self):
        """The job is stored right and the scheduler is not firing it: this loop's last sweep
        is older than twice the interval. No reader may say two minutes."""
        loop = self.sweep_loop()
        self.job({"kind": "interval", "minutes": 2})
        self.assertNotEqual(sweep_wait.line(loop), "", "not swept yet: nothing proves it stopped")
        self.assertEqual(sweep_wait.trouble(loop), "")
        self.last_ran(loop, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60)))
        self.assertNotEqual(sweep_wait.line(loop), "", "a minute ago, on a 2m job: it runs")
        self.last_ran(loop, "2020-01-01T00:00:00Z")
        stopped = sweep_wait.trouble(loop)
        self.assertTrue(stopped.startswith("watchdog:run: last run 2020-01-01T00:00:00Z"), stopped)
        self.assertIn("is older than 2× the 2m schedule", stopped)
        self.assertEqual(sweep_wait.line(loop), "")
        check, = hook_checks.check_hooks(loop, offline=True)
        self.assertNotIn("is set to run", check.detail)
        lines = watch_sweep_ingress.switched({**loop, "ingress": "repo-hooks"}, loop)
        self.assertIn(f"  ⚠️ [widgets] the watchdog job will not sweep this loop ({stopped})", lines)
        self.assertFalse([line for line in lines if "is set to run" in line])
        self.assertEqual(cli_install._sweep_job_lines(loop, True), [
            f"⚠️ the watchdog job will not sweep this loop ({stopped}): `hermes dk doctor --loop "
            "widgets` has the rest"])
        self.assertEqual(cli_install._sweep_job_lines(loop, False), [])

    def test_init_keeps_its_warning_over_state_that_proves_the_watchdog_stopped(self):
        """A loop made again over state an earlier one left: the job is stored right, and this
        loop's record says it has not swept since 2020."""
        loop = self.sweep_loop()
        self.job({"kind": "interval", "minutes": 2})
        self.last_ran(loop, "2020-01-01T00:00:00Z")
        (config.config_dir() / "widgets.json").unlink()
        rc, out = self.install("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        self.assertIn("⚠️ no --schedule was given: this loop hears nothing until a watchdog job "
                      "runs", out)
        self.assertIn("Found: the watchdog job will not sweep this loop (watchdog:run: last run "
                      "2020-01-01T00:00:00Z", out)
        self.assertNotIn("is set to run", out)


for _name in dir(tsw.Wait):               # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Job):
        setattr(Job, _name, None)

if __name__ == "__main__":
    unittest.main()
