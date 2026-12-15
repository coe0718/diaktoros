"""The wizard's "fix" step on a later run: a loop already here that only reviews (#3107).

On the real ``setup`` (``test_start_review_setup``'s fixture): the loop is installed by the
review step in one run, or by hand, and gets its fixer in another, from
``start_fix_later.offer``. Where the wizard asks it, and that no review turn is spent first,
is tests/test_start_fix_later_wizard.py.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_start_review_setup as installed  # noqa: E402
from diaktoros import app_ingress, config, try_target  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.cli import checks as cli_checks  # noqa: E402
from diaktoros.cli import start_command, start_fix, start_fix_later, try_command  # noqa: E402

t = installed.t
PROFILE, ASK = "fixer-profile", "Add a fixer to it? [y/N]:"


class Later(installed.Step):
    def setUp(self):
        super().setUp()
        self.fixer = t.SEAT_PATS[1].read_text().strip()
        self.whose[self.fixer] = t.FIXER
        self.enterContext(mock.patch.object(start_fix, "_has_model", return_value=True))
        self.push = {t.FIXER: True}                 # what GitHub says of each account (#3113)

    def reviewing(self, lid: str = "widgets"):
        """An earlier run: the review step installed its loop, and the person stopped."""
        code, out = self.step(["y", self.reviewer, "", "y"])
        self.assertEqual(code, 0, out)
        self.prompts.clear(), self.ran.clear()
        return config.config_dir() / f"{lid}.json"

    def later(self, typed, interactive=True):
        """``start_fix_later.offer`` for ``t.REPO`` with ``typed`` at the keyboard."""
        keys = list(typed)

        def read(prompt=""):
            self.prompts.append(prompt.strip())
            if not keys:
                raise EOFError
            key = keys.pop(0)
            return key() if callable(key) else key
        scratch, out = self.root / "scratch-later", io.StringIO()
        scratch.mkdir(exist_ok=True)
        with mock.patch.object(cli_checks, "cmd_doctor", self.recorder("doctor")), \
                mock.patch.object(cli_checks, "cmd_selftest", self.recorder("selftest")), \
                mock.patch("builtins.input", side_effect=read), \
                mock.patch.object(start_command.getpass, "getpass", side_effect=read), \
                mock.patch.object(try_target, "login", side_effect=lambda file, _repo: self.whose[
                    pathlib.Path(file).read_text().strip()]), \
                mock.patch.object(try_target, "can_push", side_effect=lambda file, _repo: self.push[
                    self.whose[pathlib.Path(file).read_text().strip()]]), \
                contextlib.redirect_stdout(out):
            t.parser_for(None)
            code = start_fix_later.offer(argparse.Namespace(), t.REPO, scratch,
                                         try_command.redactor(), interactive)
        self.left = keys
        return code, out.getvalue()

    def test_the_loop_an_earlier_run_installed_gets_its_fixer(self):
        self.reviewing()
        code, out = self.later(["y", self.fixer, PROFILE, "y", ""])
        self.assertEqual((code, self.left), (0, []), out)
        self.assertEqual(self.prompts[0], ASK)
        loop = config.load_id("widgets")
        self.assertEqual((config.loop_seats(loop), loop["fixers"], loop["seats"]["fixer"]["profile"]),
                         (("reviewer", "fixer"), [t.FIXER], PROFILE))
        self.assertFalse(config.unattended_fixer_push_enabled(loop))
        self.assertEqual(self.ran, ["doctor", "selftest"])
        self.assertIn(f"This host already has a loop for {t.REPO} ([widgets]) that only reviews. "
                      f"It reads GitHub as {t.READ_LOGIN}, reviews as {t.REVIEWER} the pull "
                      f"requests of {t.READ_LOGIN}, and is live.", out)
        self.assertIn(f"{t.READ_LOGIN}'s stay review-only", out)
        self.assertLess(out.index("This host already has a loop"), out.index("Step 3."))
        self.assertNotIn(self.fixer, out)

    def test_a_loop_installed_by_hand_under_its_own_id_gets_one_too(self):
        rc, out = self.setup_cli(
            "--yes", "--no-fixer", "--ingress", "sweep", "--repo", t.REPO, "--id", "by-hand",
            "--host", t.HOST, "--reviewer", t.REVIEWER, "--reviewer-profile", "reviewer-profile",
            "--reviewer-token", str(t.SEAT_PATS[0]), "--read-token", t.READ_LOGIN,
            "--read-token-file", str(t.READ_PAT), "--review-only", "octo", "--review-only", "ada",
            *[f"--{key}={value}" for key, value in self.paths.items()])
        self.assertEqual(rc, 0, out)
        self.ran.clear()
        code, out = self.later(["y", self.fixer, PROFILE, "y", ""])
        self.assertEqual(code, 0, out)
        self.assertIn(f"([by-hand]) that only reviews. It reads GitHub as {t.READ_LOGIN}, reviews "
                      f"as {t.REVIEWER} the pull requests of ada and octo, and is paused.", out)
        self.assertIn("ada and octo's stay review-only", out)
        loop = config.load_id("by-hand")
        self.assertEqual((loop["fixers"], sorted(loop["review_only"])), ([t.FIXER], ["ada", "octo"]))
        self.assertFalse((config.config_dir() / "widgets.json").exists())

    def test_yes_to_pushes_turns_them_on_and_a_paused_loop_is_said_to_be(self):
        self.reviewing()
        app_ingress.set_paused(state_mod.state_for(config.load_id("widgets")), True)
        code, out = self.later(["y", self.fixer, PROFILE, "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn("and is paused.", out)
        self.assertTrue(config.unattended_fixer_push_enabled(config.load_id("widgets")))
        # #3124: no review is promised while the loop stays paused; it is told how to arm it.
        self.assertNotIn("the loop reviews it", out)
        self.assertIn("Fixer pushes are on. The loop is paused: it reviews and fixes nothing "
                      "until you arm it with `hermes dk arm --loop widgets`.", out)

    def flagged(self, paused):
        """The loop an earlier run installed, its pause flag set (``None``: unreadable)."""
        self.reviewing()
        st = state_mod.state_for(config.load_id("widgets"))
        if paused is None:
            app_ingress.set_paused(st, True)
            (st.dir / app_ingress.FILE).write_text("{not json")
        else:
            app_ingress.set_paused(st, paused)

    def test_no_to_pushes_on_a_paused_loop_says_it_reviews_nothing_until_armed(self):
        self.flagged(True)
        code, out = self.later(["y", self.fixer, PROFILE, "y", ""])
        self.assertEqual(code, 0, out)
        self.assertNotIn("goes on only reviewing", out)               # #3124
        self.assertIn("Fixer pushes stay off. The loop is paused: it reviews nothing until "
                      "you arm it", out)
        self.assertIn("`hermes dk arm --loop widgets`", out)

    def test_an_armed_loop_is_still_promised_its_review(self):
        self.flagged(False)
        code, out = self.later(["y", self.fixer, PROFILE, "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn(f"Fixer pushes are on. Open a pull request as {t.FIXER} and the loop "
                      "reviews it", out)
        self.assertNotIn("hermes dk arm", out)

    def test_a_pause_flag_that_cannot_be_read_is_not_taken_as_armed(self):
        self.flagged(None)
        code, out = self.later(["y", self.fixer, PROFILE, "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("the loop reviews it", out)                  # #3124, as #1599
        self.assertIn("Fixer pushes are on. Whether the loop is paused cannot be read. A paused "
                      "loop reviews and fixes nothing until it is armed: `hermes dk status --loop "
                      "widgets` says whether it is, and `hermes dk arm --loop widgets` arms it.",
                      out)                                            # #3138: no run-on

    def test_a_fixer_whose_account_cannot_push_is_refused_here_as_in_the_first_run(self):
        path = self.reviewing()
        before, self.push[t.FIXER] = path.read_bytes(), False
        code, out = self.later(["y", self.fixer, self.fixer, self.fixer, PROFILE])
        self.assertEqual((code, self.left, path.read_bytes()), (2, [PROFILE], before), out)
        self.assertEqual(out.count(f"{t.FIXER} cannot write to {t.REPO}"), 3)

    def test_no_or_nobody_to_ask_changes_nothing_and_the_wizard_goes_on(self):
        path = self.reviewing()
        before = path.read_bytes()
        for typed, interactive, asked in ((["n", "y"], True, [ASK]), ([], True, [ASK]),
                                          (["y"], False, [])):
            self.prompts.clear()
            code, out = self.later(typed, interactive)
            self.assertIsNone(code, out)
            self.assertEqual((self.prompts, path.read_bytes(), self.ran), (asked, before, []))
            self.assertEqual("Going on with one review" in out, bool(asked))

    def test_a_loop_changed_between_being_shown_and_the_yes_gets_no_fixer(self):
        path = self.reviewing()

        def meanwhile():                            # shown; changed; then the last yes
            path.write_text(json.dumps({**json.loads(path.read_text()),
                                        "review_only": ["someone-else"]}, indent=2))
            return "y"
        code, out = self.later(["y", self.fixer, PROFILE, meanwhile, "y"])
        self.assertEqual((code, self.left), (2, ["y"]), out)
        self.assertIn("the loop is not as it was when this change was confirmed", out)
        self.assertFalse(config.has_fixer(config.load_id("widgets")))


class Which(installed.Step):
    """Which loops the step is offered for: one loop for the repository, reviewing only, on
    the sweep. Anything else is left to ``setup`` and ``set``."""

    def loop(self, **changed) -> dict:
        return {"id": "by-hand", "repo": t.REPO, "ingress": "sweep", "fixers": [],
                "seats": {"reviewer": {"login": "vex-bot"}}, **changed}

    def found(self, loop=None, ids=("by-hand",), seen=(b"{}", b"{}"), raises=None):
        reads = iter(seen)
        with mock.patch.object(config, "loop_ids_for_repo", return_value=list(ids)), \
                mock.patch.object(config, "load_id", side_effect=raises,
                                  return_value=loop or self.loop()), \
                mock.patch.object(start_fix_later.as_seen, "read", side_effect=lambda _id: next(reads)):
            return start_fix_later.reviewing(t.REPO)

    def test_one_loop_that_only_reviews_on_the_sweep_under_its_own_id(self):
        loop, seen = self.found()
        self.assertEqual((loop["id"], seen), ("by-hand", b"{}"))

    def test_everything_else_is_not_offered(self):
        fixer = {"reviewer": {"login": "vex-bot"}, "fixer": {"login": "fix-bot"}}
        for why, how in (
                ("no loop", {"ids": ()}), ("two loops for the repository", {"ids": ("a", "b")}),
                ("it has a fixer", {"loop": self.loop(seats=fixer, fixers=["fix-bot"])}),
                ("on repo hooks", {"loop": self.loop(ingress="repo-hooks")}),
                ("another repository's", {"loop": self.loop(repo="acme/other")}),
                ("it does not load", {"raises": config.ConfigError("broken")}),
                ("no file", {"seen": (b"", b"")}),
                ("written while it was read", {"seen": (b"{}", b"{ }")})):
            self.assertIsNone(self.found(**how), why)


for _class in (Later, Which):
    for _name in dir(installed.Step):                      # the fixture's own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class                                                 # not collected a second time

if __name__ == "__main__":
    unittest.main()
