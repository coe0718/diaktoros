"""``hermes dk start`` picking up a reviewer profile where it stopped (#2857).

``test_start_resume``'s wizard and helpers; these are the runs where a profile was named, at
the question or as a flag, and the person comes back.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import stat
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_command as base  # noqa: E402
import test_start_resume as resume  # noqa: E402
from diaktoros.cli import start_resume  # noqa: E402

TOKEN, TOKEN_Q, PICK, GO, KEPT = base.TOKEN, base.TOKEN_Q, resume.PICK, resume.GO, resume.KEPT
RUN = "Run that now? [Y/n]:"


class Profiles(resume.Resume):
    def test_stopped_for_a_profile_it_comes_back_asking_only_for_the_token(self):
        self.hermes()
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "n"], env=self.env)
        self.assertEqual(code, 2, out)
        self.assertIn(KEPT, out)
        self.assertEqual(json.loads(self.file.read_text()), {
            "version": 1, "step": "try", "repo": "acme/widgets", "pr": "7",
            "reviewer_profile": "rev", "at": mock.ANY})
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        (self.turn.root / "modelled-rev").touch()      # the person gave it a model, in Hermes
        self.prompts.clear()
        code, out = self.start(typed=["", TOKEN, "y"], env=self.env, again=True)
        self.assertEqual((code, self.asked()), (0, [PICK, TOKEN_Q, GO]), out)
        self.assertIn("Last time this stopped before a review of acme/widgets#7, with reviewer "
                      "profile rev. The token was not kept and is asked for again.", out)
        self.assertIn("== the review it would post: REQUEST_CHANGES ==", out)
        self.assertEqual(self.setups, [("setup", "--repo", "acme/widgets",
                                        "--reviewer-profile", "rev")])
        self.assertFalse(os.path.lexists(self.file))
        self.assertNotIn(KEPT, out)

    def test_a_kept_profile_that_still_cannot_review_is_offered_to_hermes_again(self):
        log = self.hermes()
        self.start(typed=["acme/widgets", TOKEN, "7", "rev", "n"], env=self.env)
        self.prompts.clear()
        code, out = self.start(typed=["", TOKEN, "", "n"], env=self.env, again=True)
        self.assertEqual((code, self.asked()), (0, [PICK, TOKEN_Q, RUN, GO]), out)
        self.assertEqual(self.ran(log), ["-p default profile create rev", "-p rev model"])
        # The launch profile is not tried first: the person named another, and that is kept.
        self.assertNotIn(("profile", "default", "reviewer"), self.c.asked[-3:])

    def test_a_profile_named_by_flag_is_kept_and_is_the_one_that_reviews_on_coming_back(self):
        # Review F1 on #2957: the flag's profile was not kept, so the resumed turn was spent
        # on the launch profile's model.
        self.turn.agent = mock.Mock(side_effect=KeyboardInterrupt)
        code, out = self.start("--reviewer-profile", "vex", typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual(code, 130, out)
        self.assertEqual(json.loads(self.file.read_text())["reviewer_profile"], "vex")
        self.c.asked.clear()
        code, out = self.start(typed=["", TOKEN], again=True)
        self.assertEqual((code, self.asked()[-2:]), (130, [PICK, TOKEN_Q]), out)
        self.assertIn("with reviewer profile vex.", out)
        self.assertEqual([a for a in self.c.asked if a[0] == "profile"],
                         [("profile", "vex", "reviewer")])
        # Round 4: and it is in the first thing kept. Ctrl-C right after that first write
        # left a file with no profile, which picked up with the launch profile.
        start_resume.forget()
        real = start_resume.keep

        def keep_then_stop(answers, interactive):
            real(answers, interactive)
            raise KeyboardInterrupt
        with mock.patch.object(start_resume, "keep", side_effect=keep_then_stop) as kept:
            code, out = self.start("--reviewer-profile", "vex",
                                   typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual((code, kept.call_count), (130, 1), out)
        self.assertEqual(json.loads(self.file.read_text())["reviewer_profile"], "vex")
        self.c.asked.clear()
        self.assertEqual(self.start(typed=["", TOKEN], again=True)[0], 130)
        self.assertEqual([a for a in self.c.asked if a[0] == "profile"],
                         [("profile", "vex", "reviewer")])
        # Round 2: it is kept before it is resolved, since that can be interrupted too.
        start_resume.forget()
        self.c.resolve = mock.Mock(side_effect=KeyboardInterrupt)
        code, out = self.start("--reviewer-profile", "vex", typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual((code, self.c.resolve.call_count), (130, 1), out)
        self.assertEqual(json.loads(self.file.read_text())["reviewer_profile"], "vex")
        del self.c.resolve
        # One with no model stops the run, and is still the one kept to come back to.
        start_resume.forget()
        self.c.profile_error = "profile vex has no model configured"
        code, out = self.start("--reviewer-profile", "vex", typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual(code, 2, out)
        self.assertEqual(json.loads(self.file.read_text())["reviewer_profile"], "vex")

    def test_a_name_only_an_existing_profile_can_have_is_kept_and_never_given_to_hermes(self):
        # Round 2, F1: ``Vex.prod`` is a profile Diaktoros accepts and Hermes would not make.
        # Kept only as a name Hermes takes, it was dropped, and the launch profile reviewed.
        self.turn.agent = mock.Mock(side_effect=KeyboardInterrupt)
        code, out = self.start("--reviewer-profile", "Vex.prod",
                               typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual(code, 130, out)
        self.assertEqual(json.loads(self.file.read_text())["reviewer_profile"], "Vex.prod")
        self.c.asked.clear()
        self.assertEqual(self.start(typed=["", TOKEN], again=True)[0], 130)
        self.assertEqual([a for a in self.c.asked if a[0] == "profile"],
                         [("profile", "Vex.prod", "reviewer")])
        # With no model it is still not a name to create: nothing is offered or run.
        log = self.hermes()
        self.prompts.clear()
        code, out = self.start(typed=["", TOKEN], env=self.env, again=True)
        self.assertEqual((code, self.asked(), self.ran(log)),
                         (2, [PICK, TOKEN_Q, base.PROFILE_Q], []), out)
        self.assertIn("A profile's name is lowercase letters, digits, - and _", out)

    def test_a_name_no_profile_can_have_keeps_nothing_so_the_launch_profile_is_not_picked(self):
        # Round 3: kept without its profile, the file read as "none was named".
        for name in ("../x", "a/b", ".hidden", "-p", "x" * 256, "a b"):
            self.keep()
            start_resume.keep({"repo": "acme/widgets", "pr": "7", "reviewer_profile": name}, True)
            self.assertFalse(os.path.lexists(self.file), name)
        self.turn.agent = mock.Mock(side_effect=KeyboardInterrupt)
        self.c.profile_error = "profile a/b not found"
        code, out = self.start("--reviewer-profile", "a/b", typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual((code, os.path.lexists(self.file)), (2, False), out)
        self.assertNotIn(KEPT, out)

    def test_a_profile_name_as_long_as_a_directorys_can_be_is_kept_and_reviews(self):
        # Round 3, F1: a 200-character cap dropped an existing 201-character profile.
        self.turn.agent = mock.Mock(side_effect=KeyboardInterrupt)
        for name in ("p" * 201, "p" * 255):
            start_resume.forget()
            code, out = self.start("--reviewer-profile", name, typed=["acme/widgets", TOKEN, "7"])
            self.assertEqual(code, 130, out)
            self.assertEqual(json.loads(self.file.read_text())["reviewer_profile"], name)
            self.assertLessEqual(self.file.stat().st_size, start_resume.BYTES)
            self.c.asked.clear()
            self.assertEqual(self.start(typed=["", TOKEN], again=True)[0], 130)
            self.assertEqual([a for a in self.c.asked if a[0] == "profile"],
                             [("profile", name, "reviewer")])


for _name in dir(resume.Resume):       # each module runs its own tests
    if _name.startswith("test_") and _name not in vars(Profiles):
        setattr(Profiles, _name, None)

if __name__ == "__main__":
    unittest.main()
