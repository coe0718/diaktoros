"""`setup --add-fixer` gives an installed loop that only reviews its fixer seat (#2966, slice 2).

Every other command refuses to add one by name (#3009). This one does it as `init` would have:
the same checks, one change of config, route and intent record that is taken back together,
then `doctor` and `selftest`. Fixer pushes stay off: turning them on is its own decision.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import re
import shlex
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_setup as base  # noqa: E402
import test_setup_no_fixer as no_fixer  # noqa: E402
from diaktoros import config, onboarding, route_intent, routes  # noqa: E402
from diaktoros.gate import shims as gate_shims  # noqa: E402

t = base.t
ROUTE = f"{base.LOOP_ID}-fix"
OFF = (f"Fixer pushes are OFF, so nothing is fixed yet and the loop is paused: it reviews nothing "
       f"until you arm it with `hermes dk arm --loop {base.LOOP_ID}`. To turn them on: hermes dk "
       f"fixer-push --loop {base.LOOP_ID} --enable --acknowledge-pr-race")             # #3124


class AddFixer(no_fixer.NoFixer):
    def setUp(self):
        super().setUp()
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep"))
        self.assertEqual(rc, 0, out)
        self.before, self.ran[:] = base.LOOP_FILE.read_bytes(), []

    def add(self, *extra, fixer=True, **how) -> tuple[int, str]:
        given = (["--fixer", t.FIXER, "--fixer-profile", "fixer-profile",
                  "--fixer-token", str(t.SEAT_PATS[1])] if fixer else [])
        return self.setup_cli("--yes", "--add-fixer", "--repo", t.REPO, "--id", base.LOOP_ID,
                              *given, *extra, **how)

    def shim(self) -> tuple:
        """``(status, path, detail)`` of the fixer gate's shim in the fixer's profile home."""
        return gate_shims.state(gate_shims.home_for("fixer-profile"),
                                gate_shims.GATE_SCRIPT["fixer"])

    def unchanged(self, out: str):
        self.assertEqual(base.LOOP_FILE.read_bytes(), self.before, out)
        self.assertIsNone(routes.route(ROUTE))
        self.assertEqual(self.ran, [], out)


class Adds(AddFixer):
    def test_the_seat_its_route_and_its_token_are_written_and_the_checks_run(self):
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        raw, loop = self.raw(), config.load_id(base.LOOP_ID)
        self.assertEqual(raw["fixers"], [t.FIXER])
        self.assertEqual((raw["seats"]["fixer"]["profile"], raw["seats"]["fixer"]["route"],
                          raw["seats"]["fixer"]["login"]), ("fixer-profile", ROUTE, t.FIXER))
        self.assertEqual(raw["tokens"][t.FIXER], str(t.SEAT_PATS[1]))
        self.assertEqual(config.loop_seats(loop), ("reviewer", "fixer"))
        self.assertTrue(config.has_fixer(loop))
        self.assertIsNotNone(routes.route(ROUTE))
        self.assertIn(ROUTE, route_intent.load(loop) or {})          # ours to rewrite later
        self.assertEqual(self.shim()[0], "ok")                       # and its gate's shim
        self.assertEqual(self.ran, ["doctor", "selftest"])
        self.assertIn(f"   ✅ fixer seat added: {t.FIXER}, profile fixer-profile, route {ROUTE}", out)

    def test_everything_else_about_the_loop_is_as_it_was(self):
        self.add()
        was, now = json.loads(self.before), self.raw()
        for key in ("fixers", "seats", "tokens"):
            was.pop(key, None), now.pop(key, None)
        self.assertEqual(now, was)
        self.assertFalse(now.get("unattended_fixer_push"))
        self.assertEqual(self.raw()["seats"]["reviewer"], json.loads(self.before)["seats"]["reviewer"])
        self.assertEqual(self.raw()["review_only"], [no_fixer.AUTHOR])

    def test_fixer_pushes_stay_off_and_it_says_how_to_turn_them_on(self):
        rc, out = self.add()
        self.assertIs(config.unattended_fixer_push_enabled(config.load_id(base.LOOP_ID)), False)
        self.assertIn(OFF, out)
        self.assertIn(f"It fixes the pull requests {t.FIXER} opens; pull requests by "
                      f"{no_fixer.AUTHOR} stay review-only. Fixer pushes stay off.", out)

    def test_a_push_switch_turned_on_in_the_file_by_hand_is_not_carried_into_a_fixer(self):
        """It cannot be: config refuses that file, so there is no such loop to add a seat to."""
        base.LOOP_FILE.write_text(json.dumps(
            {**json.loads(self.before), "unattended_fixer_push": True}))
        rc, out = self.add()
        self.assertEqual(rc, 2, out)
        self.assertIn("unattended_fixer_push needs a fixer seat", out)
        self.assertFalse(self.raw().get("seats", {}).get("fixer"))

    def test_run_again_it_keeps_the_seat_and_runs_only_the_checks(self):
        self.add()
        written, self.ran[:] = base.LOOP_FILE.read_bytes(), []
        rc, out = self.add(fixer=False)                          # nothing is asked for
        self.assertEqual((rc, self.ran), (0, ["doctor", "selftest"]), out)
        self.assertIn(f"has its fixer seat ({t.FIXER}): kept, nothing asked", out)
        self.assertEqual(base.LOOP_FILE.read_bytes(), written)

    def test_a_failed_check_keeps_the_seat_and_says_to_run_it_again(self):
        self.fail_check = "doctor"
        rc, out = self.add()
        self.assertEqual((rc, self.ran), (1, ["doctor"]), out)
        self.assertTrue(config.has_fixer(config.load_id(base.LOOP_ID)))
        self.assertIn("setup --add-fixer stopped at the checks", out)
        self.assertIn(f"re-run `hermes dk setup --add-fixer --repo {t.REPO} --id {base.LOOP_ID}` "
                      f"— the seat is kept. {OFF}", out)
        self.assertNotIn("the checks pass", out)
        self.rerun_as_printed(out, base.LOOP_ID)

    def rerun_as_printed(self, out: str, loop_id: str):
        """#3097: the line it prints, taken from its output and run, is that loop's."""
        printed = shlex.split(re.search(r"re-run `hermes dk setup ([^`]+)`", out).group(1))
        self.assertEqual(printed[printed.index("--id") + 1], loop_id)
        self.fail_check, self.ran[:] = None, []
        rc, out = self.setup_cli("--yes", *printed)
        self.assertEqual((rc, self.ran), (0, ["doctor", "selftest"]), out)
        self.assertIn(f"[{loop_id}] has its fixer seat", out)

    def test_the_rerun_line_for_a_loop_named_after_its_repository(self):
        """The default id, where leaving --id out would have worked by luck."""
        self.assertEqual(
            t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", base.LOOP_ID]))[0], 0)
        default = "widgets"
        argv = [part for part in self.flags("--ingress", "sweep")]
        del argv[argv.index("--id"):argv.index("--id") + 2]
        rc, out = self.setup_cli(*argv)
        self.assertEqual(rc, 0, out)
        self.fail_check, self.ran[:] = "doctor", []
        rc, out = self.setup_cli("--yes", "--add-fixer", "--repo", t.REPO, "--fixer", t.FIXER,
                                 "--fixer-profile", "fixer-profile",
                                 "--fixer-token", str(t.SEAT_PATS[1]))
        self.assertEqual(rc, 1, out)
        self.assertIn(f"--repo {t.REPO} --id {default}` — the seat is kept", out)
        self.rerun_as_printed(out, default)

    def test_a_kept_seat_whose_pushes_are_on_is_not_called_off(self):
        """Review of #3096, F3: run again on a loop whose pushes were turned on since."""
        self.add()
        base.LOOP_FILE.write_text(json.dumps({**self.raw(), "unattended_fixer_push": True}))
        for failing, rc in ((None, 0), ("selftest", 1)):
            self.fail_check = failing
            got, out = self.add(fixer=False)
            self.assertEqual(got, rc, out)
            self.assertIn("Fixer pushes are ON for this loop, but the loop is paused: it reviews "
                          f"and fixes nothing until you arm it with `hermes dk arm --loop "
                          f"{base.LOOP_ID}`. To turn them off: hermes dk fixer-push --loop "
                          f"{base.LOOP_ID} --disable", out)                            # #3124
            self.assertNotIn("OFF", out)
            self.assertNotIn("only reviewing", out)

    def test_a_dry_run_shows_the_change_and_writes_nothing(self):
        rc, out = self.add("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"adds to [{base.LOOP_ID}]: fixer {t.FIXER}", out)
        self.assertIn("dry run: nothing written", out)
        self.unchanged(out)


    def test_a_dry_run_with_the_seat_in_place_runs_no_check(self):
        """Review of #3096, F7: with the seat already there, a dry run used to run doctor and
        selftest, and selftest writes onboarding stage records. It now stops before the
        checks: no check runs, and the loop file and the onboarding record are unchanged."""
        self.assertEqual(self.add()[0], 0)
        record = config.state_dir(config.load_id(base.LOOP_ID)) / onboarding.FILE
        loop_file, self.ran[:] = base.LOOP_FILE.read_bytes(), []
        kept = record.read_bytes() if record.exists() else None
        rc, out = self.add("--dry-run", fixer=False)
        self.assertEqual((rc, self.ran), (0, []), out)
        self.assertIn(f"has its fixer seat ({t.FIXER}): kept, nothing asked", out)
        self.assertIn("the checks (doctor, selftest) are not run; nothing written", out)
        self.assertEqual(base.LOOP_FILE.read_bytes(), loop_file)
        self.assertEqual(record.read_bytes() if record.exists() else None, kept)

    def test_the_identity_refusal_names_this_loop_for_add_fixer(self):
        """#3099, with an id that is not the repository's name: the command it prints,
        split as a shell would, is for the loop it refused."""
        rc, out = t.run_cli(t.parser_for(None).parse_args(
            ["identity", "--loop", base.LOOP_ID, "--seat", "fixer",
             "--pat", f"{t.FIXER}={t.SEAT_PATS[1]}"]))
        self.assertEqual(rc, 2, out)
        printed = shlex.split(re.search(r"`hermes dk setup (--add-fixer [^`]+)`", out).group(1))
        self.assertEqual(printed, ["--add-fixer", "--repo", t.REPO, "--id", base.LOOP_ID])
        self.assertNotEqual(base.LOOP_ID, t.REPO.split("/")[-1])


class Refuses(AddFixer):
    def refused(self, why: str, *extra, **how):
        rc, out = self.add(*extra, **how)
        self.assertEqual(rc, 2, out)
        self.assertIn("setup --add-fixer refused: ", out)
        self.assertIn(why, out)
        self.assertIn("nothing written", out)
        self.unchanged(out)

    def test_no_loop_under_that_id(self):
        self.refused("cannot be used", "--id", "nothere")

    def test_a_loop_of_another_repository(self):
        self.refused(f"is for {t.REPO}, not acme/other", "--repo", "acme/other")

    def test_missing_answers_named_by_their_flags(self):
        self.refused("it needs --fixer, --fixer-profile, --fixer-token", fixer=False)

    def test_the_reviewers_login_or_profile_is_not_a_fixers(self):
        for flag, value in (("--fixer", t.REVIEWER), ("--fixer", t.READ_LOGIN),
                            ("--fixer-profile", "reviewer-profile")):
            with self.subTest(flag=flag, value=value):
                given = {"--fixer": t.FIXER, "--fixer-profile": "fixer-profile",
                         "--fixer-token": str(t.SEAT_PATS[1]), flag: value}
                self.refused("", *[part for pair in given.items() for part in pair], fixer=False)

    def test_a_token_file_others_can_read(self):
        loose = t.SEAT_PATS[1].with_name("loose.pat")
        loose.write_text("x")
        loose.chmod(0o644)
        self.addCleanup(loose.unlink)
        self.refused("group/other can read it", "--fixer", t.FIXER, "--fixer-profile",
                     "fixer-profile", "--fixer-token", str(loose), fixer=False)

    def test_a_route_of_that_name_that_is_somebody_elses(self):
        theirs = {**routes.route(f"{base.LOOP_ID}-review"), "prompt": "someone else's",
                  "script": "their_gate.py"}
        routes.restore_entries({ROUTE: theirs})
        rc, out = self.add()
        self.assertEqual(rc, 2, out)
        self.assertIn("setup --add-fixer refused: ", out)
        self.assertEqual((routes.route(ROUTE), base.LOOP_FILE.read_bytes(), self.ran),
                         (theirs, self.before, []))

    def test_a_file_that_is_not_ours_where_the_gate_shim_goes(self):
        _status, path, _detail = self.shim()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n# somebody's own script\n")
        self.addCleanup(path.unlink)
        self.refused("was not written by Diaktoros")
        self.assertEqual(path.read_text(), "#!/bin/sh\n# somebody's own script\n")

    def test_a_flag_that_is_about_installing_a_loop(self):
        for flag in ("--no-fixer", "--new", "--arm", "--held-as=x"):
            with self.subTest(flag=flag):
                rc, out = self.add(flag, fixer=flag != "--no-fixer")
                self.assertEqual(rc, 2, out)
                self.unchanged(out)

    def test_a_loop_that_is_not_on_the_sweep(self):
        raw = json.loads(self.before)
        base.LOOP_FILE.write_text(json.dumps({**raw, "ingress": "repo-hooks"}))
        self.before = base.LOOP_FILE.read_bytes()
        self.refused("a fixer there needs its route wired to GitHub")


for _class in (AddFixer, Adds, Refuses):
    for _name in dir(no_fixer.NoFixer):                    # the fixtures' own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class                                                 # not collected a second time

if __name__ == "__main__":
    unittest.main()
