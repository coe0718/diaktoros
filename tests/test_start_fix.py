"""The wizard's "fix" step: the loop the review step installed gets its fixer (#2966, slice 3).

On ``test_start_review``'s fixture: the keyboard is a list, GitHub says whose token each is,
and ``setup``, ``arm`` and ``fixer-push`` are recorded, not run. What this proves is what the
step says and asks, in what order, what it hands each verb, and when a token becomes a file.
``setup --add-fixer`` itself is tests/test_setup_add_fixer.py.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import stat
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_review as review  # noqa: E402
from diaktoros import config, seat_model  # noqa: E402
from diaktoros.cli import as_seen, start_fix  # noqa: E402

FIX = "ghp_the_fixers_token_00000000000000000000"
REV, TOKEN, GO = review.REV, review.TOKEN, review.GO
FIX_Q = "GitHub token of a third account, the one that pushes the fixes (not shown):"
PROFILE_Q, ADD, PUSH = ("Hermes profile the fixer runs as:", "Add the fixer? [y/N]:",
                        "Turn on fixer pushes now? [y/N]:")
REVIEWED = [*review.TO_TRY, "y", REV, "", "y"]          # the review step, said yes to
# ``setup`` is recorded, so no loop file is there: what was shown is the empty file, and what
# the read-back judged is whatever ``_in_place`` is made to say here (``READ_BACK``).
SHOWN, READ_BACK = as_seen.digest(b""), b"the loop with its fixer"
ENABLE = ("fixer-push", "--loop", "widgets", "--enable", "--acknowledge-pr-race",
          f"--if-config={as_seen.digest(READ_BACK)}")


class Fix(review.Review):
    def setUp(self):
        super().setUp()
        self.accounts[FIX] = "fix-bot"
        self.profiles, self.made, self.differs_fix = {"default", "fixer"}, [], ""
        self.fails = None                               # an argument of the verb that exits 1
        self.enterContext(mock.patch.object(
            start_fix.config, "profile_exists", side_effect=lambda name: name in self.profiles))
        self.enterContext(mock.patch.object(start_fix.start_profile, "set_up", self.set_up))
        # ``setup`` is recorded, so no fixer seat is there to read back (``InPlace`` below).
        self.enterContext(mock.patch.object(
            start_fix, "_in_place", side_effect=lambda *_a: (self.differs_fix, READ_BACK)))
        # and no loop to read a pause flag from: the review step's loop is live (#3124).
        self.enterContext(mock.patch.object(start_fix.start_fix_paused, "_paused", return_value=False))
        self.modelless, self.settings = set(), {}       # profiles Hermes has no model for
        self.picks = True                               # Hermes's picker gives a profile one
        asked = self.c.resolve

        def resolve(profile, seat, settings):
            self.settings[seat] = settings
            if profile in self.modelless:
                self.c.asked.append(("profile", profile, seat))
                raise seat_model.SeatModelError(f"profile {profile} has no model")
            return asked(profile, seat, settings)
        self.c.resolve = resolve

    def set_up(self, name: str, again: str = "") -> bool:
        """Hermes's own commands, stood in for: it makes the profile, or the person says no."""
        self.made.append(name)
        if name != "refused":
            self.profiles.add(name)
            if self.picks:
                self.modelless.discard(name)
        return name != "refused"

    @property
    def setup_status(self) -> int:
        """The fixture's answer for the verb it just recorded: 1 for the one made to fail."""
        return int(bool(self.setups) and self.fails in self.setups[-1])

    @setup_status.setter
    def setup_status(self, _status):                    # the fixture's own default: not used
        pass

    def add(self, file=None, profile="fixer") -> tuple:
        return ("setup", "--yes", "--add-fixer", "--repo=acme/widgets", "--id=widgets",
                "--fixer=fix-bot", f"--fixer-profile={profile}",
                f"--fixer-token={file or self.keys / 'fix-bot-pat'}", f"--if-config={SHOWN}")

    def after_review(self) -> list:
        """What the step ran, past the review step's own ``setup`` and ``arm``."""
        return self.setups[2:]

    def said_to_fix(self) -> list:
        return self.asked()[7:]                         # past the review step's questions


class Adds(Fix):
    def test_a_token_a_profile_and_a_yes_add_the_fixer_and_pushes_stay_off(self):
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", ""])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_fix(), [GO, FIX_Q, PROFILE_Q, ADD, PUSH])
        self.assertEqual(self.prompts[8][0], "hidden")             # the token is never echoed
        self.assertEqual(self.after_review(), [self.add()])        # no fixer-push
        self.assertEqual(self.saved()["fix-bot-pat"], FIX + "\n")
        self.assertEqual(stat.S_IMODE((self.keys / "fix-bot-pat").stat().st_mode), 0o600)
        self.assertNotIn(FIX, out)
        self.assertNotIn(FIX, " ".join(map(str, self.setups[-1])))  # a path, never the token
        self.assertIn("Fixer pushes stay off, and the loop goes on only reviewing. To turn them "
                      f"on: `{config.fixer_push_enable_command('widgets')}`", out)
        self.assertEqual(self.made, [])                 # there, with a model: Hermes not run
        self.assertIn(("profile", "fixer", "fixer"), self.c.asked)
        self.assertIsNotNone(self.settings["fixer"])    # asked as the try step asked: this host's
        self.assertIs(self.settings["fixer"], self.settings["reviewer"])

    def test_what_it_means_is_said_before_anything_is_asked_for(self):
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", ""])
        self.assertEqual(code, 0, out)
        told = out.index("its token needs write access to acme/widgets")
        self.assertIn("It fixes the pull requests its own account opens. mona's stay "
                      "review-only: reviewed, never pushed to.", out)
        self.assertLess(out.index('The next step is "Add a fixer"'), told)
        self.assertIn("a third GitHub account's token (the fixer), a second Hermes profile, for "
                      "it, and your say-so twice", out)
        self.assertLess(out.index("The loop is installed."), out.index('"Add a fixer"'))

    def test_where_the_token_goes_is_said_and_nothing_is_saved_before_the_yes(self):
        seen = {}

        def at_the_question():
            seen["files"] = sorted(self.saved())
            return "n"
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", at_the_question])
        self.assertEqual((code, seen["files"]), (0, ["mona-pat", "vex-bot-pat"]), out)
        self.assertIn(f"fix-bot's is saved, mode 0600, to {self.keys / 'fix-bot-pat'}.", out)
        self.assertIn("a fixer: fix-bot, running as profile fixer. Fixer pushes stay off until "
                      "you turn them on, which is asked next.", out)
        self.assertEqual((self.after_review(), sorted(self.saved())),
                         ([], ["mona-pat", "vex-bot-pat"]))        # the no: nothing changed
        self.assertIn("Stopping here is fine: the loop goes on reviewing, it has no fixer, and "
                      "no token was saved by this step. When you want one: `hermes dk setup "
                      "--add-fixer --repo acme/widgets --id widgets`.", out)

    def test_a_token_given_as_a_file_is_used_where_it_is_and_not_copied(self):
        file = self.keys.parent / "my-fixer-token"
        file.write_text(FIX + "\n")
        self.addCleanup(file.unlink)
        code, out = self.start("--fixer-token", str(file), "--fixer-profile", "fixer",
                               typed=[*REVIEWED, "y", "y", ""])
        self.assertEqual((code, self.said_to_fix()), (0, [GO, ADD, PUSH]), out)
        self.assertEqual(self.after_review(), [self.add(file=file.resolve())])
        self.assertNotIn("fix-bot-pat", self.saved())
        self.assertNotIn("is saved, mode 0600", out[out.index("Step 3."):])

    def test_yes_to_pushes_runs_the_one_command_that_turns_them_on(self):
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", "y"])
        self.assertEqual((code, self.after_review()), (0, [self.add(), ENABLE]), out)
        self.assertEqual(" ".join(("hermes", "dk", *ENABLE[:-1])),     # and bound to the loop
                         config.fixer_push_enable_command("widgets"))    # that was read back
        self.assertLess(out.index("closed, made a draft or retargeted"), out.index("Fixer pushes are on."))
        self.assertIn("To turn them off: `hermes dk fixer-push --loop widgets --disable`", out)


class Stops(Fix):
    def test_no_or_no_answer_to_the_offer_ends_well_with_the_loop_as_it_was(self):
        for typed in (["n"], [""], []):
            self.setups.clear()
            self.prompts.clear()
            for path in self.keys.glob("*"):
                path.unlink()
            code, out = self.start(typed=[*REVIEWED, *typed])
            self.assertEqual((code, self.after_review(), self.said_to_fix()), (0, [], [GO]), out)
            self.assertIn("Stopping here is fine: the loop goes on reviewing", out)
            self.assertNotIn("Step 3.", out)

    def test_with_yes_on_the_command_line_the_wizard_never_gets_here(self):
        self.terminal = False
        code, out = self.start("--yes", "--repo", "acme/widgets", "--pr", "7",
                               env={"GH_TOKEN": TOKEN})
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertNotIn("Add a fixer\":", out)

    def test_the_readers_or_the_reviewers_token_is_refused_and_asked_again(self):
        code, out = self.start(typed=[*REVIEWED, "y", TOKEN, REV, FIX, "fixer", "y", ""])
        self.assertEqual((code, self.after_review()), (0, [self.add()]), out)
        self.assertEqual(self.said_to_fix()[:4], [GO, FIX_Q, FIX_Q, FIX_Q])
        self.assertIn("that is mona's token, the account the loop reads GitHub as.", out)
        self.assertIn("that is vex-bot's token, the account the loop reviews as.", out)
        self.setups.clear()
        code, out = self.start(typed=[*REVIEWED, "y", TOKEN, TOKEN, REV, FIX])
        self.assertEqual((code, self.after_review(), self.left), (2, [], [FIX]), out)

    def test_a_token_github_will_not_name_or_none_at_all_ends_it_with_nothing_changed(self):
        for typed, why in ((["ghp_unknown_to_github"], "can't tell whose token that is"),
                           ([""], "not given. (--fixer-token)")):
            self.setups.clear()
            code, out = self.start(typed=[*REVIEWED, "y", *typed * 3])
            self.assertEqual((code, self.after_review()), (2, []), out)
            self.assertIn(why, out)
            self.assertNotIn("fix-bot-pat", self.saved())

    def test_the_reviewers_profile_is_refused_and_a_new_one_is_hermes_to_make(self):
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "default", "brand-new", "y", ""])
        self.assertEqual((code, self.after_review()), (0, [self.add(profile="brand-new")]), out)
        self.assertIn("default is the reviewer's profile. The fixer runs as one of its own", out)
        self.assertEqual(self.made, ["brand-new"])      # Hermes's commands; no file written here
        self.setups.clear()
        (self.keys / "fix-bot-pat").unlink()
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "refused", "refused", "refused", "y"])
        self.assertEqual((code, self.after_review()), (2, []), out)
        self.assertNotIn("fix-bot-pat", self.saved())

    def test_a_setup_that_fails_keeps_pushes_unasked_and_says_how_to_run_it_again(self):
        self.fails = "--add-fixer"
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", "y"])
        self.assertEqual(code, 1, out)
        self.assertEqual(self.after_review(), [self.add()])
        self.assertNotIn(PUSH, self.asked())
        self.assertIn("Re-running is safe: `hermes dk setup --add-fixer --repo=acme/widgets "
                      "--id=widgets --fixer=fix-bot --fixer-profile=fixer", out)

    def test_a_fixer_that_is_not_the_one_asked_for_is_said_and_pushes_are_not_offered(self):
        self.differs_fix = "its fixer is someone-else, not fix-bot"
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", "y"])
        self.assertEqual((code, self.after_review()), (1, [self.add()]), out)
        self.assertNotIn(PUSH, self.asked())
        self.assertIn("the loop's fixer is not the one this step asked for: its fixer is "
                      "someone-else, not fix-bot. Nothing more was changed", out)

    def test_a_fixer_push_that_is_refused_keeps_the_seat_and_says_so(self):
        self.fails = "fixer-push"
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", "y"])
        self.assertEqual((code, self.after_review()), (1, [self.add(), ENABLE]), out)
        self.assertIn("Fixer pushes were not turned on", out)
        self.assertNotIn("Fixer pushes are on.", out)


for _name in dir(review.Review):                           # the fixture's own tests are not ours
    for _class in (Fix, Adds, Stops):
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class                                                 # not collected a second time

if __name__ == "__main__":
    unittest.main()
