"""The wizard's review step through the real `setup` and `init` (#2965, #3016 review F2).

``test_start_review`` records ``setup``; here it runs, on ``test_setup``'s fixture (stub GitHub,
temp home, a fake scheduler; ``doctor``, ``selftest`` and ``arm`` recorded). What this proves is
that the step's answers install the loop it describes, and that it never calls a loop that was
already there the one it installed.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import json
import pathlib
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_setup as base  # noqa: E402
from diaktoros import app_ingress, config, runtime_detect, try_target  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.cli import checks as cli_checks  # noqa: E402
from diaktoros.cli import start_command, start_review, try_command  # noqa: E402

WIZARDS = t.LOOPS_DIR / "widgets.json"          # the wizard installs under the repository's name


class Step(base.Setup):
    def setUp(self):
        super().setUp()
        self.addCleanup(WIZARDS.unlink, missing_ok=True)
        self.keys = config.home() / "keys"
        shutil.rmtree(self.keys, True)
        self.addCleanup(shutil.rmtree, self.keys, True)
        self.reader, self.reviewer = t.READ_PAT.read_text().strip(), t.SEAT_PATS[0].read_text().strip()
        self.whose = {self.reader: t.READ_LOGIN, self.reviewer: t.REVIEWER}
        self.prompts: list[str] = []
        # The step passes no host paths: `setup --yes` detects them, as `try` just did.
        found = mock.patch.object(runtime_detect, "detect", return_value={
            key: str(path) for key, path in self.paths.items()})
        found.start()
        self.addCleanup(found.stop)

    def step(self, typed, existing=None) -> tuple[int, str]:
        """``start_review.offer`` after a review of ``t.REPO``#7, ``typed`` at the keyboard,
        the first token typed too (so both are saved). ``existing``: what the look for a loop
        already here answers, to reach the read-back (default: the real look)."""
        keys = list(typed)

        def read(prompt=""):
            self.prompts.append(prompt.strip())
            if not keys:
                raise EOFError
            return keys.pop(0)
        scratch = self.root / "scratch"
        scratch.mkdir(exist_ok=True)
        token = scratch / "token"
        token.write_text(self.reader)
        args = argparse.Namespace(reviewer_token="", review_only="")
        out = io.StringIO()
        with mock.patch.object(cli_checks, "cmd_doctor", self.recorder("doctor")), \
                mock.patch.object(cli_checks, "cmd_selftest", self.recorder("selftest")), \
                mock.patch.object(cli_checks, "cmd_arm", self.recorder("arm")), \
                mock.patch("builtins.input", side_effect=read), \
                mock.patch.object(start_command.getpass, "getpass", side_effect=read), \
                mock.patch.object(try_target, "login",
                                  side_effect=lambda file, _repo: self.whose[
                                      pathlib.Path(file).read_text().strip()]), \
                mock.patch.object(try_target, "readable"), \
                (mock.patch.object(start_review, "_existing", return_value=existing)
                 if existing is not None else contextlib.nullcontext()), \
                contextlib.redirect_stdout(out):
            t.parser_for(None)                       # as `hermes dk` starts: the verbs' parser
            code = start_review.offer(args, {"repo": t.REPO, "pr": "7"}, token, scratch,
                                      try_command.redactor(), True)
        self.left = keys
        return code, out.getvalue()

    def saved(self) -> list[str]:
        return sorted(path.name for path in self.keys.glob("*")) if self.keys.exists() else []


class Installs(Step):
    def test_its_answers_install_the_loop_it_describes(self):
        code, out = self.step(["y", self.reviewer, "", "y"])
        self.assertEqual(code, 0, out)
        loop = config.load_id("widgets")
        self.assertEqual((config.loop_seats(loop), config.sweep_ingress(loop), loop["reviewers"],
                          loop["review_only"], loop["read_token"], loop["repo"]),
                         (("reviewer",), True, [t.REVIEWER], [t.READ_LOGIN], t.READ_LOGIN, t.REPO))
        self.assertEqual({login: path for login, path in loop["tokens"].items()},
                         {t.READ_LOGIN: str(self.keys / f"{t.READ_LOGIN}-pat"),
                          t.REVIEWER: str(self.keys / f"{t.REVIEWER}-pat")})
        self.assertFalse(app_ingress.paused(state_mod.state_for(loop)))    # live, as it says
        self.assertEqual(self.ran, ["doctor", "selftest"])
        self.assertIn("The loop is installed.", out)
        self.assertIn("live already: a loop on the sweep is armed when it is installed", out)
        for secret in (self.reader, self.reviewer):
            self.assertNotIn(secret, out)
        self.assertEqual(start_review._not_as_asked(t.REPO, t.REVIEWER, t.READ_LOGIN), "")

    def test_what_it_reads_back_is_the_loop_not_setups_status(self):
        self.step(["y", self.reviewer, "", "y"])
        loop = config.load_id("widgets")
        self.assertEqual(start_review._not_as_asked(t.REPO, "someone-else", "nobody"),
                         "its reviewer is not someone-else, it does not review nobody's pull "
                         "requests")
        app_ingress.set_paused(state_mod.state_for(loop), True)
        self.assertEqual(start_review._not_as_asked(t.REPO, t.REVIEWER, t.READ_LOGIN),
                         "it is paused")
        WIZARDS.write_text("{")
        self.assertIn("it does not load", start_review._not_as_asked(t.REPO, t.REVIEWER, "x"))


class AlreadyThere(Step):
    def ordinary(self, lid: str = base.LOOP_ID) -> bytes:
        """Today's loop for the repository, with a fixer and repo hooks, installed first."""
        flags = [lid if flag == base.LOOP_ID else flag for flag in self.flags()]
        rc, out = self.setup_cli(*flags)
        self.assertEqual(rc, 0, out)
        self.ran.clear()
        return (t.LOOPS_DIR / f"{lid}.json").read_bytes()

    def untouched(self, code: int, out: str, want: int = 0):
        self.assertEqual((code, self.prompts, self.saved(), self.ran), (want, [], [], []), out)
        self.assertNotIn("The loop is installed", out)

    def test_a_loop_for_the_repository_is_not_offered_the_step_or_asked_for_a_token(self):
        before = self.ordinary()
        self.addCleanup((t.LOOPS_DIR / f"{base.LOOP_ID}.json").unlink, missing_ok=True)
        code, out = self.step(["y", self.reviewer, "", "y"])
        self.untouched(code, out)
        self.assertIn(f"This host already has a loop for {t.REPO} ([{base.LOOP_ID}]), so there "
                      "is nothing for the wizard to install: it never changes a loop that is "
                      "there.", out)
        self.assertNotIn("The next step is", out)
        self.assertEqual((t.LOOPS_DIR / f"{base.LOOP_ID}.json").read_bytes(), before)
        self.assertFalse(WIZARDS.exists())

    def test_a_loop_of_that_name_for_another_repository_is_not_run_into(self):
        WIZARDS.write_text(json.dumps({"id": "widgets", "repo": "elsewhere/widgets"}))
        code, out = self.step(["y", self.reviewer, "", "y"])
        self.untouched(code, out)
        self.assertIn("A loop named [widgets] is already installed here for another repository",
                      out)
        self.assertIn(f"--repo {t.REPO} --id NAME", out)

    def test_a_loop_setup_kept_is_never_called_the_one_it_installed(self):
        """The look for a loop missed one (it appeared meanwhile): ``setup`` keeps it and
        returns 0, and the step reads the loop back instead of believing the status."""
        before = self.ordinary("widgets")
        code, out = self.step(["y", self.reviewer, "", "y"], existing="")
        self.assertEqual(code, 1, out)
        self.assertIn("is configured — kept as it is", out)                 # what setup did
        self.assertIn("setup finished, but the loop here is not the one this step asked for: "
                      "it has a fixer seat, its pull requests arrive by repo-hooks", out)
        self.assertIn(f"it does not review {t.READ_LOGIN}'s pull requests", out)
        self.assertNotIn("The loop is installed", out)
        self.assertEqual(WIZARDS.read_bytes(), before)


for _name in dir(base.Setup):                              # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(Step, _name, None)

if __name__ == "__main__":
    unittest.main()
