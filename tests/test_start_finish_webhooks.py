"""The finish step's third part: the loop is moved off the sweep onto webhooks (#3378).

On ``test_start_finish``'s fixture: the keyboard is a list and the verbs are recorded, not
run, so these prove what the part says and asks, in what order, what it hands which verb, and
when it undoes. The part against a real loop file and a GitHub that keeps the repository's
webhooks is tests/test_start_finish_webhooks_loop.py.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import json
import pathlib
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_finish as fin  # noqa: E402
import commands_doc  # noqa: E402
from diaktoros import wizard_finish  # noqa: E402
from diaktoros.cli import as_seen, setup_command, start_declined  # noqa: E402
from diaktoros.cli import start_finish_webhooks as hooks  # noqa: E402

FIXED, GO = fin.FIXED, fin.GO
MORE, MOVE = "Set up webhooks? [y/N]:", "Move the loop onto webhooks? [y/N]:"
HOST_Q = "Address GitHub can reach your Hermes gateway at:"
THERE = "https://hooks.example.test"
YES = ["y", THERE, "y"]
LOOP = {**fin.LOOP, "read_token": "owner", "host": "http://127.0.0.1:8644"}
SEEN = json.dumps(LOOP).encode()
MADE = [101, 102]
UNDONE = ("It was undone: the webhooks this part created are deleted and the loop on "
          "acme/widgets hears from the watchdog's sweep again, as before.")


class Asks(fin.Finish):
    def setUp(self):
        super().setUp()
        self.webhooks, self.found = True, (LOOP, SEEN)
        self.paused, self.unready, self.at, self.unproven = False, "", "moved", ""
        self.listening, self.left, self.undone = True, [], []
        self.taken, self.creates, self.deliveries, self.proofs = [], MADE, set(), []

        @contextlib.contextmanager
        def recording():                                # what `apply --hooks` would have noted
            yield list(self.creates)
        for where, name, does in (
                (hooks, "_ready", lambda *_a: self.unready),
                (hooks, "_taken", lambda *_a: (self.taken, "")),
                (hooks, "_proven", lambda *a: self.proofs.append(a) or self.unproven),
                (hooks.undo, "state", lambda *_a: self.at),
                (hooks.undo, "undo", lambda *a: self.undone.append(a[:5]) or self.left),
                (hooks.hooks_made, "recording", recording),
                (hooks.hook_ping, "known", lambda *_a: self.deliveries),
                (hooks.config, "hook_roles", lambda _loop: ("reviewer", "fixer"))):
            self.enterContext(mock.patch.object(where, name, side_effect=does))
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
                made = [] if breaks == "set" else MADE      # what `apply` had created by then
                self.assertEqual(self.undone, [("widgets", SEEN, THERE, made, "owner")])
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

    def interrupted(self, at_verb: str, where: str) -> tuple:
        """Ctrl-C as ``at_verb`` returns, with the loop then ``where``."""
        seen, out, self.at = [], io.StringIO(), where

        def verb(*argv):
            seen.append(argv[0])
            if argv[0] == at_verb:
                raise KeyboardInterrupt
            return 0
        with mock.patch.object(setup_command, "_verb", side_effect=verb), redirect_stdout(out):
            with self.assertRaises(KeyboardInterrupt):
                hooks._move(argparse.Namespace(), LOOP, SEEN, THERE, "owner", "acme/widgets")
        return seen, out.getvalue()

    def test_an_interrupt_after_the_move_undoes_it_and_is_still_an_interrupt(self):
        for at_verb, ran, made in (("set", 1, []), ("apply", 2, MADE), ("arm", 3, MADE)):
            with self.subTest(at_verb):
                self.undone.clear()
                seen, out = self.interrupted(at_verb, "moved")
                self.assertEqual(seen, ["set", "apply", "arm"][:ran])
                self.assertEqual(self.undone, [("widgets", SEEN, THERE, made, "owner")])
                self.assertIn("\nInterrupted.\n\nWebhooks were not set up: it was interrupted.\n"
                              + UNDONE, out)

    def test_an_interrupt_in_a_set_that_changed_nothing_undoes_nothing(self):
        seen, out = self.interrupted("set", "as it was")
        self.assertEqual((seen, self.undone), (["set"], []))
        self.assertEqual(out, "\nInterrupted.\n")

    def test_an_interrupt_with_a_loop_that_is_not_the_one_shown_says_to_look(self):
        for where in ("other", "unknown"):
            with self.subTest(where):
                seen, out = self.interrupted("set", where)
                self.assertEqual((seen, self.undone), (["set"], []))
                self.assertIn("The loop is not the one this part showed you", out)


class Creates(Asks):
    """Between the move and arming: only webhooks this run created, and only fresh pings."""

    def failed(self, ran: int, why: str, made: list):
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 1, out)
        self.assertEqual(self.after_fix(), self.moved()[:ran])
        self.assertEqual(self.undone, [("widgets", SEEN, THERE, made, "owner")])
        self.assertIn(f"Webhooks were not set up: {why}.\n{UNDONE}", out)

    def test_a_webhook_for_the_loops_routes_that_appeared_meanwhile_stops_it_before_apply(self):
        self.taken = [55]
        self.failed(1, "a webhook for one of the loop's routes appeared on the repository "
                       "meanwhile (55), and this part does not start over one", [])

    def test_an_apply_that_did_not_create_every_webhook_itself_is_a_failure_before_arm(self):
        self.creates = [101]
        self.failed(2, "`apply --hooks` did not create every webhook itself: one for the loop's "
                       "routes appeared on the repository meanwhile", [101])

    def test_deliveries_that_cannot_be_read_before_arm_are_a_failure_before_arm(self):
        self.deliveries = None
        self.failed(2, "the new webhooks' deliveries could not be read, so a ping could not be "
                       "told from an older one", MADE)

    def test_the_proof_is_asked_of_the_created_webhooks_with_what_each_had_before_arm(self):
        self.deliveries = {7, 8}
        code, out = self.start(typed=[*FIXED, "n", *YES])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.proofs, [("widgets", "owner", {101: {7, 8}, 102: {7, 8}})])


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


if __name__ == "__main__":
    unittest.main()
