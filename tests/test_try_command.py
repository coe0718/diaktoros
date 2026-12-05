"""``hermes dk try``: the command over ``try_turn.review``.

The turn is the real one (``test_try_turn``'s stand-ins for the sandbox process, the model proxy
and GitHub); the command is driven through the real ``hermes dk`` parser. What is checked here is
the command's own promises: what it prints, what it refuses to start, and that the Hermes home
holds exactly what it held before, however the run ends.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import commands_doc  # noqa: E402  the real `hermes dk` parser
import test_try_turn  # noqa: E402
from diaktoros import config, seat_model, selftest, try_turn  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.cli import try_command  # noqa: E402

TOKEN = "s3cret-" + "x9" * 12          # not shaped like a token: only knowing it redacts it


def tree(root: pathlib.Path) -> dict:
    """Every path under ``root`` with its type, size and bytes: what "nothing changed" means."""
    return {p.relative_to(root).as_posix(): (p.is_dir(), p.read_bytes() if p.is_file() else b"")
            for p in sorted(root.rglob("*"))}


class Command(unittest.TestCase):
    def setUp(self):
        self.turn = test_try_turn.Turn("test_it_returns_the_review_the_agent_submitted_for_the_staged_head")
        self.turn.setUp()
        self.addCleanup(self.turn.doCleanups)
        self.home = config.home()
        (self.home / "profiles" / "vex").mkdir(parents=True, exist_ok=True)
        (self.home / "profiles" / "vex" / "config.yaml").write_text("model: m\n")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home / "profiles", True))
        self.reviewer = self.turn.reviewer
        self.reviewer.describe.return_value = "profile vex: provider / m via model.invalid"
        self.runtime = self.turn.settings              # what check_runtime answers; None = unusable
        self.runtime_problems = []                      # (name, detail, fix) it reports
        self.sandbox_problem = ""
        self.profile_error = ""
        self.asked = []
        self.scratch = []
        # What this host's paths are detected as, asked only when there is no runtime file.
        self.detected = {"source": "/s", "venv": "/v", "runtime": "/r"}
        self.detections = 0

    def check_runtime(self, report, path):
        self.asked.append(("runtime", pathlib.Path(path), pathlib.Path(path).read_text()
                           if pathlib.Path(path).is_file() else None))
        self.private = selftest._private_file(pathlib.Path(path))[0]   # the real check's first rule
        for name, detail, fix in self.runtime_problems:
            report.add("runtime", name, selftest.FAIL, detail.format(path=path),
                       fix.format(path=path))
        return None if self.runtime_problems else self.runtime

    def detect(self):
        self.detections += 1
        return self.detected

    def prerequisites(self, report, native):
        if self.sandbox_problem:
            report.add("bubblewrap", "bwrap:installed", selftest.FAIL, self.sandbox_problem,
                       "install bubblewrap")
        return not self.sandbox_problem

    def resolve(self, profile, seat, settings):
        self.asked.append(("profile", profile, seat))
        if self.profile_error:
            raise seat_model.SeatModelError(self.profile_error)
        return self.reviewer

    def dk(self, *argv, env=None, token=TOKEN):
        """``(exit status, what it printed)`` for ``hermes dk try ARGV``."""
        args = commands_doc.parser().parse_args(["try", *argv])
        out = io.StringIO()
        real_temp = tempfile.TemporaryDirectory

        def temp(*a, **kw):
            made = real_temp(*a, **kw)
            self.scratch.append(pathlib.Path(made.name))
            return made
        environ = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        environ.update({"GH_TOKEN": token} if env is None else env)
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch.object(selftest, "check_runtime", side_effect=self.check_runtime), \
                mock.patch("diaktoros.runtime_detect.detect", side_effect=self.detect), \
                mock.patch.object(selftest, "_sandbox_prerequisites", side_effect=self.prerequisites), \
                mock.patch.object(seat_model, "resolve_profile", side_effect=self.resolve), \
                mock.patch.object(try_command.tempfile, "TemporaryDirectory", side_effect=temp), \
                contextlib.redirect_stdout(out):
            code = self.turn.review(call=lambda: args.func(args))
        return code, out.getvalue()

    def test_it_prints_the_review_what_it_looked_at_and_what_it_is_not(self):
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7", "--reviewer-profile", "vex")
        self.assertEqual(code, 0)
        self.assertIn("== the review it would post: REQUEST_CHANGES ==", out)
        self.assertIn(test_try_turn.BODY, out)
        self.assertIn(f"head {self.turn.fx.head[:12]} (work into main)\n", out)
        self.assertIn("model tokens: 1,200 in / 340 out", out)
        self.assertIn("reviewer: profile vex: provider / m via model.invalid", out)
        self.assertIn(try_command.WHAT_IT_IS, out)
        self.assertIn("Nothing was posted to GitHub and nothing was installed.", out)
        self.assertIn(("profile", "vex", "reviewer"), self.asked)

    def test_the_hermes_home_holds_what_it_held_before_however_the_run_ends(self):
        endings = {
            "a review": (lambda sock: broker_ipc.request(
                "review", verdict="APPROVE", body=test_try_turn.FINE, socket_path=sock), 0),
            "no review": (lambda sock: None, 1),
            "interrupted": (mock.Mock(side_effect=KeyboardInterrupt), None)}
        for name, (agent, status) in endings.items():
            self.turn.agent, self.turn.seen = agent, {}
            before = tree(self.home)
            with self.subTest(name):
                if status is None:
                    with self.assertRaises(KeyboardInterrupt):
                        self.dk("--repo", "acme/widgets", "--pr", "7")
                else:
                    self.assertEqual(self.dk("--repo", "acme/widgets", "--pr", "7")[0], status)
                self.assertEqual(tree(self.home), before)
                self.assertTrue(self.scratch)
                self.assertFalse([p for p in [*self.scratch, *self.turn.scratch] if p.exists()])
            self.scratch.clear()
            self.turn.scratch.clear()

    def test_a_turn_with_no_review_exits_1_and_shows_what_the_sandbox_last_printed(self):
        self.turn.agent = lambda sock: None
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 1)
        self.assertIn("no review: ", out)
        self.assertIn("    last words\n", out)
        self.assertIn("Nothing was posted to GitHub and nothing was installed.", out)
        self.assertNotIn("the review it would post", out)

    def test_a_pull_request_that_cannot_be_staged_exits_1_with_the_reason(self):
        self.turn.s.pr["state"] = "closed"
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual((code, "no review: PR unavailable or closed" in out), (1, True))

    def test_the_token_comes_from_a_file_or_the_environment_and_is_never_shown(self):
        named = self.turn.root / "my-token"
        named.write_text(TOKEN)
        os.chmod(named, 0o600)
        for argv, env in ((("--token-file", str(named)), {}),
                          ((), {"GH_TOKEN": TOKEN}), ((), {"GITHUB_TOKEN": TOKEN})):
            self.turn.agent = lambda sock: broker_ipc.request(
                "review", verdict="REQUEST_CHANGES", socket_path=sock,
                body=f"I found {TOKEN} and MODEL-KEY in the tree.\n\nNot verified: nothing")
            code, out = self.dk("--repo", "acme/widgets", "--pr", "7", *argv, env=env)
            self.assertEqual(code, 0, out)
            self.assertNotIn(TOKEN, out)
            self.assertNotIn("MODEL-KEY", out)
            self.assertIn("I found [REDACTED] and [REDACTED] in the tree.", out)
            self.assertNotIn(TOKEN, self.turn.seen["query"])
        self.assertEqual(named.read_text(), TOKEN)
        flags = {flag for action in commands_doc.verbs(commands_doc.parser())["try"]._actions
                 for flag in action.option_strings}
        self.assertEqual(flags, {"-h", "--help", "--repo", "--pr", "--reviewer-profile", "--token-file",
                                 "--timeout"}, "no flag takes the token itself")

    def test_a_token_from_the_environment_is_held_private_and_only_for_the_run(self):
        held = []

        def agent(sock):
            held.extend((p, p.stat().st_mode & 0o777, p.read_text())
                        for s in self.scratch for p in s.glob("token"))
            return broker_ipc.request("review", verdict="APPROVE", body=test_try_turn.FINE,
                                      socket_path=sock)
        self.turn.agent = agent
        old = os.umask(0)                           # a permissive umask must not widen it
        try:
            self.assertEqual(self.dk("--repo", "acme/widgets", "--pr", "7")[0], 0)
        finally:
            os.umask(old)
        self.assertEqual([(mode, text) for _p, mode, text in held], [(0o600, TOKEN)])
        self.assertFalse(held[0][0].exists())

    def test_without_a_token_or_with_a_bad_target_it_exits_2_before_checking_anything(self):
        for argv, env, why in (
                (("--repo", "acme/widgets", "--pr", "7"), {}, "no GitHub token: pass --token-file"),
                (("--repo", "acme/widgets", "--pr", "7", "--token-file", "/nope/token"), {},
                 "no token file at /nope/token"),
                (("--repo", "acme", "--pr", "7"), None, "--repo is owner/name"),
                (("--repo", "acme/widgets/x", "--pr", "7"), None, "--repo is owner/name"),
                (("--repo", "acme/widgets", "--pr", "0"), None, "--repo is owner/name")):
            self.asked.clear()
            code, out = self.dk(*argv, env=env)
            self.assertEqual((code, why in out), (2, True), out)
            self.assertEqual(self.asked, [])
            self.assertNotIn("answer", self.turn.seen)

    def test_each_thing_missing_is_printed_with_its_fix_and_nothing_is_spent(self):
        self.runtime_problems = [("runtime:venv", "/v lacks bin/hermes", "point venv at Hermes")]
        self.sandbox_problem = "bwrap is not in /usr/bin:/bin"
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 2)
        self.assertIn("  ✗ runtime:venv: /v lacks bin/hermes\n      fix: point venv at Hermes\n", out)
        self.assertIn("  ✗ bwrap:installed: bwrap is not in /usr/bin:/bin\n      fix: install "
                      "bubblewrap\n", out)
        self.assertIn("cannot try until the above is fixed", out)
        self.assertNotIn(("profile", "default", "reviewer"), self.asked)
        self.assertNotIn("answer", self.turn.seen)
        self.assertEqual(self.turn.github, [], "GitHub was not asked anything")

    def test_a_profile_that_gives_no_model_names_the_ones_that_exist(self):
        self.profile_error = "profile default has no model configured"
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 2)
        self.assertIn("  ✗ profile: profile default has no model configured\n"
                      "      fix: pass --reviewer-profile NAME (profiles here: vex), or create one with "
                      "`hermes profile create NAME`\n", out)
        self.assertNotIn("answer", self.turn.seen)

    def test_with_no_runtime_file_the_detected_paths_are_checked_from_a_copy_and_none_is_written(self):
        runtime_file = selftest.runtime_path()
        self.assertFalse(runtime_file.exists())
        found = self.detected = {"source": "/s", "venv": "/v", "runtime": "/r", "go": "/g"}
        code, _out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        _kind, path, content = next(a for a in self.asked if a[0] == "runtime")
        self.assertEqual(json.loads(content), found)
        self.assertTrue(self.private, "the real check refuses a runtime file that is not private")
        self.assertNotEqual(path, runtime_file)
        self.assertTrue(any(path.is_relative_to(s) for s in self.scratch))
        self.assertFalse(runtime_file.exists())
        self.assertFalse(path.exists())

    def test_a_problem_with_a_detected_path_never_points_at_the_copy_that_is_about_to_go(self):
        runtime_file = selftest.runtime_path()
        self.runtime_problems = [("runtime:venv", "{path} names a venv without bin/hermes",
                                  "edit {path}: point venv at Hermes")]
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 2)
        self.assertIn(f"  ✗ runtime:venv: {runtime_file} (not written: these are the paths "
                      "detected on this host) names a venv without bin/hermes\n"
                      f"      fix: edit {runtime_file}: point venv at Hermes\n", out)
        self.assertNotIn("dk-try-cmd-", out)

    def test_with_no_runtime_file_and_no_hermes_to_detect_it_says_what_was_not_found(self):
        runtime_file = selftest.runtime_path()
        self.detected = {"source": "/s"}
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 2)
        self.assertIn(f"  ✗ runtime:detect: no runtime file at {runtime_file}, and this host's "
                      "venv, runtime could not be found\n", out)
        self.assertIn(f"or write {runtime_file} naming them", out)
        self.assertNotIn("dk-try-cmd-", out)
        self.assertFalse([a for a in self.asked if a[0] == "runtime"])
        self.assertFalse(runtime_file.exists())

    def test_a_runtime_file_that_exists_is_the_one_checked_and_is_left_as_it_was(self):
        runtime_file = selftest.runtime_path()
        runtime_file.parent.mkdir(parents=True, exist_ok=True)
        runtime_file.write_text('{"mine": true}')
        self.addCleanup(runtime_file.unlink)
        self.assertEqual(self.dk("--repo", "acme/widgets", "--pr", "7")[0], 0)
        self.assertEqual(self.detections, 0, "a host with a runtime file is not searched")
        self.assertIn(("runtime", runtime_file, '{"mine": true}'), self.asked)
        self.assertEqual(runtime_file.read_text(), '{"mine": true}')

    def test_nothing_a_model_or_github_wrote_can_drive_the_terminal(self):
        self.turn.s.pr["head"]["repo"] = {"full_name": "mallory/widgets"}
        self.turn.s.pr["draft"] = True
        self.turn.agent = lambda sock: broker_ipc.request(
            "review", verdict="REQUEST_CHANGES", socket_path=sock,
            body="F1: \x1b[2J\x1b]0;owned\x07 wiped\r\nNot verified: nothing\x9b31m")
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("F1: [2J]0;owned wiped\nNot verified: nothing31m\n== end ==", out)
        self.assertFalse(set(out) & {"\x1b", "\x07", "\r", "\x9b"})
        self.assertIn("(work into main), from a fork, a draft\n", out)

    def test_a_partial_view_and_paths_left_out_are_said_under_the_review(self):
        self.turn.files = (None, "HTTP 404: Not Found")
        self.turn.fx.tree = {**self.turn.fx.tree, "tree": [
            *self.turn.fx.tree["tree"],
            {"path": "link", "mode": "120000", "type": "blob", "sha": "d" * 40, "size": 3}]}
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("  the reviewer was not shown the whole change: the PR's file list could "
                      "not be read (HTTP 404: Not Found)\n", out)
        self.assertIn("  left out of the sandbox's copy: 1 path(s) (symlinks, submodules)\n", out)

    def test_the_turn_gets_the_given_timeout_or_a_reviewer_turns_budget(self):
        seen = []
        real = try_turn.review

        def review(token_file, **kw):
            seen.append(kw["timeout"])
            return real(token_file, **kw)
        with mock.patch.object(try_turn, "review", side_effect=review):
            self.dk("--repo", "acme/widgets", "--pr", "7")
            self.dk("--repo", "acme/widgets", "--pr", "7", "--timeout", "45")
        self.assertEqual(seen, [config.DEFAULT_TURN_BUDGET_S, 45])


if __name__ == "__main__":
    unittest.main()
