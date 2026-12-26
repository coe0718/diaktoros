"""The finish step's second part: the loop labels new issues (#3378).

On ``test_start_finish``'s fixture: the keyboard is a list and the verbs are recorded, not
run. What this proves is what the part says and asks, in what order, and what it hands
``triage``. ``triage --if-config`` itself is tests/test_triage_if_config.py, and the part
against a real loop file is the ``Loop`` class below.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_gate_shims as tgs  # noqa: E402
import test_start_finish as fin  # noqa: E402
import commands_doc  # noqa: E402
from diaktoros import config, wizard_finish, wizard_steps  # noqa: E402
from diaktoros.cli import as_seen, start_declined, start_finish, start_finish_triage  # noqa: E402
from diaktoros.config import blocks  # noqa: E402

FIXED, GO = fin.FIXED, fin.GO
MORE, ON = "Label new issues too? [y/N]:", "Turn issue triage on? [y/N]:"
PROFILE_Q, WHO_Q, LABELS_Q = ("Hermes profile that reads new issues:",
                              "GitHub logins whose new issues get labels:", "Labels it may apply:")
YES = ["y", "default", "Owner, @second", "bug, good first issue", "y"]
# Said as what it is (#3445): which issues a sweep takes and how many, not that the first one does.
RULE = ("each watchdog sweep that runs queues at most 10 issues, oldest first: open, by an allowed "
        "author, with no triage or fix label, not queued before, and between 5 minutes and 3 days old. "
        "One it leaves, for that limit or an error, is queued by a later sweep only if one runs "
        "while all of that still holds, and otherwise never")
WHEN = f"The loop has no webhook, so an issue is not labelled at once: {RULE}"
BY_HAND = ("hermes dk triage --loop widgets --enable --triage-profile PROFILE --author LOGIN "
           "--labels LABELS")


class Triage(fin.Finish):
    def setUp(self):
        super().setUp()
        self.triage, self.has_triage, self.differs_triage = True, "asked", ""
        self.enterContext(mock.patch.object(
            start_finish_triage, "_in_place",
            side_effect=lambda *_a: (self.has_triage, self.differs_triage)))

    def turned_on(self, profile="default", authors=("Owner", "second"),
                  labels="bug,good first issue") -> tuple:
        return ("triage", "--loop=widgets", "--enable", f"--triage-profile={profile}",
                *[f"--author={login}" for login in authors], f"--labels={labels}",
                f"--if-config={as_seen.digest(fin.SEEN)}")


class Adds(Triage):
    def test_it_is_offered_after_a_no_to_the_adjudicator_and_turned_on_for_the_shown_loop(self):
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, MORE, PROFILE_Q, WHO_Q, LABELS_Q, ON])
        self.assertEqual(self.after_fix(), [self.turned_on()])
        self.assertIn("That is fine: the loop goes on as it is, with no adjudicator.", out)
        self.assertIn("Issue triage is on for new issues from Owner, second; what `triage` said above "
                      "is how the loop hears of them. To turn it off: `hermes dk triage --loop widgets --disable`.", out)
        self.assertIn("`hermes dk triage --loop widgets --fix-label LABEL --maintainer LOGIN`", out)
        self.assertEqual(self.made, [])                 # the reviewer's profile: Hermes not run
        self.assertIn(("profile", "default", "triage"), self.c.asked)

    def test_it_follows_an_adjudicator_that_was_added(self):
        code, out = self.start(typed=[*FIXED, "y", "arbiter", "y", *YES])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.after_fix(), [fin.Finish.turned_on(self), self.turned_on()])
        self.assertLess(out.index("The adjudicator is in place"), out.index("Another part of"))

    def test_what_it_means_is_said_before_anything_is_asked_for(self):
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 0, out)
        told = out.index('Another part of "Finish the loop", if you want it: label new issues.')
        for said in (f"It needs {wizard_finish.TRIAGE.needs}.",
                     "It needs no new GitHub account: it labels as rev-bot, the reviewer's account, "
                     "whose token must be allowed to write issues (a fine-grained token: Issues, "
                     "read and write).",
                     f" {WHEN}."):
            self.assertIn(said, out)
            self.assertLess(told, out.index(said))
            self.assertLess(out.index(said), out.index("The profile may be one the loop already"))
        shown = out.index("This turns issue triage on for the loop on acme/widgets: profile default "
                          "reads the new issues of Owner, second and applies up to three of: bug, "
                          "good first issue. The labels must exist on the repository. Nothing else "
                          "about the loop changes.")
        self.assertLess(out.index("The profile may be one the loop already uses, such as default."),
                        shown)

    def test_a_no_at_either_question_changes_nothing_and_says_the_command_for_later(self):
        for typed in ([""], ["n"], [*YES[:-1], ""], [*YES[:-1], "n"]):
            with self.subTest(typed):
                self.setups.clear()
                self.prompts.clear()
                code, out = self.start(typed=[*FIXED, "n", *typed])
                self.assertEqual(code, 0, out)
                self.assertEqual(self.after_fix(), [])
                self.assertIn("That is fine: the loop goes on as it is and labels no issues. When "
                              f"you want it: `{BY_HAND}`.", out)

    def test_the_flags_are_the_answers_and_are_not_asked(self):
        code, out = self.start("--triage-profile", "fixer", "--triage-author", "owner",
                               "--triage-labels", "bug", typed=[*FIXED, "n", "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, MORE, ON])
        self.assertEqual(self.after_fix(), [self.turned_on("fixer", ("owner",), "bug")])

    def test_no_loop_for_it_and_the_step_ends_as_it_did(self):
        self.triage = False
        code, out = self.start(typed=[*FIXED, "n"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO])
        self.assertNotIn("Another part of", out)


class Answers(Triage):
    def test_a_typo_is_asked_again_and_what_is_wrong_is_said(self):
        code, out = self.start(typed=[*FIXED, "n", "y", "Bad Name", "default", "bad_login", "owner",
                                      "bug, Bug", "bug", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, MORE, PROFILE_Q, PROFILE_Q, WHO_Q, WHO_Q,
                                                 LABELS_Q, LABELS_Q, ON])
        for said in ("a profile's name is lowercase letters", "bad_login: a GitHub login is",
                     "a label is there twice"):
            self.assertIn(said, out)
        self.assertEqual(self.after_fix(), [self.turned_on(authors=("owner",), labels="bug")])

    def test_as_a_flag_a_wrong_answer_stops_the_part_with_nothing_run(self):
        for flag, value in (("--triage-profile", "Bad Name"), ("--triage-author", "a b_c"),
                            ("--triage-labels", " , ")):
            with self.subTest(flag):
                self.setups.clear()
                code, out = self.start(flag, value, typed=[*FIXED, "n", "y", "default", "owner", "bug"])
                self.assertEqual(code, 2, out)
                self.assertEqual(self.after_fix(), [])

    def test_a_login_typed_twice_is_asked_for_once(self):
        code, out = self.start(typed=[*FIXED, "n", "y", "default", "Owner, second, OWNER", "bug", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.after_fix(), [self.turned_on(labels="bug")])
        self.assertIn("reads the new issues of Owner, second and applies", out)

    def test_an_answer_not_given_stops_it(self):
        for typed in (["y", ""], ["y", "default", ""], ["y", "default", "owner", ""]):
            with self.subTest(typed):
                self.setups.clear()
                code, out = self.start(typed=[*FIXED, "n", *typed])
                self.assertEqual(code, 2, out)
                self.assertIn(": not given. (--triage-", out)
                self.assertEqual(self.after_fix(), [])

    def test_a_profile_that_is_not_there_is_made_by_hermes(self):
        code, out = self.start(typed=[*FIXED, "n", "y", "labeller", *YES[2:]])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.made, ["labeller"])
        self.assertEqual(self.after_fix(), [self.turned_on("labeller")])
        self.profiles.add("nomodel")
        self.modelless.add("nomodel")
        self.picks = False
        self.setups.clear()
        code, out = self.start(typed=[*FIXED, "n", "y", "nomodel", "nomodel", "nomodel"])
        self.assertEqual(code, 2, out)
        self.assertIn("profile nomodel cannot run triage yet", out)
        self.assertEqual(self.after_fix(), [])


class Later(Triage):
    def setUp(self):
        super().setUp()
        self.here, self.adjudicated = True, True        # a whole loop, but for triage

    def test_it_is_offered_for_the_loop_that_is_here_and_a_yes_turns_it_on(self):
        code, out = self.start(typed=["acme/widgets", *YES])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.asked()[1:], [MORE, PROFILE_Q, WHO_Q, LABELS_Q, ON])
        self.assertEqual(self.setups, [self.turned_on()])
        self.assertNotIn("== the review it would post:", out)

    def test_a_no_then_a_yes_goes_on_with_the_one_review_and_changes_nothing(self):
        code, out = self.start(typed=["acme/widgets", "n", "y", fin.fix.TOKEN, "7", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertNotIn("labels no issues. When you want it", out)    # that is the part's own stop
        self.assertIn("== the review it would post:", out)
        # What the desktop page says of its finish command rests on this (#3475): after the
        # no it asks before the review, and only a yes brings the token and the pull request.
        self.assertEqual(self.asked()[1:5], [MORE, fin.REVIEW_Q, fin.fix.review.base.TOKEN_Q,
                                             fin.fix.review.base.PR_Q])

    def test_a_no_to_the_part_and_to_the_review_asks_for_no_token(self):
        code, out = self.start(typed=["acme/widgets", "n", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1:], [MORE, fin.REVIEW_Q])
        self.assertIn("Stopping here; nothing was changed.", out)
        self.assertNotIn("== the review it would post:", out)

    def test_with_no_adjudicator_either_both_are_asked_and_two_noes_go_on(self):
        self.adjudicated = False
        code, out = self.start(typed=["acme/widgets", "n", "n", "y", fin.fix.TOKEN, "7", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1:4], [fin.LATER, MORE, fin.REVIEW_Q])     # asked once, after both
        self.assertIn("== the review it would post:", out)
        going = "Going on with one review, which changes nothing here."
        self.assertEqual(out.count(going), 1)
        self.assertLess(out.index("Another part of"), out.index(going))     # after both, not between
        self.prompts.clear()                            # and neither is asked the next time
        code, out = self.start(typed=["acme/widgets", fin.fix.TOKEN, "7", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1], fin.fix.review.base.TOKEN_Q)
        self.assertNotIn("Another part of", out)

    def test_a_no_is_remembered_for_this_part_alone_and_a_flag_asks_again(self):
        loop = self.found[0]
        code, out = self.start(typed=["acme/widgets", "n", "n"])
        self.assertEqual(code, 0, out)
        self.assertIn("   Kept: this loop is not offered labels on new issues again. To be asked: "
                      "`hermes dk start --triage-profile PROFILE`.\n", out)
        self.assertEqual((start_declined.has(loop, "triage"), start_declined.has(loop, "adjudicator")),
                         (True, False))
        self.prompts.clear()
        code, out = self.start("--triage-labels", "bug", typed=["acme/widgets", "y", "default", "owner", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.setups, [self.turned_on(authors=("owner",), labels="bug")])
        self.assertFalse(start_declined.has(loop, "triage"))

    def test_a_no_on_the_steps_own_run_is_kept_too(self):
        self.here, self.adjudicated = False, False
        code, out = self.start(typed=[*FIXED, "n", "n"])
        self.assertEqual(code, 0, out)
        loop = self.found[0]
        self.assertEqual((start_declined.has(loop, "adjudicator"), start_declined.has(loop, "triage")),
                         (True, True))

    def test_a_loop_with_webhooks_is_not_said_to_have_none(self):
        # #3444: this part takes a loop by any ingress, and called every one of them swept.
        for ingress, how in (
                ({"ingress": "repo-hooks"}, "hermes dk apply --loop widgets --hooks --admin-token "
                 "LOGIN creates the issues hook (paused), then `arm`"),
                ({"ingress": "app-webhook", "ingress_app": "read[bot]"}, "subscribe read[bot]'s webhook "
                 "to issues in the App's settings (Permissions & events), unless it already is")):
            with self.subTest(ingress):
                self.found = ({**fin.LOOP, **ingress}, fin.SEEN)
                code, out = self.start(typed=["acme/widgets", *YES])
                self.assertEqual(code, 0, out)
                self.assertNotIn("The loop has no webhook", out)
                self.assertIn("The loop hears of an issue at once only through a webhook for issues, "
                              "which this part does not set up. For that, once triage is on: "
                              f"{how}. Without it, {RULE}.", out)


class Verb(Triage):
    def run_failed(self, has, differs=""):
        self.fails, self.has_triage, self.differs_triage = "--enable", has, differs
        self.setups.clear()
        return self.start(typed=[*FIXED, "n", *YES])

    def test_a_triage_that_failed_is_told_from_the_loop_as_it_now_is(self):
        for has, differs, said, unsaid in (
                ("none", "", "Triage was not turned on; what `triage` said is above. Nothing else "
                 "was changed. Again: `hermes dk triage --loop widgets --enable --triage-profile "
                 "default --author Owner --author second --labels 'bug,good first issue'`", "turned on:"),
                ("asked", "", "Triage was turned on: the loop on acme/widgets has it as asked. But "
                 "`triage` did not finish (exit 1)", "Again:"),
                ("other", "its triage is not the one asked for", "has a triage that is not the one "
                 "this part asked for: its triage is not the one asked for", "Again:"),
                ("unknown", "it cannot be read (ValueError)", "so whether triage is on is not "
                 "known", "Again:")):
            with self.subTest(has):
                code, out = self.run_failed(has, differs)
                self.assertEqual(code, 1, out)
                self.assertIn(said, out)
                self.assertNotIn(unsaid, out)
                self.assertNotIn("Issue triage is on:", out)

    def test_a_triage_that_finished_on_another_loop_is_not_called_done(self):
        self.differs_triage = "something other than its triage has changed since this part showed it to you"
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 1, out)
        self.assertIn("triage finished, but the loop is not the one this part asked for", out)
        self.assertNotIn("Issue triage is on:", out)


class Part(unittest.TestCase):
    def test_its_answers_are_flags_of_start_and_what_it_hands_triage_are_flags_of_triage(self):
        verbs, part = commands_doc.verbs(commands_doc.parser()), wizard_finish.TRIAGE
        self.assertEqual((part.verb, wizard_finish.PARTS), ("triage", (part,)))
        self.assertNotIn(part, wizard_steps.STEPS)
        known = {flag for action in verbs["start"]._actions for flag in action.option_strings}
        self.assertEqual([ask.flag for ask in part.asks if ask.flag not in known], [])
        known = {flag for action in verbs["triage"]._actions for flag in action.option_strings}
        self.assertEqual([flag for flag in part.covers if flag not in known], [])
        self.assertEqual(part.covers, tuple(f for _p, flags in wizard_finish.TRIAGE_NEEDS for f in flags))
        for ask in part.asks:
            self.assertFalse(ask.secret, ask.key)
            self.assertTrue(ask.optional, ask.key)

    def test_what_is_and_is_not_an_answer(self):
        _profile, who, labels = wizard_finish.TRIAGE.asks
        for text, found in (("Owner", ["Owner"]), ("@a, b  c", ["a", "b", "c"]), ("app[bot]", ["app[bot]"])):
            self.assertEqual((wizard_steps.problem(who, text), wizard_finish.logins(text)), ("", found))
        for text in ("", " , ", "a_b", "x" * 40, "-lead"):
            self.assertTrue(wizard_steps.problem(who, text), text)
        self.assertEqual(wizard_finish.labels(" bug , good first issue,,P1 "), ["bug", "good first issue", "P1"])
        for text in ("", ",", "bug,BUG", "x" * 51, "two\nlines", "a`b", "a{b", "a}b",
                     ",".join(f"l{n}" for n in range(config.TRIAGE_LABELS_MAX + 1))):
            self.assertTrue(wizard_steps.problem(labels, text), text[:20])
        self.assertEqual(wizard_steps.problem(labels, ",".join(
            f"l{n}" for n in range(config.TRIAGE_LABELS_MAX))), "")
        for text in ("a`b", "a{b", "x" * 51, "bug,Bug"):       # what it refuses, triage refuses
            with self.assertRaises(config.ConfigError):
                blocks.normalize_triage({"route": "r", "profile": "p", "authors": ["a"],
                                         "labels": wizard_finish.labels(text)}, {}, "here")
        self.assertEqual(wizard_steps.problem(labels, "bug, good first issue"), "")


class Loop(tgs.Base):
    """Against a real loop file and the real ``triage``."""

    def setUp(self):
        super().setUp()
        self.install("acme/widgets")
        self.file = config.config_dir() / "widgets.json"
        self.shown = self.file.read_bytes()
        self.want = start_finish_triage._asked("arbiter", ["Owner"], ["bug", "docs"])

    def turn_on(self, *more):
        return self.run_cli(["triage", "--loop", "widgets", "--enable", "--triage-profile", "arbiter",
                             "--author", "Owner", "--labels", "bug,docs",
                             "--if-config", as_seen.digest(self.shown), *more])

    def test_the_loop_it_is_offered_for_has_a_fixer_and_no_triage(self):
        loop, seen = start_finish.unfinished("acme/widgets", "triage")
        self.assertEqual((loop["id"], seen), ("widgets", self.shown))
        self.assertEqual(start_finish_triage._in_place("widgets", self.shown, self.want)[0], "none")
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        self.assertIsNone(start_finish.unfinished("acme/widgets", "triage"), "it has its triage")
        self.assertIsNotNone(start_finish.unfinished("acme/widgets"), "and still no adjudicator")

    def test_the_read_back_passes_what_a_real_triage_wrote_and_nothing_else(self):
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        self.assertEqual(start_finish_triage._in_place("widgets", self.shown, self.want), ("asked", ""))
        has, differs = start_finish_triage._in_place("widgets", self.shown, {**self.want, "labels": ["bug"]})
        self.assertEqual((has, differs), ("other", "its triage is not the one asked for (labels)"))
        rc, out = self.run_cli(["set", "--loop", "widgets", "--cap", "7"])
        self.assertEqual(rc, 0, out)
        has, differs = start_finish_triage._in_place("widgets", self.shown, self.want)
        self.assertEqual(has, "asked")
        self.assertIn("something other than its triage has changed", differs)
        self.file.write_text("{not json")
        self.assertEqual(start_finish_triage._in_place("widgets", self.shown, self.want)[0], "unknown")

    def test_several_logins_in_any_order_and_case_read_back_as_asked(self):
        # Review P1: the command saves the logins lowercase, once each and sorted. Compared
        # with them as typed, a change that worked was reported as failed.
        rc, out = self.run_cli(["triage", "--loop", "widgets", "--enable", "--triage-profile", "arbiter",
                                "--author", "Zed", "--author", "alice", "--author", "ZED",
                                "--labels", "bug,docs", "--if-config", as_seen.digest(self.shown)])
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.file.read_bytes())["triage"]["authors"], ["alice", "zed"])
        want = start_finish_triage._asked("arbiter", ["Zed", "alice", "ZED"], ["bug", "docs"])
        self.assertEqual(start_finish_triage._in_place("widgets", self.shown, want), ("asked", ""))

    def test_a_triage_with_any_setting_this_part_did_not_ask_for_is_not_the_one_asked_for(self):
        # Review P1: the confirmation says labels only, up to three. A saved triage that also
        # comments, or may apply another number, or labels as another account, read as asked.
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        saved = json.loads(self.file.read_bytes())
        for key, value in (("comment", True), ("max_labels", 1), ("max_labels", 4),
                           ("login", "other-bot"), ("fix_label", "agent-fix"),
                           ("auto_fix_labels", ["bug"]), ("fix_daily_turns", 3),
                           ("authors", ["owner", "second"]), ("profile", "critic")):
            with self.subTest(key=key, value=value):
                self.file.write_text(json.dumps({**saved, "triage": {**saved["triage"], key: value}}))
                self.assertEqual(start_finish_triage._in_place("widgets", self.shown, self.want),
                                 ("other", f"its triage is not the one asked for ({key})"))
        for where, loop in (("seats", {**saved, "seats": {**saved["seats"], "triage": {"daily_turns": 2}}}),
                            ("maintainers", {**saved, "maintainers": ["owner"]})):
            with self.subTest(where=where):
                self.file.write_text(json.dumps(loop))
                has, differs = start_finish_triage._in_place("widgets", self.shown, self.want)
                self.assertEqual(has, "asked")
                self.assertIn("something other than its triage has changed", differs)
        self.file.write_text(json.dumps({**saved, "triage": {**saved["triage"], "route": ""}}))
        self.assertEqual(start_finish_triage._in_place("widgets", self.shown, self.want)[0], "none")

    def test_the_desktop_page_says_of_this_loop_what_the_terminal_would(self):
        # #3378 part 4, on a real loop file: no mock between the page and the terminal's answers.
        from diaktoros import desktop_setup

        def page():
            view = desktop_setup.setup_view()
            loop = next(found for found in view["loops"] if found["id"] == "widgets")
            state = next(step["state"] for step in view["steps"] if step["key"] == "finish")
            return view["next"], state, loop["finish_lacks"], loop["finish_way"], loop["finish_command"]
        start = "hermes dk start --repo=acme/widgets"
        self.assertEqual(page(), ("finish", "next", ["adjudicator", "triage"], "start", start))
        loop = config.load_id("widgets")
        start_declined.said_no(loop, "adjudicator")
        self.addCleanup(start_declined.gone, "widgets")
        self.assertEqual(page(), ("finish", "next", ["adjudicator", "triage"], "start", start))
        start_declined.said_no(loop, "triage")
        self.assertEqual(page(), ("", "declined", ["adjudicator", "triage"], "declined", ""))
        start_declined.asked(loop, "triage")
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        self.assertEqual(page(), ("", "declined", ["adjudicator"], "declined", ""))
        start_declined.asked(loop, "adjudicator")
        self.assertEqual(page(), ("finish", "next", ["adjudicator"], "start", start))
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator-profile", "arbiter"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(page(), ("", "done", [], "", ""))

    def test_a_loop_told_no_that_the_terminal_cannot_reach_gets_no_boxes_and_no_command(self):
        # #3452 F1, with the terminal's real check and real kept noes: a second loop of the
        # repository, and every part declined, was still handed a command.
        from diaktoros import desktop_api, desktop_finish, desktop_setup
        loop = config.load_id("widgets")
        for part in start_declined.PARTS:
            start_declined.said_no(loop, part)
        self.addCleanup(start_declined.gone, "widgets")
        reached = desktop_setup.command_view("finish", {"adjudicator_profile": "arbiter"}, "widgets")
        self.assertEqual(reached["command"],
                         "hermes dk start --repo=acme/widgets --adjudicator-profile=arbiter")
        with mock.patch.object(config, "loop_ids_for_repo", return_value=["widgets", "other"]):
            self.assertIsNone(start_finish.unfinished("acme/widgets"))
            mine = next(one for one in desktop_setup.setup_view()["loops"] if one["id"] == "widgets")
            self.assertEqual((mine["finish_way"], mine["finish_command"], mine["finish_declined"]),
                             ("hand", "", []))
            with self.assertRaises(desktop_api.BadRequest) as refused:
                desktop_setup.command_view("finish", {"adjudicator_profile": "arbiter"}, "widgets")
            self.assertEqual(str(refused.exception), desktop_finish.UNREACHED)

    def test_a_swept_loop_is_not_told_to_make_a_hook(self):
        from diaktoros.cli import triage_command
        loop = json.loads(self.shown)
        self.assertIn("next: hermes dk apply --loop widgets --hooks --admin-token LOGIN",
                      triage_command._no_hook(loop))
        said = triage_command._no_hook({**loop, "ingress": "sweep"})
        self.assertIn(f"no repo hook is needed: this loop is swept, and {RULE}", said)
        self.assertNotIn("--hooks", said)
        said = triage_command._no_hook({**loop, "ingress": "app-webhook", "ingress_app": "read[bot]"})
        self.assertIn("next: subscribe read[bot]'s webhook to issues", said)
        self.assertNotIn("--hooks", said)


if __name__ == "__main__":
    unittest.main()
