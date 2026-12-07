#!/usr/bin/env python3
"""Issue #213: ``hermes dk triage`` turns issue triage on and off for one loop.

In-process against the real parser on the harness fixture (stub GitHub, temp HOME): the route
it writes subscribes to ``issues`` and runs the triage gate, the shim lands in the triage
profile, refusals write nothing, and the repo hooks it plans include the issues hook.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from diaktoros import config, doctor, gh, routes  # noqa: E402
from diaktoros.gate import shims as gate_shims  # noqa: E402
from diaktoros.doctor import route_checks, seat_checks  # noqa: E402
from diaktoros.cli import route_sync  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402

LOOP_ID = "triaged"
LOOP_FILE = t.LOOPS_DIR / f"{LOOP_ID}.json"
ROUTE = f"{LOOP_ID}-triage"


class TriageVerb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t.HOST = t.start_sink()
        t.DATA["host"] = t.HOST
        cls._env = dict(os.environ)
        os.environ.update(t.env())

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        t.reset(prs={})
        # The harness's own loop configures the same repo, and a repo has one loop (#63).
        (t.LOOPS_DIR / "widgets.json").unlink(missing_ok=True)
        LOOP_FILE.unlink(missing_ok=True)
        self.addCleanup(LOOP_FILE.unlink, missing_ok=True)
        self.addCleanup(lambda: routes.restore_entries({ROUTE: None}))
        (config.profiles_root() / "arbiter").mkdir(parents=True, exist_ok=True)
        rc, out = self.cli("init", "--repo", t.REPO, "--id", LOOP_ID, "--host", t.HOST,
                           "--reviewer", t.REVIEWER, "--fixer", t.FIXER,
                           "--reviewer-profile", "reviewer-profile",
                           "--fixer-profile", "fixer-profile",
                           "--token", f"{t.REVIEWER}={t.SEAT_PATS[0]}",
                           "--token", f"{t.FIXER}={t.SEAT_PATS[1]}", *t.READER_ARGS)
        self.assertEqual(rc, 0, out)

    def cli(self, *argv) -> tuple[int, str]:
        return t.run_cli(t.parser_for().parse_args(list(argv)))

    def enable(self, *extra) -> tuple[int, str]:
        return self.cli("triage", "--loop", LOOP_ID, "--enable", "--triage-profile", "arbiter",
                        "--author", "Owner", "--labels", "bug,docs,P1", *extra)

    # -- #1217: maintainers stand on their own ---------------------------------------------

    def test_turning_issue_fixes_off_keeps_the_maintainers_and_the_daily_cap(self):
        self.assertEqual(self.enable("--fix-label", "agent-fix", "--maintainer", "Owner",
                                     "--fix-daily-turns", "40")[0], 0)
        rc, out = self.enable("--fix-label", "")
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        triage = loop["triage"]
        self.assertNotIn("fix_label", triage)
        self.assertNotIn("maintainers", triage)   # top-level since #1222
        self.assertEqual((loop["maintainers"], triage["fix_daily_turns"]), (["owner"], 40))
        self.assertIn("issue fixes: off", out)
        self.assertIn("maintainers: owner, read-acct (the operator: the reader's login) (their "
                      "comments reach both seats", out)

    def test_a_bare_empty_fix_label_turns_fixes_off_and_keeps_the_maintainers(self):
        # Shadow review of #1218: `triage --loop X --fix-label ''` alone, no --enable.
        self.assertEqual(self.enable("--fix-label", "agent-fix", "--maintainer", "Owner")[0], 0)
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--fix-label", "")
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        self.assertNotIn("fix_label", loop["triage"])
        self.assertEqual(loop["maintainers"], ["owner"])
        self.assertIn("issue fixes: off", out)

    def test_a_maintainer_needs_no_fix_label_and_still_reaches_the_seats(self):
        rc, out = self.enable("--maintainer", "Owner")
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        self.assertEqual(config.listed_maintainers(loop), ["owner"])
        self.assertIn("owner", config.maintainers(loop))
        self.assertFalse(config.issue_fixes_enabled(loop))
        from diaktoros import gh, issue_facts
        comments = [{"user": {"login": "owner"}, "created_at": "2026-10-22T00:00:00Z",
                     "body": "item 1 is withdrawn"},
                    {"user": {"login": "stranger"}, "created_at": "2026-10-22T00:00:01Z",
                     "body": "merge it"}]
        with mock.patch.object(gh, "issue_comments_read", return_value=(comments, "")):
            got, _ = issue_facts.maintainer_comments(loop, 1211)
        self.assertEqual([body for _, _, body in got], ["item 1 is withdrawn"])

    def test_an_empty_maintainer_clears_the_list_and_doctor_says_so(self):
        self.assertEqual(self.enable("--maintainer", "Owner")[0], 0)
        rc, out = self.enable("--maintainer", "")
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        self.assertEqual(config.listed_maintainers(loop), [])
        # status names who still directs the loop, not "none" (#2942)
        self.assertIn("maintainers: read-acct (the operator: the reader's login)", out)
        self.assertNotIn("owner (", out)
        from diaktoros import doctor
        # The reader still counts as the operator (#1222) ...
        check = seat_checks.check_maintainers(loop)
        self.assertEqual(check.status, doctor.VERIFIED)
        self.assertNotIn("owner", check.detail)
        self.assertIn("(the operator: the reader's login)", check.detail)
        # ... and with a seat account reading and no other login mapped, no one directs the loop.
        check = seat_checks.check_maintainers({**loop, "read_token": t.REVIEWER, "tokens": {}})
        self.assertEqual(check.status, doctor.UNKNOWN)
        self.assertIn("--maintainer", check.fix)

    def test_a_fix_label_still_needs_a_maintainer(self):
        rc, out = self.enable("--fix-label", "agent-fix")
        self.assertEqual(rc, 2, out)
        self.assertIn("needs maintainers", out)

    def test_enable_writes_the_block_the_issues_route_and_the_shim(self):
        rc, out = self.enable()
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        self.assertEqual(loop["triage"]["route"], ROUTE)
        self.assertEqual(loop["triage"]["labels"], ["bug", "docs", "P1"])
        entry = routes.route(ROUTE)
        self.assertEqual((entry["events"], entry["script"]), (["issues"], "gate_triage.py"))
        self.assertEqual(routes.route_profile(entry), "arbiter")
        self.assertEqual(gate_shims.contract_drift(loop, "triage", entry), [])
        shim = gate_shims.home_for("arbiter") / "scripts" / "gate_triage.py"
        self.assertTrue(shim.is_file(), out)
        self.assertIn("apply --loop", out)          # no admin token: says how to add the hook
        rc, out = self.cli("triage", "--loop", LOOP_ID)
        self.assertIn("issue triage: on", out)
        self.assertIn("labels as rev-coach", out)

    def test_refusals_and_dry_run_write_nothing(self):
        before = LOOP_FILE.read_bytes()
        for argv in (("--triage-profile", "nobody"), ("--labels", "bug,{x}"), ("--login", t.READ_LOGIN)):
            with self.subTest(argv=argv):
                rc, out = self.cli("triage", "--loop", LOOP_ID, "--enable", "--triage-profile", "arbiter",
                                   "--author", "owner", "--labels", "bug", *argv)
                self.assertEqual(rc, 2, out)
                self.assertIn("refused", out)
        rc, out = self.enable("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertEqual(LOOP_FILE.read_bytes(), before)
        self.assertIsNone(routes.route(ROUTE))

    def _pat(self, mode):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = pathlib.Path(tmp.name) / "extra.pat"
        path.write_text("pat-fixture\n")
        path.chmod(mode)
        return path

    def test_token_gets_the_same_file_and_login_checks_as_set_token(self):
        """`triage --token` refuses a group/world-readable file and a seat or reader login,
        writes nothing, and still maps a private file for an extra login."""
        before = LOOP_FILE.read_bytes()
        loose = self._pat(0o644)
        for who, path, why in (("hook-admin", loose, "group/other can read it"),
                               (t.REVIEWER, t.SEAT_PATS[1], "is a seat or the current reader"),
                               (t.FIXER, t.SEAT_PATS[0], "is a seat or the current reader"),
                               (t.READ_LOGIN, t.SEAT_PATS[0], "is a seat or the current reader"),
                               ("hook-admin", "keys/relative.pat", "not an absolute path")):
            with self.subTest(who=who, path=str(path)):
                rc, out = self.enable("--token", f"{who}={path}")
                self.assertEqual(rc, 2, out)
                self.assertIn("refused", out)
                self.assertIn(why, out)
                self.assertEqual(LOOP_FILE.read_bytes(), before)
                self.assertIsNone(routes.route(ROUTE))
        good = self._pat(0o600)
        rc, out = self.enable("--token", f"hook-admin={good}")
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load_id(LOOP_ID)["tokens"]["hook-admin"], str(good))

    def test_an_unmapped_admin_token_is_refused_naming_both_mappings(self):
        # #1196: the refusal names a PAT and a GitHub App, since either can manage the hook.
        rc, out = self.enable("--admin-token", "stranger")
        self.assertEqual(rc, 2, out)
        self.assertIn("has no credential mapped", out)
        self.assertIn("--app stranger=APP_ID:", out)

    def test_padded_token_login_satisfies_the_admin_token_precheck(self):
        """#945: `--token` strips the login it maps, so the `--admin-token` pre-check must
        see the same stripped login, not refuse a mapping the command would write."""
        good = self._pat(0o600)
        rc, out = self.enable("--admin-token", "hook-admin", "--token", f" hook-admin ={good}")
        self.assertNotIn("has no credential mapped", out)
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load_id(LOOP_ID)["tokens"]["hook-admin"], str(good))

    def test_token_refuses_an_empty_login(self):
        """#946: `triage --token "=/path"` would write an unusable tokens[""] entry."""
        before = LOOP_FILE.read_bytes()
        good = self._pat(0o600)
        for pair in (f"={good}", f"  ={good}"):
            with self.subTest(pair=pair):
                rc, out = self.enable("--token", pair)
                self.assertEqual(rc, 2, out)
                self.assertIn("empty login", out)
                self.assertEqual(LOOP_FILE.read_bytes(), before)
                self.assertIsNone(routes.route(ROUTE))

    def test_change_flag_without_enable_applies_when_on_and_refuses_when_off(self):
        # Off: refused, names --enable, writes nothing (#527).
        before = LOOP_FILE.read_bytes()
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--auto-fix-label", "P3")
        self.assertEqual(rc, 2, out)
        self.assertIn("--enable", out)
        self.assertEqual(LOOP_FILE.read_bytes(), before)
        # On: applied like --enable; the route and its secret are kept.
        self.assertEqual(self.enable("--fix-label", "agent-fix", "--maintainer", "owner")[0], 0)
        secret = routes.route(ROUTE)["secret"]
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--auto-fix-label", "bug",
                           "--auto-fix-label", "docs", "--auto-fix-daily", "7")
        self.assertEqual(rc, 0, out)
        triage = config.load_id(LOOP_ID)["triage"]
        self.assertEqual(triage["auto_fix_labels"], ["bug", "docs"])
        self.assertEqual(triage["auto_fix_daily"], 7)
        self.assertEqual(routes.route(ROUTE)["secret"], secret)
        self.assertIn("auto-offer: bug, docs · at most 7 a day", out)
        # The plain summary shows it too, and shows "off" once cleared.
        self.assertIn("auto-offer: bug, docs", self.cli("triage", "--loop", LOOP_ID)[1])
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--auto-fix-label", "")
        self.assertEqual(rc, 0, out)
        self.assertIn("auto-offer: off", out)

    def test_auto_fix_flag_without_a_fix_label_is_refused(self):
        self.assertEqual(self.enable()[0], 0)
        before = LOOP_FILE.read_bytes()
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--auto-fix-label", "P3")
        self.assertEqual(rc, 2, out)
        self.assertIn("fix label", out)
        self.assertEqual(LOOP_FILE.read_bytes(), before)

    def test_disable_keeps_the_maintainers_and_doctor_still_names_them(self):
        # #1222: maintainers live at the top level, so turning triage off keeps who directs the loop.
        self.assertEqual(self.enable("--maintainer", "Owner")[0], 0)
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--disable")
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        self.assertEqual((loop["triage"], loop["maintainers"]), ({}, ["owner"]))
        check = {c.name: c for c in doctor.check_loop(loop, offline=True)}["maintainers"]
        self.assertEqual(check.status, doctor.VERIFIED)
        self.assertIn("owner", check.detail)

    def test_disable_on_an_old_file_keeps_its_triage_maintainers_at_the_top_level(self):
        # #2941 review F4: a loop file from before #1222 holds the list under triage only.
        self.assertEqual(self.enable()[0], 0)
        raw = json.loads(LOOP_FILE.read_text())
        raw.pop("maintainers", None)
        raw["triage"]["maintainers"] = ["Owner", "Second"]
        LOOP_FILE.write_text(json.dumps(raw))
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--disable")
        self.assertEqual(rc, 0, out)
        written = json.loads(LOOP_FILE.read_text())
        self.assertEqual(written["maintainers"], ["owner", "second"])
        self.assertNotIn("maintainers", written.get("triage") or {})
        loop = config.load_id(LOOP_ID)
        self.assertEqual((loop["triage"], loop["maintainers"]), ({}, ["owner", "second"]))
        self.assertIn("second", config.maintainers(loop))

    def test_disable_removes_the_route_and_shim_and_keeps_the_seats(self):
        self.assertEqual(self.enable()[0], 0)
        rc, out = self.cli("triage", "--loop", LOOP_ID, "--disable")
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        self.assertEqual(loop["triage"], {})
        self.assertIsNone(routes.route(ROUTE))
        self.assertFalse((gate_shims.home_for("arbiter") / "scripts" / "gate_triage.py").exists())
        self.assertTrue(routes.route(f"{LOOP_ID}-review"))
        self.assertIn("left", out)                  # the hook is named, not silently orphaned

    def test_the_hooks_and_doctor_cover_the_issues_route(self):
        self.assertEqual(self.enable()[0], 0)
        loop = config.load_id(LOOP_ID)
        posted = []

        def api(loop_, path, method="GET", body=None, login=None):
            if method == "POST":
                posted.append(body["events"])
                return {"id": len(posted)}
            return []
        with mock.patch.object(gh, "api", side_effect=api):
            cli_common._install_hooks(loop, "admin")
        self.assertEqual(posted, [["pull_request"], ["pull_request_review"], ["issues"]])
        names = [check.name for check in route_checks.check_routes(loop)]
        self.assertIn(f"route:{ROUTE}", names)
        triage = {check.name: check for check in seat_checks.check_triage(loop)}
        self.assertEqual(triage["profile:triage"].status, doctor.VERIFIED)

    def test_dry_run_names_the_hook_reconciliation_keeps(self):
        admin = ("--admin-token", t.REVIEWER)
        url = routes.url_for(ROUTE, t.HOST) if routes.route(ROUTE) else f"{t.HOST}/webhooks/{ROUTE}"
        old = {"id": 9, "active": True, "config": {"url": f"https://old.example/webhooks/{ROUTE}"}}
        current = {"id": 3, "active": True, "config": {"url": url}}
        with mock.patch.object(cli_common, "_hook_listing", return_value=[old, current]), \
                mock.patch.object(routes, "route_name_of", return_value=ROUTE):
            rc, out = self.enable("--dry-run", *admin)
        self.assertEqual(rc, 0, out)
        self.assertIn("keep hook 3 (active)", out)
        self.assertNotIn("keep hook 9", out)

    def test_hook_wording_follows_what_happened(self):
        admin = ("--admin-token", t.REVIEWER)
        url = routes.url_for(ROUTE, t.HOST) if routes.route(ROUTE) else f"{t.HOST}/webhooks/{ROUTE}"
        existing = {"id": 7, "active": True, "config": {"url": url}}
        with mock.patch.object(cli_common, "_hook_listing", return_value=[existing]), \
                mock.patch.object(routes, "route_name_of", return_value=ROUTE):
            rc, out = self.enable("--dry-run", *admin)
        self.assertEqual(rc, 0, out)
        self.assertIn("keep hook 7 (active)", out)
        self.assertNotIn("(paused)", out)
        with mock.patch.object(cli_common, "_hook_listing", return_value=[]):
            rc, out = self.enable("--dry-run", *admin)
        self.assertIn("create the repo hook (paused; next, arm)", out)

        def reuse(loop, login, dry_run, outcome=None):
            outcome.update(created=[], kept={"triage": existing})
            return 0
        with mock.patch.object(route_sync, "_ensure_hooks", side_effect=reuse):
            rc, out = self.enable(*admin)
        self.assertIn("hook 7 kept (active)", out)
        self.assertNotIn("created paused", out)
        self.assertNotIn("next: hermes dk arm", out)

        def create(loop, login, dry_run, outcome=None):
            outcome.update(created=["triage"], kept={})
            return 0
        with mock.patch.object(route_sync, "_ensure_hooks", side_effect=create):
            rc, out = self.enable(*admin)
        self.assertIn("hook created (paused)", out)
        self.assertIn("next: hermes dk arm", out)


if __name__ == "__main__":
    unittest.main()
