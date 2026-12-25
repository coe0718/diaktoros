"""#1163 step 6: `hermes dk identity` moves one identity of an existing loop to a GitHub App (or
back to a PAT). The App is proven on GitHub before anything is written; the old login stays on
the allowlist so open PRs keep their verdicts and authorship; a run in flight refuses it."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_app_cli as app_cli  # noqa: E402
import test_token_file_settings as tfs  # noqa: E402
from diaktoros import gh  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402

BOT_REV, BOT_FIX, BOT_READ = "acme-reviewer[bot]", "acme-fixer[bot]", "acme-reader[bot]"


class Identity(app_cli.Base):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.run_cli(self.app_argv(reviewer=tfs.REV,
                                                    tokens=[(tfs.READER, self.pats["read"]),
                                                            (tfs.REV, self.pats["rev"]),
                                                            (tfs.FIX, self.pats["fix"])]))[0], 0)
        self.resolved = lambda loop, login, fetch=None: {"login": login, "id": 4242}
        patch = mock.patch.object(gh, "principal", side_effect=lambda *a, **k: self.resolved(*a, **k))
        patch.start()
        self.addCleanup(patch.stop)

    def identity(self, *argv):
        return self.run_cli(["identity", "--loop", "widgets", *argv])

    def test_the_reviewer_moves_to_an_app_keeping_the_old_login_allowed(self):
        key = self.key("rev")
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=5416187:{key}")
        self.assertEqual(rc, 0, out)
        loop = self.loop_json()
        self.assertEqual((loop["seats"]["reviewer"]["login"], loop["reviewer_seat"]),
                         (BOT_REV, BOT_REV))
        self.assertEqual(loop["apps"][BOT_REV], {"app_id": 5416187, "key_file": str(key)})
        self.assertEqual(loop["reviewers"], [tfs.REV, BOT_REV])     # the old login stays
        self.assertIn(tfs.REV, loop["tokens"])                       # and its PAT, until removed
        self.assertIn(f"reviewer: {tfs.REV} → {BOT_REV} (App 5416187", out)
        self.assertIn("hermes dk protect --loop widgets", out)       # the merge check is on now
        self.assert_no_leak()

    def test_no_uninstall_begins_while_an_identity_is_moved(self):
        # #3407: `identity` holds the host's install lock, the one `uninstall` runs inside.
        import test_set_if_config as lock
        real, said = cli_common._write_config, []

        def then_an_uninstall_tries(*args, **kwargs):
            said.append(lock.other("pass").communicate(timeout=30)[0])
            return real(*args, **kwargs)
        with mock.patch.object(cli_common, "_write_config", side_effect=then_an_uninstall_tries):
            rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=5416187:{self.key('rev')}")
        self.assertEqual(rc, 0, out)
        self.assertEqual(said, ["busy\n"], "an uninstall began inside the change")
        self.assertEqual(self.loop_json()["seats"]["reviewer"]["login"], BOT_REV)
        self.assertEqual(lock.other("pass").communicate(timeout=30)[0], "held\n")

    def test_the_fixer_and_the_reader_move_and_back_to_a_pat(self):
        rc, out = self.identity("--seat", "fixer", "--app", f"{BOT_FIX}=7:{self.key('fix')}")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.loop_json()["fixers"], [tfs.FIX, BOT_FIX])
        rc, out = self.identity("--seat", "read", "--app", f"{BOT_READ}=8:{self.key('read')}")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.loop_json()["read_token"], BOT_READ)
        rc, out = self.identity("--seat", "fixer", "--pat", f"{tfs.FIX}={self.pats['fix']}")
        self.assertEqual(rc, 0, out)
        loop = self.loop_json()
        self.assertEqual(loop["seats"]["fixer"]["login"], tfs.FIX)
        self.assertNotIn(tfs.FIX, loop["apps"])

    def test_nothing_is_written_unless_github_resolves_the_login(self):
        before = self.loop_file().read_bytes()
        key = self.key("rev")
        for resolved in (lambda *a, **k: None, lambda *a, **k: {"login": "someone-else", "id": 1},
                         lambda *a, **k: (_ for _ in ()).throw(RuntimeError("not installed"))):
            with self.subTest(resolved=resolved):
                self.resolved = resolved
                rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=1:{key}")
                self.assertEqual(rc, 2, out)
                self.assertIn("nothing written", out)
        self.assertEqual(self.loop_file().read_bytes(), before)

    def test_dry_run_proves_it_and_writes_nothing(self):
        before = self.loop_file().read_bytes()
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=1:{self.key('rev')}",
                                "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("dry run", out)
        self.assertIn("resolved on GitHub as acme-reviewer[bot]", out)
        self.assertEqual(self.loop_file().read_bytes(), before)

    def test_a_run_in_flight_refuses_it(self):
        from diaktoros import config
        from diaktoros.state import ledger
        from diaktoros.run_supervisor import Supervisor
        sup = Supervisor(config.home() / "state" / "diaktoros-runs.sqlite")
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("d", "acme/widgets", 7, "a" * 40, "reviewer")
        with ledger.connect(sup.db) as con:
            con.execute("UPDATE runs SET state='running'")
        before = self.loop_file().read_bytes()
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=1:{self.key('rev')}")
        self.assertEqual(rc, 2, out)
        self.assertIn("in flight", out)
        self.assertEqual(self.loop_file().read_bytes(), before)
        rc, out = self.identity("--seat", "fixer", "--app", f"{BOT_FIX}=7:{self.key('fix')}")
        self.assertEqual(rc, 0, out)                                 # another identity is free

    def test_the_identities_stay_distinct_accounts(self):
        # The broker denies every write on a loop whose reader and seats are not distinct, so the
        # verb refuses what init and set refuse, and writes nothing.
        before = self.loop_file().read_bytes()
        for seat in ("reviewer", "read"):
            with self.subTest(seat=seat):
                rc, out = self.identity("--seat", seat, "--pat", f"{tfs.FIX}={self.pats['fix']}")
                self.assertEqual(rc, 2, out)
                self.assertIn("refused", out)
        rc, out = self.identity("--seat", "fixer", "--pat", f"{tfs.READER}={self.pats['read']}")
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.loop_file().read_bytes(), before)

    def busy(self, seat, state="running"):
        from diaktoros import config
        from diaktoros.state import ledger
        from diaktoros.run_supervisor import Supervisor
        sup = Supervisor(config.home() / "state" / "diaktoros-runs.sqlite")
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue(f"d-{seat}", "acme/widgets", 7, "a" * 40, seat)
        with ledger.connect(sup.db) as con:
            con.execute("UPDATE runs SET state=? WHERE seat=?", (state, seat))

    def test_triage_on_the_reviewers_login_and_any_run_for_the_reader_block_the_switch(self):
        import json
        data = json.loads(self.loop_file().read_text())
        data["triage"] = {"route": "widgets-triage", "profile": "critic", "authors": ["coe0718"],
                          "labels": ["bug"]}
        self.loop_file().write_text(json.dumps(data))
        self.busy("triage")
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=1:{self.key('rev')}")
        self.assertEqual(rc, 2, out)                   # triage labels as the reviewer's login
        self.assertIn("in flight", out)
        rc, out = self.identity("--seat", "fixer", "--app", f"{BOT_FIX}=7:{self.key('fix')}")
        self.assertEqual(rc, 0, out)
        self.busy("shadow")                            # writes nothing, but reads as the reader
        rc, out = self.identity("--seat", "read", "--app", f"{BOT_READ}=8:{self.key('read')}")
        self.assertEqual(rc, 2, out)
        self.assertIn("2 run(s) acting as the read identity are in flight", out)
        data = json.loads(self.loop_file().read_text())
        data["triage"]["login"] = BOT_FIX              # triage on its own login: reviewer is free
        self.loop_file().write_text(json.dumps(data))
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=1:{self.key('rev')}")
        self.assertEqual(rc, 0, out)

    def test_an_uncertain_run_names_how_to_settle_it(self):
        self.busy("reviewer", "uncertain")
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=1:{self.key('rev')}")
        self.assertEqual(rc, 2, out)
        self.assertIn("1 uncertain: settle each with `hermes dk retry --loop widgets --pr N`", out)

    def test_set_moving_the_reader_or_adjudicator_waits_for_runs_in_flight(self):
        # #1293: `set --read-token` / `--adjudicator-login` move an identity too, so they hold the
        # same in-flight rule `identity` does, through the same ledger query.
        import json
        data = json.loads(self.loop_file().read_text())
        data["adjudicator"] = {"route": "widgets-adjudicate", "profile": "default"}
        self.loop_file().write_text(json.dumps(data))
        new = self.pat("new-reader")
        judge = self.pat("judge")
        self.busy("shadow")                            # any run reads as the reader
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["set", "--loop", "widgets", "--read-token", "new-reader",
                                "--token", f"new-reader={new}"])
        self.assertEqual(rc, 2, out)
        self.assertIn("1 run(s) acting as the read identity are in flight", out)
        self.assertEqual(self.loop_file().read_bytes(), before)
        # The adjudicator waits only for its own runs: a shadow run does not hold it up.
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator-login", "judge",
                                "--token", f"judge={judge}"])
        self.assertEqual(rc, 0, out)
        self.busy("adjudicator")
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator-login", ""])
        self.assertEqual(rc, 2, out)
        self.assertIn("acting as the adjudicator identity are in flight", out)
        self.assertEqual(self.loop_file().read_bytes(), before)
        # A setting that moves no identity is not held up by a run in flight.
        rc, out = self.run_cli(["set", "--loop", "widgets", "--cap", "4"])
        self.assertEqual(rc, 0, out)

    def test_a_refused_set_writes_nothing_even_with_an_adjudication_change(self):
        # #1293 (review F1): the in-flight refusal comes before `--adjudicator off` commits its
        # config and route, so a mixed command refused for a busy reader leaves the loop as it was.
        import json
        data = json.loads(self.loop_file().read_text())
        data["adjudicator"] = {"route": "widgets-adjudicate", "profile": "default"}
        self.loop_file().write_text(json.dumps(data))
        new = self.pat("new-reader")
        self.busy("shadow")
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator", "off",
                                "--read-token", "new-reader", "--token", f"new-reader={new}"])
        self.assertEqual(rc, 2, out)
        self.assertIn("1 run(s) acting as the read identity are in flight", out)
        self.assertNotIn("adjudication off", out)
        self.assertEqual(self.loop_file().read_bytes(), before)

    def test_set_remapping_the_adjudicators_credential_waits_for_its_runs(self):
        # #1293 (review F2): the same login with a new token file still moves the adjudicator.
        import json
        data = json.loads(self.loop_file().read_text())
        data["adjudicator"] = {"route": "widgets-adjudicate", "profile": "default"}
        self.loop_file().write_text(json.dumps(data))
        old, new = self.pat("judge-old"), self.pat("judge-new")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator-login", "judge",
                                "--token", f"judge={old}"])
        self.assertEqual(rc, 0, out)
        self.busy("adjudicator")
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["set", "--loop", "widgets", "--token", f"judge={new}"])
        self.assertEqual(rc, 2, out)
        self.assertIn("1 run(s) acting as the adjudicator identity are in flight", out)
        self.assertEqual(self.loop_file().read_bytes(), before)
        # Re-mapping the same file moves nothing, so it is not held up.
        rc, out = self.run_cli(["set", "--loop", "widgets", "--token", f"judge={old}"])
        self.assertEqual(rc, 0, out)

    def test_set_adjudicator_off_counts_as_moving_a_busy_adjudicators_login(self):
        # #1293 (review F3): `--adjudicator off` drops the adjudicator's login, so it waits for an
        # adjudicator run even when `--adjudicator-login` names the same login, and writes nothing.
        import json
        from diaktoros import routes
        data = json.loads(self.loop_file().read_text())
        data["adjudicator"] = {"route": "widgets-adjudicate", "profile": "default"}
        self.loop_file().write_text(json.dumps(data))
        judge = self.pat("judge")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator-login", "judge",
                                "--token", f"judge={judge}"])
        self.assertEqual(rc, 0, out)
        self.busy("adjudicator")
        route_before = routes.route("widgets-adjudicate")
        before = self.loop_file().read_bytes()
        for argv in (["--adjudicator", "off", "--adjudicator-login", "judge"],
                     ["--adjudicator", "off"]):
            rc, out = self.run_cli(["set", "--loop", "widgets", *argv])
            self.assertEqual(rc, 2, out)
            self.assertIn("1 run(s) acting as the adjudicator identity are in flight", out)
            self.assertNotIn("adjudication off", out)
            self.assertEqual(self.loop_file().read_bytes(), before)
            self.assertEqual(routes.route("widgets-adjudicate"), route_before)

    def test_the_adjudicator_moves_and_only_seats_keep_an_allowlisted_login(self):
        import json
        from diaktoros import config
        data = json.loads(self.loop_file().read_text())
        data["adjudicator"] = {"route": "widgets-adjudicate", "profile": "default"}
        self.loop_file().write_text(json.dumps(data))
        judge = "acme-judge[bot]"
        rc, out = self.identity("--seat", "adjudicator", "--app", f"{judge}=9:{self.key('adj')}")
        self.assertEqual(rc, 0, out)
        loop = config.load_id("widgets")
        self.assertEqual(config.adjudicator_login(loop), judge)
        self.assertEqual(self.loop_json()["apps"][judge]["app_id"], 9)
        rc, out = self.identity("--seat", "read", "--app", f"{BOT_READ}=8:{self.key('read')}")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("stays on the allowlist", out)   # the reader never was on one

    def test_a_stale_form_never_moves_an_app_identity_back(self):
        # #1296: the form still names the reviewer's old PAT login. apply refuses rather than drop
        # the App (and with it the merge check); --identity-from-form says the form wins.
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=5416187:{self.key('rev')}")
        self.assertEqual(rc, 0, out)
        form = {"reviewer_login": tfs.REV, "reviewer_profile": "critic"}
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["apply", "--loop", "widgets"], settings=form)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"this loop's reviewer is the GitHub App '{BOT_REV}'", out)
        self.assertIn("--identity-from-form", out)
        self.assertEqual(self.loop_file().read_bytes(), before)
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"], settings=form)
        self.assertEqual(self.loop_json()["seats"]["reviewer"]["login"], tfs.REV, out)
        rc, out = self.run_cli(["apply", "--loop", "widgets"],
                               settings={"reviewer_login": tfs.REV, "fixer_login": tfs.FIX})
        self.assertNotIn("GitHub App", out)            # a form that matches a PAT loop is fine

    def test_identity_from_form_says_what_stays_and_that_the_merge_check_is_off(self):
        # #1307: the bypass keeps the App mapped and on the allowlist (as `identity` does) and,
        # for a reviewer, turns `merge_check: auto` off; apply says both, naming the ways out.
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=5416187:{self.key('rev')}")
        self.assertEqual(rc, 0, out)
        form = {"reviewer_login": tfs.REV, "reviewer_profile": "critic"}
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"], settings=form)
        loop = self.loop_json()
        self.assertEqual(loop["seats"]["reviewer"]["login"], tfs.REV, out)
        self.assertIn(BOT_REV, loop["apps"])                         # the App stays mapped
        self.assertIn(f"the reviewer moved from the GitHub App '{BOT_REV}' to '{tfs.REV}'", out)
        self.assertIn("its 'apps' entry and its login on 'reviewers' stay", out)
        self.assertIn("the diaktoros/review merge check is now off", out)
        self.assertIn("hermes dk protect --loop widgets --admin-token LOGIN --remove", out)
        self.assertIn("hermes dk set --loop widgets --merge-check on", out)

    def test_identity_from_form_on_a_fixer_says_nothing_of_the_merge_check(self):
        rc, out = self.identity("--seat", "fixer", "--app", f"{BOT_FIX}=7:{self.key('fix')}")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                               settings={"fixer_login": tfs.FIX})
        self.assertEqual(self.loop_json()["seats"]["fixer"]["login"], tfs.FIX, out)
        self.assertIn(f"the fixer moved from the GitHub App '{BOT_FIX}' to '{tfs.FIX}'", out)
        self.assertNotIn("merge check", out)

    def _reviewer_on_app(self):
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=5416187:{self.key('rev')}")
        self.assertEqual(rc, 0, out)
        return self.loop_json()

    def test_identity_from_form_says_the_app_pinned_ruleset_blocks_until_rewritten(self):
        # #1979 review F1: `set --merge-check on` alone leaves protect's ruleset pinned to the old
        # App, which a PAT reviewer's commit status never satisfies. Follow the advice through
        # the protection module itself: the pinned ruleset blocks, the rewritten one does not.
        from diaktoros import config, protection
        before = self._reviewer_on_app()
        pinned = protection.ruleset_body(before)["rules"][0]["parameters"]["required_status_checks"]
        self.assertEqual(pinned[0].get("integration_id"), 5416187)
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                               settings={"reviewer_login": tfs.REV, "reviewer_profile": "critic"})
        self.assertEqual(rc, 0, out)
        self.assertIn("its ruleset is pinned to the App 5416187, which the PAT reviewer can never "
                      "satisfy: every PR stays blocked", out)
        self.assertIn("`hermes dk set --loop widgets --merge-check on`, then rewrite the ruleset "
                      "with `hermes dk protect --loop widgets --admin-token LOGIN`", out)
        self.assertIn("drops the App pin", out)
        rc, out = self.run_cli(["set", "--loop", "widgets", "--merge-check", "on"])
        self.assertEqual(rc, 0, out)
        after = config.load_id("widgets")
        old_rule = protection.Protection(sources=[c.get("integration_id") for c in pinned])
        blocking, _, _ = protection.problems(after, old_rule)
        self.assertTrue(any("never satisfies it" in b for b in blocking), blocking)
        rewritten = protection.ruleset_body(after)["rules"][0]["parameters"]["required_status_checks"]
        self.assertNotIn("integration_id", rewritten[0])               # the pin is gone
        blocking, _, _ = protection.problems(after, protection.Protection(sources=[None]))
        self.assertEqual(blocking, [])

    def test_identity_from_form_with_the_check_kept_on_still_names_the_pin(self):
        # The form itself keeps `merge_check: on`: the check stays posted, the pin still blocks.
        self._reviewer_on_app()
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                               settings={"reviewer_login": tfs.REV, "merge_check": "on"})
        self.assertEqual(rc, 0, out)
        self.assertIn("merge check stays on, posted now as the PAT reviewer's commit status", out)
        self.assertIn("pinned to the App 5416187", out)
        self.assertIn("or rewrite it with `hermes dk protect --loop widgets --admin-token LOGIN`",
                      out)
        self.assertNotIn("is now off", out)

    def test_identity_from_form_turning_the_check_back_on_still_names_the_pin(self):
        # #1979 review round 2, F1: `set --merge-check off` leaves protect's ruleset (pinned to
        # the App) in place, so a move that turns the check on again meets the same pin.
        from diaktoros import config, protection
        self._reviewer_on_app()
        rc, out = self.run_cli(["set", "--loop", "widgets", "--merge-check", "off"])
        self.assertEqual(rc, 0, out)
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                               settings={"reviewer_login": tfs.REV, "merge_check": "on"})
        self.assertEqual(rc, 0, out)
        after = config.load_id("widgets")
        self.assertTrue(config.merge_check_on(after))
        blocking, _, _ = protection.problems(after, protection.Protection(sources=[5416187]))
        self.assertTrue(any("never satisfies it" in b for b in blocking), blocking)
        self.assertIn("merge check is now on, posted as the PAT reviewer's commit status", out)
        self.assertIn("turning merge_check off since leaves the ruleset in place", out)
        self.assertIn("its ruleset is pinned to the App 5416187, which the PAT reviewer can never "
                      "satisfy: every PR stays blocked", out)
        self.assertIn("hermes dk protect --loop widgets --admin-token LOGIN --remove", out)

    def test_identity_from_form_off_before_and_after_still_names_the_pin(self):
        self._reviewer_on_app()
        rc, out = self.run_cli(["set", "--loop", "widgets", "--merge-check", "off"])
        self.assertEqual(rc, 0, out)
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                               settings={"reviewer_login": tfs.REV})
        self.assertEqual(rc, 0, out)
        self.assertIn("merge check stays off", out)
        self.assertIn("pinned to the App 5416187", out)
        self.assertIn("hermes dk set --loop widgets --merge-check on", out)

    def test_identity_from_form_to_another_app_says_protect_re_pins_it(self):
        # #1979 review round 2, F3: the form names another App already mapped (999). A rewritten
        # ruleset is pinned to that App (protection.ruleset_body), never opened to any source.
        from diaktoros import config, protection
        other = "acme-reviewer-two[bot]"
        rc, out = self.identity("--seat", "reviewer", "--app", f"{other}=999:{self.key('rev2')}")
        self.assertEqual(rc, 0, out)
        self._reviewer_on_app()
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                               settings={"reviewer_login": other})
        self.assertEqual(rc, 0, out)
        after = config.load_id("widgets")
        self.assertEqual(protection.reviewer_app_id(after), 999, out)
        rewritten = protection.ruleset_body(after)["rules"][0]["parameters"]["required_status_checks"]
        self.assertEqual(rewritten[0].get("integration_id"), 999)
        self.assertIn(f"stays on, posted now as a check run of the App '{other}' (999)", out)
        self.assertIn("pinned to the App 5416187, which the new reviewer App 999's check run does "
                      "not satisfy", out)
        self.assertIn("re-pins diaktoros/review to the App 999", out)
        for wrong in ("commit status", "drops the App pin", "any source", "PAT reviewer"):
            self.assertNotIn(wrong, out)

    def test_identity_from_form_dry_run_reports_only_what_would_happen(self):
        # #1979 review F2: a dry run writes nothing, so it never reports the move as done.
        self._reviewer_on_app()
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form", "--dry-run"],
                               settings={"reviewer_login": tfs.REV})
        self.assertEqual(self.loop_file().read_bytes(), before, out)
        self.assertIn(f"the reviewer would move from the GitHub App '{BOT_REV}'", out)
        self.assertIn("merge check would stop being posted", out)
        self.assertNotIn("is now off", out)
        self.assertNotIn("moved from", out)

    def test_identity_from_form_says_nothing_when_apply_is_refused_or_rolled_back(self):
        # #1979 review F2: a refusal after the guard, or a failed write rolled back, moves nothing
        # and so must report nothing as moved.
        from diaktoros.cli import common as cli_common
        self._reviewer_on_app()
        before = self.loop_file().read_bytes()
        with mock.patch.object(cli_common, "_write_config", side_effect=OSError("disk full")):
            rc2, out2 = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                                     settings={"reviewer_login": tfs.REV})
        self.assertEqual(rc2, 2, out2)
        self.assertIn("reconciliation FAILED", out2)
        self.assertEqual(self.loop_file().read_bytes(), before)
        from diaktoros import config
        from diaktoros.cli import apply_command
        refuse = config.ConfigError("the reviewer seat cannot run")    # a check after the guard
        with mock.patch.object(apply_command, "_verify_write", side_effect=refuse):
            rc, out = self.run_cli(["apply", "--loop", "widgets", "--identity-from-form"],
                                   settings={"reviewer_login": tfs.REV})
        self.assertEqual(rc, 2, out)
        self.assertIn("settings refused: the reviewer seat cannot run", out)
        self.assertEqual(self.loop_file().read_bytes(), before)
        for text in (out, out2):
            self.assertNotIn("moved from the GitHub App", text)
            self.assertNotIn("merge check", text)

    def test_a_stale_form_never_moves_a_fixer_app_back(self):
        # #1307: the #1296 guard covers every seat, not only the reviewer.
        rc, out = self.identity("--seat", "fixer", "--app", f"{BOT_FIX}=7:{self.key('fix')}")
        self.assertEqual(rc, 0, out)
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["apply", "--loop", "widgets"], settings={"fixer_login": tfs.FIX})
        self.assertEqual(rc, 2, out)
        self.assertIn(f"this loop's fixer is the GitHub App '{BOT_FIX}'", out)
        self.assertEqual(self.loop_file().read_bytes(), before)

    def test_a_stale_form_never_moves_an_adjudicator_app_back(self):
        import json
        data = json.loads(self.loop_file().read_text())
        data["adjudicator"] = {"route": "widgets-adjudicate", "profile": "default"}
        self.loop_file().write_text(json.dumps(data))
        judge = "acme-judge[bot]"
        rc, out = self.identity("--seat", "adjudicator", "--app", f"{judge}=9:{self.key('adj')}")
        self.assertEqual(rc, 0, out)
        # The form's login has its own PAT, so only the #1296 guard can refuse this push.
        rc, out = self.run_cli(["set", "--loop", "widgets", "--token",
                                f"judge-person={self.pat('judge-person')}"])
        self.assertEqual(rc, 0, out)
        before = self.loop_file().read_bytes()
        rc, out = self.run_cli(["apply", "--loop", "widgets"],
                               settings={"adjudicator_login": "judge-person"})
        self.assertEqual(rc, 2, out)
        self.assertIn(f"this loop's adjudicator is the GitHub App '{judge}'", out)
        self.assertEqual(self.loop_file().read_bytes(), before)

    def test_a_form_still_moves_a_pat_seat(self):
        # Only a seat on a GitHub App is guarded: the form moving one PAT login to another is the
        # push apply has always been.
        rc, out = self.run_cli(["apply", "--loop", "widgets", "--dry-run"],
                               settings={"fixer_login": "fix-two"})
        self.assertNotIn("is the GitHub App", out)
        self.assertNotIn("--identity-from-form", out)

    def test_identity_says_when_the_form_still_names_the_old_login(self):
        rc, out = self.run_cli(["identity", "--loop", "widgets", "--seat", "reviewer", "--app",
                                f"{BOT_REV}=5416187:{self.key('rev')}"],
                               settings={"reviewer_login": tfs.REV})
        self.assertEqual(rc, 0, out)
        self.assertIn(f"the plugin settings still name {tfs.REV} for the reviewer: set "
                      f"reviewer_login to {BOT_REV} (or blank it), or `apply` refuses to run", out)

    def test_the_note_on_a_pat_move_says_apply_moves_it_back(self):
        # #1306: only a seat on an App is guarded, so a PAT move's note must not promise a refusal
        # and must say what the next apply does, which this test then watches it do.
        form = {"fixer_login": tfs.FIX}
        rc, out = self.run_cli(["identity", "--loop", "widgets", "--seat", "fixer", "--pat",
                                f"fix-two={self.pat('fix2')}"], settings=form)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"or the next `apply` moves the fixer back to {tfs.FIX}", out)
        self.assertNotIn("refuses", out)
        rc, out = self.run_cli(["apply", "--loop", "widgets"], settings=form)
        self.assertEqual(self.loop_json()["seats"]["fixer"]["login"], tfs.FIX, out)

    def test_usage_refusals(self):
        self.assertEqual(self.identity("--seat", "reviewer")[0], 2)            # neither
        rc, out = self.identity("--seat", "reviewer", "--app", f"{BOT_REV}=1:{self.key('rev')}",
                                "--pat", f"{tfs.REV}={self.pats['rev']}")
        self.assertEqual(rc, 2, out)
        rc, out = self.identity("--seat", "adjudicator", "--app", f"x[bot]=1:{self.key('adj')}")
        self.assertEqual(rc, 2, out)
        self.assertIn("no adjudicator route", out)


if __name__ == "__main__":
    unittest.main()
