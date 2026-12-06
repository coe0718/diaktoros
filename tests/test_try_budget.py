"""#2901: ``hermes dk try`` with a reviewer that runs past its budget. The sandbox is killed
(``trusted_turn.TurnBudgetExceeded``), and the command reports it as it reports any turn that
ended without a review: exit status 1, the sandbox's last output, and nothing posted. Before, the
exception left the command uncaught.

The command, the turn and the kill are the real ones (``test_try_command``'s stand-ins); only the
sandbox process times out.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_try_command  # noqa: E402  its fixture: the command over the real turn


class Budget(unittest.TestCase):
    def setUp(self):
        self.cmd = test_try_command.Command("test_it_prints_the_review_what_it_looked_at_and_what_it_is_not")
        self.cmd.setUp()
        self.addCleanup(self.cmd.doCleanups)

    def test_a_reviewer_past_its_budget_is_reported_with_its_last_output(self):
        def timed_out(**kw):
            raise subprocess.TimeoutExpired(["sandbox"], kw["timeout"], output=b"still thinking",
                                            stderr=b"last words before the kill")
        self.cmd.turn.run_sandbox = timed_out
        code, out = self.cmd.dk("--repo", "acme/widgets", "--pr", "7", "--timeout", "30")
        self.assertEqual(code, 1)
        self.assertIn("no review: the reviewer ran past its 30s budget and was stopped\n", out)
        self.assertIn("    last words before the kill\n", out)
        self.assertIn("Nothing was posted to GitHub and nothing was installed.", out)


if __name__ == "__main__":
    unittest.main()
