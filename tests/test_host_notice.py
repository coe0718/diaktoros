#!/usr/bin/env python3
"""#3132: the operator's host notice destination, and a gate's send when no watchdog sweeps.

A refused config with no readable loop and no snapshot to speak through is sent to the host
destination the operator set (``host_notice``), all-clear included; the route registry alone is
never one. With no watchdog sweep recorded, or the last stale, a gate that records an unannounced
refusal starts one sweep, detached, and a burst starts one; with a fresh sweep, none.
"""
from __future__ import annotations
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import json
import pathlib
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_config_refused as refused  # noqa: E402
import test_token_file_settings as tf  # noqa: E402
from diaktoros import config, config_refused, doctor, host_notice, routes  # noqa: E402
from diaktoros.cli import setup_command  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402

T0 = refused.T0
HOST_ROUTE = "dk-host"
OTHER = "acme/other"


class Base(refused.Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: host_notice.path().unlink(missing_ok=True))
        cfg = self.widgets()
        cfg.pop("observer", None)                 # no loop can take a notice
        (t.LOOPS_DIR / "widgets.json").write_text(json.dumps(cfg))

    def host_posts(self, route: str = HOST_ROUTE) -> list[dict]:
        return [t.notice(r) for r in t.observer_posts(route)]

    def set_host(self, route: str = HOST_ROUTE) -> str:
        return host_notice.install(host_notice.check(route, "telegram", t.HOST))


class Destination(Base):
    def test_with_no_loop_or_snapshot_the_host_destination_gets_one_notice_and_the_all_clear(self):
        self.assertIn(f"route {HOST_ROUTE} (telegram", self.set_host())
        stray = self.stray()
        lines = config_refused.sweep(T0)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f"via [{host_notice.HOST_ID}]", lines[0])
        self.assertEqual(config_refused.sweep(T0 + 60), [])          # once per cause
        [notice] = self.host_posts()
        self.assertEqual(notice["event"], "config_refused")
        self.assertIn("ruleset.json", notice["message"])
        stray.unlink()
        lines = config_refused.sweep(T0 + 120)
        self.assertIn("config loads again", lines[0])
        self.assertEqual([n["event"] for n in self.host_posts()], ["config_refused", "config_loaded"])

    def test_a_route_only_in_the_registry_is_never_a_destination(self):
        # The route exists, written exactly as `set` writes it, but no host file authorizes it.
        self.set_host()
        host_notice.path().unlink()
        self.assertIsNotNone(routes.route(HOST_ROUTE))
        self.stray()
        lines = config_refused.sweep(T0)
        self.assertIn("this line is the notice", lines[0])
        self.assertIn("--host-notice-route", lines[0])
        self.assertEqual(self.host_posts(), [])

    def test_a_route_moved_away_from_what_the_file_authorizes_gets_nothing(self):
        self.set_host()
        subs = json.loads(t.SUBS.read_text())
        subs[HOST_ROUTE]["deliver"] = "discord"                      # rewritten by someone else
        t.SUBS.write_text(json.dumps(subs))
        self.stray()
        config_refused.sweep(T0)
        self.assertEqual(self.host_posts(), [])

    def test_a_readable_loop_still_comes_first(self):
        self.set_host()
        t.observer_route()                                           # widgets has a feed again
        self.stray()
        lines = config_refused.sweep(T0)
        self.assertIn("via [widgets]", lines[0])
        self.assertEqual(self.host_posts(), [])

    def test_a_real_loop_named_like_the_destination_does_not_hide_it(self):
        # Review of #3162, F9: a readable loop with the host pseudo-loop's id, whose feed can't
        # take the notice (its state directory is gone), must not stand in for the destination.
        self.set_host()
        t.observer_route()
        cfg = {**self.widgets(), "id": host_notice.HOST_ID, "repo": "acme/elsewhere",
               "state_dir": str(t.TMP / "host-notice-gone")}
        (t.LOOPS_DIR / f"{host_notice.HOST_ID}.json").write_text(json.dumps(cfg))
        self.addCleanup((t.LOOPS_DIR / f"{host_notice.HOST_ID}.json").unlink, missing_ok=True)
        widgets = self.widgets()
        widgets.pop("observer")                                      # widgets: no feed again
        (t.LOOPS_DIR / "widgets.json").write_text(json.dumps(widgets))
        self.assertEqual(config.load_id(host_notice.HOST_ID)["id"], host_notice.HOST_ID)
        self.stray()
        lines = config_refused.sweep(T0)
        self.assertIn(f"via [{host_notice.HOST_ID}]", lines[0])
        self.assertEqual([n["event"] for n in self.host_posts()], ["config_refused"])

    def test_moving_and_clearing_the_destination_removes_the_old_route(self):
        self.set_host()
        self.set_host("dk-host-2")
        self.assertIsNone(routes.route(HOST_ROUTE))
        self.assertIsNotNone(routes.route("dk-host-2"))
        self.assertIn("removed", host_notice.clear())
        self.assertIsNone(routes.route("dk-host-2"))
        self.assertIsNone(host_notice.read())
        self.assertEqual(host_notice.describe(), "not set")

    def test_a_loops_route_name_or_a_bad_host_is_refused(self):
        t.observer_route()
        with self.assertRaisesRegex(ValueError, "loop widgets's"):
            host_notice.check("widgets-observe", "telegram", t.HOST)
        with self.assertRaises(ValueError):
            host_notice.check(HOST_ROUTE, "telegram", "")
        with self.assertRaises(ValueError):
            host_notice.check("a b", "telegram", t.HOST)

    def test_its_files_are_host_files_and_doctor_passes_them(self):
        # #3162 review F5: registered in config.HOST_FILES, with no name from before the rename,
        # so doctor's old-name check never reads them as leftovers.
        self.set_host()
        self.assertEqual(host_notice.path(), config.home() / "diaktoros-host.json")
        self.assertEqual(host_notice.state_dir(), config.home() / "state/diaktoros-host-notice")
        self.assertEqual({config.HOST_FILES[k][1] for k in ("host_notice", "host_notice_state")},
                         {None})
        self.assertTrue(host_notice.path().exists() and host_notice.state_dir().is_dir())
        self.assertEqual(doctor.check_host_names().status, doctor.VERIFIED)

    def test_an_unreadable_host_file_is_never_overwritten(self):
        host_notice.path().write_text("{not json")
        self.assertIsNone(host_notice.read())
        with self.assertRaises(ValueError):
            self.set_host()
        self.assertEqual(host_notice.path().read_text(), "{not json")


class GateSend(Base):
    def unswept(self) -> None:
        data = self.record()
        data.pop("watchdog_at", None)
        config_refused.path().write_text(json.dumps(data))

    def burst(self, count: int = 10) -> mock.MagicMock:
        with mock.patch.object(config_refused, "_start_sweep") as start:
            for _ in range(count):
                self.event(9, "synchronize")
        return start

    def test_with_no_watchdog_sweep_a_burst_starts_one_sweep(self):
        self.stray()
        self.unswept()
        self.assertEqual(self.burst().call_count, 1)

    def test_with_a_stale_sweep_a_burst_starts_one_sweep(self):
        self.stray()
        self.swept(time.time() - config_refused.GATE_SEND_STALE_S - 5)
        self.assertEqual(self.burst().call_count, 1)

    def test_with_a_fresh_sweep_the_gates_send_nothing(self):
        self.stray()
        self.swept()
        self.assertEqual(self.burst().call_count, 0)

    def test_an_announced_cause_is_not_sent_again_by_a_gate(self):
        self.set_host()
        self.stray()
        self.unswept()
        config_refused.sweep(time.time(), source="gate")            # what the gate started
        self.assertNotIn("watchdog_at", self.record())               # a gate's is not a watchdog's
        self.assertEqual(len(self.host_posts()), 1)
        data = self.record()
        data["repos"][t.REPO]["gate_send_at"] = 0
        config_refused.path().write_text(json.dumps(data))
        self.assertEqual(self.burst().call_count, 0)

    def test_another_cause_in_the_same_minute_starts_its_own_sweep(self):
        # #3162 review F2: the throttle is per cause, so a second repository's refusal right after
        # the first's sweep is not left waiting for a gate event that may never come.
        self.stray()
        self.stray("other", repo=OTHER)
        self.unswept()
        with mock.patch.object(config_refused, "_start_sweep", return_value=True) as start:
            self.event(9)
            config_refused.record_gate(OTHER, t.pr_payload(3), "refused", "gate_reviewer")
            self.event(10)
        self.assertEqual(start.call_count, 2)

    def test_a_sweep_that_fails_to_start_is_tried_by_the_next_gate(self):
        self.stray()
        self.unswept()
        with mock.patch.object(config_refused.subprocess, "Popen", side_effect=OSError("no fork")):
            self.event(9)
        self.assertNotIn("gate_send_at", self.record()["repos"][t.REPO])
        self.assertEqual(self.burst(1).call_count, 1)

    def test_the_gate_log_is_emptied_past_its_cap(self):
        log = config_refused.gate_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("x" * (config_refused.GATE_LOG_MAX + 1))
        self.addCleanup(config_refused._STARTED.clear)
        with mock.patch.object(config_refused.subprocess, "Popen") as popen:
            self.assertTrue(config_refused._start_sweep())
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(log.stat().st_size, 0)
        log.write_text("kept\n")                                    # under the cap: appended to
        with mock.patch.object(config_refused.subprocess, "Popen"):
            config_refused._start_sweep()
        self.assertEqual(log.read_text(), "kept\n")

    def test_a_gate_sweep_that_reaches_no_one_marks_nothing(self):
        # #3162 review F3: its line has no reader, so the cause stays due for whoever can say it.
        self.stray()
        self.unswept()
        lines = config_refused.sweep(time.time(), source="gate")
        self.assertIn("this line is the notice", lines[0])
        self.assertIsNone(self.record()["repos"][t.REPO]["notified_at"])
        self.set_host()
        lines = config_refused.sweep(time.time(), source="gate")
        self.assertIn(f"via [{host_notice.HOST_ID}]", lines[0])
        self.assertEqual(len(self.host_posts()), 1)

    def test_a_real_gate_starts_a_detached_sweep_that_sends(self):
        self.set_host()
        self.stray()
        self.unswept()
        proc = self.gate("gate_reviewer.py", t.pr_payload(7))
        self.assertTrue(proc.stdout.startswith("[SILENT]"), proc)
        deadline = time.monotonic() + 60
        while not self.host_posts() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual([n["event"] for n in self.host_posts()], ["config_refused"])

    def test_a_real_gates_sweep_with_no_destination_logs_its_line_and_leaves_it_due(self):
        self.stray()
        self.unswept()
        proc = self.gate("gate_reviewer.py", t.pr_payload(7))
        self.assertTrue(proc.stdout.startswith("[SILENT]"), proc)
        log = config_refused.gate_log()
        deadline = time.monotonic() + 60
        while "this line is the notice" not in (log.read_text() if log.exists() else ""):
            self.assertLess(time.monotonic(), deadline, "the detached sweep logged nothing")
            time.sleep(0.2)
        self.assertIsNone(self.record()["repos"][t.REPO]["notified_at"])
        self.set_host()
        config_refused.sweep()                                       # the watchdog, back
        self.assertEqual([n["event"] for n in self.host_posts()], ["config_refused"])


class CliPaths(unittest.TestCase):
    """The same destination through ``set`` (no ``--loop``), ``init``, ``apply`` and ``setup``."""
    setUp_fixture = tf.TokenFileSettingsTests.setUp
    pat = tf.TokenFileSettingsTests.pat
    run_cli = tf.TokenFileSettingsTests.run_cli
    init_argv = tf.TokenFileSettingsTests.init_argv
    GATEWAY = "https://gateway.example"

    def setUp(self):
        self.setUp_fixture()
        self.addCleanup(lambda: host_notice.path().unlink(missing_ok=True))
        self.addCleanup(routes.restore_entries, {n: None for n in (
            HOST_ROUTE, "dk-host-2", host_notice.DEFAULT_ROUTE)})

    def destination(self):
        notice = host_notice.read()
        return notice and (notice["observer"]["route"], notice["observer"]["deliver"],
                           notice["host"])

    def test_set_needs_no_loop_for_it_and_needs_one_otherwise(self):
        rc, out = self.run_cli(["set", "--host-notice-route", HOST_ROUTE, "--host", self.GATEWAY])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.destination(), (HOST_ROUTE, "telegram", self.GATEWAY))
        self.assertEqual(routes.route(HOST_ROUTE)["deliver"], "telegram")
        rc, out = self.run_cli(["set", "--host-notice-deliver", "discord"])   # keeps route, host
        self.assertEqual((rc, self.destination()), (0, (HOST_ROUTE, "discord", self.GATEWAY)), out)
        rc, out = self.run_cli(["set", "--host-notice-off"])
        self.assertEqual((rc, self.destination()), (0, None), out)
        self.assertIsNone(routes.route(HOST_ROUTE))
        rc, out = self.run_cli(["set", "--cap", "4"])
        self.assertEqual(rc, 2, out)
        self.assertIn("set needs --loop", out)
        # #3162 review F4: a loop flag beside the host notice's, with no loop, is refused whole.
        rc, out = self.run_cli(["set", "--host-notice-route", HOST_ROUTE, "--host", self.GATEWAY,
                                "--cap", "4"])
        self.assertEqual(rc, 2, out)
        self.assertIn("--cap", out)
        self.assertIsNone(self.destination())

    def test_init_sets_it_with_the_loops_host_and_set_defaults_to_that_host(self):
        rc, out = self.run_cli(self.init_argv("--host-notice-route", HOST_ROUTE))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.destination(), (HOST_ROUTE, "telegram", self.GATEWAY))
        rc, out = self.run_cli(["set", "--host-notice-route", "dk-host-2"])
        self.assertEqual((rc, self.destination()), (0, ("dk-host-2", "telegram", self.GATEWAY)), out)
        self.assertIsNone(routes.route(HOST_ROUTE))

    def test_init_refuses_a_bad_destination_with_nothing_written(self):
        rc, out = self.run_cli(self.init_argv("--host-notice-route", "a b"))
        self.assertEqual(rc, 2, out)
        self.assertIn("--host-notice-route", out)
        self.assertFalse((config.config_dir() / "widgets.json").exists())
        self.assertIsNone(self.destination())

    def test_init_refuses_its_own_new_loops_route_names(self):
        # #3162 review F1: the loop isn't written yet, so the check must read its routes too.
        for route in ("widgets-review", "widgets-breach"):
            with self.subTest(route=route):
                rc, out = self.run_cli(self.init_argv("--host-notice-route", route))
                self.assertEqual(rc, 2, out)
                self.assertIn("loop widgets's", out)
                self.assertFalse((config.config_dir() / "widgets.json").exists())
                self.assertIsNone(routes.route(route))
                self.assertIsNone(self.destination())

    def test_set_refuses_a_loops_route_name(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        seat_route = config.load_id("widgets")["seats"]["reviewer"]["route"]
        rc, out = self.run_cli(["set", "--host-notice-route", seat_route])
        self.assertEqual(rc, 2, out)
        self.assertIn("loop widgets's", out)
        self.assertIsNone(self.destination())

    def test_apply_pushes_the_forms_destination_once(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        form = {"host_notice_route": "dk-host-2", "host_notice_deliver": "discord"}
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--dry-run"], form)
        self.assertIn("would set the host notice destination: route dk-host-2 (discord)", out)
        self.assertIsNone(self.destination())
        self.run_cli(["apply", "--loop", "widgets"], form)
        self.assertEqual(self.destination(), ("dk-host-2", "discord", self.GATEWAY))
        _rc, out = self.run_cli(["apply", "--loop", "widgets"], form)
        self.assertNotIn("host notice destination", out)              # already matches

    def test_setup_passes_it_to_init_from_its_flag_or_the_form(self):
        d = settings_form.settings_defaults({"host_notice_route": "from-form"})
        flag = mock.Mock(host_notice_route=HOST_ROUTE, host_notice_deliver="discord")
        self.assertEqual(setup_command._host_notice_argv(flag, d, False),
                         [f"--host-notice-route={HOST_ROUTE}", "--host-notice-deliver=discord"])
        unset = mock.Mock(host_notice_route=None, host_notice_deliver=None)
        self.assertEqual(setup_command._host_notice_argv(unset, d, False),
                         ["--host-notice-route=from-form", "--host-notice-deliver=telegram"])
        blank = settings_form.settings_defaults({})
        self.assertEqual(setup_command._host_notice_argv(unset, blank, False), [])


if __name__ == "__main__":
    unittest.main()
