"""The wizard's "review" step: a loop that only reviews, installed by `setup` (#2965).

On ``test_start_command``'s fixture: the real ``try`` turn, a keyboard that is a list, and
GitHub's answers stood in for, including whose token each is. ``setup`` is recorded, not run:
what this proves is what the step asks, what it hands ``setup``, and when a token becomes a file.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import shutil
import stat
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_command as base  # noqa: E402
from diaktoros import config, try_target  # noqa: E402
from diaktoros.cli import start_review  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402

TOKEN = base.TOKEN
REV = "ghp_the_reviewers_token_0000000000000000"
GO, INSTALL = "Continue? [y/N]:", "Install it? [y/N]:"
REV_Q = "GitHub token of a second account, the one that posts the reviews (not shown):"
WHOSE_Q = "GitHub login whose pull requests it reviews [mona]:"
TO_TRY, ARM = ["acme/widgets", TOKEN, "7"], ("arm", "--loop=widgets", "--held-as=run-1")


class Review(base.Start):
    def setUp(self):
        super().setUp()
        self.accounts[REV] = "vex-bot"
        self.keys = config.home() / "keys"
        shutil.rmtree(self.keys, True)
        for path in (config.home(), *config.home().parents):   # whatever this machine's umask:
            info = path.stat()                                 # a home nobody else can write
            if info.st_uid == os.getuid() and info.st_mode & 0o022 and not info.st_mode & 0o1000:
                path.chmod(info.st_mode & 0o7755)
        self.addCleanup(shutil.rmtree, self.keys, True)
        # ``setup`` is recorded here, not run, so no loop is there to read back: what the step
        # makes of the loop ``setup`` left is ``test_start_review_setup``'s, on the real one.
        self.differs = ""
        read_back = mock.patch.object(start_review.start_loop, "not_as_asked",
                                      side_effect=lambda *_a: self.differs)
        read_back.start()
        self.addCleanup(read_back.stop)
        # ... and no loop to be held: paused as `setup` leaves it, started once `arm` has run.
        self.enterContext(mock.patch.object(start_review.start_loop, "held", side_effect=(
            lambda _repo: ARM not in self.setups or self.arm_fails)))
        self.enterContext(mock.patch.object(start_review.start_loop, "unstarted", (
            lambda repo, under: f"UNSTARTED {repo} {under}")))
        self.enterContext(mock.patch.object(        # the id its install is held under (#3024)
            start_review.secrets, "token_hex", return_value="run-1"))
        self.arm_fails = False

    def verbs(self, *args, **kwargs) -> list:
        """What a finished step ran: `setup` with its answers, then `arm` for that loop."""
        installed = self.argv(*args, **kwargs)
        return [installed, ARM]

    def asked(self) -> list[str]:
        return [prompt for _kind, prompt in self.prompts]

    def argv(self, reviewer_file=None, reader_file=None, author="mona", profile="default",
             port=8644) -> tuple:
        return ("setup", "--yes", "--new", "--held-as=run-1", "--no-fixer", "--ingress=sweep", "--repo=acme/widgets",
                "--reviewer=vex-bot", f"--reviewer-token={reviewer_file or self.keys / 'vex-bot-pat'}",
                "--read-token=mona", f"--read-token-file={reader_file or self.keys / 'mona-pat'}",
                f"--review-only={author}", f"--host=http://127.0.0.1:{port}",
                f"--reviewer-profile={profile}")

    def saved(self) -> dict:
        return {path.name: path.read_text() for path in sorted(self.keys.glob("*"))} \
            if self.keys.exists() else {}


class Installs(Review):
    def test_one_new_token_and_two_yeses_install_a_loop_that_only_reviews(self):
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.asked()[3:], [GO, REV_Q, WHOSE_Q, INSTALL, GO])   # GO: the fixer
        self.assertEqual(self.prompts[4][0], "hidden")            # the token is never echoed
        self.assertEqual(self.setups, self.verbs())
        self.assertEqual(self.saved(), {"mona-pat": TOKEN + "\n", "vex-bot-pat": REV + "\n"})
        for path in self.keys.glob("*"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertEqual(stat.S_IMODE(self.keys.stat().st_mode), 0o700)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn(REV, out)
        self.assertNotIn(REV, " ".join(self.setups[0]))            # a path, never the token
        self.assertIn("The first token is mona's: the loop reads GitHub as that account.", out)
        self.assertIn("reviews mona's pull requests as vex-bot", out)
        self.assertIn("The loop is installed.", out)
        self.assertIn('The next step is "Add a fixer"', out)      # tests/test_start_fix.py

    def test_where_each_token_goes_is_said_before_the_person_is_asked(self):
        seen = {}

        def at_the_question():
            seen["files"] = self.saved()
            return "y"
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", at_the_question])
        self.assertEqual((code, seen["files"]), (0, {}), out)      # nothing saved before the yes
        self.assertIn(f"saved, mode 0600: mona's to {self.keys / 'mona-pat'}; vex-bot's to "
                      f"{self.keys / 'vex-bot-pat'}.", out)

    def test_another_author_and_a_named_profile_go_to_setup(self):
        code, out = self.start("--reviewer-profile", "vex", typed=[*TO_TRY, "y", REV, "octo", "y"])
        self.assertEqual((code, self.setups), (0, self.verbs(author="octo", profile="vex")), out)
        self.setups.clear()
        code, out = self.start("--review-only", "octo-2", typed=[*TO_TRY, "y", REV, "y"])
        self.assertEqual((code, self.setups), (0, self.verbs(author="octo-2")), out)
        self.assertNotIn(WHOSE_Q, self.asked()[-3:])

    def test_tokens_given_as_files_are_used_where_they_are_and_nothing_is_saved(self):
        mine, theirs = self.c.home / "mine.pat", self.c.home / "theirs.pat"
        for path, value in ((mine, TOKEN), (theirs, REV)):
            path.write_text(value)
            path.chmod(0o600)
            self.addCleanup(path.unlink, missing_ok=True)
        code, out = self.start("--token-file", str(mine), "--reviewer-token", str(theirs),
                               typed=["acme/widgets", "7", "y", "", "y"], env={})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.setups, self.verbs(theirs.resolve(), mine.resolve()))
        self.assertFalse(self.keys.exists())
        self.assertNotIn("saved, mode 0600", out)
        self.assertNotIn(REV_Q, self.asked())

    def test_the_gateways_own_port_is_the_address(self):
        with mock.patch.object(start_review.failures, "gateway_webhook_setting",
                               return_value=(9001, "config.yaml")) as read:
            code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups), (0, self.verbs(port=9001)), out)
        read.assert_called_once_with("port", 8644)

    def test_a_loop_that_cannot_be_started_is_said_to_be_held_not_installed_and_live(self):
        self.arm_fails = True
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups), (1, self.verbs()), out)
        self.assertIn("\nUNSTARTED acme/widgets run-1\n", out)    # start_loop's, as it reads
        self.assertNotIn("Open a pull request", out)

    def test_setups_exit_status_is_the_wizards_and_the_way_back_is_said(self):
        self.setup_status = 3
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual(code, 3, out)
        self.assertIn("picks up from the token files: `hermes dk setup "
                      + " ".join(self.argv()[4:]) + "`", out)
        self.assertNotIn("The loop is installed", out)
        self.assertEqual(sorted(self.saved()), ["mona-pat", "vex-bot-pat"])
        self.assertNotIn(REV, out)


class Stops(Review):
    def nothing(self, code, out, want=0):
        self.assertEqual((code, self.setups, self.saved()), (want, [], {}), out)

    def test_no_at_the_last_question_installs_nothing_and_saves_no_token(self):
        for no in ("n", "", "nope"):
            code, out = self.start(typed=[*TO_TRY, "y", REV, "", no])
            self.nothing(code, out)
            self.assertIn(base.STOPPING, out)

    def test_the_end_of_input_or_ctrl_c_anywhere_before_the_yes_leaves_no_file(self):
        # No token: it could not start. A token and then nothing: the author is the reader, and
        # no answer to "Install it?" is a no.
        for typed, want in (([*TO_TRY, "y"], 2), ([*TO_TRY, "y", REV], 0),
                            ([*TO_TRY, "y", KeyboardInterrupt], 130),
                            ([*TO_TRY, "y", REV, KeyboardInterrupt], 130),
                            ([*TO_TRY, "y", REV, "", KeyboardInterrupt], 130)):
            with self.subTest(typed=len(typed), want=want):
                code, out = self.start(typed=typed)
                self.nothing(code, out, want)
        self.assertFalse(self.keys.exists())

    def test_the_readers_own_token_is_not_a_reviewer_and_is_asked_again_three_times(self):
        code, out = self.start(typed=[*TO_TRY, "y", TOKEN, TOKEN, TOKEN, "y"])
        self.nothing(code, out, 2)
        self.assertEqual(self.asked().count(REV_Q), 3)
        self.assertEqual(out.count("that is mona's token again, the account the loop reads as"), 3)
        self.assertEqual(self.left, ["y"])
        code, out = self.start(typed=[*TO_TRY, "y", TOKEN, REV, "", "y"])   # a typo, then right
        self.assertEqual((code, self.setups), (0, self.verbs()), out)

    def test_a_token_github_does_not_know_or_that_cannot_read_the_pull_request(self):
        code, out = self.start(typed=[*TO_TRY, "y", "not-a-token", "also-not", "nor-this"])
        self.nothing(code, out, 2)
        self.assertEqual(out.count("that token can't read acme/widgets#7:"), 3)
        self.assertNotIn("not-a-token", out)

    def test_a_reviewer_file_that_is_no_reviewer_is_not_asked_again(self):
        mine = self.c.home / "same.pat"
        mine.write_text(TOKEN)
        self.addCleanup(mine.unlink, missing_ok=True)
        code, out = self.start("--reviewer-token", str(mine), typed=[*TO_TRY, "y", REV])
        self.nothing(code, out, 2)
        self.assertNotIn(REV_Q, self.asked())
        self.assertEqual(self.left, [REV])
        self.assertEqual(out.count("that is mona's token again"), 1)     # said once, not thrice

    def test_a_second_account_that_cannot_read_the_pull_request_is_no_reviewer(self):
        """A real account, and not the reader's, that the repository does not let in."""
        self.accounts["ghp_outsider"] = "outsider"
        inside = self.turn.s.answer

        def answer(loop, path, login, limit, accept):
            held = pathlib.Path(loop["tokens"][login]).read_text().strip()
            if held == "ghp_outsider" and path.endswith("/pulls/7"):
                self.denied(path)
            return inside(loop, path, login, limit, accept)
        self.turn.s.answer = answer
        code, out = self.start(typed=[*TO_TRY, "y", "ghp_outsider", REV, "", "y"])
        self.assertEqual((code, self.setups), (0, self.verbs()), out)
        self.assertEqual(out.count("that token can't read acme/widgets#7:"), 1)
        self.assertIn("Add its account to the repository (a review needs write access)", out)
        self.assertEqual(sorted(self.saved()), ["mona-pat", "vex-bot-pat"])

    def test_a_login_that_is_not_one_is_refused_before_anything_is_saved(self):
        code, out = self.start(typed=[*TO_TRY, "y", REV, "acme/widgets", "y"])
        self.nothing(code, out, 2)
        self.assertIn("--review-only: a GitHub login is", out)

    def test_a_port_that_cannot_be_told_stops_it_with_what_to_add(self):
        with mock.patch.object(start_review.failures, "gateway_webhook_setting",
                               return_value=(None, "config.yaml does not parse")):
            code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.nothing(code, out, 2)
        self.assertIn("(config.yaml does not parse)", out)
        self.assertIn("--host http://127.0.0.1:PORT", out)


class WhoseToken(unittest.TestCase):
    def test_only_a_well_formed_login_is_a_login(self):
        for answer, login in (({"login": "mona"}, "mona"), ({"login": "app[bot]"}, "app[bot]")):
            with mock.patch.object(try_target.trusted_fetch, "_json", return_value=answer):
                self.assertEqual(try_target.login("/k/t", "acme/widgets"), login)
        for answer in ({}, [], {"login": 7}, {"login": "a/b"}, {"login": ""}, None):
            with mock.patch.object(try_target.trusted_fetch, "_json", return_value=answer), \
                    self.assertRaises(FetchDenied):
                try_target.login("/k/t", "acme/widgets")


for _name in dir(base.Start):                              # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(Review, _name, None)

if __name__ == "__main__":
    unittest.main()
