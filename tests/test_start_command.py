"""``hermes dk start``: the first-run wizard in a terminal (#2857).

Driven through the real ``hermes dk`` parser, with the real ``try`` turn behind
``test_try_command``'s stand-ins. The keyboard is a list of what the person types; every prompt
shown is recorded, so a test can say exactly what was asked.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
import warnings
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_try_command  # noqa: E402
import test_try_turn  # noqa: E402
from diaktoros import seat_model, wizard_steps  # noqa: E402
from diaktoros.cli import setup_command, start_command  # noqa: E402

TOKEN = test_try_command.TOKEN
REPO_Q = "GitHub repository (owner/name), or a pull request's address:"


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
                key = keys.pop(0)
                if key is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return key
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
            ("shown", REPO_Q), ("shown", "Pull request number:"),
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

    def test_a_typo_at_the_keyboard_is_asked_again_and_three_end_it(self):
        code, out = self.start(typed=["widgets", "acme/widgets", "seven", "0", "7", TOKEN, "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual([p for _k, p in self.prompts][:5],
                         [REPO_Q, REPO_Q, "Pull request number:", "Pull request number:",
                          "Pull request number:"])
        self.assertIn("   a repository is owner/name, as in its GitHub address\n", out)
        self.assertEqual(out.count("a pull request is its number"), 2)
        self.assertNotIn("--repo:", out, "at the keyboard the fix is to type it again, not a flag")

        self.prompts.clear()
        self.turn.seen = {}
        code, out = self.start(typed=["one", "two", "three", "acme/widgets"])
        self.assertEqual(code, 2)
        self.assertEqual([p for _k, p in self.prompts], [REPO_Q] * 3)
        self.assertEqual(self.left, ["acme/widgets"])
        self.assertFalse("answer" in self.turn.seen)

    def test_an_empty_answer_or_a_wrong_flag_is_not_asked_again(self):
        for argv, typed, why, asked in (
                ((), [""], f"{REPO_Q[:-1]}: not given.", 1),
                ((), [], f"{REPO_Q[:-1]}: not given.", 1),
                ((), ["acme/widgets", "7", ""], "GitHub token that can read it: not given.", 3),
                (("--repo", "widgets"), ["acme/widgets"], "--repo: a repository is owner/name", 0),
                (("--repo", "acme/widgets", "--pr", "x"), ["7"], "--pr: a pull request is its", 0)):
            self.prompts.clear()
            code, out = self.start(*argv, typed=typed)
            self.assertEqual((code, why in out), (2, True), out)
            self.assertEqual(len(self.prompts), asked, argv)
            self.assertFalse("answer" in self.turn.seen)

    def test_a_pasted_pull_request_address_answers_both_and_the_number_is_not_asked(self):
        for typed in (["https://github.com/acme/widgets/pull/7", TOKEN, "n"],
                      ["acme/widgets#7", TOKEN, "n"]):
            self.prompts.clear()
            code, out = self.start(typed=typed)
            self.assertEqual(code, 0, out)
            self.assertEqual([p for _k, p in self.prompts],
                             [REPO_Q, "GitHub token that can read it (not shown):",
                              "Continue? [y/N]:"])
            self.assertIn("one reviewer turn on acme/widgets#7.", out)
        self.prompts.clear()
        code, out = self.start(typed=["acme/widgets", "#7", TOKEN, "n"])
        self.assertEqual(code, 0, out)
        code, out = self.start("--repo", "https://github.com/acme/widgets/pull/7",
                               typed=[TOKEN, "n"])
        self.assertEqual(code, 0, out)

    def test_an_address_given_for_the_number_may_change_the_repository_and_says_so(self):
        self.turn.s.pr["base"]["repo"] = {"full_name": "acme/gadgets"}
        self.turn.s.pr["head"]["repo"] = {"full_name": "acme/gadgets"}
        code, out = self.start(typed=["acme/widgets", "github.com/acme/gadgets/pull/7", TOKEN, "n"])
        self.assertEqual(code, 0, out)
        self.assertIn("   taking repo acme/gadgets from that\n", out)
        self.assertIn("one reviewer turn on acme/gadgets#7.", out)
        self.assertIn("`hermes dk setup --repo acme/gadgets`", out)

    def test_ctrl_c_at_a_prompt_or_in_the_turn_ends_it_in_one_line(self):
        for typed, agent in ((["acme/widgets", KeyboardInterrupt], None),
                             (["acme/widgets", "7", KeyboardInterrupt], None),
                             (["acme/widgets", "7", TOKEN], mock.Mock(side_effect=KeyboardInterrupt))):
            if agent:
                self.turn.agent = agent
            code, out = self.start(typed=typed)
            self.assertEqual(code, 130)
            self.assertTrue(out.endswith("\nStopped. Nothing was posted to GitHub, and nothing was "
                                         "installed by this command.\n"), out)
            self.assertNotIn("Traceback", out)
            self.assertFalse([p for p in self.c.scratch if p.exists()])
            self.assertEqual(self.setups, [])

    def test_with_yes_or_no_terminal_it_asks_nothing_and_names_the_missing_flag(self):
        for argv, terminal in ((("--yes",), True), ((), False)):
            self.terminal = terminal
            code, out = self.start(*argv, typed=["acme/widgets"])
            self.assertEqual(code, 2)
            self.assertEqual(self.prompts, [])
            self.assertIn(f"{REPO_Q[:-1]}: not given.", out)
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

    def test_a_terminal_that_cannot_hide_typing_is_not_given_the_token_to_show(self):
        # getpass's own fallback, the real one: when it cannot turn echo off it warns and then
        # reads with echo on. The prompt says "(not shown)", so that read must not happen.
        import getpass
        import io
        waiting = io.StringIO(TOKEN + "\n")
        shown = io.StringIO()

        def cannot_hide(prompt):
            self.prompts.append(("hidden", prompt.strip()))
            with mock.patch.object(sys, "stdin", waiting):
                return getpass.fallback_getpass(prompt, shown)
        keys = ["acme/widgets", "7"]
        with mock.patch("builtins.input", side_effect=lambda prompt="": keys.pop(0)), \
                mock.patch.object(start_command.getpass, "getpass", side_effect=cannot_hide), \
                mock.patch.object(start_command.sys.stdin, "isatty", return_value=True), \
                warnings.catch_warnings(record=True) as leaked:
            warnings.simplefilter("always")
            code, out = self.c.dk(env={}, verb="start")
        self.assertEqual(code, 2)
        self.assertEqual(waiting.tell(), 0, "the token was not read")
        self.assertNotIn(TOKEN, out + shown.getvalue())
        self.assertIn("This terminal cannot hide what is typed, so the token is not read here. "
                      "Give it as a file (--token-file) or in $GH_TOKEN.\n", out)
        self.assertEqual(len([p for kind, p in self.prompts if kind == "hidden"]), 1,
                         "and it is not asked again")
        self.assertEqual([w for w in leaked if issubclass(w.category, getpass.GetPassWarning)], [])
        self.assertFalse("answer" in self.turn.seen)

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
            REPO_Q, "Pull request number:",
            "Hermes profile whose model reviews:", "GitHub token that can read it (not shown):"])
        # About to be asked, the person is told what to choose from, not which flag to pass.
        self.assertIn("  ✗ profile: profile default has no model configured\n"
                      "      fix: profiles here: vex\n", out)
        self.assertNotIn("--reviewer-profile", out.split("Continue?")[0].split("When you")[0]
                         .split("That worked")[0])
        self.assertEqual([a for a in self.c.asked if a[0] == "profile"],
                         [("profile", "default", "reviewer"), ("profile", "vex", "reviewer")])

    def test_no_usable_profile_stops_before_the_token_is_asked_for(self):
        self.c.profile_error = "profile default has no model configured"
        code, out = self.start(typed=["acme/widgets", "7", "nope", "nah", "no", TOKEN])
        self.assertEqual(code, 2)
        self.assertEqual([p for _k, p in self.prompts],
                         [REPO_Q, "Pull request number:"] + ["Hermes profile whose model reviews:"] * 3)
        self.assertEqual(self.left, [TOKEN], "the token was never read")

    def test_a_profile_given_as_a_flag_that_has_no_model_gets_the_flags_fix_and_no_question(self):
        self.c.profile_error = "profile nope has no model configured"
        code, out = self.start("--reviewer-profile", "nope", typed=["acme/widgets", "7", "vex"])
        self.assertEqual(code, 2)
        self.assertEqual([p for _k, p in self.prompts], [REPO_Q, "Pull request number:"])
        self.assertIn("fix: pass --reviewer-profile NAME (profiles here: vex), or create one "
                      "with `hermes profile create NAME`", out)

    def test_a_profile_that_was_named_goes_on_to_setup_and_the_launch_profile_does_not(self):
        code, _out = self.start("--reviewer-profile", "vex", typed=["acme/widgets", "7", TOKEN, "y"])
        self.assertEqual(self.setups, [("setup", "--repo", "acme/widgets", "--reviewer-profile", "vex")])
        self.setups.clear()
        code, out = self.start("--reviewer-profile", "vex", typed=["acme/widgets", "7", TOKEN, "n"])
        self.assertIn("`hermes dk setup --repo acme/widgets --reviewer-profile vex`", out)
        self.start(typed=["acme/widgets", "7", TOKEN, "y"])
        self.assertEqual(self.setups, [("setup", "--repo", "acme/widgets")])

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
