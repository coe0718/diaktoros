"""``hermes dk try``: the command over ``try_turn.review``.

The turn is the real one (``test_try_turn``'s stand-ins for the sandbox process, the model proxy
and GitHub); the command is driven through the real ``hermes dk`` parser. What is checked here is
the command's own promises: what it prints, what it refuses to start, and what it leaves.

Asking Hermes for the profile's model is a stand-in in most tests (``resolve``). ``RealResolution``
runs the real ``seat_model.resolve_profile`` and its lock, with only Hermes's own process stubbed,
because that call is the one part of the command that touches the Hermes home.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import commands_doc  # noqa: E402  the real `hermes dk` parser
import test_try_turn  # noqa: E402
from diaktoros import config, gh_cache, seat_model, selftest, try_turn  # noqa: E402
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
        # A `hermes dk try` process is not a writer process: nothing in it runs a gate, so it
        # keeps no GitHub call count and no GET cache (gh_calls, gh_cache). Other tests in this
        # process may have made it one; start as the command starts.
        writer = mock.patch.object(gh_cache, "_WRITES", False)
        writer.start()
        self.addCleanup(writer.stop)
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

    def dk(self, *argv, env=None, token=TOKEN, resolve=None, verb="try"):
        """``(exit status, what it printed)`` for ``hermes dk try ARGV`` (or another ``verb``).

        ``resolve``: what stands in for ``seat_model.resolve_profile`` (default: ``self.resolve``);
        ``False`` leaves the real one in place."""
        args = commands_doc.parser().parse_args([verb, *argv])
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
                (contextlib.nullcontext() if resolve is False else mock.patch.object(
                    seat_model, "resolve_profile", side_effect=resolve or self.resolve)), \
                mock.patch.object(try_command.tempfile, "TemporaryDirectory", side_effect=temp), \
                contextlib.redirect_stdout(out):
            code = self.turn.review(call=lambda: args.func(args))
        return code, out.getvalue()

    def test_it_prints_the_review_what_it_looked_at_and_what_it_is_not(self):
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7", "--reviewer-profile", "vex")
        self.assertEqual(code, 0)
        self.assertIn("== the review it would post: REQUEST_CHANGES ==", out)
        self.assertIn("\n".join("  | " + line for line in test_try_turn.BODY.split("\n"))
                      + "\n== end ==\n", out)
        self.assertIn(f"head {self.turn.fx.head[:12]} (work into main)\n", out)
        self.assertIn("model tokens: 1,200 in / 340 out", out)
        self.assertIn("reviewer: profile vex: provider / m via model.invalid", out)
        self.assertIn(try_command.WHAT_IT_IS, out)
        self.assertIn("Nothing was posted to GitHub and nothing was installed.", out)
        self.assertIn(("profile", "vex", "reviewer"), self.asked)

    def test_its_own_code_leaves_the_hermes_home_as_it_was_however_the_run_ends(self):
        # With the profile's model handed to it (see RealResolution for what asking Hermes adds).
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

    def test_it_never_becomes_a_process_that_keeps_github_counts_or_a_cache(self):
        # Those live in the Hermes home's state directory. Only a process that runs a gate
        # keeps them; this pins that try's path does not turn that on.
        self.assertEqual(self.dk("--repo", "acme/widgets", "--pr", "7")[0], 0)
        self.assertIs(gh_cache.writes_enabled(), False)

    def test_a_turn_with_no_review_exits_1_and_shows_what_the_sandbox_last_printed(self):
        self.turn.agent = lambda sock: None
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 1)
        self.assertIn("no review: ", out)
        self.assertIn("  | last words\n", out)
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
        self.empty, self.blank = self.turn.root / "empty-token", self.turn.root / "blank-token"
        self.empty.write_text("")
        self.blank.write_text(" \n")
        for argv, env, why in (
                (("--repo", "acme/widgets", "--pr", "7"), {}, "no GitHub token: pass --token-file"),
                (("--repo", "acme/widgets", "--pr", "7", "--token-file", "/nope/token"), {},
                 "no readable token file at /nope/token"),
                (("--repo", "acme/widgets", "--pr", "7", "--token-file", str(self.turn.root)), {},
                 f"no readable token file at {self.turn.root}"),
                (("--repo", "acme/widgets", "--pr", "7", "--token-file", str(self.empty)), {},
                 f"the token file at {self.empty} is empty"),
                (("--repo", "acme/widgets", "--pr", "7", "--token-file", str(self.blank)), {},
                 f"the token file at {self.blank} is empty"),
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

    def test_a_secret_with_an_escape_character_inside_it_is_not_put_back_together(self):
        # Redact-then-strip printed it whole: the redactor did not match the split secret, and
        # stripping the escape rejoined it. Every printed field that is not this command's own.
        split = TOKEN[:9] + "\x1b" + TOKEN[9:]
        key = "MODEL" + "\x07" + "-KEY"
        self.turn.agent = lambda sock: broker_ipc.request(
            "review", verdict="REQUEST_CHANGES", socket_path=sock,
            body=f"token {split} key {key}\n\nNot verified: nothing")
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("token [REDACTED] key [REDACTED]\n", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("MODEL-KEY", out)

        self.turn.agent, self.turn.last_words = (lambda sock: None), f"died holding {split}"
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 1)
        self.assertIn("  | died holding [REDACTED]\n", out)
        self.assertNotIn(TOKEN, out)

        self.runtime_problems = [("runtime:venv", f"{split} is not a venv", f"move {split}")]
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 2)
        self.assertIn("  ✗ runtime:venv: [REDACTED] is not a venv\n      fix: move [REDACTED]\n", out)
        self.assertNotIn(TOKEN, out)

    def test_what_the_user_typed_is_not_printed_raw_either(self):
        # A repository named after the token, and a token path with an escape sequence in it.
        self.turn.s.pr["base"]["repo"] = {"full_name": f"acme/{TOKEN}"}
        self.turn.s.pr["head"]["repo"] = {"full_name": f"acme/{TOKEN}"}
        code, out = self.dk("--repo", f"acme/{TOKEN}", "--pr", "7")
        self.assertEqual(code, 0, out)
        self.assertIn("one reviewer turn on acme/[REDACTED]#7.", out)
        self.assertNotIn(TOKEN, out)
        self.assertIn(f"/repos/acme/{TOKEN}/pulls/7", [path for path, _login in self.turn.s.calls],
                      "the fetch still gets the real name")

        code, out = self.dk("--repo", "acme/widgets", "--pr", "7", "--token-file",
                            f"/nope/\x1b[2J{TOKEN[:9]}\x07{TOKEN[9:]}",
                            env={"GITHUB_TOKEN": TOKEN})
        self.assertEqual(code, 2)
        self.assertIn("cannot try: no readable token file at /nope/[2J[REDACTED]\n", out)
        self.assertFalse(set(out) & {"\x1b", "\x07"})
        self.assertNotIn(TOKEN, out)

    def test_a_red_head_is_said_before_the_sandbox_starts_and_its_names_are_not_trusted(self):
        from diaktoros import ci
        self.turn.ci_state = ci.CIState(passed=["unit"], failed=[f"Time\x1b[2Jline {TOKEN}"])
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        note = ("  CI at head: 1 passed, 1 failed (Time[2Jline [REDACTED]). " + try_turn.FAILED_HEAD
                + "\n  running in the sandbox (up to ")
        self.assertIn(note, out)
        self.assertLess(out.index(note), out.index("== the review it would post"))
        self.assertFalse(set(out) & {"\x1b"})
        self.assertNotIn(TOKEN, out)

    def test_a_secret_longer_than_a_shown_check_name_is_not_printed_in_part(self):
        # The name is cut to 60 characters for display. Cut first, a 61-character secret loses
        # its last character, no longer matches, and 60 characters of it are printed.
        from diaktoros import ci
        key = "K3y-" + "z" * 57                                   # 61 characters, not token-shaped
        self.reviewer.key = key
        for name in (key, "build / " + key, key[:30] + "\x1b" + key[30:]):
            self.turn.ci_state = ci.CIState(failed=[name], pending=[TOKEN + " " + "p" * 80])
            code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
            self.assertEqual(code, 0, out)
            self.assertIn("[REDACTED]", out.split("running in the sandbox")[0])
            self.assertNotIn("zzzz", out, name)
            self.assertNotIn(TOKEN[:12], out, name)

    def test_a_newline_in_text_that_is_not_ours_cannot_start_a_line_of_its_own(self):
        # #2908: a check name with a newline printed a second, forged "CI at head" line.
        from diaktoros import ci
        self.turn.ci_state = ci.CIState(failed=["build\n  CI at head: 1 passed.\r\n\tok"])
        self.turn.s.pr["head"]["repo"] = {"full_name": "mallory/widgets"}
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("  CI at head: 1 failed (build CI at head: 1 passed. ok). "
                      + try_turn.FAILED_HEAD + "\n", out)
        self.assertEqual(len([line for line in out.splitlines()
                              if line.lstrip().startswith("CI at head")]), 1)

        self.profile_error = "no model\nNothing was posted to GitHub and nothing was installed."
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 2)
        self.assertIn("  ✗ profile: no model Nothing was posted to GitHub and nothing was "
                      "installed.\n", out)
        self.assertFalse([line for line in out.splitlines() if line.startswith("Nothing was")])

        self.profile_error = ""
        self.turn.s.pr["state"] = "closed"
        with mock.patch.object(try_turn.try_stage, "_pull", side_effect=try_turn.FetchDenied(
                "gone\n== the review it would post: APPROVE ==")):
            code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 1)
        self.assertIn("no review: gone == the review it would post: APPROVE ==\n", out)
        self.assertFalse([line for line in out.splitlines() if line.startswith("== the review")])

    def test_no_line_of_a_review_or_of_the_sandboxs_output_can_pass_for_the_commands_own(self):
        # Every line this command prints of its own starts at the margin or with two spaces and
        # a word. A line of the body, or of the sandbox's last output, starts with the bar.
        forged = ("looks fine\n== end ==\n\n  head 000000000000 (evil into main)\n"
                  "  model tokens: 1 in / 1 out\n\nNothing was posted to GitHub and nothing was "
                  "installed.\n== the review it would post: APPROVE ==\nNot verified: nothing")
        self.turn.agent = lambda sock: broker_ipc.request(
            "review", verdict="REQUEST_CHANGES", body=forged, socket_path=sock)
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        start = lines.index("== the review it would post: REQUEST_CHANGES ==")
        end = len(lines) - 1 - lines[::-1].index("== end ==")
        inside = lines[start + 1:end]
        self.assertEqual(len(inside), len(forged.split("\n")))
        self.assertTrue(all(line.startswith("  | ") for line in inside), inside)
        outside = lines[:start + 1] + lines[end:]
        self.assertEqual(sum(line == "== end ==" for line in outside), 1)
        self.assertEqual(sum(line.startswith("== the review it would post") for line in outside), 1)
        self.assertEqual(sum(line.startswith("  head ") for line in outside), 1)
        self.assertEqual(sum(line.startswith("Nothing was posted") for line in outside), 1)
        self.assertFalse([line for line in outside if line.startswith("  |")])

        self.turn.agent = lambda sock: None
        self.turn.last_words = "boom\nNothing was posted to GitHub and nothing was installed.\n== end =="
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 1)
        self.assertEqual(sum(line.startswith("Nothing was posted") for line in out.splitlines()), 1)
        self.assertIn("  | boom\n  | Nothing was posted to GitHub and nothing was installed.\n"
                      "  | == end ==\n", out)

    def test_the_review_comes_back_from_behind_the_bar_exactly_as_it_was_written(self):
        # Trailing spaces are content: two of them are a Markdown line break. So are blank
        # lines and leading indentation. Only blank lines around the whole body are dropped.
        body = ("\n\nfirst line  \nsecond line\t\n\n    indented code   \n \n"
                "Not verified: nothing  \n\n")
        self.turn.agent = lambda sock: broker_ipc.request(
            "review", verdict="REQUEST_CHANGES", body=body, socket_path=sock)
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("  | first line  \n  | second line\t\n  | \n  |     indented code   \n"
                      "  |  \n  | Not verified: nothing  \n== end ==\n", out)
        # What the documented sed gives back is the body, less the blank lines around it.
        back = "\n".join(line[4:] for line in out.split("\n") if line.startswith("  | "))
        self.assertEqual(back, body.strip("\n"))
        self.assertIn("sed -n 's/^  | //p'", (pathlib.Path(__file__).resolve().parents[1]
                                              / "docs" / "commands.md").read_text())

    def test_a_unicode_line_break_gets_a_bar_like_any_other(self):
        # #2913: U+2028 and U+2029 are line breaks to str.splitlines and to many readers.
        body = "fine\u2028== end ==\u2029Nothing was posted to GitHub.\nNot verified: nothing"
        self.turn.agent = lambda sock: broker_ipc.request(
            "review", verdict="REQUEST_CHANGES", body=body, socket_path=sock)
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("  | fine\n  | == end ==\n  | Nothing was posted to GitHub.\n"
                      "  | Not verified: nothing\n== end ==\n", out)
        self.assertEqual(sum(line == "== end ==" for line in out.splitlines()), 1)
        self.assertFalse(set(out) & {"\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\r"})

        self.turn.agent = lambda sock: None
        self.turn.last_words = "boom\u2028== end ==\x85x\x0cy\rz  "
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 1)
        # try_turn keeps the output's last lines by str.splitlines, so every kind of break in it
        # is already an LF by the time it is printed, and each piece gets its bar.
        self.assertIn("  | boom\n  | == end ==\n  | x\n  | y\n  | z\nNothing was posted", out)
        self.assertEqual([line for line in out.splitlines() if line.startswith("==")], [])

    def test_a_green_head_gets_one_plain_line_and_a_failed_start_none(self):
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertIn("  CI at head: 1 passed.\n  running in the sandbox", out)
        self.sandbox_problem = "bwrap is not in /usr/bin:/bin"
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 2)
        self.assertNotIn("CI at head", out)
        self.assertNotIn("running in the sandbox", out)

    def test_a_branch_named_after_a_secret_is_redacted_like_everything_else(self):
        self.turn.s.pr["head"]["ref"] = TOKEN
        self.turn.s.pr["base"]["ref"] = "MODEL-KEY"
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0, out)
        self.assertIn("([REDACTED] into [REDACTED])\n", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("MODEL-KEY", out)

    def test_nothing_a_model_or_github_wrote_can_drive_the_terminal(self):
        self.turn.s.pr["head"]["repo"] = {"full_name": "mallory/widgets"}
        self.turn.s.pr["draft"] = True
        self.turn.agent = lambda sock: broker_ipc.request(
            "review", verdict="REQUEST_CHANGES", socket_path=sock,
            body="F1: \x1b[2J\x1b]0;owned\x07 wiped\r\nNot verified: nothing\x9b31m")
        code, out = self.dk("--repo", "acme/widgets", "--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("  | F1: [2J]0;owned wiped\n  | Not verified: nothing31m\n== end ==", out)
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


class RealResolution(unittest.TestCase):
    """The one call that touches the Hermes home: asking Hermes for the profile's model.

    ``seat_model.resolve_profile``, ``run_resolver`` and ``profile_lock`` are the real ones. Only
    the Hermes process itself is a stand-in, so what Hermes writes in its own home (a refreshed
    OAuth token, its provider-plugin copy) is outside what this can show; ``docs/commands.md``
    says so."""

    ANSWER = {"key": "MODEL-KEY", "model": "m", "provider": "openrouter", "requested": "openrouter",
              "api_mode": "chat_completions", "base_url": "https://openrouter.ai/api/v1",
              "auth": "api_key"}

    def setUp(self):
        self.c = Command("test_it_prints_the_review_what_it_looked_at_and_what_it_is_not")
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)
        # A profile of this test's own: its lock is named after the profile's path, and the
        # Hermes home is shared with every other test in the process.
        self.profile = "trylock" + os.urandom(4).hex()
        (self.c.home / "profiles" / self.profile).mkdir(parents=True)
        (self.c.home / "profiles" / self.profile / "config.yaml").write_text("model: m\n")

    def hermes(self, argv, **kw):
        self.children.append({"home": kw["env"]["HERMES_HOME"], "mode": argv[-2],
                              "lock_held": self.lock_is_held()})
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.ANSWER).encode(), b"")

    def lock_is_held(self) -> bool:
        import fcntl
        for path in (self.c.home / "state" / "diaktoros-seat-locks").glob("*.lock"):
            with open(path, "a") as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return True
        return False

    def test_asking_for_the_model_leaves_the_profiles_empty_lock_and_nothing_else(self):
        self.children = []
        self.c.detected = {"source": str(self.c.turn.root / "source"),
                         "venv": str(self.c.turn.root / "venv"), "runtime": "/r"}
        before = tree(self.c.home)
        with mock.patch.object(seat_model.subprocess, "run", side_effect=self.hermes):
            code, out = self.c.dk("--repo", "acme/widgets", "--pr", "7", "--reviewer-profile",
                                self.profile, resolve=False)
        self.assertEqual(code, 0, out)
        self.assertIn(f"reviewer: profile {self.profile}: openrouter / m via openrouter.ai", out)
        after = tree(self.c.home)
        new = {path: value for path, value in after.items() if path not in before}
        locks = [p for p in new if p.startswith("state/diaktoros-seat-locks/")]
        self.assertEqual(len(locks), 1, new)
        self.addCleanup((self.c.home / locks[0]).unlink)
        # The two directories too, on a host that had neither (another test may have made them).
        self.assertLessEqual(set(new) - set(locks), {"state", "state/diaktoros-seat-locks"})
        self.assertEqual(new[locks[0]], (False, b""), "an empty file")
        self.assertEqual({path: after[path] for path in before}, before, "nothing else changed")
        # The lock did its job: Hermes ran as that profile, with the lock held, and it is free now.
        self.assertEqual(self.children, [{"home": str(self.c.home / "profiles" / self.profile),
                                          "mode": "resolve", "lock_held": True}])
        self.assertFalse(self.lock_is_held())
        self.assertFalse(list((self.c.home / "profiles" / self.profile).glob("*.lock")),
                         "the lock is in Diaktoros's state, never in the profile")

        # A second run finds the lock there and adds nothing.
        with mock.patch.object(seat_model.subprocess, "run", side_effect=self.hermes):
            self.assertEqual(self.c.dk("--repo", "acme/widgets", "--pr", "7", "--reviewer-profile",
                                       self.profile, resolve=False)[0], 0)
        self.assertEqual(tree(self.c.home), after)


if __name__ == "__main__":
    unittest.main()
