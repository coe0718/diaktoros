"""What ``doctor`` and ``selftest`` check for a loop on the sweep (#2991, review of #2992).

It has no repo hooks. It needs its seats' routes exactly as a webhook loop does: the sweep
posts each delivery to them. ``doctor`` checks those routes whether or not hooks exist, and
``selftest`` reads and pings no hook, saying why.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_ingress_sweep_cli as cli  # noqa: E402
from diaktoros import config, doctor, hook_ping, route_intent, routes, selftest  # noqa: E402
from diaktoros.config import ingress  # noqa: E402
from diaktoros.doctor import route_checks  # noqa: E402

NEVER = AssertionError("a sweep loop has no hook to read, ping or redeliver")


class Checks(cli.Cli):
    def setUp(self):
        super().setUp()
        rc, out = self.install("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        self.loop = config.load_id("widgets")
        self.names = route_intent.routes_of(self.loop)

    def seats(self) -> dict:
        """Each seat route's check, by seat."""
        found = {check.name: check for check in route_checks.check_routes(self.loop)}
        return {seat: found.get(f"route:{self.names[seat]}") or found.get(f"route:{seat}")
                for seat in ("reviewer", "fixer")}

    def edit(self, name: str, **fields) -> None:
        path = routes.subs_path()
        data = json.loads(path.read_text())
        data[name].update(fields)
        path.write_text(json.dumps(data))

    # -- doctor: the routes a delivery is posted to -----------------------------------------------

    def test_its_seat_routes_are_checked_though_it_has_no_hooks(self):
        self.assertEqual(config.hook_roles(self.loop), ())
        self.assertEqual(ingress.delivery_roles(self.loop), ("reviewer", "fixer"))
        self.assertEqual({seat: check.status for seat, check in self.seats().items()},
                         {"reviewer": doctor.VERIFIED, "fixer": doctor.VERIFIED})

    def test_a_missing_reviewer_route_fails_with_and_without_the_intent_record(self):
        for intent in (True, False):
            with self.subTest(intent_record=intent):
                if not intent:
                    route_intent.path(self.loop).unlink()
                    self.assertIsNone(route_intent.load(self.loop))
                kept = routes.route(self.names["reviewer"])
                routes.restore_entries({self.names["reviewer"]: None})
                seats = self.seats()
                self.assertEqual(seats["reviewer"].status, doctor.ABSENT, seats["reviewer"])
                self.assertEqual(seats["fixer"].status, doctor.VERIFIED, seats["fixer"])
                rc, out = self.run_cli(["doctor", "--loop", "widgets", "--offline"])
                self.assertNotEqual(rc, 0, out)
                self.assertIn(f"route:{self.names['reviewer']}", out)
                routes.restore_entries({self.names["reviewer"]: kept})
                self.assertEqual(self.seats()["reviewer"].status, doctor.VERIFIED)

    def test_a_misconfigured_route_fails_without_an_intent_record_to_compare(self):
        route_intent.path(self.loop).unlink()
        name = self.names["reviewer"]
        for fields, said in (({"enabled": False}, "disabled in the registry"),
                             ({"deliver_only": True}, "deliver_only is set"),
                             ({"script": "gate_fixer.py"}, "runs gate script"),
                             ({"secret": ""}, "registered without a secret")):
            with self.subTest(fields=fields):
                kept = routes.route(name)
                self.edit(name, **fields)
                check = self.seats()["reviewer"]
                self.assertIn(check.status, (doctor.MISMATCH, doctor.ABSENT), check)
                self.assertIn(said, check.detail)
                routes.restore_entries({name: kept})
        self.assertEqual(self.seats()["reviewer"].status, doctor.VERIFIED)

    def test_triage_is_a_delivery_role_when_the_loop_has_it(self):
        with mock.patch.object(config, "triage_enabled", return_value=True):
            self.assertEqual(ingress.delivery_roles(self.loop), ("reviewer", "fixer", "triage"))
        hooked = {**self.loop, "ingress": "repo-hooks"}
        self.assertEqual(ingress.delivery_roles(hooked), config.hook_roles(hooked))
        self.assertEqual(ingress.delivery_roles(
            {**self.loop, "ingress": "app-webhook", "ingress_app": "acme-reader"}), ())

    # -- selftest: no hook is read or pinged ------------------------------------------------------

    def hook_step(self, ping: bool):
        report = selftest.Report(out=io.StringIO())
        with mock.patch.object(selftest.gh, "hooks_read", side_effect=NEVER), \
                mock.patch.object(selftest.gh, "api", side_effect=NEVER), \
                mock.patch.object(hook_ping, "ping", side_effect=NEVER), \
                mock.patch.object(selftest, "check_app_signature", side_effect=NEVER):
            selftest.check_hook_signatures(report, self.loop, ping=ping, login="someone")
        return report

    def test_selftest_skips_the_hook_step_and_says_why_with_and_without_ping(self):
        for ping in (False, True):
            with self.subTest(ping=ping):
                report = self.hook_step(ping)
                self.assertEqual(report.results, [(
                    "hooks", "hooks:signature", selftest.SKIP,
                    "this loop hears from the watchdog's sweep (ingress sweep): it has no repo "
                    "hooks whose secret could be checked", "")])
                self.assertFalse(report.failed())
                self.assertIn("it has no repo hooks whose secret could be checked",
                              report.out.getvalue())
        self.assertEqual(selftest._hooks_step(self.loop),
                         "8. Repo hooks: none, this loop hears from the watchdog's sweep")

    def test_a_webhook_loop_still_reads_its_hooks(self):
        loop = {**self.loop, "ingress": "repo-hooks"}
        report = selftest.Report(out=io.StringIO())
        with mock.patch.object(selftest.gh, "hooks_read", return_value=(None, "refused")) as read:
            selftest.check_hook_signatures(report, loop)
        read.assert_called_once()
        self.assertEqual(report.results[0][2], selftest.WARN)
        self.assertTrue(selftest._hooks_step(loop).startswith("8. Repo hooks: does each secret"))


for _name in dir(cli.Cli):                # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Checks):
        setattr(Checks, _name, None)

if __name__ == "__main__":
    unittest.main()
