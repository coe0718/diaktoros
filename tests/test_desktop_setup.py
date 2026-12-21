#!/usr/bin/env python3
"""The first-run wizard's routes for the desktop page (#2967): the steps, where this host is,
the host check, and the command to run. The page takes no token and runs no step."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import json
import pathlib
import shlex
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import config, desktop_api, desktop_setup, wizard_steps  # noqa: E402
from diaktoros.cli import start_command, start_resume, try_command, try_runtimes  # noqa: E402

SECRETS = [ask.key for step in wizard_steps.STEPS for ask in step.asks if ask.secret]


def parsed(command: str) -> dict:
    """What the real ``hermes dk start`` parser makes of a command this module returned."""
    words = shlex.split(command)
    assert words[:3] == ["hermes", "dk", "start"], command
    parser = argparse.ArgumentParser()
    start_command.add_start(parser.add_subparsers())
    return {key: value for key, value in vars(parser.parse_args(["start", *words[3:]])).items()
            if value and key not in ("func", "yes")}


class Command(unittest.TestCase):
    def test_answers_become_the_flags_the_terminal_parses(self):
        got = desktop_setup.command_view("try", {"repo": "https://github.com/acme/widgets/pull/7",
                                                 "reviewer_profile": "it's $(odd) name"})
        self.assertEqual(got["problems"], {})
        self.assertEqual(parsed(got["command"]), {"repo": "acme/widgets", "pr": "7",
                                                  "reviewer_profile": "it's $(odd) name"})
        fix = desktop_setup.command_view("fix", {"repo": "acme/widgets", "review_only": "alice",
                                                 "fixer_profile": "fixer-1"})
        self.assertEqual(parsed(fix["command"]), {"repo": "acme/widgets", "review_only": "alice",
                                                  "fixer_profile": "fixer-1"})
        # What the command will still ask for in the terminal: every token up to that step.
        self.assertEqual([len(desktop_setup.command_view(step, {})["terminal"])
                          for step in ("try", "review", "fix")], [1, 2, 3])
        self.assertEqual(desktop_setup.command_view("try", {})["command"], "hermes dk start",
                         "an answer left out is asked at the keyboard")

    def test_a_wrong_answer_is_said_by_the_terminals_own_rule_and_gives_no_command(self):
        ask = {a.key: a for a in wizard_steps.step("try").asks}
        got = desktop_setup.command_view("try", {"repo": "acme/widgets", "pr": "seven"})
        self.assertEqual(got, {"step": "try", "command": "", "terminal": got["terminal"],
                               "problems": {"pr": wizard_steps.problem(ask["pr"], "seven")}})
        self.assertEqual(desktop_setup.command_view("try", {"repo": "#7"})["problems"],
                         {"repo": wizard_steps.problem(ask["repo"], "#7")},
                         "a number is no answer to the repository, whatever else it is")
        self.assertEqual(desktop_setup.command_view("try", {"pr": "ow!ner/name#7"})["problems"],
                         {"pr": wizard_steps.problem(ask["repo"], "ow!ner/name")},
                         "an address is checked in every answer it gives")
        for bad in ("acme/widgets\n--yes", "a" * 201, 7, ["acme/widgets"]):
            self.assertEqual(desktop_setup.command_view("try", {"repo": bad}),
                             {"step": "try", "command": "", "terminal": got["terminal"],
                              "problems": {"repo": "one line of at most 200 characters"}})
        self.assertNotIn("review_only", desktop_setup.command_view("try", {})["problems"])

    def test_a_token_is_refused_and_is_in_nothing_that_comes_back(self):
        self.assertEqual(sorted(SECRETS), ["fixer_token", "reviewer_token", "token"])
        for key in SECRETS:
            for value in ("ghp_THESECRETVALUE", ""):
                with self.assertRaises(desktop_api.BadRequest) as refused:
                    desktop_setup.command_view("fix", {"repo": "acme/widgets", key: value})
                self.assertEqual(str(refused.exception), desktop_setup.SECRET)
        # A token typed where the repository goes is refused as no repository, and not echoed.
        got = desktop_setup.command_view("try", {"repo": "ghp_THESECRETVALUE"})
        self.assertEqual(got["command"], "")
        self.assertNotIn("THESECRET", json.dumps(got))

    def test_what_is_not_a_step_with_answers_or_not_one_of_its_answers(self):
        for step in ("preflight", "loop", "nope", "", None):
            with self.assertRaises(desktop_api.NotFound):
                desktop_setup.command_view(step, {})
        for given in ({"fixer_profile": "x"}, {"yes": "1"}, {"--repo": "a/b"}, [], "repo", None):
            with self.assertRaises(desktop_api.BadRequest):
                desktop_setup.command_view("try", given)


class Where(unittest.TestCase):
    def view(self, loops=(), kept=None) -> dict:
        with mock.patch.object(config, "readable_loops", return_value=(list(loops), [])), \
                mock.patch.object(start_resume, "load", return_value=kept):
            return desktop_setup.setup_view()

    def states(self, view: dict) -> dict:
        return {step["key"]: step["state"] for step in view["steps"]}

    def test_the_steps_are_the_terminals_and_the_next_follows_the_loops_here(self):
        reviews = {"id": "w", "repo": "acme/widgets", "fixers": [], "seats": {"reviewer": {}}}
        fixes = {"id": "g", "repo": "acme/gadgets", "fixers": ["fixer-bot"],
                 "seats": {"reviewer": {}, "fixer": {}}}
        none = self.view()
        self.assertEqual([{k: v for k, v in step.items() if k != "state"}
                          for step in none["steps"]], wizard_steps.describe())
        self.assertEqual((none["next"], none["loops"], none["kept"], self.states(none)),
                         ("try", [], {}, {"preflight": "check", "try": "next", "review": "later",
                                          "fix": "later", "loop": "other"}))
        one = self.view([reviews])
        self.assertEqual((one["next"], self.states(one)["review"], self.states(one)["fix"],
                          one["loops"]),
                         ("fix", "done", "next", [{"id": "w", "repo": "acme/widgets",
                                                   "fixer": False}]))
        both = self.view([reviews, fixes])
        self.assertEqual((both["next"], self.states(both)["fix"], both["loops"][1]["fixer"]),
                         ("", "done", True))

    def test_what_the_terminal_kept_is_shown_and_nothing_else_of_it(self):
        kept = {"version": 1, "step": "try", "repo": "acme/widgets", "pr": "7", "at": 1.0,
                "reviewer_profile": "", "token": "ghp_NEVERKEPT"}
        self.assertEqual(self.view(kept=kept)["kept"], {"repo": "acme/widgets", "pr": "7"})


class Preflight(unittest.TestCase):
    def view(self, failed) -> dict:
        def redact(text):
            return text.replace("hunter2", "[REDACTED]")
        with mock.patch.object(try_command, "redactor", return_value=redact), \
                mock.patch.object(try_command, "host_check",
                                  return_value=({"python": "/x"}, failed)) as check, \
                mock.patch.object(try_runtimes, "host", return_value=["  needed: Rust at /r",
                                                                      "    – Go: none hunter2"]):
            view = desktop_setup.preflight_view()
        self.assertFalse(check.call_args.args[0].exists(), "its scratch directory is removed")
        return view

    def test_a_ready_host_lists_its_runtimes_and_a_missing_thing_comes_with_its_fix(self):
        self.assertEqual(self.view([]), {"ready": True, "missing": [], "runtimes": [
            "needed: Rust at /r", "– Go: none [REDACTED]"]})
        missing = self.view([("bwrap", "not on PATH hunter2\nsecond line", "apt install bubblewrap")])
        self.assertEqual(missing, {"ready": False, "runtimes": [], "missing": [
            {"name": "bwrap", "detail": "not on PATH [REDACTED] second line",
             "fix": "apt install bubblewrap"}]})

    def test_the_terminal_says_the_same_check(self):
        with mock.patch.object(try_command, "host_check", return_value=({}, [("a", "b", "c")])), \
                mock.patch("builtins.print") as said:
            self.assertIsNone(try_command.host_ready(pathlib.Path("/nowhere"), str))
        self.assertEqual([call.args[0] for call in said.call_args_list],
                         ["  ✗ a: b", "      fix: c"])
        with mock.patch.object(try_command, "host_check", return_value=({"k": 1}, [])):
            self.assertEqual(try_command.host_ready(pathlib.Path("/nowhere"), str), {"k": 1})


if __name__ == "__main__":
    unittest.main()
