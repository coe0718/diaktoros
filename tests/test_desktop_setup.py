#!/usr/bin/env python3
"""The first-run wizard's routes for the desktop page (#2967): the steps, where this host is,
the host check, and the command to run. The page takes no token and runs no step."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import importlib.util
import json
import pathlib
import shlex
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import (config, desktop_api, desktop_finish, desktop_setup, wizard_finish,  # noqa: E402
                       wizard_steps)
from diaktoros.cli import (start_command, start_declined, start_finish, start_fix_later,  # noqa: E402
                           start_profile, start_resume,
                           try_command, try_runtimes)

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
        dashed = desktop_setup.command_view("try", {"reviewer_profile": "-myprofile"})
        self.assertEqual(dashed["command"], "hermes dk start --reviewer-profile=-myprofile")
        self.assertEqual(parsed(dashed["command"]), {"reviewer_profile": "-myprofile"},
                         "#3283: a value that begins with a dash is still its flag's value")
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
                               "profiles": {},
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
                              "profiles": {},
                              "problems": {"repo": "one line of at most 200 characters"}})
        self.assertNotIn("review_only", desktop_setup.command_view("try", {})["problems"])

    def test_a_token_is_refused_and_is_in_nothing_that_comes_back(self):
        self.assertEqual(sorted(SECRETS), ["fixer_token", "reviewer_token", "token"])
        for key in SECRETS:
            for value in ("ghp_THESECRETVALUE", ""):
                with self.assertRaises(desktop_api.BadRequest) as refused:
                    desktop_setup.command_view("fix", {"repo": "acme/widgets", key: value})
                self.assertEqual(str(refused.exception), desktop_setup.SECRET)
        # A token typed into any box is refused and echoed nowhere, the box that takes any
        # text included (review F1): prefixes also cut short, a key, a long unbroken run.
        free = [ask.key for ask in desktop_setup._asks("fix") if not ask.secret]
        self.assertEqual(sorted(free), ["fixer_profile", "pr", "repo", "review_only",
                                        "reviewer_profile"])
        for pasted in ("ghp_THESECRETVALUE0123456789", "ghp_SHORT", "github_pat_11AAAA_THESECRET",
                       "sk-THESECRET0123456789abcd", "Bearer THESECRET", "x" + "THESECRET" * 5,
                       "see ghs_THESECRET here"):
            for key in free:
                got = desktop_setup.command_view("fix", {key: pasted, "repo": "acme/widgets"}
                                                 if key != "repo" else {key: pasted})
                self.assertEqual((got["command"], got["problems"][key]),
                                 ("", desktop_setup.CREDENTIAL_NAME if key.endswith("_profile")
                                  else desktop_setup.CREDENTIAL), (key, pasted))
                self.assertNotIn("THESECRET", json.dumps(got))
                self.assertNotIn("SHORT", json.dumps(got))
        for fine in ("desk-tools/task-runner", "ask-me/sk-lib", "acme/laughs_out"):      # not a key: no refusal
            self.assertEqual(desktop_setup.command_view("try", {"repo": fine})["problems"], {})
        # Nor is what the caller sent echoed in a refusal: a key, or the step's name.
        for call in (lambda: desktop_setup.command_view("try", {"ghp_THESECRET": "x"}),
                     lambda: desktop_setup.command_view("ghp_THESECRET", {})):
            with self.assertRaises((desktop_api.BadRequest, desktop_api.NotFound)) as refused:
                call()
            self.assertNotIn("THESECRET", str(refused.exception))

    def test_a_profile_named_is_said_to_be_there_or_comes_with_hermes_commands(self):
        # Review of #3373, F3: the terminal checks that the profile exists and offers Hermes's
        # commands for one that does not (start_profile). The page is told the same.
        asked = []

        def exists(name):
            asked.append(name)
            return name == "reviewer-1"
        with mock.patch.object(config, "profile_exists", side_effect=exists):
            there = desktop_setup.command_view("try", {"reviewer_profile": "reviewer-1"})
            missing = desktop_setup.command_view("fix", {"reviewer_profile": "newone",
                                                         "fixer_profile": "reviewer-1"})
            odd = desktop_setup.command_view("try", {"reviewer_profile": "../../etc"})
        self.assertEqual(there["profiles"], {"reviewer_profile": {
            "name": "reviewer-1", "valid": True, "exists": True, "commands": []}})
        self.assertEqual(missing["profiles"], {
            "reviewer_profile": {"name": "newone", "valid": True, "exists": False, "commands": [
                "hermes -p default profile create newone", "hermes -p newone model"]},
            "fixer_profile": {"name": "reviewer-1", "valid": True, "exists": True, "commands": []}})
        self.assertEqual(missing["profiles"]["reviewer_profile"]["commands"],
                         ["hermes " + " ".join(step) for step in start_profile.commands("newone")],
                         "the terminal's own commands, not a second list")
        # A name that cannot be a profile's is asked about nowhere: no path outside is probed.
        self.assertEqual(odd["profiles"], {"reviewer_profile": {
            "name": "../../etc", "valid": False, "exists": False, "commands": []}})
        self.assertNotIn("../../etc", asked)
        self.assertEqual(desktop_setup.command_view("try", {"repo": "acme/widgets"})["profiles"], {})
        # Where profiles live cannot be told under a named launch profile: nothing is said.
        with mock.patch.object(config, "profile_exists", side_effect=config.ConfigError("named")):
            self.assertEqual(desktop_setup.command_view(
                "try", {"reviewer_profile": "reviewer-1"})["profiles"], {})

    def test_what_is_not_a_step_with_answers_or_not_one_of_its_answers(self):
        for step in ("preflight", "loop", "nope", "", None):
            with self.assertRaises(desktop_api.NotFound):
                desktop_setup.command_view(step, {})
        for given in ({"fixer_profile": "x"}, {"yes": "1"}, {"--repo": "a/b"}, [], "repo", None):
            with self.assertRaises(desktop_api.BadRequest):
                desktop_setup.command_view("try", given)


class Where(unittest.TestCase):
    REVIEWS = {"id": "w", "repo": "acme/widgets", "fixers": [], "seats": {"reviewer": {}},
               "ingress": "sweep"}
    FIXES = {"id": "g", "repo": "acme/gadgets", "fixers": ["fixer-bot"],
             "seats": {"reviewer": {}, "fixer": {}}, "ingress": "sweep"}

    def view(self, loops=(), kept=None, offered=("acme/widgets",), finishable=(), no=()) -> dict:
        """``offered``: the repositories whose loop the terminal would offer its fixer.
        ``finishable``: the (repository, part) pairs it would offer a part of the finish step
        for, as the one loop of that repository. ``no``: the (loop id, part) pairs told no."""
        def unfinished(repo, part="adjudicator"):
            mine = [loop for loop in loops if loop["repo"] == repo]
            return (mine[0], b"") if (repo, part) in finishable and len(mine) == 1 else None
        with mock.patch.object(config, "readable_loops", return_value=(list(loops), [])), \
                mock.patch.object(start_finish, "unfinished", side_effect=unfinished), \
                mock.patch.object(start_declined, "has",
                                  side_effect=lambda loop, part: (loop["id"], part) in no), \
                mock.patch.object(start_resume, "peek", return_value=kept), \
                mock.patch.object(config, "sweep_ingress",
                                  side_effect=lambda loop: loop["ingress"] == "sweep"), \
                mock.patch.object(start_fix_later, "reviewing",
                                  side_effect=lambda repo: ({}, b"") if repo in offered else None):
            return desktop_setup.setup_view()

    def states(self, view: dict) -> dict:
        return {step["key"]: step["state"] for step in view["steps"]}

    def test_the_steps_are_the_terminals_and_the_next_follows_the_loops_here(self):
        none = self.view()
        told = [{k: v for k, v in step.items() if k != "state"} for step in none["steps"]]
        finish = next(step for step in told if step["key"] == "finish")
        self.assertEqual(finish["needs"], wizard_steps.FINISH.needs + "; for label new issues: "
                         + wizard_finish.TRIAGE.needs)          # both parts, in one step
        # The finish step is sent every part's asks, each saying whose it is (for the boxes).
        self.assertEqual([(ask["key"], ask["part"]) for ask in finish["asks"]],
                         [("adjudicator_profile", "adjudicator"), ("triage_profile", "triage"),
                          ("triage_author", "triage"), ("triage_labels", "triage")])
        for ask in finish["asks"]:
            self.assertFalse(ask["secret"])
            self.assertTrue(ask["optional"])
        mine = wizard_steps.describe()[4]["asks"]
        self.assertEqual([{k: v for k, v in ask.items() if k != "part"} for ask in finish["asks"][:1]], mine)
        self.assertEqual([dict(step, needs=wizard_steps.step(step["key"]).needs,
                               asks=mine if step["key"] == "finish" else step["asks"]) for step in told],
                         wizard_steps.describe())
        self.assertEqual(none["profiles"], {})
        self.assertEqual((none["next"], none["loops"], none["kept"], self.states(none)),
                         ("try", [], {}, {"preflight": "check", "try": "next", "review": "later",
                                          "fix": "later", "finish": "later", "loop": "other"}))
        one = self.view([self.REVIEWS])
        self.assertEqual((one["next"], self.states(one)), ("fix", {
            "preflight": "check", "try": "done", "review": "done", "fix": "next",
            "finish": "later", "loop": "other"}), "#3284: a rung behind the next one is done, not later")
        self.assertEqual(one["loops"], [{"id": "w", "repo": "acme/widgets", "fixer": False,
                                         "fixer_way": "start",
                                         "fixer_command": "hermes dk start --repo=acme/widgets",
                                         "finish_lacks": [], "finish_declined": [],
                                         "finish_way": "", "finish_command": ""}])
        both = self.view([self.FIXES])
        self.assertEqual((both["next"], self.states(both)["try"], self.states(both)["fix"],
                          both["loops"][0]["fixer"], both["loops"][0]["fixer_command"]),
                         ("", "done", "done", True, ""))
        mixed = self.view([self.FIXES, self.REVIEWS])
        self.assertEqual((mixed["next"], self.states(mixed)["fix"]), ("fix", "next"),
                         "one loop's fixer does not finish another loop's rung")

    def test_the_fixer_rung_is_next_only_where_the_terminal_offers_it(self):
        # #3285: `hermes dk start` offers a fixer to the one loop of a repository, on the
        # sweep. Any other loop that only reviews gets the command that does reach it.
        second = dict(self.REVIEWS, id="w2")
        two = self.view([self.REVIEWS, second], offered=())
        self.assertEqual((two["next"], self.states(two)["fix"]), ("", "blocked"))
        self.assertEqual([(loop["fixer_way"], loop["fixer_command"]) for loop in two["loops"]],
                         [("setup", "hermes dk setup --add-fixer --id=w"),
                          ("setup", "hermes dk setup --add-fixer --id=w2")])
        hooked = self.view([dict(self.REVIEWS, ingress="repo-hooks")], offered=())
        self.assertEqual((hooked["next"], self.states(hooked)["fix"],
                          hooked["loops"][0]["fixer_way"], hooked["loops"][0]["fixer_command"]),
                         ("", "blocked", "sweep", "hermes dk set --loop=w --ingress=sweep"))
        for loop in two["loops"] + hooked["loops"]:          # each is a command the CLI has
            self.assertEqual(shlex.split(loop["fixer_command"])[:2], ["hermes", "dk"])

    def finish(self, loops, **how) -> tuple:
        view = self.view(loops, **how)
        return (view["next"], self.states(view)["finish"],
                [(loop["finish_lacks"], loop["finish_way"], loop["finish_command"])
                 for loop in view["loops"]])

    def test_the_finish_rung_follows_what_the_terminal_would_offer_each_loop(self):
        # #3378 part 4. A loop with a fixer lacks both parts; what is said of it is the
        # terminal's answer (start_finish.unfinished, start_declined.has), not a rule here.
        both, start = ["adjudicator", "triage"], "hermes dk start --repo=acme/gadgets"
        pairs = (("acme/gadgets", "adjudicator"), ("acme/gadgets", "triage"))
        self.assertEqual(self.finish([self.FIXES], finishable=pairs),
                         ("finish", "next", [(both, "start", start)]))
        # The terminal reaches a loop for every part it lacks or for none: a fixture where it
        # answers for one part only is a loop it cannot reach.
        self.assertEqual(self.finish([self.FIXES], finishable=pairs[1:]),
                         ("", "blocked", [(both, "hand", "")]))
        # An earlier rung is next for another loop: one "next" only, and this loop keeps its line.
        self.assertEqual(self.finish([self.FIXES, self.REVIEWS], finishable=pairs),
                         ("fix", "later", [(both, "start", start), ([], "", "")]))
        # Told no to every part it lacks: nothing is offered, and the badge says why.
        no = (("g", "adjudicator"), ("g", "triage"))
        self.assertEqual(self.finish([self.FIXES], finishable=pairs, no=no),
                         ("", "declined", [(both, "declined", "")]))
        self.assertEqual(self.finish([self.FIXES], finishable=pairs, no=no[:1]),    # one no
                         ("finish", "next", [(both, "start", start)]))
        # Not reachable from `hermes dk start`: two loops of one repository.
        twin = dict(self.FIXES, id="g2")
        self.assertEqual(self.finish([self.FIXES, twin], finishable=pairs),
                         ("", "blocked", [(both, "hand", ""), (both, "hand", "")]))
        # #3452 F1: and no more reachable for having been told no, to one part or to both.
        for told in (no, no[:1], (("g", "adjudicator"), ("g2", "triage"))):
            with self.subTest(told=told):
                view = self.view([self.FIXES, twin], finishable=pairs, no=told)
                self.assertEqual((view["next"], self.states(view)["finish"]), ("", "blocked"))
                self.assertEqual([(loop["finish_way"], loop["finish_command"], loop["finish_declined"])
                                  for loop in view["loops"]], [("hand", "", []), ("hand", "", [])])
        whole = dict(self.FIXES, adjudicator={"route": "g-breach"}, triage={"route": "g-triage"})
        self.assertEqual(self.finish([whole]), ("", "done", [([], "", "")]))
        half = dict(self.FIXES, adjudicator={"route": "g-breach"})
        self.assertEqual(self.finish([half], finishable=pairs[1:]),
                         ("finish", "next", [(["triage"], "start", start)]))
        self.assertEqual(self.finish([self.REVIEWS]), ("fix", "later", [([], "", "")]))
        odd = dict(self.FIXES, repo="acme/it's $(odd)")
        command = self.finish([odd], finishable=(("acme/it's $(odd)", "adjudicator"),
                                                 ("acme/it's $(odd)", "triage")))[2][0][2]
        self.assertEqual(shlex.split(command), ["hermes", "dk", "start", "--repo=acme/it's $(odd)"])

    SEATS = {"reviewer": {"profile": "critic"}, "fixer": {"profile": "coder"}}

    def boxes(self, given, loop=None, lid="g", **how) -> dict:
        """The finish step's command for the loop ``lid`` among FIXES (or ``loop``)."""
        loops = [dict(loop or self.FIXES, seats=self.SEATS)]
        pairs = how.pop("finishable", (("acme/gadgets", "adjudicator"), ("acme/gadgets", "triage")))

        def unfinished(repo, part="adjudicator"):
            return (loops[0], b"") if (repo, part) in pairs else None
        with mock.patch.object(config, "readable_loops", return_value=(loops, [])), \
                mock.patch.object(start_finish, "unfinished", side_effect=unfinished), \
                mock.patch.object(start_declined, "has",
                                  side_effect=lambda loop, part: part in how.get("no", ())), \
                mock.patch.object(config, "profile_exists", return_value=True):
            return desktop_setup.command_view("finish", given, lid)

    def test_the_finish_boxes_become_the_command_the_terminal_parses_for_that_loop(self):
        # #3378 part 4b. Every answer is optional; the repository is the loop's, never typed.
        self.assertEqual(self.boxes({})["command"], "hermes dk start --repo=acme/gadgets")
        got = self.boxes({"adjudicator_profile": "arbiter", "triage_profile": "critic",
                          "triage_author": "Owner, @second", "triage_labels": "bug, good first issue"})
        self.assertEqual((got["problems"], got["step"], got["loop"], got["terminal"]), ({}, "finish", "g", []))
        self.assertEqual(parsed(got["command"]), {
            "repo": "acme/gadgets", "adjudicator_profile": "arbiter", "triage_profile": "critic",
            "triage_author": "Owner, @second", "triage_labels": "bug, good first issue"})
        self.assertEqual(sorted(got["profiles"]), ["adjudicator_profile", "triage_profile"])
        odd = self.boxes({"triage_labels": "it's $(odd), -dash"}, loop=dict(self.FIXES, repo="a/it's"),
                         finishable=(("a/it's", "adjudicator"), ("a/it's", "triage")))
        self.assertEqual(parsed(odd["command"]), {"repo": "a/it's", "triage_labels": "it's $(odd), -dash"})
        long = ",".join(f"label-{n}" for n in range(90))            # longer than one answer's 200
        self.assertGreater(len(long), desktop_setup.ANSWER_MAX)
        self.assertEqual(parsed(self.boxes({"triage_labels": long})["command"])["triage_labels"], long)
        self.assertIn("triage_labels", self.boxes({"triage_labels": "x," * 1001})["problems"])

    def test_only_what_the_loop_lacks_is_an_answer_and_each_is_checked_as_the_terminal_checks(self):
        half = dict(self.FIXES, adjudicator={"route": "g-breach"})
        with self.assertRaises(desktop_api.BadRequest):             # it has its adjudicator
            self.boxes({"adjudicator_profile": "arbiter"}, loop=half)
        self.assertEqual(parsed(self.boxes({"triage_labels": "bug"}, loop=half)["command"]),
                         {"repo": "acme/gadgets", "triage_labels": "bug"})
        for given, key, said in (
                ({"adjudicator_profile": "Bad Name"}, "adjudicator_profile", "lowercase letters"),
                ({"triage_author": "a_b"}, "triage_author", "a_b: "),
                ({"triage_labels": "bug,BUG"}, "triage_labels", "a label is there twice"),
                ({"triage_labels": "a`b"}, "triage_labels", "no braces, backticks"),
                ({"triage_profile": "ghp_" + "a" * 36}, "triage_profile", "looks like a token"),
                ({"triage_labels": "sk-" + "a" * 20}, "triage_labels", "looks like a token")):
            with self.subTest(given=given):
                got = self.boxes(given)
                self.assertEqual((got["command"], list(got["problems"])), ("", [key]))
                self.assertIn(said, got["problems"][key])
                self.assertNotIn("ghp_", json.dumps({**got, "problems": {}}))
        for body in ({"repo": "acme/other"}, {"token": "ghp_X"}, {"reviewer_profile": "critic"}, []):
            with self.subTest(body=body), self.assertRaises(desktop_api.BadRequest):
                self.boxes(body)

    def test_the_adjudicator_may_not_be_a_seats_profile_as_the_terminal_says(self):
        for name, whose in (("critic", "the reviewer's"), ("coder", "the fixer's")):
            got = self.boxes({"adjudicator_profile": name, "triage_profile": name})
            self.assertEqual(got["command"], "")
            self.assertEqual(got["problems"], {"adjudicator_profile": desktop_finish.TAKEN.format(
                name=name, whose=whose)})                           # triage may share one
            self.assertEqual(list(got["profiles"]), ["triage_profile"])
        self.assertIn("so it runs as neither's", desktop_finish.TAKEN)

    def test_a_loop_told_no_gets_a_command_only_when_a_declined_part_is_named(self):
        no = ("adjudicator", "triage")
        got = self.boxes({}, no=no)
        self.assertEqual((got["command"], got["problems"]),
                         ("", {"adjudicator_profile": desktop_finish.DECLINED}))
        for given in ({"adjudicator_profile": "arbiter"}, {"triage_labels": "bug"}):
            got = self.boxes(given, no=no)
            self.assertEqual(got["problems"], {})
            self.assertEqual(parsed(got["command"]), {"repo": "acme/gadgets", **given})
        one = self.boxes({}, no=("adjudicator",))                   # triage is still offered
        self.assertEqual((one["command"], one["problems"]), ("hermes dk start --repo=acme/gadgets", {}))
        wrong = self.boxes({"triage_labels": "bug,BUG"}, no=no)     # a wrong answer is its own problem
        self.assertEqual(list(wrong["problems"]), ["triage_labels"])

    def test_no_command_for_a_loop_the_terminal_cannot_reach_or_that_is_not_here(self):
        for how in ({"loop": self.REVIEWS, "lid": "w"}, {"finishable": ()},
                    {"loop": dict(self.FIXES, adjudicator={"route": "r"}, triage={"route": "t"})}):
            with self.subTest(how=sorted(how)), self.assertRaises(desktop_api.BadRequest) as refused:
                self.boxes({}, **how)
            self.assertEqual(str(refused.exception), desktop_finish.UNREACHED)
        # #3452 F1: a loop told no to every part is no exception when the terminal cannot reach
        # it. One it can reach, told no, has its command (the test above this one).
        for given in ({}, {"adjudicator_profile": "arbiter"}, {"triage_labels": "bug"}):
            with self.subTest(given=given), self.assertRaises(desktop_api.BadRequest) as refused:
                self.boxes(given, finishable=(), no=("adjudicator", "triage"))
            self.assertEqual(str(refused.exception), desktop_finish.UNREACHED)
        for lid in ("nobody", "", None, ["g"], {"id": "g"}):
            with self.subTest(lid=lid), self.assertRaises(desktop_api.NotFound):
                self.boxes({}, lid=lid)
        with self.assertRaises(desktop_api.BadRequest):
            desktop_setup.command_view("try", {}, "g")              # no other step is for a loop

    def test_the_terminal_is_asked_with_its_own_rule(self):
        with mock.patch.object(config, "readable_loops", return_value=([self.REVIEWS], [])), \
                mock.patch.object(start_resume, "peek", return_value=None), \
                mock.patch.object(config, "sweep_ingress", return_value=True), \
                mock.patch.object(start_fix_later, "reviewing", return_value=None) as asked:
            view = desktop_setup.setup_view()
        asked.assert_called_once_with("acme/widgets")
        self.assertEqual(view["loops"][0]["fixer_way"], "setup")

    def test_what_the_terminal_kept_is_shown_and_nothing_else_of_it(self):
        kept = {"version": 1, "step": "try", "repo": "acme/widgets", "pr": "7", "at": 1.0,
                "reviewer_profile": "", "token": "ghp_NEVERKEPT"}
        self.assertEqual(self.view(kept=kept)["kept"], {"repo": "acme/widgets", "pr": "7"})
        with mock.patch.object(config, "profile_exists", return_value=False):
            named = self.view(kept=dict(kept, reviewer_profile="nonexistent"))
        self.assertEqual((named["kept"]["reviewer_profile"], named["profiles"]),
                         ("nonexistent", {"reviewer_profile": {
                             "name": "nonexistent", "valid": True, "exists": False, "commands": [
                                 "hermes -p default profile create nonexistent",
                                 "hermes -p nonexistent model"]}}))
        pasted = dict(kept, reviewer_profile="ghp_PASTEDINTOTHEWRONGBOX")
        view = self.view(kept=pasted)
        self.assertEqual((view["kept"], view["withheld"]), ({}, True),
                         "a kept answer that looks like a token is not shown, and then none is")
        self.assertIs(self.view(kept=kept)["withheld"], False)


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


class _HTTPException(Exception):
    def __init__(self, status_code: int, detail: str = ""):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


class _Router:
    """What ``dashboard/plugin_api.py`` uses of FastAPI's router: decorators that register."""

    def __init__(self):
        self.routes = {}

    def _register(self, verb: str):
        def at(path: str = "", **_kwargs):
            def keep(fn):
                self.routes[verb, path] = fn
                return fn
            return keep
        return at

    def __getattr__(self, verb: str):
        return self._register(verb)


class Routes(unittest.TestCase):
    """The route functions themselves, run without FastAPI (review F2): the file is loaded
    with a stand-in for the four names it imports, so these run wherever the suite does."""

    @classmethod
    def setUpClass(cls):
        fake = types.ModuleType("fastapi")
        fake.APIRouter, fake.HTTPException = _Router, _HTTPException
        fake.Body = lambda default=None, **_kwargs: default
        fake.Request = fake.WebSocket = object
        path = pathlib.Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"
        spec = importlib.util.spec_from_file_location("dk_plugin_api_setup_routes", path)
        cls.api = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"fastapi": fake}):
            spec.loader.exec_module(cls.api)
        cls.routes = cls.api.router.routes

    def refused(self, fn, *args) -> tuple:
        with self.assertRaises(_HTTPException) as raised:
            fn(*args)
        return raised.exception.status_code, raised.exception.detail

    def test_the_command_route_takes_only_its_body_and_maps_each_refusal(self):
        command = self.routes["post", "/setup/command"]
        body_is = "body must be {step, answers}, and {loop} for the finish step alone"
        for body in (None, [], "x", {"step": "try", "answers": {}, "token": "ghp_THESECRETVALUE"},
                     {"step": "try", "loop": "w"}, {"step": "finish", "answers": {}},
                     {"step": "fix", "answers": {}, "loop": "w"}):
            self.assertEqual(self.refused(command, body), (400, body_is))
        self.assertEqual(self.refused(command), (400, body_is), "no body at all is the same refusal")
        self.assertEqual(self.refused(command, {"step": "finish", "answers": {}, "loop": "nobody"})[0], 404)
        self.assertEqual(self.refused(command, {"step": "finish", "answers": {}, "loop": ["w"]})[0], 404)
        self.assertEqual(self.refused(command, {"step": "try", "answers": {"token": "ghp_X"}}),
                         (400, desktop_setup.SECRET))
        self.assertEqual(self.refused(command, {"step": "try", "answers": {"nope": "1"}})[0], 400)
        self.assertEqual(self.refused(command, {"step": "try", "answers": []})[0], 400)
        self.assertEqual(self.refused(command, {"step": "loop", "answers": {}})[0], 404)
        self.assertEqual(self.refused(command, {"answers": {}})[0], 404)
        given = {"step": "review", "answers": {"repo": "acme/widgets#7"}}
        self.assertEqual(command(given), desktop_setup.command_view("review", given["answers"]))
        self.assertEqual(command({"step": "try"})["command"], "hermes dk start")

    def test_the_two_reads_forward_and_a_failed_read_is_unavailable(self):
        for path, view in (("/setup", "setup_view"), ("/setup/preflight", "preflight_view")):
            with mock.patch.object(desktop_setup, view, return_value={"from": view}):
                self.assertEqual(self.routes["get", path](), {"from": view})
            with mock.patch.object(desktop_setup, view, side_effect=OSError("/home/x/secret")):
                self.assertEqual(self.refused(self.routes["get", path]),
                                 (503, "Desktop read unavailable; retry the read."))
        self.assertEqual({key for key in self.routes if "setup" in key[1]},
                         {("get", "/setup"), ("get", "/setup/preflight"),
                          ("post", "/setup/command"),
                      # #3372: a Hermes profile, made by Hermes (test_profile_setup)
                      ("post", "/setup/profile/plan"), ("post", "/setup/profile")})


if __name__ == "__main__":
    unittest.main()
