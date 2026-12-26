"""The finish step's third part: the loop is moved off the sweep onto webhooks (#3378).

``Asks`` is on ``test_start_finish``'s fixture: the keyboard is a list and the verbs are
recorded, not run, so it proves what the part says and asks, in what order, what it hands
which verb, and when it undoes. ``Loop`` is the part against a real loop file, the real
``set``, ``apply --hooks`` and ``arm``, and a GitHub that keeps the repository's webhooks
(tests/_hook_world.py): what is on the repository and in the loop after it works, and after
each way it fails.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import io
import json
import os
import pathlib
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_gate_shims as tgs  # noqa: E402
import test_start_finish as fin  # noqa: E402
import commands_doc  # noqa: E402
from diaktoros import config, desktop_finish, hook_ping, wizard_finish  # noqa: E402
from diaktoros.cli import as_seen, setup_command, start_declined, start_finish  # noqa: E402
from diaktoros.cli import start_finish_webhooks as hooks  # noqa: E402

FIXED, GO = fin.FIXED, fin.GO
MORE, MOVE = "Set up webhooks? [y/N]:", "Move the loop onto webhooks? [y/N]:"
HOST_Q = "Address GitHub can reach your Hermes gateway at:"
THERE = "https://hooks.example.test"
YES = ["y", THERE, "y"]
LOOP = {**fin.LOOP, "read_token": "owner", "host": "http://127.0.0.1:8644"}
SEEN = json.dumps(LOOP).encode()
UNDONE = ("It was undone: the webhooks this part created are deleted and the loop on "
          "acme/widgets hears from the watchdog's sweep again, as before.")


class Asks(fin.Finish):
    def setUp(self):
        super().setUp()
        self.webhooks, self.found = True, (LOOP, SEEN)
        self.paused, self.unready, self.at, self.unproven = False, "", "moved", ""
        self.listening, self.left, self.undone = True, [], []
        for name, does in (
                ("_ready", lambda *_a: (None, self.unready) if self.unready else ({7}, "")),
                ("_state", lambda *_a: self.at), ("_proven", lambda *_a: self.unproven),
                ("_undo", lambda *a: self.undone.append(a[:5]) or self.left)):
            self.enterContext(mock.patch.object(hooks, name, side_effect=does))
        self.enterContext(mock.patch.object(hooks.start_fix_paused, "_paused",
                                            side_effect=lambda _lid: self.paused))
        self.enterContext(mock.patch.object(
            hooks.hook_checks, "gateway_reachable",
            side_effect=lambda _host: (self.listening, "hooks.example.test:443 — refused")))

    breaks = None                       # the verb of this part that exits 1: set, apply or arm

    @property
    def setup_status(self) -> int:
        """Past the fix step, so the review step's own ``arm`` is not the one that fails."""
        ran = self.after_fix()
        return int(bool(ran) and ran[-1][0] == self.breaks)

    @setup_status.setter
    def setup_status(self, _status):
        pass

    def moved(self, *admin) -> list:
        return [("set", "--loop=widgets", f"--host={THERE}", "--ingress=repo-hooks",
                 f"--if-config={as_seen.digest(SEEN)}"),
                ("apply", "--loop=widgets", "--hooks", *admin), ("arm", "--loop=widgets", *admin)]


class Moves(Asks):
    def test_it_is_offered_last_and_a_yes_moves_the_shown_loop_and_arms_its_webhooks(self):
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, MORE, HOST_Q, MOVE])
        self.assertEqual(self.after_fix(), self.moved())
        self.assertEqual(self.undone, [])
        self.assertIn(f"Webhooks are in place: GitHub tells the loop on acme/widgets of a pull "
                      f"request when it happens, at {THERE}, and each webhook's ping was answered.", out)
        self.assertIn("To go back: `hermes dk set --loop widgets --host http://127.0.0.1:8644 "
                      "--ingress sweep`, then delete the webhooks", out)

    def test_what_it_takes_is_said_before_the_first_question_and_the_change_before_the_last(self):
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 0, out)
        told = out.index('Another part of "Finish the loop", if you want it: hear of pull requests at once.')
        for said in ("It needs the address GitHub can reach your Hermes gateway at, an account the "
                     "loop already has a token for that may manage the repository's webhooks, and "
                     "your say-so before the loop is changed.",
                     "without one, say no: the sweep needs none and loses nothing but the minutes."):
            self.assertLess(told, out.index(said))
            self.assertLess(out.index(said), out.index("\nHear of pull requests at once\n"))
        shown = (f"This moves the loop on acme/widgets onto webhooks: its address becomes {THERE}, "
                 "owner creates the loop's webhooks on the repository, and GitHub pings each one. "
                 "If a ping is not answered, all of it is undone and the loop stays on the sweep. \n")
        self.assertIn(shown, out)
        self.assertNotIn("From this host nothing answers", out)

    def test_an_address_nothing_answers_at_from_here_is_said_and_still_asked(self):
        self.listening = False
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 0, out)
        self.assertIn("From this host nothing answers at that address (hooks.example.test:443 — "
                      "refused); it may still answer GitHub, and the ping is what finds out.", out)
        self.assertEqual(self.after_fix(), self.moved())

    def test_a_no_at_either_question_changes_nothing_and_says_the_way_back(self):
        for typed in (["n"], ["y", THERE, "n"]):
            with self.subTest(typed):
                self.setups.clear()
                code, out = self.start(typed=[*FIXED, "n", *typed])
                self.assertEqual((code, self.after_fix()), (0, []), out)
                self.assertIn("That is fine: the loop goes on hearing from the watchdog's sweep. "
                              "When you want webhooks: `hermes dk start --repo=acme/widgets "
                              "--webhook-host https://YOUR-GATEWAY`.\n", out)

    def test_the_flags_are_the_answers_and_another_account_is_named_to_both_verbs(self):
        code, out = self.start("--webhook-host", THERE + "/", "--hook-admin", "boss",
                               typed=[*FIXED, "n", "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, MORE, MOVE])
        self.assertEqual(self.after_fix(), self.moved("--admin-token=boss"))
        self.assertIn("boss creates the loop's webhooks", out)

    def test_its_answers_are_flags_of_start_and_every_flag_it_hands_a_verb_is_that_verbs(self):
        verbs, part = commands_doc.verbs(commands_doc.parser()), wizard_finish.WEBHOOKS
        self.assertEqual((part.verb, wizard_finish.PARTS[-1]), ("set", part))
        known = {flag for action in verbs["start"]._actions for flag in action.option_strings}
        self.assertEqual([ask.flag for ask in part.asks if ask.flag not in known], [])
        for argv in self.moved("--admin-token=boss"):
            known = {flag for action in verbs[argv[0]]._actions for flag in action.option_strings}
            self.assertEqual([flag for flag in argv[1:] if flag.split("=")[0] not in known], [])
        handed = {flag.split("=")[0] for flag in self.moved()[0][1:]}
        self.assertEqual(set(part.covers), handed)
        for ask in part.asks:
            self.assertFalse(ask.secret, ask.key)       # this part takes no token
            self.assertTrue(ask.optional, ask.key)


class Refuses(Asks):
    def test_an_address_that_is_no_origin_is_asked_again_and_as_a_flag_stops_the_part(self):
        code, out = self.start(typed=[*FIXED, "n", "y", "hooks.example.test", THERE, "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.said_to_finish(), [GO, MORE, HOST_Q, HOST_Q, MOVE])
        self.setups.clear()
        code, out = self.start("--webhook-host", "nowhere", typed=[*FIXED, "n", "y"])
        self.assertEqual((code, self.after_fix()), (2, []), out)

    def test_a_login_that_is_none_stops_it_with_nothing_run(self):
        code, out = self.start("--hook-admin", "not a login", typed=[*FIXED, "n", "y", THERE])
        self.assertEqual((code, self.after_fix()), (2, []), out)
        self.assertIn("--hook-admin: a GitHub login is letters, digits and hyphens", out)

    def test_what_stands_in_its_way_is_said_and_nothing_is_run(self):
        self.unready = "owner cannot read the webhooks of acme/widgets (HTTP 404)"
        code, out = self.start(typed=[*FIXED, "n", "y", THERE])
        self.assertEqual((code, self.after_fix()), (2, []), out)
        self.assertIn(f"   {self.unready}.\nNothing was changed.", out)
        self.assertNotIn(MOVE, self.asked())

    def test_a_paused_loop_is_not_offered_it_and_its_flag_says_why(self):
        for paused in (True, None):                     # None: the flag cannot be read
            with self.subTest(paused):
                self.paused = paused
                self.setups.clear(), self.prompts.clear()
                code, out = self.start(typed=[*FIXED, "n"])
                self.assertEqual((code, self.said_to_finish(), self.after_fix()), (0, [GO], []), out)
                self.assertNotIn("if you want it: hear of pull requests at once", out)
                self.setups.clear(), self.prompts.clear()
                code, out = self.start("--webhook-host", THERE, typed=[*FIXED, "n"])
                self.assertEqual((code, self.after_fix()), (0, []), out)
                self.assertIn("--webhook-host: the loop on acme/widgets is paused, and setting up "
                              "webhooks would start it. Arm it first: `hermes dk arm --loop widgets`.", out)


class Undoes(Asks):
    def test_a_set_that_left_the_loop_as_it_was_runs_nothing_more_and_undoes_nothing(self):
        self.breaks, self.at = "set", "as it was"
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 1, out)
        self.assertEqual((self.after_fix(), self.undone), (self.moved()[:1], []))
        self.assertIn("Webhooks were not set up: `set` did not finish (exit 1), and what it said "
                      "is above. The loop is as it was; nothing was changed.", out)

    def test_a_loop_that_is_not_the_one_shown_is_left_alone_whatever_set_said(self):
        for at in ("other", "unknown"):
            for breaks in ("set", None):
                with self.subTest((at, breaks)):
                    self.breaks, self.at = breaks, at
                    self.setups.clear(), self.undone.clear()
                    code, out = self.start(typed=[*FIXED, "n", *YES])
                    self.assertEqual(code, 1, out)
                    self.assertEqual((self.after_fix(), self.undone), (self.moved()[:1], []))
                    self.assertIn("The loop is not the one this part showed you, so nothing more "
                                  "was done here. Look before running anything again: `hermes dk "
                                  "status --loop widgets`.", out)

    def test_each_later_failure_undoes_the_move_and_says_which(self):
        for breaks, ran, why in (
                ("set", 1, "`set` did not finish (exit 1)"),
                ("apply", 2, "`apply --hooks` could not create them"),
                ("arm", 3, "`arm` could not make them live, or the gateway refused GitHub's ping"),
                (None, 3, "GitHub's ping of webhook 101 was not answered")):
            with self.subTest(breaks):
                self.breaks, self.unproven = breaks, "" if breaks else why
                self.setups.clear(), self.undone.clear()
                code, out = self.start(typed=[*FIXED, "n", *YES])
                self.assertEqual(code, 1, out)
                self.assertEqual(self.after_fix(), self.moved()[:ran])
                self.assertEqual(self.undone, [("widgets", SEEN, THERE, {7}, "owner")])
                self.assertIn(f"Webhooks were not set up: {why}.\n{UNDONE}", out)
                self.assertIn("Nothing was saved.", out)
                self.assertNotIn("Webhooks are in place", out)

    def test_what_the_undo_left_is_said_in_order_with_the_check(self):
        self.breaks, self.left = "arm", ["webhook 101 was not deleted (HTTP 404): `gh api -X DELETE "
                                        "repos/acme/widgets/hooks/101`", "the loop was not set back"]
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 1, out)
        self.assertIn("Undoing it did not finish. Still to do, in this order:\n   webhook 101 was "
                      "not deleted (HTTP 404): `gh api -X DELETE repos/acme/widgets/hooks/101`\n   "
                      "the loop was not set back\nThen check: `hermes dk doctor --loop widgets`.", out)
        self.assertNotIn("It was undone", out)

    def test_an_interrupt_after_the_move_undoes_it_and_is_still_an_interrupt(self):
        seen = []

        def verb(*argv):
            seen.append(argv)
            if "--hooks" in argv:
                raise KeyboardInterrupt
            return 0
        out = io.StringIO()
        with mock.patch.object(setup_command, "_verb", side_effect=verb), redirect_stdout(out):
            with self.assertRaises(KeyboardInterrupt):
                hooks._move(argparse.Namespace(), LOOP, SEEN, THERE, "owner", {7}, "acme/widgets")
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.undone, [("widgets", SEEN, THERE, {7}, "owner")])
        self.assertIn("Interrupted: undoing the move to webhooks.", out.getvalue())
        self.assertIn(UNDONE, out.getvalue())


class Kept(Asks):
    def setUp(self):
        super().setUp()
        self.here = True
        start_declined.said_no(LOOP, "adjudicator")     # these are about the third part alone

    def test_a_no_on_a_later_run_is_kept_and_the_flag_is_asking_again(self):
        code, out = self.start(typed=["acme/widgets", "n", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[1:], [MORE, fin.REVIEW_Q])
        self.assertIn("Kept: this loop is not offered webhooks again. To be asked: `hermes dk "
                      "start --webhook-host PROFILE`.", out)
        self.assertTrue(start_declined.has(LOOP, "webhooks"))
        self.prompts.clear()
        code, out = self.start(typed=["acme/widgets", fin.fix.TOKEN, "7", "n"])
        self.assertNotIn(MORE, self.asked())
        self.prompts.clear()
        code, out = self.start("--webhook-host", THERE, typed=["acme/widgets", "y", "y"])
        self.assertEqual((code, self.setups), (0, self.moved()), out)
        self.assertFalse(start_declined.has(LOOP, "webhooks"))


def world(**change) -> dict:
    return {"hooks": [], "deliveries": {}, "ping": 200, "refuse": [], "fail": [], "calls": [],
            **change}


class Loop(tgs.Base):
    """Against a real loop file, the real verbs, and a GitHub that keeps the webhooks."""

    def setUp(self):
        super().setUp()
        self.github = self.tmp / "hook-world.json"
        self.set_world()
        self.enterContext(mock.patch.dict(os.environ, {
            "HOOK_WORLD": str(self.github),
            "DIAKTOROS_GH_STUB": str(pathlib.Path(__file__).with_name("_hook_world.py"))}))
        self.enterContext(mock.patch.object(hook_ping, "PING_WAIT", 0.0))
        self.install("acme/widgets")
        for argv in (["set", "--loop", "widgets", "--ingress", "sweep"], ["arm", "--loop", "widgets"]):
            rc, out = self.run_cli(argv)
            self.assertEqual(rc, 0, out)
        self.file = config.config_dir() / "widgets.json"
        self.loop, self.shown = start_finish.unfinished("acme/widgets", "webhooks")
        self.reader = self.loop["read_token"]
        self.after = {**self.loop, "host": THERE, "ingress": "repo-hooks"}

    def set_world(self, **change):
        now = json.loads(self.github.read_text()) if self.github.exists() else world()
        self.github.write_text(json.dumps({**now, **change}))

    def on_github(self, key="hooks"):
        return json.loads(self.github.read_text())[key]

    def writes(self) -> list:
        return [call[0] for call in self.on_github("calls") if call[0] != "GET"]

    def move(self) -> tuple:
        kept, wrong = hooks._ready(self.loop, self.after, self.reader)
        self.assertEqual(wrong, "")
        out = io.StringIO()
        with redirect_stdout(out):
            code = hooks._move(argparse.Namespace(), self.loop, self.shown, THERE, self.reader,
                               kept, "acme/widgets")
        return code, out.getvalue()

    def as_it_was(self):
        self.assertEqual(json.loads(self.file.read_bytes()), json.loads(self.shown))
        self.assertIsNotNone(start_finish.unfinished("acme/widgets", "webhooks"))

    def test_it_works_and_the_loop_is_on_webhooks_that_are_live_and_answered(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.assertIn("Webhooks are in place", out)
        self.assertEqual(hooks._state("widgets", self.shown, THERE), "moved")
        made = self.on_github()
        self.assertEqual(sorted(hook["config"]["url"] for hook in made),
                         [f"{THERE}/p/coder/webhooks/widgets-fix", f"{THERE}/p/critic/webhooks/widgets-review"])
        self.assertTrue(all(hook["active"] for hook in made))
        self.assertIsNone(start_finish.unfinished("acme/widgets", "webhooks"), "nothing left to offer")
        self.assertEqual(hooks._proven("widgets", self.reader), "")

    def test_a_ping_the_gateway_refuses_undoes_everything(self):
        self.set_world(ping=401)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("Webhooks were not set up: `arm` could not make them live, or the gateway "
                      f"refused GitHub's ping.\n{UNDONE}", out)
        self.assertEqual(self.on_github(), [])
        self.as_it_was()

    def test_a_ping_nobody_saw_arrive_is_a_failure_here_though_arm_only_warns(self):
        self.set_world(ping=None)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("no ping delivery seen", out)                # arm's warning: it exited 0
        self.assertIn("Webhooks were not set up: GitHub's ping of webhook 101, 102 was not "
                      f"answered by the gateway at {THERE}.\n{UNDONE}", out)
        self.assertEqual(self.on_github(), [])
        self.as_it_was()

    def test_a_hook_that_was_there_before_survives_the_undo(self):
        theirs = {"id": 55, "active": True, "name": "web", "events": ["push"],
                  "config": {"url": "https://ci.example.test/hook", "content_type": "json"}}
        self.set_world(hooks=[theirs], ping=500)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.on_github(), [theirs])
        self.as_it_was()

    def test_it_does_not_start_over_a_hook_for_one_of_the_loops_routes(self):
        for url in (f"{THERE}/p/critic/webhooks/widgets-review",        # this install's
                    "https://old.example.test/webhooks/widgets-fix"):   # another's, same route
            with self.subTest(url):
                self.set_world(hooks=[{"id": 9, "active": False, "config": {"url": url}}], calls=[])
                kept, wrong = hooks._ready(self.loop, self.after, self.reader)
                self.assertIsNone(kept)
                self.assertIn("acme/widgets already has webhooks for this loop's routes (9). This "
                              "part creates the webhooks it then answers for, and would delete "
                              "them to undo itself", wrong)
                self.assertIn(f"`hermes dk set --loop widgets --host {THERE} --ingress repo-hooks`, "
                              "then `hermes dk apply --loop widgets --hooks` and `hermes dk arm "
                              "--loop widgets`", wrong)
                self.assertEqual(self.writes(), [])

    def test_an_account_that_cannot_read_the_webhooks_is_told_what_it_takes(self):
        self.set_world(refuse=[self.reader])
        kept, wrong = hooks._ready(self.loop, self.after, self.reader)
        self.assertIsNone(kept)
        self.assertIn(f"{self.reader} cannot read the webhooks of acme/widgets (", wrong)
        self.assertIn("a fine-grained token: Webhooks, read and write", wrong)
        self.assertIn("`hermes dk set --loop widgets --token LOGIN=/abs/path/to/its/token`, then "
                      f"`hermes dk start --webhook-host {THERE} --hook-admin LOGIN`", wrong)
        self.assertEqual(self.writes(), [])

    def test_an_account_the_loop_has_no_token_for_is_refused_before_github_is_asked(self):
        kept, wrong = hooks._ready(self.loop, self.after, "stranger")
        self.assertIsNone(kept)
        self.assertIn("--admin-token 'stranger' has no credential mapped on this loop", wrong)
        self.assertEqual(self.on_github("calls"), [])

    def test_a_hook_github_will_not_delete_is_named_and_the_loop_still_goes_back(self):
        self.set_world(ping=401, fail=["DELETE"])
        code, out = self.move()
        self.assertEqual(code, 1, out)
        for number in (101, 102):
            self.assertIn(f"webhook {number} was not deleted (", out)
            self.assertIn(f"`gh api -X DELETE repos/acme/widgets/hooks/{number}`", out)
        self.assertIn("Undoing it did not finish.", out)
        self.assertNotIn("was not set back", out)
        self.as_it_was()

    def test_the_undo_deletes_only_hooks_that_were_not_there_when_it_started(self):
        # ``_ready`` does not start over a hook for the loop's routes; were one there all the
        # same, it is not this part's to delete.
        code, out = self.move()
        self.assertEqual(code, 0, out)
        left = hooks._undo("widgets", self.shown, THERE, {101}, self.reader, lambda *_a: 0)
        self.assertEqual(left, [])
        self.assertEqual([hook["id"] for hook in self.on_github()], [101])

    def test_a_loop_something_else_changed_meanwhile_is_not_set_back(self):
        rc, out = self.run_cli(["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"])
        self.assertEqual(rc, 0, out)
        rc, out = self.run_cli(["set", "--loop", "widgets", "--cap", "7"])
        self.assertEqual(rc, 0, out)
        ran = []
        left = hooks._undo("widgets", self.shown, THERE, set(), self.reader, lambda *a: ran.append(a))
        self.assertEqual(ran, [])
        self.assertEqual(len(left), 1)
        self.assertIn("the loop is no longer as this part left it, so it was not set back onto the "
                      "sweep. Look first (`hermes dk status --loop widgets`), then: `hermes dk set "
                      "--loop widgets --host https://gateway.example --ingress sweep`", left[0])
        self.assertEqual(json.loads(self.file.read_bytes())["cap"], 7)

    def test_where_the_loop_is_against_the_one_shown(self):
        self.assertEqual(hooks._state("widgets", self.shown, THERE), "as it was")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(hooks._state("widgets", self.shown, THERE), "moved")
        self.assertEqual(hooks._state("widgets", self.shown, "https://else.example.test"), "other")
        self.file.write_text("{not json")
        self.assertEqual(hooks._state("widgets", self.shown, THERE), "unknown")

    def test_too_few_webhooks_is_not_proof(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.set_world(hooks=self.on_github()[:1])
        self.assertEqual(hooks._proven("widgets", self.reader),
                         "the loop needs 2 webhooks and the repository has 1 of them")

    def test_the_desktop_page_does_not_show_the_part_yet(self):
        self.assertTrue(wizard_finish.lacks(self.loop, "webhooks"))
        self.assertNotIn("webhooks", desktop_finish.where(self.loop)["finish_lacks"])
        self.assertIn("webhooks", start_declined.PARTS)


class Answered(unittest.TestCase):
    LOOP = {"id": "widgets", "repo": "acme/widgets", "read_token": "owner"}

    def ask(self, deliveries, error=""):
        calls = []

        def fetch(_loop, path, **kwargs):
            calls.append((kwargs.get("method", "GET"), path))
            return (None, error) if error else (deliveries, "")
        with mock.patch.object(hook_ping.gh, "fetch", side_effect=fetch):
            found = hook_ping.answered(self.LOOP, 101, None, wait=0)
        self.assertEqual({method for method, _path in calls}, {"GET"}, "it sends nothing")
        return found

    def test_only_a_newest_ping_answered_2xx_is_a_yes(self):
        ping = {"event": "ping", "status_code": 200, "delivered_at": "2026-12-26T00:00:01Z"}
        late = {"event": "ping", "status_code": 401, "delivered_at": "2026-12-26T00:00:02Z"}
        self.assertTrue(self.ask([ping]))
        self.assertTrue(self.ask([{**late, "event": "pull_request"}, ping]))
        for none in ([], [late], [ping, late], [{**ping, "status_code": None}],
                     [{**ping, "event": "pull_request"}]):
            with self.subTest(none):
                self.assertFalse(self.ask(none))
        self.assertFalse(self.ask(None, error="HTTP 404"))


if __name__ == "__main__":
    unittest.main()
