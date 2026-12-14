"""The operator's commands on a loop with no fixer seat (#2965).

Each says what such a loop is, and none names a fixer it does not have: a fixer's own setting
is refused by name with nothing written, and the plugin settings' fixer fields (one form for
every loop) are left out of an `apply` and named.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_one_seat_init as one_seat  # noqa: E402
import test_token_file_settings as tfs  # noqa: E402
from diaktoros import broker, config, doctor, pacing, selftest, selftest_denials  # noqa: E402
from diaktoros.config import ingress  # noqa: E402
from diaktoros.doctor import seat_checks  # noqa: E402

NO_SEAT = "[widgets] has no fixer seat (it only reviews)"


class Base(one_seat.Base):
    def setUp(self):
        super().setUp()
        self.install()
        self.written = self.loop_file().read_text()

    def cli(self, *argv, rc=0, settings=None) -> str:
        got, out = self.run_cli(list(argv), settings=settings)
        self.assertEqual(got, rc, out)
        self.assertNotIn("Traceback", out)
        return out

    def assert_unwritten(self):
        self.assertEqual(self.loop_file().read_text(), self.written)


class Says(Base):
    def test_status_names_the_seat_it_has_and_that_it_has_no_fixer(self):
        out = self.cli("status", "--loop", "widgets")
        self.assertIn("  parallel:   reviewer 1 (serialized)\n", out)
        self.assertIn("  turn:       reviewer 900s per turn (killed past it)\n", out)
        self.assertIn("  steps:      reviewer 60 per turn (agent steps; `set "
                      "--reviewer-max-steps N`)\n", out)
        self.assertIn("  fixer push: none (no fixer seat: nothing is ever pushed)\n", out)
        self.assertIn(f"  seats:      reviewer={tfs.REV} (critic) · no fixer seat (this loop "
                      "only reviews)\n", out)
        self.assertNotIn("fixer 900s", out)
        self.assertNotIn("--fixer-max-steps", out)

    def test_list_says_it_has_no_fixer_seat(self):
        out = self.cli("list")
        self.assertIn(f"cap=3 reviewer=1 no fixer seat reviewers={tfs.REV}", out)
        self.assertNotIn("fixers=", out)

    def test_show_has_no_row_for_a_fixer_seat(self):
        out = self.cli("show", "--loop", "widgets")
        self.assertIn("seats.reviewer.route", out)
        self.assertNotIn("seats.fixer.", out)

    def test_explain_speaks_of_its_reviewer_not_of_both_seats(self):
        out = self.cli("explain", "--loop", "widgets", "--pr", "7")
        self.assertIn("no event can reach its reviewer while a repo hook is missing", out)
        self.assertNotIn("both seats", out)

    def test_doctor_reports_no_fixer_as_a_fact_not_a_fault(self):
        loop = config.load_id("widgets")
        push, ci = doctor.check_fixer_push(loop), doctor.check_fix_ci(loop)
        self.assertEqual((push.status, ci.status), (doctor.VERIFIED, doctor.VERIFIED))
        self.assertIn("none — this loop has no fixer seat: it only reviews", push.detail)
        self.assertEqual(push.fix, "")                  # nothing to opt in to
        self.assertIn("this loop has no fixer seat to hand it to", ci.detail)
        budget = doctor.check_turn_budget(loop).detail
        self.assertIn("reviewer 900s per isolated turn", budget)
        self.assertNotIn("fixer", budget)
        self.assertIn("(their comments reach the reviewer)",
                      seat_checks.check_maintainers(loop).detail)

    def test_doctor_runs_no_fixer_check(self):
        out = self.cli("doctor", "--loop", "widgets", "--offline", rc=1)
        for name in ("profile:fixer", "credential:fixer", "model:fixer", "extras:fixer"):
            self.assertNotIn(name, out)
        self.assertIn("profile:reviewer", out)

    def test_pacing_counts_no_fixer_turns(self):
        self.assertEqual(sorted(pacing.seats(config.load_id("widgets"))["seats"]),
                         [pacing.REVIEW_ONLY_SEAT, "reviewer"])

    def test_selftest_asks_for_the_identities_it_has(self):
        loop = config.load_id("widgets")
        self.assertEqual(selftest._roles(loop), [("read", tfs.READER), ("reviewer", tfs.REV)])

    def test_selftest_has_a_hint_for_a_denial_in_the_names_it_has(self):
        names = broker.loop_identities(config.load_id("widgets"))[1]
        self.assertEqual(names, "read and reviewer")
        for rule in ("must use distinct identities", "credential mappings required",
                     "must use distinct credential files", "tokens resolve to the same principal"):
            hint = selftest_denials.fix_for(f"{names} {rule}")
            self.assertEqual(hint, selftest_denials.fix_for(f"read, reviewer and fixer {rule}"))
            self.assertNotEqual(hint, selftest_denials.GENERIC, rule)


class Refuses(Base):
    def test_a_fixers_own_limit_is_refused_by_name(self):
        for flag in ("--fixer-concurrency", "--fixer-turn-budget", "--fixer-daily-turns",
                     "--fixer-daily-tokens", "--fixer-max-steps"):
            with self.subTest(flag=flag):
                out = self.cli("set", "--loop", "widgets", flag, "20", rc=2)
                self.assertIn(f"refused: {NO_SEAT}, and {flag} sets a fixer's own limit; "
                              "nothing written", out)
                self.assert_unwritten()
        out = self.cli("set", "--loop", "widgets", "--fixer-max-steps", "20",
                       "--fixer-daily-turns", "3", "--cap", "4", rc=2)
        self.assertIn("--fixer-daily-turns, --fixer-max-steps set a fixer's own limit", out)
        self.assert_unwritten()                         # the cap beside them was not written

    def test_the_reviewers_and_the_loops_settings_are_still_set(self):
        out = self.cli("set", "--loop", "widgets", "--cap", "4", "--reviewer-max-steps", "40")
        self.assertIn("cap: 3 → 4", out)
        loop = config.load_id("widgets")
        self.assertEqual((loop["cap"], config.max_steps(loop, "reviewer")), (4, 40))
        self.assertEqual(config.loop_seats(loop), ("reviewer",))

    def test_what_only_a_fixer_could_do_cannot_be_turned_on(self):
        out = self.cli("set", "--loop", "widgets", "--fix-ci", "on", rc=2)
        self.assertIn("fix_ci needs a fixer seat, and this loop has none", out)
        out = self.cli("fixer-push", "--loop", "widgets", "--enable", "--acknowledge-pr-race",
                       rc=2)
        self.assertIn("unattended_fixer_push needs a fixer seat, and this loop has none", out)
        self.assert_unwritten()

    def test_its_review_only_list_cannot_be_emptied(self):
        out = self.cli("set", "--loop", "widgets", "--no-review-only", rc=2)
        self.assertIn("a loop with no fixer seat reviews its 'review_only' authors' pull "
                      "requests; list at least one", out)
        for flags, key in ((["--update-behind", "on"], "update_behind"),
                           (["--fixer-check", "echo other"], "fixer_check"),          # #3011
                           (["--fixer-scope-lock", "on"], "fixer_scope_lock"),
                           (["--review-only-update", "on", "--acknowledge-branch-push"],
                            "review_only_update")):
            out = self.cli("set", "--loop", "widgets", *flags, rc=2)
            self.assertIn(f"{key} needs a fixer seat, and this loop has none", out)
        self.assert_unwritten()

    def test_there_is_no_fixer_identity_to_move(self):
        out = self.cli("identity", "--loop", "widgets", "--seat", "fixer",
                       "--pat", f"{tfs.FIX}={self.pats['fix']}", rc=2)
        self.assertIn(f"refused: {NO_SEAT}, so there is no fixer identity to move", out)
        self.assertIn("`hermes dk setup --add-fixer --repo acme/widgets --id widgets`", out)  # #3099
        self.assert_unwritten()

    def test_no_model_runs_as_a_fixer(self):
        out = self.cli("models", "--loop", "widgets", "--seat", "fixer", rc=1)
        self.assertIn(f"{NO_SEAT}, so no model runs as one", out)


class Applies(Base):
    """The plugin settings are one form for every loop: a fixer there is another loop's."""

    FIXERS = {"fixer_login": tfs.FIX, "fixer_profile": "coder", "fixer_concurrency": 2,
              "fixer_max_steps": "50", "fixer_daily_tokens": "1000", "fix_ci": True,
              "fixer_check": "echo check", "fixer_scope_lock": True}

    def test_the_forms_fixer_fields_are_left_out_and_named(self):
        out = self.cli("apply", "--loop", "widgets", settings={**self.FIXERS, "cap": 5})
        self.assertIn(f"{NO_SEAT}, so these settings were not applied to it: fixer_login, "
                      "fixer_profile, fixer_concurrency, fixer_max_steps, fixer_daily_tokens, "
                      "fix_ci, fixer_check, fixer_scope_lock\n", out)
        loop = config.load_id("widgets")
        self.assertEqual((loop["cap"], config.loop_seats(loop), loop["fixers"], loop["fix_ci"],
                          loop["fixer_check"], loop["fixer_scope_lock"]),
                         (5, ("reviewer",), [], False, "", False))        # #3011

    def test_a_form_that_names_no_fixer_says_nothing_of_one(self):
        out = self.cli("apply", "--loop", "widgets",
                       settings={"cap": 5, "fix_ci": False, "fixer_login": " ",
                                 "fixer_max_steps": ""})
        self.assertNotIn("were not applied", out)
        self.assertEqual(config.load_id("widgets")["cap"], 5)

    def test_a_fixers_token_file_in_the_form_does_not_stop_the_push(self):
        form = {"fixer_token_file": str(self.pats["fix"]), "cap": 4}
        out = self.cli("apply", "--loop", "widgets", settings=form)
        self.assertIn("were not applied to it: fixer_token_file\n", out)
        self.assertEqual(config.load_id("widgets")["cap"], 4)
        self.assertNotIn(tfs.FIX, self.loop_file().read_text())

    def test_a_loop_with_a_fixer_takes_the_whole_form(self):
        both = {"seats": {"fixer": {"login": "fixer"}}, "fixers": ["fixer"]}
        self.assertEqual(ingress.loop_form(both, self.FIXERS), (self.FIXERS, []))
        self.assertEqual(ingress.loop_form(both, None), ({}, []))
        only = {"seats": {"reviewer": {}}, "fixers": []}
        self.assertEqual(ingress.loop_form(only, {"cap": 5, "fixer_app_id": 7, "update_behind": 1}),
                         ({"cap": 5}, ["fixer_app_id", "update_behind"]))


if __name__ == "__main__":
    unittest.main()
