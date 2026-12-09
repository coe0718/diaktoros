"""``hermes dk start`` picking up where it stopped (#2857).

The same wizard, keyboard and stand-ins as ``test_start_command``; here the same person comes
back, so a run starts with what the one before kept (``again=True``).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import os
import pathlib
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_command as base  # noqa: E402
import test_try_command  # noqa: E402
from diaktoros.cli import start_resume  # noqa: E402

TOKEN, REPO_Q, TOKEN_Q, PR_Q = base.TOKEN, base.REPO_Q, base.TOKEN_Q, base.PR_Q
PICK, GO = "Pick up there? [Y/n]:", "Continue? [y/N]:"
KEPT = "Kept for a day so `hermes -p default dk start` can pick up here"
FRESH = ["acme/widgets", TOKEN, "7", "n"]


class Resume(base.Start):
    def setUp(self):
        super().setUp()
        start_resume.forget()
        self.file = start_resume.path()

    def asked(self):
        return [prompt for _kind, prompt in self.prompts]

    def keep(self, **change):
        """A kept file as the wizard writes it, with ``change`` made to what is in it."""
        start_resume.keep({"repo": "acme/widgets", "pr": "7"}, True)
        if change:
            kept = {**json.loads(self.file.read_text()), **change}
            self.file.write_text(json.dumps({k: v for k, v in kept.items() if v is not None}))

    def fresh(self, typed=()):
        """A run that was offered nothing: its first question is the repository. With nothing
        typed it stops there, so what is left afterwards is not a finished review's doing."""
        self.prompts.clear()
        code, out = self.start(typed=typed, again=True)
        asked = [REPO_Q, TOKEN_Q, PR_Q, GO] if typed else [REPO_Q]
        self.assertEqual((code, self.asked()), (0 if typed else 2, asked), out)
        self.assertNotIn("Last time", out)
        return out

    def test_a_file_owned_by_someone_else_is_removed_unoffered(self):
        # Review F2: the owner check had no test. The file's own stat, with only its owner
        # changed, is refused; unchanged, the same file is offered.
        real = os.fstat

        def someone_elses(fd):
            mine = real(fd)
            return os.stat_result((*mine[:4], mine.st_uid + 1, *mine[5:10]))
        self.keep()
        self.assertEqual(start_resume.load(), {"repo": "acme/widgets", "pr": "7"})
        with mock.patch.object(start_resume.os, "fstat", side_effect=someone_elses):
            self.assertIsNone(start_resume._read())
        self.assertTrue(os.path.lexists(self.file))
        with mock.patch.object(start_resume.os, "fstat", side_effect=someone_elses):
            self.fresh()
        self.assertFalse(os.path.lexists(self.file))

    def test_the_token_is_never_kept_and_ctrl_c_in_the_turn_keeps_the_rest(self):
        self.turn.agent = mock.Mock(side_effect=KeyboardInterrupt)
        code, out = self.start(typed=["acme/widgets", TOKEN, "7"], env={})
        self.assertEqual(code, 130)
        self.assertTrue(out.endswith(
            "   " + KEPT + ": the repository, the pull request's number and a profile's name. "
            "Not the token.\n\nStopped. Nothing was posted to GitHub, and nothing was installed "
            "by this command.\n"), out)
        self.assertEqual(set(json.loads(self.file.read_text())), start_resume.KEYS)
        for found in self.file.parent.iterdir():
            self.assertNotIn(TOKEN.encode(), found.read_bytes() if found.is_file() else b"")

    def test_a_review_that_was_printed_leaves_nothing_kept(self):
        before = test_try_command.tree(self.c.home)
        self.keep()
        code, out = self.start(typed=["", TOKEN, "n"], again=True)
        self.assertEqual((code, self.asked()), (0, [PICK, TOKEN_Q, GO]), out)
        self.assertEqual(test_try_command.tree(self.c.home), before)

    def test_saying_no_forgets_it_and_asks_everything(self):
        self.keep()
        code, out = self.start(typed=["n", *FRESH], again=True)
        self.assertEqual((code, self.asked()), (0, [PICK, REPO_Q, TOKEN_Q, PR_Q, GO]), out)
        self.assertIn("   Forgotten. Starting over.\n", out)
        self.assertLess(out.index("this host can run a sandboxed turn"), out.index("Last time"))
        self.keep()                          # forgotten at the answer, not by the review
        code, out = self.start(typed=["no"], again=True)
        self.assertEqual((code, self.asked()[-2:]), (2, [PICK, REPO_Q]), out)
        self.assertFalse(os.path.lexists(self.file))
        self.assertNotIn(KEPT, out)

    def test_the_end_of_input_at_the_offer_takes_nothing_and_forgets_nothing(self):
        self.keep()
        kept = self.file.read_bytes()
        code, out = self.start(typed=[], again=True)
        self.assertEqual((code, self.asked()), (2, [PICK, REPO_Q]), out)
        self.assertEqual(self.file.read_bytes(), kept)

    def test_a_day_old_or_one_dated_ahead_is_removed_unoffered(self):
        now = int(time.time())
        # Round 2, F3: an integer too large for a float raised OverflowError out of every run.
        for at in (now - start_resume.DAY, now + 60, str(now), None, 10 ** 400, -10 ** 400):
            self.keep(at=at)
            self.fresh()
            self.assertFalse(os.path.lexists(self.file), at)
        self.keep(at=now - start_resume.DAY + 60)
        self.assertEqual(self.start(typed=["", TOKEN, "n"], again=True)[0], 0)
        self.assertEqual(self.asked()[-3:], [PICK, TOKEN_Q, GO])

    def test_a_file_that_is_not_exactly_what_is_written_is_removed_unoffered(self):
        for change in ({"extra": 1}, {"version": 2}, {"step": "loop"}, {"repo": "../etc"},
                       {"repo": "acme/widgets --yes"}, {"repo": ["acme/widgets"]}, {"pr": "0"},
                       {"pr": 7}, {"pr": "7 "}, {"reviewer_profile": "-p"},
                       {"reviewer_profile": None}, {"reviewer_profile": "Rev\x1b[2J"},
                       {"reviewer_profile": "../x"}, {"reviewer_profile": "x" * 256}):
            self.keep(**change)
            self.fresh()
            self.assertFalse(os.path.lexists(self.file), change)
        for body in (b"[]", b"{", b"\xff", b'"' + b"a" * start_resume.BYTES + b'"',
                     b"[" * 100000):
            self.file.write_bytes(body)
            self.fresh()
            self.assertFalse(os.path.lexists(self.file), body[:9])

    def test_a_link_or_a_directory_in_its_place_is_never_read_or_written_through(self):
        self.keep()
        real = self.turn.root / "someone-elses.json"
        real.write_bytes(self.file.read_bytes())
        self.file.unlink()
        self.file.symlink_to(real)
        kept = real.read_bytes()
        self.fresh()
        self.assertEqual(real.read_bytes(), kept)
        self.assertFalse(os.path.lexists(self.file))
        # A directory there cannot be replaced: the wizard goes on, and keeps nothing.
        self.file.mkdir()
        self.addCleanup(lambda: self.file.is_dir() and self.file.rmdir())
        self.fresh(FRESH)
        self.assertEqual(list(self.file.iterdir()), [])

    def test_only_a_run_at_the_keyboard_with_no_target_flag_offers_or_changes_it(self):
        self.keep(pr="8")
        kept = self.file.read_bytes()
        env = {"GH_TOKEN": TOKEN}
        target = ("--repo", "acme/widgets", "--pr", "7")
        code, out = self.start(*target, "--yes", env=env, again=True)
        self.assertEqual((code, self.asked()), (0, []), out)
        self.terminal = False
        self.assertEqual(self.start(*target, env=env, again=True)[0], 0)
        code, stopped = self.start("--repo", "acme/widgets", env=env, again=True)
        self.assertEqual((code, self.asked(), self.file.read_bytes()), (2, [], kept))
        self.assertNotIn(KEPT, out + stopped)
        # At the keyboard a flag is a new target: nothing is offered, and it replaces the old.
        self.terminal = True
        self.turn.agent = mock.Mock(side_effect=KeyboardInterrupt)
        code, out = self.start("--repo", "acme/widgets", typed=[TOKEN, "7"], env={}, again=True)
        self.assertEqual((code, self.asked()), (130, [TOKEN_Q, PR_Q]), out)
        self.assertEqual(json.loads(self.file.read_text())["pr"], "7")

    def test_a_kept_pull_request_that_can_no_longer_be_read_is_asked_for_again(self):
        self.keep(pr="8")                    # closed since: GitHub shows the fixture only #7
        code, out = self.start(typed=["", TOKEN, "7", "n"], again=True)
        self.assertEqual((code, self.asked()), (0, [PICK, TOKEN_Q, PR_Q, GO]), out)
        self.assertIn("   That is the pull request kept from last time, so it is asked for "
                      "again.\n   Open pull requests in acme/widgets", out)
        self.assertIn("acme/widgets#7. Nothing is posted", out)

    def test_a_token_that_cannot_read_the_repository_ends_it_and_keeps_what_was_kept(self):
        self.keep(pr="8")
        kept = self.file.read_bytes()
        self.open, self.status = None, 401
        code, out = self.start(typed=["", TOKEN, "7"], again=True)
        self.assertEqual((code, self.asked(), self.left), (2, [PICK, TOKEN_Q], ["7"]), out)
        self.assertIn("GitHub did not accept this token", out)
        self.assertEqual(self.file.read_bytes(), kept)

    def test_the_notice_names_the_profile_it_is_kept_under(self):           # #2975
        launch = pathlib.Path(os.environ["HERMES_HOME"]) / "profiles" / "vex"
        for env, name in (({}, "default"), ({"HERMES_HOME": str(launch)}, "vex")):
            with self.subTest(name=name), mock.patch.dict(os.environ, env), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                start_resume.keep({"repo": "acme/widgets", "pr": "7"}, True)
                start_resume.note()
                start_resume.forget()
            self.assertIn(f"Kept for a day so `hermes -p {name} dk start` can pick up", out.getvalue())


for _name in dir(base.Start):          # the wizard's own tests are run by their own module
    if _name.startswith("test_"):
        setattr(Resume, _name, None)

if __name__ == "__main__":
    unittest.main()
