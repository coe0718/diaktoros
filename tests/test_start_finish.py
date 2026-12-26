"""The wizard's "finish" step: the loop that reviews and fixes gets an adjudicator (#3378).

On ``test_start_fix``'s fixture: the keyboard is a list, and ``setup``, ``arm``, ``fixer-push``
and ``set`` are recorded, not run. What this proves is what the step says and asks, in what
order, and what it hands ``set``. ``set --if-config`` itself is tests/test_set_if_config.py,
and the step against a real loop file is tests/test_start_finish_loop.py.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_fix as fix  # noqa: E402
from diaktoros.cli import as_seen, start_declined, start_finish  # noqa: E402

GO, FIX, REVIEWED = fix.GO, fix.FIX, fix.REVIEWED
FIXED = [*REVIEWED, "y", FIX, "fixer", "y", ""]         # the fix step, said yes to; pushes left off
PROFILE_Q, ADD = "Hermes profile the adjudicator runs as:", "Add the adjudicator? [y/N]:"
REVIEW_Q = "See one review of a pull request now? It asks for a GitHub token. [y/N]:"
LATER = "Add an adjudicator to it? [y/N]:"
SEEN = b'{"the loop": "as it was shown"}'
LOOP = {"id": "widgets", "repo": "acme/widgets", "ingress": "sweep", "adjudicator": {},
        "seats": {"reviewer": {"profile": "default", "login": "rev-bot"},
                  "fixer": {"profile": "fixer", "login": "fix-bot"}}}


class Finish(fix.Fix):
    def setUp(self):
        super().setUp()
        self.profiles |= {"arbiter"}
        self.found, self.has_finish, self.differs_finish = (LOOP, SEEN), "asked", ""
        # No loop is on disk (``setup`` is recorded), so this says what is: nothing to finish
        # until the fix step has added its fixer, unless a test puts one here from the start.
        start_declined._write([])                       # no test's no is another test's
        # ``triage``: whether the same loop is also offered the step's second part
        # (tests/test_start_finish_triage.py); off here, so these are the adjudicator's alone.
        self.here, self.triage = False, False
        self.enterContext(mock.patch.object(start_finish, "unfinished", side_effect=self.unfinished))
        self.enterContext(mock.patch.object(
            start_finish, "_in_place", side_effect=lambda *_a: (self.has_finish, self.differs_finish)))

    def unfinished(self, _repo, part="adjudicator"):
        there = self.here or any("--add-fixer" in verb for verb in self.setups)
        if part == "triage":
            return self.found if there and self.triage else None
        if part == "webhooks":                          # tests/test_start_finish_webhooks.py
            return self.found if there and self.webhooks else None
        return self.found if there and not self.adjudicated else None

    webhooks = False                    # whether it is also offered the step's third part
    adjudicated = False                 # a test may say the loop has its adjudicator already

    def turned_on(self, profile="arbiter") -> tuple:
        return ("set", "--loop=widgets", f"--adjudicator-profile={profile}",
                f"--if-config={as_seen.digest(SEEN)}")

    def after_fix(self) -> list:
        """What the step ran, past the review step's verbs and the fix step's ``setup``."""
        return self.setups[3:]

    def said_to_finish(self) -> list:
        return self.asked()[12:]                        # past the fix step's questions


class Adds(Finish):
    def test_a_profile_and_a_yes_turn_adjudication_on_for_the_loop_that_was_shown(self):
        code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, PROFILE_Q, ADD])
        self.assertEqual(self.after_fix(), [self.turned_on()])
        self.assertIn("The adjudicator is in place: when a pull request spends its verdict cap, "
                      "profile arbiter rules and the ruling comes to you.", out)
        self.assertIn("To turn it off: `hermes dk set --loop widgets --adjudicator off`.", out)
        self.assertEqual(self.made, [])                 # there, with a model: Hermes not run
        self.assertIn(("profile", "arbiter", "adjudicator"), self.c.asked)
        self.assertIs(self.settings["adjudicator"], self.settings["reviewer"])

    def test_what_it_means_is_said_before_anything_is_asked_for(self):
        code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
        self.assertEqual(code, 0, out)
        told = out.index('The next step is "Finish the loop"')
        for said in ("It needs a third Hermes profile, for an adjudicator, and your say-so before "
                     "the loop is changed.",
                     "reviews as profile default and fixes as profile fixer, and has no adjudicator",
                     "An adjudicator needs no GitHub account.",
                     "nothing is posted on the pull request unless you name an account for that "
                     "later (`hermes dk set --loop widgets --adjudicator-login LOGIN`)"):
            self.assertIn(said, out)
            self.assertLess(told, out.index(said))
            self.assertLess(out.index(said), out.index("Step 4. Finish the loop"))
        shown = out.index("This gives the loop on acme/widgets an adjudicator running as profile "
                          "arbiter. Nothing else about the loop changes.")
        self.assertLess(out.index("Step 4. Finish the loop"), shown)

    def test_a_no_at_either_question_changes_nothing_and_says_the_command_for_later(self):
        for typed in ([""], ["n"], ["y", "arbiter", ""], ["y", "arbiter", "n"]):
            with self.subTest(typed):
                self.setups.clear()
                self.prompts.clear()
                code, out = self.start(typed=[*FIXED, *typed])
                self.assertEqual(code, 0, out)
                self.assertEqual(self.after_fix(), [])
                self.assertIn("That is fine: the loop goes on as it is, with no "
                              "adjudicator. When you want one: `hermes dk set --loop widgets "
                              "--adjudicator-profile PROFILE`.", out)

    def test_no_loop_to_finish_and_the_fix_step_ends_as_it_did(self):
        self.found = None
        code, out = self.start(typed=FIXED)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [])
        self.assertNotIn('The next step is "Finish the loop"', out)

    def test_the_flag_is_the_answer_and_is_not_asked(self):
        code, out = self.start("--adjudicator-profile", "arbiter", typed=[*FIXED, "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, ADD])
        self.assertEqual(self.after_fix(), [self.turned_on()])


class Profile(Finish):
    def test_a_seats_own_profile_is_refused_before_set_is_run_and_asked_again(self):
        code, out = self.start(typed=[*FIXED, "y", "default", "fixer", "arbiter", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn("default is the reviewer's profile. The adjudicator rules between the "
                      "reviewer and the fixer, so it runs as neither's", out)
        self.assertIn("fixer is the fixer's profile.", out)
        self.assertEqual(self.said_to_finish(), [GO, PROFILE_Q, PROFILE_Q, PROFILE_Q, ADD])
        self.assertEqual(self.after_fix(), [self.turned_on()])

    def test_as_a_flag_a_seats_profile_stops_the_step_with_nothing_run(self):
        code, out = self.start("--adjudicator-profile", "fixer", typed=[*FIXED, "y"])
        self.assertEqual(code, 2, out)
        self.assertEqual(self.after_fix(), [])
        self.assertEqual(self.said_to_finish(), [GO])

    def test_a_name_hermes_would_not_give_a_profile_is_said_and_asked_again(self):
        code, out = self.start(typed=[*FIXED, "y", "Bad Name", "arbiter", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn("a profile's name is lowercase letters, digits, - and _", out)
        self.assertEqual(self.made, [])
        self.assertEqual(self.after_fix(), [self.turned_on()])

    def test_one_that_is_not_there_is_made_by_hermes_and_then_used(self):
        code, out = self.start(typed=[*FIXED, "y", "judge", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.made, ["judge"])
        self.assertEqual(self.after_fix(), [self.turned_on("judge")])

    def test_one_with_no_model_is_offered_to_hermes_and_refused_if_it_still_has_none(self):
        self.modelless.add("arbiter")
        code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn("profile arbiter cannot run the adjudicator yet", out)
        self.assertEqual(self.made, ["arbiter"])
        self.assertEqual(self.after_fix(), [self.turned_on()])
        self.setups.clear()
        self.modelless.add("arbiter")
        self.picks = False                              # Hermes's picker gives it none
        code, out = self.start("--adjudicator-profile", "arbiter", typed=[*FIXED, "y"])
        self.assertEqual(code, 2, out)
        self.assertEqual(self.after_fix(), [])

    def test_nothing_typed_three_times_or_hermes_declined_stops_with_nothing_run(self):
        for typed in (["y", ""], ["y", "refused"] * 1 + ["refused", "refused"]):
            with self.subTest(typed):
                self.setups.clear()
                code, out = self.start(typed=[*FIXED, *typed])
                self.assertEqual(code, 2, out)
                self.assertEqual(self.after_fix(), [])


class Later(Finish):
    """A later run: a loop here that has its fixer and no adjudicator, found on the way to one
    review, once the repository is known and before the token is asked for."""

    def setUp(self):
        super().setUp()
        self.here = True

    def test_it_is_offered_for_the_loop_that_is_here_and_a_yes_adds_it(self):
        code, out = self.start(typed=["acme/widgets", "y", "arbiter", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.asked()[1:], [LATER, PROFILE_Q, ADD])
        self.assertEqual(self.setups, [self.turned_on()])
        self.assertIn("The adjudicator is in place", out)
        self.assertNotIn("== the review it would post:", out)      # no review run, no token asked

    def test_a_no_is_asked_before_a_review_and_a_no_to_that_ends_with_nothing_changed(self):
        # #3475: the same command finishes a loop and shows a review, and the review asks for
        # a token. After a declined part it is asked about; it is not walked into.
        code, out = self.start(typed=["acme/widgets", "n", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1:], [LATER, REVIEW_Q])
        self.assertIn("   Stopping here; nothing was changed. For one review: `hermes dk start "
                      "--repo=acme/widgets --pr=NUMBER`.\n", out)
        for unsaid in ("Going on with one review", "== the review it would post:"):
            self.assertNotIn(unsaid, out)
        self.assertNotIn(fix.review.base.TOKEN_Q, self.asked())

    def test_only_a_run_that_named_no_pull_request_is_asked_before_the_review(self):
        # Review F1: the two runs side by side, so the test is about the condition and fails
        # where nothing is asked at all. The same declined offer; only `--pr` differs.
        code, out = self.start(typed=["acme/widgets", "n", "y", fix.TOKEN, "7", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1:4], [LATER, REVIEW_Q, fix.review.base.TOKEN_Q])
        self.assertIn("== the review it would post:", out)
        start_declined.asked(self.found[0], "adjudicator")      # the no above is not this test's
        self.prompts.clear()
        code, out = self.start("--pr", "7", typed=["acme/widgets", "n", fix.TOKEN, "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1:3], [LATER, fix.review.base.TOKEN_Q])    # that run asked for it
        self.assertNotIn(REVIEW_Q, self.asked())
        self.assertNotIn(fix.review.base.PR_Q, self.asked())
        self.assertIn("== the review it would post:", out)

    def test_a_no_then_a_yes_goes_on_with_the_one_review_and_changes_nothing(self):
        code, out = self.start(typed=["acme/widgets", "n", "y", fix.TOKEN, "7", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1:4], [LATER, REVIEW_Q, fix.review.base.TOKEN_Q])
        self.assertIn("Going on with one review, which changes nothing here.", out)
        self.assertNotIn("with no adjudicator. When you want one", out)   # that is the step's own stop
        self.assertIn("== the review it would post:", out)

    def test_a_no_is_remembered_and_the_part_is_not_offered_to_that_loop_again(self):
        code, out = self.start(typed=["acme/widgets", "n", "n"])
        self.assertEqual(code, 0, out)
        self.assertIn("   Kept: this loop is not offered an adjudicator again. To be asked: "
                      "`hermes dk start --adjudicator-profile PROFILE`.\n", out)
        self.assertTrue(start_declined.has(self.found[0], "adjudicator"))
        self.prompts.clear()
        code, out = self.start(typed=["acme/widgets", fix.TOKEN, "7", "n"])     # no question now
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1], fix.review.base.TOKEN_Q)
        self.assertNotIn('The next step is "Finish the loop"', out)
        self.assertNotIn("Going on with one review", out)      # nothing was asked to go on from
        self.assertIn("== the review it would post:", out)
        other = {**self.found[0], "id": "second"}               # another loop is still asked
        self.assertFalse(start_declined.has(other, "adjudicator"))
        self.assertFalse(start_declined.has(self.found[0], "triage"))

    def test_the_parts_flag_is_asking_and_drops_the_kept_no(self):
        start_declined.said_no(self.found[0], "adjudicator")
        self.prompts.clear()
        code, out = self.start("--adjudicator-profile", "arbiter", typed=["acme/widgets", "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.asked()[1:], [LATER, ADD])
        self.assertEqual(self.setups, [self.turned_on()])
        self.assertFalse(start_declined.has(self.found[0], "adjudicator"))

    def test_a_no_at_the_last_question_is_not_kept(self):
        code, out = self.start(typed=["acme/widgets", "y", "arbiter", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertFalse(start_declined.has(self.found[0], "adjudicator"))

    def test_nobody_to_ask_and_it_is_not_offered(self):
        self.terminal = False
        code, out = self.start("--yes", "--repo", "acme/widgets", "--pr", "7", env={"GH_TOKEN": fix.TOKEN})
        self.assertEqual((code, self.prompts, self.setups), (0, [], []), out)
        self.assertNotIn('The next step is "Finish the loop"', out)

    def test_ctrl_c_says_what_was_and_was_not_changed(self):
        for upto in (["y"], ["y", "arbiter"]):
            code, out = self.start(typed=["acme/widgets", *upto, KeyboardInterrupt])
            self.assertEqual((code, self.setups), (130, []), out)
            self.assertIn("nothing was installed by this command.", out)


class Set(Finish):
    def test_a_set_that_fails_is_said_with_the_command_to_run_again(self):
        self.fails = "--adjudicator-profile=arbiter"
        self.has_finish, self.differs_finish = "none", "its adjudicator runs as profile none, not arbiter"
        code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
        self.assertEqual(code, 1, out)
        self.assertNotIn("The adjudicator was added", out)
        self.assertIn("The adjudicator was not added; what `set` said is above. Nothing else was "
                      "changed. Again: `hermes dk set --loop widgets --adjudicator-profile arbiter`", out)
        self.assertNotIn("--if-config", out)            # theirs runs on the loop as they find it
        self.assertNotIn("The adjudicator is in place", out)

    def test_a_set_that_exits_nonzero_with_the_adjudicator_in_place_is_not_called_not_added(self):
        # Review F2: `set` writes the config and route, then installs shims; a shim that fails
        # leaves the adjudicator on and `set` nonzero. The step said "not added" and offered a
        # retry that finds it on and repairs nothing.
        self.fails = "--adjudicator-profile=arbiter"                  # and the read-back finds it there
        code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
        self.assertEqual(code, 1, out)
        self.assertIn("The adjudicator was added: the loop on acme/widgets has it, as profile arbiter. "
                      "But `set` did not finish (exit 1), and what `set` said is above, with the command "
                      "that repairs it.", out)
        self.assertIn("Then check: `hermes dk doctor --loop widgets`.", out)
        self.assertIn("Do not run `set` again for this", out)
        self.assertNotIn("was not added", out)
        self.assertNotIn("Again: `hermes dk set", out)
        self.assertNotIn("The adjudicator is in place", out)

    def test_a_failed_set_is_only_called_not_added_when_the_loop_has_no_adjudicator(self):
        # Review F2, second round: any difference in the read-back was taken as "not added",
        # so a change beside a committed adjudicator, or a loop that could not be read, still
        # got the retry that finds it on and repairs nothing.
        self.fails = "--adjudicator-profile=arbiter"
        elsewhere = "something other than its adjudicator has changed since this step showed it to you"
        for has, differs, said, unsaid in (
                ("asked", elsewhere,
                 ["The adjudicator was added: the loop on acme/widgets has it, as profile arbiter.",
                  "The loop also differs from the one you were shown: " + elsewhere + "."],
                 ["was not added", "Again: `hermes dk set"]),
                ("none", elsewhere + ", its adjudicator runs as profile none, not arbiter",
                 ["The adjudicator was not added; what `set` said is above. The loop does differ "
                  "from the one you were shown:", "Again: `hermes dk set --loop widgets --adjudicator-profile arbiter`"],
                 ["Nothing else was changed", "The adjudicator was added"]),
                ("other", "its adjudicator runs as profile judge, not arbiter",
                 ["`set` did not finish (exit 1), and the loop on acme/widgets has an adjudicator that is "
                  "not the one this step asked for: its adjudicator runs as profile judge, not arbiter.",
                  "look before doing anything else: `hermes dk status --loop widgets`."],
                 ["was not added", "The adjudicator was added", "Again: `hermes dk set"]),
                ("unknown", "it cannot be read (JSONDecodeError)",
                 ["`set` did not finish (exit 1), and the loop cannot be read back (it cannot be read "
                  "(JSONDecodeError)), so whether the adjudicator was added is not known.",
                  "Look before running anything again: `hermes dk status --loop widgets`."],
                 ["was not added", "The adjudicator was added", "Again: `hermes dk set", "Nothing else was changed"])):
            with self.subTest(has):
                self.setups.clear()
                self.has_finish, self.differs_finish = has, differs
                code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
                self.assertEqual(code, 1, out)
                for text in said:
                    self.assertIn(text, out)
                for text in (*unsaid, "The adjudicator is in place"):
                    self.assertNotIn(text, out)

    def test_a_loop_that_is_not_as_asked_after_set_is_said_and_not_called_done(self):
        self.differs_finish = "its adjudicator runs as profile other, not arbiter"
        code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
        self.assertEqual(code, 1, out)
        self.assertIn("set finished, but the loop is not the one this step asked for: its "
                      "adjudicator runs as profile other, not arbiter. Nothing more was changed; "
                      "see `hermes dk status --loop widgets`.", out)
        self.assertNotIn("The adjudicator is in place", out)

    def test_a_paused_loop_is_said_to_rule_nothing_until_it_is_armed(self):
        with mock.patch.object(start_finish.start_fix_paused, "_paused", return_value=True):
            code, out = self.start(typed=[*FIXED, "y", "arbiter", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn("The loop is paused: it reviews, fixes and rules nothing until you arm it "
                      "with `hermes dk arm --loop widgets`.", out)


if __name__ == "__main__":
    unittest.main()
