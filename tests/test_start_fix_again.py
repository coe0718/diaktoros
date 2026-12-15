"""What a later run is told to run to give a loop its fixer, when the wizard would not (#3116,
#3123).

``hermes dk start`` offers the fix step on a later run only for the one loop it finds for the
repository (``start_fix_later.reviewing``). With two loops for it, sending someone back to the
wizard only repeats the review, so they are given ``setup --add-fixer`` instead: in the notice
for a loop that is there (#3123), and after a no to Hermes's profile commands (#3116).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import pathlib
import unittest
from unittest import mock

from diaktoros import config
from diaktoros.cli import start_fix, start_fix_later, start_loop, start_profile, try_command

REPO = "acme/widgets"
BY_HAND = f"`hermes dk setup --add-fixer --repo {REPO} --id a` with its --fixer"


class Loops(unittest.TestCase):
    def loops(self, *ids):
        """This host's loops for ``REPO``: ``ids``, each a fixerless loop on the sweep."""
        loop = {"id": ids[0], "repo": REPO, "ingress": "sweep", "fixers": [],
                "seats": {"reviewer": {"login": "vex-bot"}}}
        for patch in (mock.patch.object(config, "loop_ids_for_repo", return_value=list(ids)),
                      mock.patch.object(config, "load_id", return_value=loop),
                      mock.patch.object(start_fix_later.as_seen, "read", return_value=b"{}")):
            self.enterContext(patch)


class Notice(Loops):
    def test_with_two_loops_it_names_the_command_not_the_wizard(self):
        self.loops("a", "b")
        said = start_loop.existing(REPO, try_command.redactor())
        self.assertNotIn("`hermes dk start` offers that", said)          # #3123
        self.assertIn(f"It only reviews; to give it a fixer, run {BY_HAND}", said)

    def test_with_the_one_loop_it_still_names_the_wizard(self):
        self.loops("a")
        said = start_loop.existing(REPO, try_command.redactor())
        self.assertIn("It only reviews; to give it a fixer, `hermes dk start` offers that once it "
                      f"has asked for the repository, or by hand: `hermes dk setup --add-fixer "
                      f"--repo {REPO} --id a`.", said)


class Profile(Loops):
    def said_no(self, again, answer=lambda _: "n") -> str:
        out = io.StringIO()
        with mock.patch.object(start_profile.config, "profile_exists", return_value=True), \
                mock.patch.object(start_profile, "_named_launch", return_value=""), \
                mock.patch.object(start_profile.cli_common, "_hermes_bin", return_value="hermes"), \
                mock.patch("builtins.input", side_effect=answer), contextlib.redirect_stdout(out):
            self.assertFalse(start_profile.set_up("fixer", again))
        return out.getvalue()

    def test_a_no_is_told_what_to_run_once_the_profile_is_ready(self):
        self.loops("a", "b")
        said = self.said_no(start_loop.fixer_again(REPO, "a", REPO))
        self.assertNotIn("dk start` again", said)                          # #3116
        self.assertIn(f"By hand: hermes -p fixer model; then run {BY_HAND}", said)

    def test_a_no_with_the_one_loop_is_still_told_to_run_the_wizard_again(self):
        self.loops("a")
        said = self.said_no(start_loop.fixer_again(REPO, "a", REPO))
        self.assertIn("Then run `hermes -p default dk start` again. By hand: hermes -p fixer "
                      "model", said)

    def test_a_loop_that_replaced_this_one_is_not_offered_in_its_place(self):
        self.loops("b")                                                     # #3134 review, F1
        self.assertIn(BY_HAND, start_loop.fixer_again(REPO, "a", REPO))

    def test_a_loop_replaced_while_the_question_is_open_is_not_offered(self):
        self.loops("a")                                                     # #3134 review, F1

        def replaced(_):
            self.loops("b")
            return "n"
        said = self.said_no(lambda: start_loop.fixer_again(REPO, "a", REPO), replaced)
        self.assertIn(f"By hand: hermes -p fixer model; then run {BY_HAND}", said)

    def test_a_profile_removed_during_its_setup_is_not_ready(self):
        with mock.patch.object(start_fix.config, "profile_exists", side_effect=[True, False]), \
                mock.patch.object(start_fix, "_has_model", side_effect=[False, True]), \
                mock.patch.object(start_fix.start_profile, "set_up", return_value=True):
            self.assertFalse(start_fix._ready("fixer", None, ""))           # #3134 review, F2

    def test_the_fix_step_hands_its_profile_question_what_to_run_instead(self):
        self.loops("a", "b")
        asked = []
        with mock.patch.object(start_fix, "_fixer", return_value=(pathlib.Path("t"), "fix-bot")), \
                mock.patch.object(start_fix, "_profile",
                                  side_effect=lambda *a: asked.append(a[-1]) or ""), \
                contextlib.redirect_stdout(io.StringIO()):
            code = start_fix.step(argparse.Namespace(), REPO,
                                  {"reader": "r", "reviewer": "v", "profile": "p", "loop": "a",
                                   "seen": b"{}"}, "ada", pathlib.Path("."),
                                  try_command.redactor())
        self.assertEqual((code, len(asked)), (2, 1))
        self.assertIn(BY_HAND, asked[0]())                 # read when printed (review, F1)


if __name__ == "__main__":
    unittest.main()
