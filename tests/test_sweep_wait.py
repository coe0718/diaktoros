"""A sweep loop's wait is the watchdog job's interval, and the loop's readers say so (#2991).

``setup`` offers such a loop a short interval; ``init``, ``set`` and ``doctor`` say what the
shared job's interval is, and a slow job comes with the scheduler's own commands to replace it.
Nothing here changes the job.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_ingress_sweep_cli as cli  # noqa: E402
from diaktoros import config, doctor, watch_sweep_ingress  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.cli import install as cli_install  # noqa: E402
from diaktoros.cli import setup_command  # noqa: E402
from diaktoros.doctor import hook_checks, sweep_wait  # noqa: E402

EVERY_15 = ("the watchdog job runs every 15m: that is the longest a pull request waits for this "
            "loop. To shorten it: `hermes cron remove j1`, then `hermes cron create 2m --name "
            "\"{name}\" --no-agent --script {shim} --deliver telegram`. A run that finds nothing "
            "changed reads no pull request, and every loop shares the job")


class Wait(cli.Cli):
    def job(self, schedule, deliver="telegram", **more):
        """The shared job as the scheduler stores one that runs, and the shim it runs. ``more``
        overrides fields, to make it one that does not."""
        shim = cli_common._write_watchdog_shim()
        store = doctor.cron_store()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"jobs": [
            {"id": "other", "name": "something else", "schedule": {"kind": "interval", "minutes": 1}},
            {"id": "j1", "name": config.watchdog_job_name(), "schedule": schedule,
             "deliver": deliver, "script": shim.name, "no_agent": True, "enabled": True,
             "state": "scheduled", "next_run_at": "2026-12-10T22:00:00Z", **more}]}))
        return config.load_id("widgets") if (config.config_dir() / "widgets.json").exists() else None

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
                self.assertNotIn("the watchdog job runs", check.detail)
                lines = watch_sweep_ingress.switched({**loop, "ingress": "repo-hooks"}, loop)
                self.assertIn(f"  ⚠️ [widgets] the watchdog job will not sweep this loop "
                              f"({sweep_wait.trouble(loop)})", lines)
                self.assertFalse([line for line in lines if "the watchdog job runs" in line])
                self.assertEqual(cli_install._sweep_job_lines(loop, True), [
                    f"⚠️ the watchdog job will not sweep this loop ({sweep_wait.trouble(loop)}): "
                    "`hermes dk doctor --loop widgets` has the fix"])
                self.assertEqual(cli_install._sweep_job_lines(loop, False), [])

    def test_init_keeps_its_warning_when_the_job_that_is_there_will_not_run(self):
        self.job({"kind": "interval", "minutes": 2}, enabled=False)
        rc, out = self.install("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        self.assertIn("⚠️ no --schedule was given: this loop hears nothing until a watchdog job "
                      "runs", out)
        self.assertIn("Found: cron:job: j1 (diaktoros watchdog) is paused or disabled", out)
        self.assertNotIn("the watchdog job runs every", out)

    def test_init_with_a_schedule_says_so_when_the_shared_job_it_found_will_not_run(self):
        self.job({"kind": "interval", "minutes": 2}, state="paused")
        with mock.patch.object(cli_install, "_install_schedule",
                               return_value=(["watchdog already scheduled"], True)):
            rc, out = self.install("--ingress", "sweep", "--schedule", "2m")
        self.assertEqual(rc, 0, out)
        self.assertIn("  watchdog already scheduled\n  ⚠️ the watchdog job will not sweep this "
                      "loop (cron:job: j1 (diaktoros watchdog) is paused or disabled): `hermes dk "
                      "doctor --loop widgets` has the fix", out)
        self.assertNotIn("the watchdog job runs every", out)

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

    def test_a_job_doctor_is_only_unsure_of_is_neither_promised_nor_called_broken(self):
        loop = self.sweep_loop()
        self.job({"kind": "cron", "expr": "*/7 * * * *"})
        with mock.patch.dict(sys.modules, {"croniter": None}):       # not installed here
            self.assertEqual((sweep_wait.line(loop), sweep_wait.trouble(loop)), ("", ""))
        self.assertEqual(cli_install._sweep_job_lines(loop, True), [])

    def slow(self) -> str:
        return EVERY_15.format(name=config.watchdog_job_name(), shim=doctor.shim_path().name)

    def sweep_loop(self) -> dict:
        rc, out = self.install("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        return config.load_id("widgets")

    def test_the_wait_is_the_jobs_interval_and_a_slow_job_is_told_how_to_be_replaced(self):
        loop = self.sweep_loop()
        self.assertEqual(sweep_wait.line(loop), "", "no job to read: doctor's cron check has it")
        self.assertIn("cron:job: no cron store at ", sweep_wait.trouble(loop))
        self.job({"kind": "interval", "minutes": 15})
        self.assertEqual(sweep_wait.line(loop), self.slow())
        for minutes in (1, 2, sweep_wait.SLOW_MIN):
            self.job({"kind": "interval", "minutes": minutes})
            self.assertEqual(sweep_wait.line(loop), f"the watchdog job runs every {minutes}m: that "
                             "is the longest a pull request waits for this loop")
        self.job({"kind": "cron", "expr": "*/7 * * * *"})
        fake = types.SimpleNamespace(croniter=lambda expression: expression)
        with mock.patch.dict(sys.modules, {"croniter": fake}):       # the scheduler's own parser
            self.assertEqual(sweep_wait.line(loop), "the watchdog job runs on its own schedule "
                             "(*/7 * * * *): a pull request waits for its next run")
        doctor.cron_store().write_text("{not json")
        self.assertEqual(sweep_wait.line(loop), "")
        self.assertIn("cron:job: ", sweep_wait.trouble(loop))

    def test_a_webhook_loop_is_told_nothing(self):
        rc, out = self.install()
        self.assertEqual(rc, 0, out)
        self.job({"kind": "interval", "minutes": 15})
        self.assertEqual(sweep_wait.line(config.load_id("widgets")), "")

    def test_doctor_says_the_wait_with_the_missing_hooks(self):
        loop = self.sweep_loop()
        said = "nothing has to reach this host from GitHub"
        check, = hook_checks.check_hooks(loop, offline=True)
        self.assertTrue(check.detail.endswith(said), check.detail)
        self.job({"kind": "interval", "minutes": 15})
        check, = hook_checks.check_hooks(loop, offline=True)
        self.assertEqual(check.status, doctor.VERIFIED)
        self.assertTrue(check.detail.endswith(f"{said}; {self.slow()}"), check.detail)

    def test_set_onto_the_sweep_says_the_wait(self):
        rc, out = self.install()
        self.assertEqual(rc, 0, out)
        self.job({"kind": "interval", "minutes": 15})
        rc, out = self.run_cli(["set", "--loop", "widgets", "--ingress", "sweep"])
        self.assertEqual(rc, 0, out)
        self.assertIn(f"  note: {self.slow()}", out)

    def test_init_says_the_wait_once_the_job_is_there_and_hints_the_short_interval(self):
        self.job({"kind": "interval", "minutes": 15})
        with mock.patch.object(cli_install, "_install_schedule",
                               return_value=(["watchdog already scheduled"], True)):
            rc, out = self.install("--ingress", "sweep", "--schedule", "2m")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"  watchdog already scheduled\n  {self.slow()}", out)
        self.assertNotIn("no --schedule was given", out)

    def test_init_without_a_schedule_names_the_short_interval(self):
        rc, out = self.install("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        self.assertIn("no --schedule was given: this loop hears nothing until a watchdog job runs "
                      "(`hermes dk init --schedule 2m ...` or `hermes dk setup`", out)
        self.assertNotIn("the watchdog job runs every", out)

    def test_init_without_a_schedule_but_with_the_shared_job_says_the_wait_and_does_not_warn(self):
        """A second loop: the one job is there already, and sweeps this loop too."""
        self.job({"kind": "interval", "minutes": 2}, deliver="")
        rc, out = self.install("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("no --schedule was given", out)
        self.assertIn("  the watchdog job runs every 2m: that is the longest a pull request waits "
                      "for this loop\n", out)
        self.job({"kind": "interval", "minutes": 30}, deliver="")
        self.assertIn("then `hermes cron create 2m --name", sweep_wait.line(config.load_id("widgets")))
        self.assertIn("--deliver local`", sweep_wait.line(config.load_id("widgets")))

    def test_setup_offers_a_sweep_loop_the_short_interval_and_any_other_fifteen_minutes(self):
        for ingress, offered in (("sweep", "2m"), ("repo-hooks", "15m"), (None, "15m")):
            args = types.SimpleNamespace(schedule="", watchdog_deliver="", dry_run=True,
                                         ingress=ingress)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                setup_command._setup_watchdog(args, "widgets", False)
            self.assertIn(f"would schedule the shared watchdog job ({offered}, deliver=local)",
                          out.getvalue(), ingress)
        args = types.SimpleNamespace(schedule="30m", watchdog_deliver="", dry_run=True,
                                     ingress="sweep")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            setup_command._setup_watchdog(args, "widgets", False)
        self.assertIn("(30m, deliver=local)", out.getvalue(), "what was asked for is kept")


for _name in dir(cli.Cli):                # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Wait):
        setattr(Wait, _name, None)

if __name__ == "__main__":
    unittest.main()
