"""``hermes dk start``: the first-run wizard in a terminal (#2857).

Driven through the real ``hermes dk`` parser, with the real ``try`` turn behind
``test_try_command``'s stand-ins. The keyboard is a list of what the person types; every prompt
shown is recorded, so a test can say exactly what was asked.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_try_command  # noqa: E402
import test_try_turn  # noqa: E402
from diaktoros import seat_model, wizard_steps  # noqa: E402
from diaktoros.cli import setup_command, start_command  # noqa: E402

TOKEN = test_try_command.TOKEN


class Start(unittest.TestCase):
    def setUp(self):
        self.c = test_try_command.Command("test_it_prints_the_review_what_it_looked_at_and_what_it_is_not")
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)
        self.turn = self.c.turn
        self.prompts, self.setups = [], []
        self.terminal = True
        self.setup_status = 0

    def start(self, *argv, typed=(), env=None):
        """``(exit status, output)`` for ``hermes dk start ARGV`` with ``typed`` at the keyboard."""
        keys = list(typed)

        def ask(kind):
            def read(prompt=""):
                self.prompts.append((kind, prompt.strip()))
                if not keys:
                    raise EOFError
                return keys.pop(0)
            return read

        def verb(*args):
            self.setups.append(args)
            return self.setup_status
        with mock.patch("builtins.input", side_effect=ask("shown")), \
                mock.patch.object(start_command.getpass, "getpass", side_effect=ask("hidden")), \
                mock.patch.object(start_command.sys.stdin, "isatty", return_value=self.terminal), \
                mock.patch.object(setup_command, "_verb", side_effect=verb):
            code, out = self.c.dk(*argv, env={} if env is None else env, verb="start")
        self.left = keys
        return code, out

    def test_from_nothing_to_a_printed_review_in_three_answers(self):
        code, out = self.start(typed=["acme/widgets", "7", TOKEN, "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.prompts, [
            ("shown", "GitHub repository (owner/name):"), ("shown", "Pull request number:"),
            ("hidden", "GitHub token that can read it (not shown):"),
            ("shown", "Continue? [y/N]:")])
        self.assertIn("== the review it would post: REQUEST_CHANGES ==", out)
        self.assertIn("Nothing was posted to GitHub and nothing was installed.", out)
        self.assertLess(out.index("Step 0. Check this host"), out.index("Step 1. See one review"))
        self.assertLess(out.index("this host can run a sandboxed turn"),
                        out.index("== the review it would post"))
        self.assertEqual(self.setups, [])

    def test_the_ladder_it_prints_is_the_step_list(self):
        _code, out = self.start(typed=["acme/widgets", "7", TOKEN, "n"])
        for number, step in enumerate(wizard_steps.STEPS):
            self.assertIn(f"  {number}. {step.title}: {step.result}.\n", out)
        self.assertIn(f"It needs {wizard_steps.step('loop').needs}.", out)

    def test_every_answer_given_as_a_flag_is_not_asked_for(self):
        token = self.turn.root / "tok"
        token.write_text(TOKEN)
        code, out = self.start("--repo", "acme/widgets", "--pr", "7", "--token-file", str(token),
                               "--reviewer-profile", "vex", typed=["n"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.prompts, [("shown", "Continue? [y/N]:")])
        self.assertIn(("profile", "vex", "reviewer"), self.c.asked)
        self.assertEqual(token.read_text(), TOKEN)

    def test_a_token_in_the_environment_is_not_asked_for_either(self):
        code, out = self.start(typed=["acme/widgets", "7", "n"], env={"GH_TOKEN": TOKEN})
        self.assertEqual(code, 0, out)
        self.assertEqual([kind for kind, _ in self.prompts], ["shown", "shown", "shown"])

    def test_a_host_that_cannot_run_a_turn_is_told_why_and_asked_nothing(self):
        self.c.sandbox_problem = "bwrap is not in /usr/bin:/bin"
        code, out = self.start(typed=["acme/widgets", "7", TOKEN])
        self.assertEqual(code, 2)
        self.assertEqual(self.prompts, [])
        self.assertIn("  ✗ bwrap:installed: bwrap is not in /usr/bin:/bin\n", out)
        self.assertIn("nothing was asked or changed", out)
        self.assertNotIn("Step 1.", out)
        self.assertEqual(self.c.asked, [a for a in self.c.asked if a[0] == "runtime"])

    def test_a_wrong_answer_stops_there_with_what_an_answer_is(self):
        for typed, why, asked in (
                (["widgets"], "--repo: a repository is owner/name", 1),
                (["acme/widgets", "#7"], "--pr: a pull request is its number", 2),
                (["acme/widgets", "7", ""], "GitHub token that can read it: not given.", 3),
                ([], "GitHub repository (owner/name): not given.", 1)):
            self.prompts.clear()
            code, out = self.start(typed=typed)
            self.assertEqual((code, why in out), (2, True), out)
            self.assertEqual(len(self.prompts), asked)
            self.assertNotIn("answer", self.turn.seen)

    def test_with_yes_or_no_terminal_it_asks_nothing_and_names_the_missing_flag(self):
        for argv, terminal in ((("--yes",), True), ((), False)):
            self.terminal = terminal
            code, out = self.start(*argv, typed=["acme/widgets"])
            self.assertEqual(code, 2)
            self.assertEqual(self.prompts, [])
            self.assertIn("GitHub repository (owner/name): not given.", out)
            self.assertIn("(--repo)", out)
        self.terminal = True
        code, out = self.start("--yes", "--repo", "acme/widgets", "--pr", "7",
                               env={"GH_TOKEN": TOKEN})
        self.assertEqual(code, 0, out)
        self.assertEqual((self.prompts, self.setups), ([], []))
        self.assertIn("Stopping here is fine: nothing is installed. When you want it: "
                      "`hermes dk setup --repo acme/widgets`", out)

    def test_a_typed_token_is_never_shown_and_is_gone_afterwards(self):
        held = []

        def agent(sock):
            held.extend((p.stat().st_mode & 0o777, p.read_text())
                        for s in self.c.scratch for p in s.glob("token"))
            return test_try_turn.broker_ipc.request(
                "review", verdict="REQUEST_CHANGES", socket_path=sock,
                body=f"I found {TOKEN}\n\nNot verified: nothing")
        self.turn.agent = agent
        code, out = self.start(typed=["acme/widgets", "7", TOKEN, "n"])
        self.assertEqual(code, 0, out)
        self.assertNotIn(TOKEN, out)
        self.assertIn("  | I found [REDACTED]\n", out)
        self.assertEqual(held, [(0o600, TOKEN)])
        self.assertFalse([p for p in self.c.scratch if p.exists()])
        self.assertNotIn(TOKEN, self.turn.seen["query"])
        self.assertFalse([p for kind, p in self.prompts if TOKEN in p])

    def test_a_profile_is_asked_for_only_when_the_launch_profile_has_no_model(self):
        def resolve(profile, seat, settings):
            self.c.asked.append(("profile", profile, seat))
            if profile == "default":
                raise seat_model.SeatModelError("profile default has no model configured")
            return self.c.reviewer
        with mock.patch.object(self.c, "resolve", side_effect=resolve):
            code, out = self.start(typed=["acme/widgets", "7", "vex", TOKEN, "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual([p for _k, p in self.prompts][:4], [
            "GitHub repository (owner/name):", "Pull request number:",
            "Hermes profile whose model reviews:", "GitHub token that can read it (not shown):"])
        self.assertIn("  ✗ profile: profile default has no model configured\n", out)
        self.assertIn("(profiles here: vex)", out)
        self.assertEqual([a for a in self.c.asked if a[0] == "profile"],
                         [("profile", "default", "reviewer"), ("profile", "vex", "reviewer")])

    def test_no_usable_profile_stops_before_the_token_is_asked_for(self):
        self.c.profile_error = "profile default has no model configured"
        code, out = self.start(typed=["acme/widgets", "7", "nope", TOKEN])
        self.assertEqual(code, 2)
        self.assertEqual([kind for kind, _ in self.prompts], ["shown", "shown", "shown"])
        self.assertIn("create one with `hermes profile create NAME`", out)
        self.assertEqual(self.left, [TOKEN], "the token was never read")

    def test_yes_to_the_next_step_runs_setup_for_that_repository_and_no_does_not(self):
        code, out = self.start(typed=["acme/widgets", "7", TOKEN, "y"])
        self.assertEqual((code, self.setups), (0, [("setup", "--repo", "acme/widgets")]))
        self.assertNotIn("Stopping here is fine", out)
        self.setups.clear()
        for no in ("n", "", "no", "maybe"):
            code, out = self.start(typed=["acme/widgets", "7", TOKEN, no])
            self.assertEqual((code, self.setups), (0, []), no)
            self.assertIn("When you want it: `hermes dk setup --repo acme/widgets`", out)

    def test_setups_own_exit_status_is_the_wizards_when_it_was_run(self):
        self.setup_status = 3
        code, _out = self.start(typed=["acme/widgets", "7", TOKEN, "y"])
        self.assertEqual((code, self.setups), (3, [("setup", "--repo", "acme/widgets")]))

    def test_a_turn_with_no_review_is_not_followed_by_an_offer(self):
        self.turn.agent = lambda sock: None
        code, out = self.start(typed=["acme/widgets", "7", TOKEN, "y"])
        self.assertEqual(code, 1)
        self.assertIn("The next step is offered once this one has worked.", out)
        self.assertNotIn("Continue?", " ".join(p for _k, p in self.prompts))
        self.assertEqual(self.setups, [])
        self.assertEqual(self.left, ["y"])

    def test_declining_leaves_the_hermes_home_as_try_leaves_it(self):
        before = test_try_command.tree(self.c.home)
        self.assertEqual(self.start(typed=["acme/widgets", "7", TOKEN, "n"])[0], 0)
        self.assertEqual(test_try_command.tree(self.c.home), before)
        self.assertFalse([p for p in [*self.c.scratch, *self.turn.scratch] if p.exists()])


if __name__ == "__main__":
    unittest.main()
