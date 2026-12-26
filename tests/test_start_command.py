"""``hermes dk start``: the first-run wizard in a terminal (#2857).

Driven through the real ``hermes dk`` parser, with the real ``try`` turn behind
``test_try_command``'s stand-ins. The keyboard is a list of what the person types; every prompt
shown is recorded, so a test can say exactly what was asked.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
import warnings
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_try_command  # noqa: E402
import test_try_turn  # noqa: E402
from diaktoros import seat_model, wizard_finish, wizard_steps  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402
from diaktoros.cli import setup_command, start_command, start_profile, start_resume  # noqa: E402

TOKEN = test_try_command.TOKEN
REPO_Q = "GitHub repository (owner/name), or a pull request's address:"
TOKEN_Q = "GitHub token that can read it (not shown):"
PR_Q = "Pull request number:"
PROFILE_Q = "Hermes profile whose model reviews:"
STOPPING = ("Stopping here is fine: nothing is installed and no token was saved. When you want "
            "it: `hermes dk start` again, or with your own token files, `hermes dk setup "
            "--no-fixer --ingress sweep --repo acme/widgets`. The whole loop, with a fixer and "
            "webhooks: `hermes dk setup --repo acme/widgets`.")


class Start(unittest.TestCase):
    def setUp(self):
        self.c = test_try_command.Command("test_it_prints_the_review_what_it_looked_at_and_what_it_is_not")
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)
        self.addCleanup(start_resume.forget)      # what one test's wizard kept is not the next one's
        self.turn = self.c.turn
        self.prompts, self.setups = [], []
        self.terminal = True
        self.setup_status = 0
        # GitHub's list of open pull requests, and each read of it. The one the fixture's turn
        # reviews is #7; any other number is a 404, as GitHub answers for one it will not show.
        self.open = [{"number": 7, "title": "Fix the parser", "user": {"login": "mona"},
                      "draft": False}]
        self.lists, self.status = [], 404
        self.accounts = {TOKEN: "mona"}          # whose token each is, as GitHub's /user says
        # What GitHub says of each account's push access there (#3113): True unless named here,
        # and None for an answer with no ``permissions`` at all.
        self.push = {}
        staged = self.turn.s.answer

        def answer(loop, path, login, limit, accept):
            if path == "/user":
                held = pathlib.Path(loop["tokens"][login]).read_text().strip()
                if held not in self.accounts:
                    self.status = 401
                    self.denied(path)
                return json.dumps({"login": self.accounts[held]}).encode()
            if path == "/repos/acme/widgets":
                held = pathlib.Path(loop["tokens"][login]).read_text().strip()
                may = self.push.get(self.accounts.get(held), True)
                if may == "denied":
                    self.denied(path)
                return json.dumps({"full_name": "acme/widgets",
                                   **({} if may is None else {"permissions": {"push": may}})}).encode()
            if "/pulls?" in path:
                self.lists.append((path, login, limit))
                if self.open is None:
                    self.denied(path)
                body = json.dumps(self.open).encode()
                if len(body) > limit:            # the transport's own bound, at the caller's limit
                    raise FetchDenied("GitHub response exceeds bounds")
                return body
            if "/pulls/" in path and not path.endswith("/pulls/7"):
                self.denied(path)
            return staged(loop, path, login, limit, accept)
        self.turn.s.answer = answer

    def denied(self, path):
        """What ``trusted_fetch._request`` raises for GitHub's ``self.status``."""
        import urllib.error
        try:
            raise urllib.error.HTTPError(path, self.status, "no", {}, None)
        except urllib.error.HTTPError as exc:
            exc.close()        # as the transport does: it holds a response open
            raise FetchDenied("GitHub response unavailable") from exc

    def start(self, *argv, typed=(), env=None, again=False):
        """``(exit status, output)`` for ``hermes dk start ARGV`` with ``typed`` at the keyboard.

        Each run starts with nothing kept from the one before, as on a host that has not run
        it, unless ``again``: then it is the same person coming back (``test_start_resume``)."""
        keys = list(typed)
        if not again:
            start_resume.forget()

        def ask(kind):
            def read(prompt=""):
                self.prompts.append((kind, prompt.strip()))
                if not keys:
                    raise EOFError
                key = keys.pop(0)
                if key is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return key() if callable(key) else key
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
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.prompts, [
            ("shown", REPO_Q), ("hidden", TOKEN_Q), ("shown", PR_Q),
            ("shown", "Continue? [y/N]:")])
        # The token comes before the number so the open pull requests can be shown to pick from.
        self.assertIn("   Open pull requests in acme/widgets, most recently updated first:\n"
                      "     #7      Fix the parser  (mona)\n", out)
        self.assertLess(out.index("Open pull requests in"), out.index("one reviewer turn on"))
        self.assertIn("== the review it would post: REQUEST_CHANGES ==", out)
        self.assertIn("Nothing was posted to GitHub and nothing was installed.", out)
        self.assertLess(out.index("Step 0. Check this host"), out.index("Step 1. See one review"))
        self.assertLess(out.index("this host can run a sandboxed turn"),
                        out.index("== the review it would post"))
        self.assertEqual(self.setups, [])

    def test_the_ladder_it_prints_is_the_step_list(self):
        _code, out = self.start(typed=["acme/widgets", TOKEN, "7", "n"])
        # The rungs, the one after "fix" among them (#3378); the whole install is the other way in.
        rungs = wizard_steps.STEPS[:-1]
        self.assertEqual([step.key for step in rungs], ["preflight", "try", "review", "fix", "finish"])
        for number, step in enumerate(rungs):
            self.assertIn(f"  {number}. {step.title}: {step.result}.\n", out)
        for part in wizard_finish.PARTS:               # the finish step's further parts, under it
            self.assertIn(f"     Then, if you want it, {part.title.lower()}: {part.result}.\n", out)
        self.assertLess(out.index("  4. Finish the loop"), out.index("Then, if you want it, label new issues"))
        self.assertIn("  Or all at once, with webhooks: install a loop with `hermes dk setup`.\n", out)
        self.assertNotIn("4. Install a loop", out)
        self.assertNotIn("5. ", out)
        self.assertEqual(out.count("Finish the loop: "), 1)
        self.assertIn(f"It needs {wizard_steps.step('review').needs}.", out)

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
        code, out = self.start(typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual(code, 2)
        self.assertEqual(self.prompts, [])
        self.assertIn("  ✗ bwrap:installed: bwrap is not in /usr/bin:/bin\n", out)
        self.assertIn("Fix the above and run `hermes -p default dk start` again; nothing was "
                      "asked or changed.", out)          # #2978: a sticky other profile aside
        self.assertNotIn("Step 1.", out)
        self.assertEqual(self.c.asked, [a for a in self.c.asked if a[0] == "runtime"])

    def test_a_typo_at_the_keyboard_is_asked_again_and_three_end_it(self):
        code, out = self.start(typed=["widgets", "acme/widgets", TOKEN, "seven", "0", "7", "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual([p for _k, p in self.prompts][:6],
                         [REPO_Q, REPO_Q, TOKEN_Q, PR_Q, PR_Q, PR_Q])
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
                ((), ["acme/widgets", ""], "GitHub token that can read it: not given.", 2),
                ((), ["acme/widgets", TOKEN, ""], "Pull request number: not given.", 3),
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
            self.assertNotIn("Open pull requests", out, "the number was given: nothing to pick")
        self.assertEqual(self.lists, [])
        self.prompts.clear()
        code, out = self.start(typed=["acme/widgets", TOKEN, "#7", "n"])
        self.assertEqual(code, 0, out)
        code, out = self.start("--repo", "https://github.com/acme/widgets/pull/7",
                               typed=[TOKEN, "n"])
        self.assertEqual(code, 0, out)

    def test_an_address_given_for_the_number_may_change_the_repository_and_says_so(self):
        self.turn.s.pr["base"]["repo"] = {"full_name": "acme/gadgets"}
        self.turn.s.pr["head"]["repo"] = {"full_name": "acme/gadgets"}
        code, out = self.start(typed=["acme/widgets", TOKEN, "github.com/acme/gadgets/pull/7", "n"])
        self.assertEqual(code, 0, out)
        self.assertIn("   taking repo acme/gadgets from that\n", out)
        self.assertIn("one reviewer turn on acme/gadgets#7.", out)
        self.assertIn("`hermes dk setup --repo acme/gadgets`", out)

    def test_ctrl_c_at_a_prompt_or_in_the_turn_ends_it_in_one_line(self):
        for typed, agent in ((["acme/widgets", KeyboardInterrupt], None),
                             (["acme/widgets", TOKEN, KeyboardInterrupt], None),
                             (["acme/widgets", TOKEN, "7"], mock.Mock(side_effect=KeyboardInterrupt))):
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
        self.assertIn(STOPPING, out)

    def test_a_typed_token_is_never_shown_and_is_gone_afterwards(self):
        held = []

        def agent(sock):
            held.extend((p.stat().st_mode & 0o777, p.read_text())
                        for s in self.c.scratch for p in s.glob("token"))
            return test_try_turn.broker_ipc.request(
                "review", verdict="REQUEST_CHANGES", socket_path=sock,
                body=f"I found {TOKEN}\n\nNot verified: nothing")
        self.turn.agent = agent
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "n"])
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
        keys = ["acme/widgets"]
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
            code, out = self.start(typed=["acme/widgets", TOKEN, "7", "vex", "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual([p for _k, p in self.prompts][:4], [
            REPO_Q, TOKEN_Q, PR_Q, PROFILE_Q])
        # About to be asked, the person is told what to choose from, not which flag to pass.
        self.assertIn("  ✗ profile: profile default has no model configured\n"
                      "      fix: profiles here: vex\n", out)
        self.assertNotIn("--reviewer-profile", out.split("Continue?")[0].split("When you")[0]
                         .split("That worked")[0])
        self.assertEqual([a for a in self.c.asked if a[0] == "profile"],
                         [("profile", "default", "reviewer"), ("profile", "vex", "reviewer")])

    def test_the_list_shows_what_github_gave_cleaned_and_says_when_there_are_more(self):
        self.open = [{"number": 7, "title": "Fix the parser", "user": {"login": "mona"}},
                     {"number": 12, "title": "x" * 90, "user": {"login": "not a login"},
                      "draft": True},
                     {"number": 3, "title": f"line one\nPull request number: 99 \x1b[2J{TOKEN}",
                      "user": None}] + [{"number": n, "title": "t"} for n in range(20, 28)]
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "n"])
        self.assertEqual(code, 0, out)
        path, login, limit = self.lists[0]
        self.assertEqual(path, "/repos/acme/widgets/pulls?state=open&sort=updated&direction=desc"
                               "&per_page=11")
        self.assertEqual((login, len(self.lists)), ("try", 1))
        self.assertGreater(limit, 256 * 1024, "a page of GitHub's list entries is large")
        shown = out.split("most recently updated first:\n")[1].split("  one reviewer turn")[0]
        lines = shown.splitlines()
        self.assertEqual(lines[:3], [
            "     #7      Fix the parser  (mona)",
            "     #12     " + "x" * 69 + "…  (draft)",          # not a login: not shown as one
            "     #3      line one Pull request number: 99 [2J[REDACTED]"])   # one line, no ESC
        self.assertEqual(len(lines), 11, "ten, and a line saying there are more")
        self.assertIn("… and more: these are the 10 most recent. Any open one's number works.",
                      lines[-1])
        self.assertNotIn("#27 ", shown)
        self.assertNotIn(TOKEN, out)

    def test_a_repository_the_token_cannot_list_ends_it_with_what_github_said(self):
        self.open = None
        for self.status, said in (
                (401, "GitHub did not accept this token"),
                (403, "GitHub refused this token (no access to it, or the token's rate limit is "
                      "spent)"),
                (404, "GitHub shows nothing there to this token (a typo, or private and the "
                      "token cannot see it)"),
                (500, "GitHub response unavailable")):
            self.prompts.clear()
            code, out = self.start(typed=["acme/widgets", TOKEN, "7"])
            self.assertEqual(code, 2)
            self.assertIn(f"   can't read acme/widgets with this token: {said}\n", out)
            self.assertEqual([p for _k, p in self.prompts], [REPO_Q, TOKEN_Q])
            self.assertEqual(self.c.asked, [a for a in self.c.asked if a[0] == "runtime"],
                             "no profile was resolved")
            self.assertFalse("answer" in self.turn.seen)

    def test_no_open_pull_request_ends_it_before_anything_else_is_asked(self):
        self.open = []
        code, out = self.start(typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual(code, 2)
        self.assertIn("   acme/widgets has no open pull request this token can see, and a review "
                      "needs one.\n", out)
        self.assertEqual([p for _k, p in self.prompts], [REPO_Q, TOKEN_Q])

    def test_a_number_the_token_cannot_read_is_asked_again_and_a_flag_is_not(self):
        code, out = self.start(typed=["acme/widgets", TOKEN, "8", "7", "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual([p for _k, p in self.prompts][:4], [REPO_Q, TOKEN_Q, PR_Q, PR_Q])
        self.assertIn("   can't read acme/widgets#8 with this token: GitHub shows nothing there "
                      "to this token", out)
        self.assertIn("one reviewer turn on acme/widgets#7.", out)

        self.prompts.clear()
        self.turn.seen = {}
        code, out = self.start(typed=["acme/widgets", TOKEN, "8", "9", "10", "7"])
        self.assertEqual((code, self.left), (2, ["7"]), "three in all, as for a typo")

    def test_typos_and_unreadable_numbers_share_the_three_tries(self):
        # One budget for the question, whatever is wrong with each answer (#2929 review F1).
        for typed in (["x", "8", "y", "7"], ["8", "x", "9", "7"], ["x", "y", "8", "7"]):
            self.prompts.clear()
            self.turn.seen = {}
            code, out = self.start(typed=["acme/widgets", TOKEN, *typed])
            self.assertEqual((code, self.left), (2, ["7"]), typed)
            self.assertEqual([p for _k, p in self.prompts], [REPO_Q, TOKEN_Q] + [PR_Q] * 3)
            self.assertFalse("answer" in self.turn.seen)
        code, out = self.start(typed=["acme/widgets", TOKEN, "x", "8", "7", "n"])
        self.assertEqual(code, 0, "the third try is still a try")

    def test_an_unreadable_address_at_the_number_prompt_leaves_the_repository_as_it_was(self):
        # Asked again, like anything else typed there that is no answer. #2930 asked for a stop
        # here; the maintainer decided on the re-ask (his comment on PR #2929: "asked again, same
        # as a bad number. The repository must not change on a refused answer"). So what must not
        # happen is the address's repository sticking: a number picked from the list shown for
        # acme/widgets would then be read in another repository.
        code, out = self.start(typed=["acme/widgets", TOKEN,
                                      "https://github.com/acme/gadgets/pull/8", "7", "n"])
        self.assertEqual(code, 0, out)
        self.assertIn("   can't read acme/gadgets#8 with this token: ", out)
        self.assertNotIn("taking repo acme/gadgets", out)
        self.assertIn("one reviewer turn on acme/widgets#7.", out)
        self.assertIn("`hermes dk setup --repo acme/widgets`", out)
        self.assertEqual([p for _k, p in self.prompts][:4], [REPO_Q, TOKEN_Q, PR_Q, PR_Q])

    def test_a_list_larger_than_its_bound_ends_it_before_anything_else(self):
        self.open = [{"number": 7, "title": "t" * (4 * 1024 * 1024 + 1)}]   # the bound, written out
        code, out = self.start(typed=["acme/widgets", TOKEN, "7"])
        self.assertEqual(code, 2)
        self.assertIn("   can't read acme/widgets with this token: GitHub response exceeds "
                      "bounds\n", out)
        self.assertEqual([p for _k, p in self.prompts], [REPO_Q, TOKEN_Q])
        self.assertEqual(self.lists[0][2], 4 * 1024 * 1024)
        self.assertFalse("answer" in self.turn.seen)

        for argv, typed in ((("--repo", "acme/widgets", "--pr", "8"), [TOKEN, "7"]),
                            ((), ["acme/widgets#8", TOKEN, "7"])):
            self.prompts.clear()
            self.c.asked.clear()
            code, out = self.start(*argv, typed=typed)
            self.assertEqual((code, self.left), (2, ["7"]), out)
            self.assertIn("can't read acme/widgets#8 with this token", out)
            self.assertNotIn("Open pull requests", out)
            self.assertEqual([a for a in self.c.asked if a[0] == "profile"], [])
        self.assertFalse("answer" in self.turn.seen)

    def test_a_pull_request_try_cannot_name_is_said_before_a_profile_or_a_sandbox(self):
        self.turn.s.pr["state"] = "closed"
        code, out = self.start("--yes", "--repo", "acme/widgets", "--pr", "7",
                               env={"GH_TOKEN": TOKEN})
        self.assertEqual(code, 2)
        self.assertIn("   --pr: can't read acme/widgets#7 with this token: PR unavailable or "
                      "closed\n", out)
        self.assertEqual([a for a in self.c.asked if a[0] == "profile"], [])
        self.assertEqual(self.lists, [], "with flags nothing is listed")

    def test_no_usable_profile_stops_before_a_turn_and_after_the_pull_request_was_read(self):
        self.c.profile_error = "profile default has no model configured"
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "Nope", "-nah", "no way", "left"])
        self.assertEqual(code, 2)
        self.assertEqual([p for _k, p in self.prompts], [REPO_Q, TOKEN_Q, PR_Q] + [PROFILE_Q] * 3)
        self.assertEqual(self.left, ["left"])
        self.assertFalse("answer" in self.turn.seen)
        # None of those is a name Hermes could be given, so nothing was offered or run.
        self.assertEqual(out.count("A profile's name is lowercase letters, digits, - and _"), 3)
        self.assertNotIn("Run that now?", out)

    def hermes(self, status: dict | None = None) -> pathlib.Path:
        """A stand-in ``hermes`` on this run's PATH lookup: it logs its arguments, gives the
        profile a model when asked to pick one, and exits with ``status[first argument]``.
        Resolution then follows it: a profile has a model once ``model`` ran for it."""
        root = self.turn.root
        log, script = root / "hermes.log", root / "hermes"
        script.write_text(f"""#!{sys.executable}
import json, os, pathlib, sys
argv = sys.argv[1:]
with open({str(log)!r}, "a") as out:
    out.write(" ".join(argv) + "\\n")
status = json.loads({json.dumps(json.dumps(status or {}))})
# Which profile a command is for, as Hermes decides it (hermes_cli/main.py,
# _apply_profile_override): the one named with -p; with none, the one last chosen with
# `hermes profile use`, kept in <root>/active_profile; else the default.
home = pathlib.Path(os.environ["HERMES_HOME"])
root = home.parent.parent if home.parent.name == "profiles" else home
sticky = root / "active_profile"
if argv[0] == "-p":
    acting, rest = argv[1], argv[2:]
else:
    acting, rest = (sticky.read_text().strip() if sticky.exists() else "default"), argv
verb = rest[0]
if verb == "model" and not status.get(verb):
    pathlib.Path({str(root)!r}, "modelled-" + acting).touch()
if verb == "profile" and not status.get(verb):
    made = root / "profiles" / rest[2]
    made = pathlib.Path(status["elsewhere"]) / rest[2] if status.get("elsewhere") else made
    made.mkdir(parents=True, exist_ok=True)
    (made / "config.yaml").write_text("model: {{}}\\n")
    pathlib.Path({str(root)!r}, "made-from-" + acting).touch()
sys.exit(status.get(verb, 0))
""")
        script.chmod(0o755)
        from diaktoros import config
        import shutil
        self.addCleanup(shutil.rmtree, config.profiles_root() / "rev", True)

        def resolve(profile, seat, settings):
            self.c.asked.append(("profile", profile, seat))
            if not (root / f"modelled-{profile}").exists():
                raise seat_model.SeatModelError(f"profile {profile} has no model configured")
            return self.c.reviewer
        self.c.resolve = resolve
        self.env = {"DIAKTOROS_HERMES": str(script)}
        return log

    def ran(self, log) -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    def test_a_new_profile_is_made_by_hermes_and_the_review_goes_on(self):
        log = self.hermes()
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "", "n"], env=self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.ran(log), ["-p default profile create rev", "-p rev model"])
        self.assertEqual([p for _k, p in self.prompts],
                         [REPO_Q, TOKEN_Q, PR_Q, PROFILE_Q, "Run that now? [Y/n]:",
                          "Continue? [y/N]:"])
        self.assertIn("   Hermes can create it and choose its model now: hermes -p default profile create rev; "
                      "then hermes -p rev model\n   What you type there goes to Hermes. Diaktoros "
                      "does not see it or keep it.\n", out)
        self.assertLess(out.index("   $ hermes -p default profile create rev"),
                        out.index("   $ hermes -p rev model"))
        self.assertLess(out.index("   $ hermes -p rev model"),
                        out.index("== the review it would post"))
        self.assertEqual([a[1] for a in self.c.asked if a[0] == "profile"], ["default", "rev", "rev"])

    def test_a_profile_that_is_there_only_has_its_model_chosen(self):
        log = self.hermes()
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "vex", "y", "n"], env=self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.ran(log), ["-p vex model"])
        self.assertIn("   Hermes can choose its model now: hermes -p vex model\n", out)
        self.ran(log) and log.unlink()
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "default", "", "n"], env=self.env)
        self.assertEqual((code, self.ran(log)), (0, ["-p default model"]), out)

    def test_every_command_names_its_profile_so_a_usual_profile_is_not_the_one_changed(self):
        # Review F6 on #2943: Hermes gives a command that names no profile the one last chosen
        # with `hermes profile use`. A bare `hermes model` for the default profile set that
        # profile's model instead, and the default stayed without one.
        from diaktoros import config
        log = self.hermes()
        usual = config.home() / "active_profile"
        usual.write_text("vex\n")
        self.addCleanup(usual.unlink, missing_ok=True)
        root = self.turn.root
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "default", "", "n"], env=self.env)
        self.assertEqual((code, self.ran(log)), (0, ["-p default model"]), out)
        self.assertEqual(((root / "modelled-default").exists(), (root / "modelled-vex").exists()),
                         (True, False), "the default profile's model was set, not the usual one's")
        log.unlink()
        (root / "modelled-default").unlink()
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "", "n"], env=self.env)
        self.assertEqual((code, self.ran(log)),
                         (0, ["-p default profile create rev", "-p rev model"]), out)
        self.assertTrue((root / "made-from-default").exists())
        self.assertFalse((root / "made-from-vex").exists(), "not made from the usual profile")
        self.assertEqual(((root / "modelled-rev").exists(), (root / "modelled-vex").exists()),
                         (True, False))

    def test_after_a_create_that_worked_the_by_hand_line_names_only_what_is_left(self):
        # Issue #2945: when the picker failed after the profile was made, the by-hand line
        # said to create the profile again, which Hermes refuses for one that exists.
        log = self.hermes({"model": 3})
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "", "rev", "n"],
                               env=self.env)
        self.assertEqual(code, 2, out)
        self.assertEqual(self.ran(log), ["-p default profile create rev", "-p rev model"])
        self.assertIn("   `hermes -p rev model` exited with status 3.\n   Then run `hermes -p default dk "
                      "start` again. By hand: hermes -p rev model\n", out)
        self.assertIn("   Hermes can choose its model now: hermes -p rev model\n", out,
                      "asked again, the profile is there and only the picker is offered")

    def test_saying_no_runs_nothing_and_says_what_to_run_by_hand(self):
        # #2947: the restart names the default profile; a bare one would launch a sticky other.
        log = self.hermes()
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "n", "rev", "no", "rev",
                                      "N", "left"], env=self.env)
        self.assertEqual((code, self.ran(log), self.left), (2, [], ["left"]), out)
        self.assertEqual(out.count("   Then run `hermes -p default dk start` again. By hand: hermes -p default "
                                   "profile create rev; then hermes -p rev model\n"), 3)
        self.assertFalse("answer" in self.turn.seen)

    def test_a_hermes_command_that_fails_stops_there_and_the_profile_is_asked_for_again(self):
        log = self.hermes({"profile": 1})
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "", "vex", "", "n"],
                               env=self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.ran(log), ["-p default profile create rev", "-p vex model"],
                         "no model was chosen for a profile that was not made")
        self.assertIn("   `hermes -p default profile create rev` exited with status 1.\n   Then run `hermes -p default "
                      "dk start` again. By hand: hermes -p default profile create rev; then hermes -p rev "
                      "model\n", out)

    def test_a_hermes_that_cannot_be_started_is_a_failed_command_not_a_traceback(self):
        # Review F5 on #2943: found on PATH and then gone, or not runnable, raised OSError.
        log = self.hermes()
        gone = self.turn.root / "no-such-hermes"
        blocked = self.turn.root / "not-executable"
        blocked.write_text("#!/bin/sh\n")
        for path, kind in ((gone, "FileNotFoundError"), (blocked, "PermissionError")):
            code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "", "rev", "n"],
                                   env={"DIAKTOROS_HERMES": str(path)})
            self.assertEqual(code, 2, out)
            self.assertIn(f"   `hermes -p default profile create rev` could not be started ({kind}).\n"
                          "   Then run `hermes -p default dk start` again. By hand:", out)
            self.assertNotIn("Traceback", out)
        self.assertEqual(self.ran(log), [])

    def test_the_end_of_input_at_the_offer_runs_nothing_and_ends_like_any_other_prompt(self):
        # Review F3: Ctrl-D at "Run that now?" raised EOFError out of the wizard.
        log = self.hermes()
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev"], env=self.env)
        self.assertEqual((code, self.ran(log)), (2, []), out)
        self.assertEqual([p for _k, p in self.prompts][-3:],
                         [PROFILE_Q, "Run that now? [Y/n]:", PROFILE_Q])
        self.assertIn("By hand: hermes -p default profile create rev; then hermes -p rev model", out)
        self.assertNotIn("Traceback", out)

    def at_the_offer(self, change):
        """Typed answers in which ``change()`` happens while "Run that now?" is on screen."""
        def agree():
            change()
            return ""
        return agree

    def test_what_runs_is_what_was_shown_when_the_profile_appears_meanwhile(self):
        # Review F4: the commands were worked out again after the answer, so a profile that
        # appeared (or went) in between ran something other than what was shown and agreed to.
        from diaktoros import config
        log = self.hermes()
        made = config.profiles_root() / "rev"

        def appear():
            made.mkdir(parents=True)
            (made / "config.yaml").write_text("model: {}\n")
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", self.at_the_offer(appear),
                                      "n"], env=self.env)
        self.assertEqual(code, 0, out)
        self.assertIn("Hermes can create it and choose its model now: hermes -p default profile create rev; "
                      "then hermes -p rev model", out)
        self.assertEqual(self.ran(log), ["-p default profile create rev", "-p rev model"])

    def test_what_runs_is_what_was_shown_when_the_profile_goes_meanwhile(self):
        import shutil
        from diaktoros import config
        log = self.hermes()
        vex = config.profiles_root() / "vex"
        kept = self.turn.root / "vex-kept"
        self.addCleanup(lambda: kept.exists() and shutil.move(str(kept), str(vex)))
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "vex",
                                      self.at_the_offer(lambda: shutil.move(str(vex), str(kept))),
                                      "n"], env=self.env)
        self.assertIn("Hermes can choose its model now: hermes -p vex model\n", out)
        self.assertEqual(self.ran(log), ["-p vex model"], "no profile was created unasked")

    def test_from_a_named_launch_profile_nothing_runs_and_what_to_run_is_said(self):
        # #2944 (decision changed after the review of #3170): Hermes keeps its profiles under its
        # root, Diaktoros under its launch home. Started from a named profile the two disagree,
        # so the command is refused before anything is asked or run, with what to run instead.
        from diaktoros import config
        log = self.hermes()
        launch = self.turn.root / "hermes-root" / "profiles" / "launch"
        launch.mkdir(parents=True)
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "rev", "rev", "left"],
                               env={**self.env, "HERMES_HOME": str(launch)})
        self.assertEqual((code, self.ran(log)), (2, []), out)
        self.assertIn("Diaktoros was started from the named Hermes profile 'launch'. For now it "
                      "runs only from the default profile", out)
        self.assertIn("Run it as `hermes -p default dk ...` instead.", out)
        self.assertEqual(self.left[0], "acme/widgets", "nothing was asked")
        self.assertNotEqual(config.home(), launch, "the env was put back")

    def test_a_profile_hermes_made_somewhere_diaktoros_does_not_read_stops_before_the_picker(self):
        elsewhere = self.turn.root / "elsewhere"
        log = self.hermes({"elsewhere": str(elsewhere)})
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "", "rev", "n"],
                               env=self.env)
        self.assertEqual(code, 2, out)
        self.assertTrue((elsewhere / "rev" / "config.yaml").exists())
        self.assertEqual(self.ran(log), ["-p default profile create rev"], "the picker was not run")
        self.assertIn("   Hermes made profile rev, but not under ", out)
        self.assertIn("where Diaktoros looks for it. Nothing more was run. If you do not want "
                      "that profile: `hermes profile delete rev`.", out)

    def test_a_profile_hermes_left_without_a_model_is_asked_for_again_three_times_in_all(self):
        log = self.hermes()
        (self.turn.root / "hermes").write_text(
            (self.turn.root / "hermes").read_text().replace(".touch()", ".exists()"))
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "vex", "", "vex", "", "vex", "",
                                      "left"], env=self.env)
        self.assertEqual((code, self.left), (2, ["left"]), out)
        self.assertEqual(self.ran(log), ["-p vex model"] * 3)
        self.assertEqual(out.count("profile vex has no model configured"), 6, "before and after")
        self.assertFalse("answer" in self.turn.seen)

    def test_with_no_hermes_to_run_the_commands_are_named_and_nothing_is_asked(self):
        self.hermes()
        with mock.patch.object(start_profile.cli_common, "_hermes_bin", return_value=None):
            code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", "rev", "rev", "left"])
        self.assertEqual((code, self.left), (2, ["left"]), out)
        self.assertIn("   There is no `hermes` on PATH here to run that with.\n   Then run `hermes -p default "
                      "dk start` again. By hand: hermes -p default profile create rev; then hermes -p rev "
                      "model\n", out)
        self.assertNotIn("Run that now?", out)

    def test_nothing_is_offered_without_a_person_or_for_a_profile_given_as_a_flag(self):
        log = self.hermes()
        token = self.turn.root / "tok"
        token.write_text(TOKEN)
        flags = ("--repo", "acme/widgets", "--pr", "7", "--token-file", str(token))
        for argv, typed in ((("--yes", *flags), []), ((*flags, "--reviewer-profile", "rev"), [""])):
            code, out = self.start(*argv, typed=typed, env=self.env)
            self.assertEqual((code, self.ran(log)), (2, []), out)
            self.assertNotIn("Run that now?", out)

    def test_ctrl_c_inside_hermes_ends_the_wizard_in_one_line(self):
        self.hermes()
        with mock.patch.object(start_profile.subprocess, "run", side_effect=KeyboardInterrupt):
            code, out = self.start(typed=["acme/widgets", TOKEN, "7", "rev", ""], env=self.env)
        self.assertEqual(code, 130, out)
        self.assertNotIn("Traceback", out)
        self.assertFalse("answer" in self.turn.seen)

    def test_a_profile_given_as_a_flag_that_has_no_model_gets_the_flags_fix_and_no_question(self):
        self.c.profile_error = "profile nope has no model configured"
        code, out = self.start("--reviewer-profile", "nope", typed=["acme/widgets", TOKEN, "7", "vex"])
        self.assertEqual(code, 2)
        self.assertEqual([p for _k, p in self.prompts], [REPO_Q, TOKEN_Q, PR_Q])
        self.assertIn("fix: pass --reviewer-profile NAME (profiles here: vex), or create one "
                      "with `hermes profile create NAME`", out)

    def test_anything_but_yes_to_the_next_step_runs_nothing_and_says_both_ways_on(self):
        """What yes does is the review step's: ``test_start_review``."""
        for no in ("n", "", "no", "maybe"):
            code, out = self.start(typed=["acme/widgets", TOKEN, "7", no])
            self.assertEqual((code, self.setups), (0, []), no)
            self.assertIn(STOPPING, out)

    def test_a_turn_with_no_review_is_not_followed_by_an_offer(self):
        self.turn.agent = lambda sock: None
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "y"])
        self.assertEqual(code, 1)
        self.assertIn("The next step is offered once this one has worked.", out)
        self.assertNotIn("Continue?", " ".join(p for _k, p in self.prompts))
        self.assertEqual(self.setups, [])
        self.assertEqual(self.left, ["y"])

    def test_declining_leaves_the_hermes_home_as_try_leaves_it(self):
        before = test_try_command.tree(self.c.home)
        self.assertEqual(self.start(typed=["acme/widgets", TOKEN, "7", "n"])[0], 0)
        self.assertEqual(test_try_command.tree(self.c.home), before)
        self.assertFalse([p for p in [*self.c.scratch, *self.turn.scratch] if p.exists()])


if __name__ == "__main__":
    unittest.main()
