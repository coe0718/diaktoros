"""`setup --no-fixer` installs a loop that only reviews, through the real `init` (#2965).

Nothing about a fixer is asked or passed on, a fixer flag beside it is refused before anything
is written, and what follows `init` (the watchdog, doctor, selftest, arm) runs as for any loop.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import builtins
import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_setup as base  # noqa: E402
from diaktoros import app_ingress, config  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.cli import setup_command, setup_fixer  # noqa: E402

AUTHOR = "maintainer"


class NoFixer(base.Setup):
    def flags(self, *extra, review_only=(AUTHOR,)) -> list[str]:
        """`setup`'s flags for a loop that only reviews: two identities, no fixer flag."""
        return ["--yes", "--no-fixer", "--repo", t.REPO, "--id", base.LOOP_ID, "--host", t.HOST,
                "--reviewer", t.REVIEWER, "--reviewer-profile", "reviewer-profile",
                "--reviewer-token", str(t.SEAT_PATS[0]),
                "--read-token", t.READ_LOGIN, "--read-token-file", str(t.READ_PAT),
                *[f"--review-only={login}" for login in review_only],
                *[f"--{key}={value}" for key, value in self.paths.items()], *extra]

    def raw(self) -> dict:
        return json.loads(base.LOOP_FILE.read_text())

    def nothing_written(self):
        self.assertFalse(base.LOOP_FILE.exists(), "a loop file was written")
        self.assertFalse(self.runtime_file.exists(), "the runtime file was written")
        self.assertEqual(self.ran, [])


class Installs(NoFixer):
    def test_it_installs_the_reviewer_seat_alone_and_runs_every_later_step(self):
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        raw = self.raw()
        self.assertEqual((list(raw["seats"]), raw.get("fixers") or [], raw["review_only"]),
                         (["reviewer"], [], [AUTHOR]))
        self.assertEqual(sorted(raw["tokens"]), sorted([t.READ_LOGIN, t.REVIEWER]))
        self.assertNotIn(t.FIXER, json.dumps(raw))
        self.assertEqual(config.loop_seats(config.load_id(base.LOOP_ID)), ("reviewer",))
        self.assertIn("  fixer        none: this loop only reviews (no fixer seat)", out)
        self.assertEqual(self.ran, ["doctor", "selftest"])     # then arm, only when asked
        self.assertNotIn("--fixer", out)

    def test_on_the_sweep_it_is_offered_the_short_interval(self):
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep"))
        self.assertEqual(rc, 0, out)
        loop = config.load_id(base.LOOP_ID)
        self.assertEqual((config.hook_roles(loop), config.loop_seats(loop)), ((), ("reviewer",)))
        self.assertIn('"create", "2m"', self.hermes.log.read_text())   # what was scheduled

    def held(self) -> bool:
        return app_ingress.paused(state_mod.state_for(config.load_id(base.LOOP_ID)))

    def test_a_loop_on_the_sweep_is_installed_held_and_started_only_when_asked(self):
        """#3017: `setup` arms only after its checks and only when asked, on the sweep too."""
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep"))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"  held: paused until `hermes dk arm --loop {base.LOOP_ID}`", out)
        self.assertIn("   held: paused, so nothing is delivered. When ready: hermes dk arm "
                      f"--loop {base.LOOP_ID}", out)
        self.assertEqual((self.held(), self.ran), (True, ["doctor", "selftest"]))
        self.assertNotIn("live already", out)
        self.assertNotIn("hook admin", out)
        self.assertIn("unattended fixer pushes: none (this loop has no fixer seat)", out)
        self.assertNotIn("fixer-push --loop", out)
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep", "--arm"))   # asked: `arm`
        self.assertEqual((rc, self.ran[-1]), (0, "arm"), out)
        self.assertIn("setup complete: the loop is live", out)

    def test_a_failed_check_leaves_a_sweep_loop_held(self):
        self.fail_check = "selftest"
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep", "--arm"))
        self.assertEqual(rc, 1, out)
        self.assertIn("setup stopped before arming", out)
        self.assertEqual((self.held(), "arm" in self.ran), (True, False))

    def test_a_sweep_loop_that_is_live_is_not_asked_to_arm(self):
        """One `init` installed itself (armed at birth), or that was armed since."""
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep"))
        app_ingress.set_paused(state_mod.state_for(config.load_id(base.LOOP_ID)), False)
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep", "--arm"))
        self.assertEqual(rc, 0, out)
        self.assertIn("   ✅ live already: the watchdog's next run delivers this loop's pull "
                      f"requests (`hermes dk arm --loop {base.LOOP_ID} --pause` holds it)", out)
        self.assertNotIn("arm", self.ran)

    def test_a_loop_on_repo_hooks_is_still_armed_only_when_asked(self):
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        self.assertNotIn("live already", out)
        self.assertIn(f"not armed. When ready: hermes dk arm --loop {base.LOOP_ID}", out)

    def test_the_forms_fixer_is_another_loops(self):
        form = {"fixer_login": t.FIXER, "fixer_profile": "fixer-profile", "fix_ci": True,
                "fixer_token_file": str(t.SEAT_PATS[1]), "fixer_check": "make test"}
        rc, out = self.setup_cli(*self.flags(), settings=form)
        self.assertEqual(rc, 0, out)
        raw = self.raw()
        self.assertEqual(list(raw["seats"]), ["reviewer"])
        self.assertNotIn(t.FIXER, json.dumps(raw))
        loop = config.load_id(base.LOOP_ID)
        self.assertEqual((loop["fix_ci"], loop["fixer_check"]), (False, ""))

    def test_a_dry_run_shows_the_install_and_writes_nothing(self):
        rc, out = self.setup_cli(*self.flags("--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn("  fixer        none: this loop only reviews (no fixer seat)", out)
        self.nothing_written()

    def test_it_needs_somebodys_pull_requests_to_review(self):
        rc, out = self.setup_cli(*self.flags(review_only=()))
        self.assertEqual(rc, 2, out)
        self.assertIn("a loop with no fixer seat reviews its 'review_only' authors' pull "
                      "requests; list at least one", out)
        self.assertFalse(base.LOOP_FILE.exists())


class Asks(NoFixer):
    def asked(self, *extra) -> list[str]:
        """Every question an interactive `setup --no-fixer --dry-run` asks, answered blank."""
        asked: list[str] = []

        def answer(prompt=""):
            asked.append(prompt)
            return ""
        flags = [flag for flag in self.flags("--dry-run", *extra) if flag != "--yes"]
        with patch.object(builtins, "input", answer), \
                patch.object(setup_command.sys.stdin, "isatty", return_value=True, create=True):
            rc, out = self.setup_cli(*flags)
        self.assertEqual(rc, 0, out)
        return asked

    def test_nothing_about_a_fixer_is_asked(self):
        asked = self.asked()
        self.assertTrue(asked, "an interactive setup asked nothing at all")
        about = [prompt for prompt in asked if "fixer" in prompt.lower()]
        self.assertEqual(about, [])

    def test_with_a_fixer_the_same_run_asks_about_it(self):
        """The control: the questions exist, and it is the flag that leaves them out."""
        with patch.object(setup_fixer, "only_reviews", return_value=False):
            asked = self.asked("--fixer", t.FIXER, "--fixer-token", str(t.SEAT_PATS[1]),
                               "--fixer-profile", "fixer-profile")
        about = [prompt for prompt in asked if "fixer" in prompt.lower()]
        self.assertEqual(len(about), 2, about)             # fix-ci, and the fixer's check

    def test_a_loop_with_a_fixer_is_asked_its_fixers_questions_together_after_the_reviewers(self):
        """#3014 review F1. The order an interactive setup asks in, nothing pre-supplied: the
        reviewer's three, then the fixer's five together, then the reader. (Before this change
        the fixer's login came second, and fix-ci and the check after the reader.)"""
        asked: list[str] = []

        def answer(prompt=""):
            asked.append(prompt)
            return ""
        flags = ["--dry-run", "--repo", t.REPO, "--id", base.LOOP_ID,
                 *[f"--{key}={value}" for key, value in self.paths.items()]]
        with patch.object(builtins, "input", answer), \
                patch.object(setup_command.sys.stdin, "isatty", return_value=True, create=True):
            self.setup_cli(*flags)
        order = ("reviewer GitHub login", "reviewer's Hermes profile",
                 "token file for the reviewer", "fixer GitHub login", "fixer's Hermes profile",
                 "token file for the fixer", "Give a failed CI check on a fixer's PR",
                 "a command the fixer always runs", "reader login", "token file for the reader",
                 "your gateway's webhook origin")
        at = [next((i for i, prompt in enumerate(asked) if phrase in prompt), None)
              for phrase in order]
        self.assertNotIn(None, at, [phrase for phrase, i in zip(order, at, strict=False) if i is None])
        self.assertEqual(at, sorted(at), list(zip(order, at, strict=False)))
        self.assertEqual(at[3:8], list(range(at[3], at[3] + 5)), "the fixer's are not together")
        self.assertEqual(at[2] + 1, at[3], "something is asked between the two seats")

    def test_whose_pull_requests_it_reviews_is_asked_in_its_own_words(self):
        flags = [flag for flag in self.flags("--dry-run", review_only=()) if flag != "--yes"]
        asked: list[str] = []

        def answer(prompt=""):
            asked.append(prompt)
            return AUTHOR if "whose pull requests this loop reviews" in prompt else ""
        with patch.object(builtins, "input", answer), \
                patch.object(setup_command.sys.stdin, "isatty", return_value=True, create=True):
            rc, out = self.setup_cli(*flags)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len([prompt for prompt in asked if "whose pull requests" in prompt]), 1)
        self.assertNotIn("the fixer never touches", " ".join(asked))


class Refused(NoFixer):
    def test_a_fixer_flag_beside_it_is_refused_before_anything_is_written(self):
        for flags, named, verb in (
                (["--fixer", t.FIXER], "--fixer", "is"),
                (["--fixer-token", str(t.SEAT_PATS[1])], "--fixer-token", "is"),
                (["--fixer-profile", "fixer-profile"], "--fixer-profile", "is"),
                (["--fixer-check", "make test"], "--fixer-check", "is"),
                (["--fix-ci", "on"], "--fix-ci", "is"),
                (["--fixer-scope-lock", "on"], "--fixer-scope-lock", "is"),
                (["--update-behind", "on"], "--update-behind", "is"),
                (["--review-only-update", "on"], "--review-only-update", "is"),
                (["--fixer-max-steps", "40"], "--fixer-max-steps", "is"),
                (["--fixer", t.FIXER, "--fix-ci", "on"], "--fixer, --fix-ci", "are")):
            with self.subTest(flags=flags):
                rc, out = self.setup_cli(*self.flags(*flags))
                self.assertEqual(rc, 2, out)
                self.assertIn("setup refused: --no-fixer installs a loop with no fixer seat, "
                              f"and {named} {verb} about a fixer: drop one or the other; "
                              "nothing written", out)
                self.nothing_written()

    def test_a_switch_turned_off_is_not_about_a_fixer(self):
        rc, out = self.setup_cli(*self.flags("--fix-ci", "off", "--update-behind", "off"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(list(self.raw()["seats"]), ["reviewer"])

    def test_without_the_flag_setup_is_as_it_was(self):
        self.assertIs(setup_fixer.refused(
            self.parsed("--fixer", t.FIXER, "--fix-ci", "on", no_fixer=False)), False)

    def parsed(self, *extra, no_fixer=True):
        flags = [flag for flag in self.flags(*extra) if no_fixer or flag != "--no-fixer"]
        return t.parser_for(None).parse_args(["setup", *flags])


for _name in dir(base.Setup):                              # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(NoFixer, _name, None)

if __name__ == "__main__":
    unittest.main()
