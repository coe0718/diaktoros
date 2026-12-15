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
import os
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
from diaktoros.cli import start_command, start_loop, start_review, try_command  # noqa: E402

WIZARDS = t.LOOPS_DIR / "widgets.json"          # the wizard installs under the repository's name


class Step(base.Setup):
    def setUp(self):
        super().setUp()
        self.addCleanup(WIZARDS.unlink, missing_ok=True)
        self.keys = config.home() / "keys"
        shutil.rmtree(self.keys, True)
        for path in (config.home(), *config.home().parents):   # whatever this machine's umask:
            info = path.stat()                                 # a home nobody else can write
            if info.st_uid == os.getuid() and info.st_mode & 0o022 and not info.st_mode & 0o1000:
                path.chmod(info.st_mode & 0o7755)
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
                mock.patch("builtins.input", side_effect=read), \
                mock.patch.object(start_command.getpass, "getpass", side_effect=read), \
                mock.patch.object(try_target, "login",
                                  side_effect=lambda file, _repo: self.whose[
                                      pathlib.Path(file).read_text().strip()]), \
                mock.patch.object(try_target, "readable"), \
                mock.patch.object(try_target, "can_push", return_value=True), \
                (mock.patch.object(start_loop, "existing", return_value=existing)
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
        self.assertEqual(self.ran, ["doctor", "selftest"])     # then the real `arm`, the step's
        self.assertIn("  held: paused until `hermes dk arm --loop widgets`", out)
        self.assertIn("   held: paused, so nothing is delivered.", out)     # as setup left it
        self.assertLess(out.index("   held: paused, so nothing"),
                        out.index("armed: this loop hears from the watchdog's sweep"))
        self.assertIn("The loop is installed.", out)
        for secret in (self.reader, self.reviewer):
            self.assertNotIn(secret, out)
        self.assertEqual(self.read_back(), "")
        # The fixture's scheduler holds a 15m job whatever it is asked for: what is said is
        # the job that is there (#3018), never the interval the step hoped for.
        self.assertIn("A review starts at the watchdog's next run and takes the time a review "
                      "takes: the watchdog job is set to run every 15m: while it does, that is "
                      "the longest a pull request waits for this loop. To shorten it:", out)
        self.assertNotIn("within a few minutes", out)

    def read_back(self, **changed) -> str:
        """``not_as_asked`` for what the step asked, on the loop file with ``changed`` in it."""
        if changed:
            raw = json.loads(WIZARDS.read_text())
            raw.update(changed)
            WIZARDS.write_text(json.dumps(raw))
        files = {t.READ_LOGIN: self.keys / f"{t.READ_LOGIN}-pat",
                 t.REVIEWER: self.keys / f"{t.REVIEWER}-pat"}
        return start_loop.not_as_asked(t.REPO, t.READ_LOGIN, t.REVIEWER, t.READ_LOGIN, files)

    def test_what_it_reads_back_is_exactly_the_loop_it_asked_for(self):
        """#3016 review F4: a loop that reviews the chosen author and another, or has a second
        reviewer, is not the loop that was asked for. Each on the real loaded loop."""
        self.step(["y", self.reviewer, "", "y"])
        whole = json.loads(WIZARDS.read_text())
        self.assertEqual(self.read_back(review_only=[t.READ_LOGIN, "somebody-else"]),
                         f"it reviews the pull requests of {t.READ_LOGIN}, somebody-else, not "
                         f"{t.READ_LOGIN}'s alone")
        self.assertEqual(self.read_back(review_only=["somebody-else"]),
                         f"it reviews the pull requests of somebody-else, not {t.READ_LOGIN}'s "
                         "alone")
        self.assertEqual(self.read_back(review_only=[t.READ_LOGIN.upper()]), "")   # one account
        self.assertEqual(self.read_back(**{**whole, "reviewers": [t.REVIEWER, "second-reviewer"]}),
                         f"its reviewers are {t.REVIEWER}, second-reviewer, not {t.REVIEWER} "
                         "alone")
        other = {**whole["tokens"], t.REVIEWER: str(t.SEAT_PATS[0])}
        self.assertEqual(self.read_back(**{**whole, "tokens": other}),
                         "its token files are not the ones this step named")
        self.assertEqual(self.read_back(**whole), "")
        files = {t.READ_LOGIN: self.keys / f"{t.READ_LOGIN}-pat",
                 t.REVIEWER: self.keys / f"{t.REVIEWER}-pat"}
        self.assertEqual(start_loop.not_as_asked(          # a login is one account however spelled
            t.REPO, t.READ_LOGIN.upper(), t.REVIEWER.upper(), t.READ_LOGIN.upper(),
            {login.upper(): path for login, path in files.items()}), "")
        self.assertEqual(start_loop.not_as_asked(t.REPO, "another-reader", t.REVIEWER,
                                                 t.READ_LOGIN, files),
                         f"it reads GitHub as {t.READ_LOGIN}, not another-reader")
        self.assertIs(start_loop.held(t.REPO), False)
        app_ingress.set_paused(state_mod.state_for(config.load_id("widgets")), True)
        self.assertIs(start_loop.held(t.REPO), True)
        WIZARDS.write_text("{")
        self.assertIn("it does not load", self.read_back())
        self.assertIs(start_loop.held(t.REPO), True)

    def test_a_failed_check_leaves_the_loop_held_not_live(self):
        """#3017: `setup` stops before arming, and on the sweep that now means what it says."""
        self.fail_check = "doctor"
        code, out = self.step(["y", self.reviewer, "", "y"])
        self.assertEqual(code, 1, out)
        loop = config.load_id("widgets")
        self.assertTrue(app_ingress.paused(state_mod.state_for(loop)))
        self.assertIn("setup stopped before arming", out)
        self.assertIn("The install did not finish", out)
        self.assertNotIn("the loop is live", out)
        self.assertNotIn("The loop is installed", out)

    def test_a_job_that_will_not_sweep_is_said_not_promised_past(self):
        """#3018: a watchdog job this host already had is kept, stopped as it may be."""
        self.step(["y", self.reviewer, "", "y"])
        self.assertIn("the watchdog job is set to run every 15m", start_loop.wait(t.REPO))
        (config.home() / "cron" / "jobs.json").write_text(json.dumps({"jobs": []}))
        said = start_loop.wait(t.REPO)
        self.assertIn("No review starts until this is fixed: the watchdog job will not sweep "
                      "this loop (", said)
        self.assertIn("`hermes dk doctor --loop widgets` says how.", said)
        self.assertNotIn("is set to run every", said)
        # #3023: a job that could only not be verified is not said to be broken.
        unsure = "the watchdog job could not be verified to run (cron:job: unknown schedule)"
        with mock.patch.object(start_loop.sweep_wait, "trouble", return_value=""), \
                mock.patch.object(start_loop.sweep_wait, "caveat", return_value=unsure):
            said = start_loop.wait(t.REPO)
        self.assertEqual(said, f"When a review starts cannot be said: {unsure}. It may well be "
                         "running; `hermes dk doctor --loop widgets` shows what could not be "
                         "checked.")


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
                      "is nothing for the wizard to install: it never installs over a loop that "
                      "is there.", out)
        self.assertNotIn("--add-fixer", out)        # it has its fixer: tests/test_start_fix_setup.py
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

    def test_a_loop_the_look_missed_is_refused_by_setup_and_left_alone(self):
        """It appeared meanwhile. ``setup --new`` installs or stops (#3024 review F3), so the
        step never goes on to read back, or start, a loop that was there."""
        before = self.ordinary("widgets")
        code, out = self.step(["y", self.reviewer, "", "y"], existing="")
        self.assertEqual((code, self.ran), (2, []), out)        # no check, and nothing armed
        self.assertIn("   ❌ loop 'widgets' is already there, and --new installs one or stops",
                      out)
        self.assertNotIn("kept as it is", out)
        self.assertNotIn("armed:", out)
        self.assertIn("The install did not finish; what it said is above.", out)
        self.assertNotIn("The loop is installed", out)
        self.assertEqual(WIZARDS.read_bytes(), before)


for _name in dir(base.Setup):                              # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(Step, _name, None)

if __name__ == "__main__":
    unittest.main()
