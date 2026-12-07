"""Ctrl-C in ``hermes dk setup`` ends it in one line, not a traceback.

``setup`` asks questions and runs long steps; an interrupt at any of them used to surface as a
``KeyboardInterrupt`` traceback from whichever frame was running.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import commands_doc  # noqa: E402
from diaktoros.cli import prompts, setup_command  # noqa: E402

SAID = prompts.STOPPED + "\n"


class Interrupt(unittest.TestCase):
    def setup(self, *argv, **patches):
        args = commands_doc.parser().parse_args(["setup", *argv])
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys.stdin, "isatty", return_value=True))
            for name, effect in patches.items():
                stack.enter_context(mock.patch.object(setup_command, name, side_effect=effect))
            stack.enter_context(contextlib.redirect_stdout(out))
            code = args.func(args)
        return code, out.getvalue()

    def test_at_the_first_question(self):
        with mock.patch("builtins.input", side_effect=KeyboardInterrupt):
            code, out = self.setup()
        self.assertEqual((code, out), (130, SAID))

    def test_in_a_step_after_the_questions_have_started(self):
        for step in ("_setup_runtime", "_setup_loop", "_setup_watchdog"):
            earlier = {"_setup_runtime": lambda *a: True, "_setup_loop": lambda *a: (None, ""),
                       "_setup_watchdog": lambda *a: (None, False)}
            patches = {name: effect for name, effect in earlier.items()
                       if list(earlier).index(name) < list(earlier).index(step)}
            patches[step] = KeyboardInterrupt
            with self.subTest(step):
                code, out = self.setup("--repo", "acme/widgets", **patches)
                self.assertEqual(code, 130)
                self.assertTrue(out.endswith(SAID), out)
                self.assertTrue(out.startswith("hermes dk setup — acme/widgets"))
                self.assertNotIn("Traceback", out)

    def test_what_it_says(self):
        self.assertEqual(prompts.STOPPED, "\nStopped: setup did not finish. Run it again to go on; "
                                          "what is already in place is kept.")

    def test_the_half_installed_advice_carries_the_hook_admin_setup_was_given(self):
        said = prompts.HALF_INSTALLED.format(loop="widgets", admin=" --admin-token octo")
        self.assertIn("\n  hermes dk uninstall --loop widgets --admin-token octo\nthen run", said)

    def test_any_other_failure_still_surfaces_as_it_did(self):
        with self.assertRaises(RuntimeError):
            self.setup("--repo", "acme/widgets", _setup_runtime=RuntimeError("disk"))

    def test_the_questions_are_the_ones_setup_reads_from_its_own_module(self):
        # Split out to cli/prompts.py; setup's callers and the tests that patch them look here.
        self.assertIs(setup_command._ask, prompts._ask)
        self.assertIs(setup_command._agree, prompts._agree)


if __name__ == "__main__":
    unittest.main()
