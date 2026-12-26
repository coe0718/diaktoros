"""The wizard's webhooks part against a real loop file and a GitHub that keeps webhooks (#3378).

The real ``set``, ``apply --hooks`` and ``arm`` run; GitHub is tests/_hook_world.py, which
keeps the repository's webhooks and their deliveries. These prove what is on the repository
and in the loop after the part works and after each way it fails. What it says and asks is
tests/test_start_finish_webhooks.py.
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
from diaktoros import config, desktop_finish, gh, hook_ping, wizard_finish  # noqa: E402
from diaktoros.cli import as_seen, setup_command, start_declined, start_finish  # noqa: E402
from diaktoros.cli import start_finish_webhooks as hooks  # noqa: E402
from diaktoros.cli import start_finish_webhooks_undo as undo  # noqa: E402

THERE = "https://hooks.example.test"
UNDONE = ("It was undone: the webhooks this part created are deleted and the loop on "
          "acme/widgets hears from the watchdog's sweep again, as before.")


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

    def move(self, then=lambda: None) -> tuple:
        self.assertEqual(hooks._ready(self.loop, self.after, self.reader), "")
        then()                              # what happens while the person reads the last question
        out, code = io.StringIO(), None
        with redirect_stdout(out):
            try:
                code = hooks._move(argparse.Namespace(), self.loop, self.shown, THERE,
                                   self.reader, "acme/widgets")
            except KeyboardInterrupt:
                code = "interrupted"
        return code, out.getvalue()

    def verb(self, *argv) -> int:
        return self.run_cli(list(argv))[0]

    def as_it_was(self):
        self.assertEqual(json.loads(self.file.read_bytes()), json.loads(self.shown))
        self.assertIsNotNone(start_finish.unfinished("acme/widgets", "webhooks"))

    def test_it_works_and_the_loop_is_on_webhooks_that_are_live_and_answered(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.assertIn("Webhooks are in place", out)
        self.assertEqual(undo.state("widgets", self.shown, THERE), "moved")
        made = self.on_github()
        self.assertEqual(sorted(hook["config"]["url"] for hook in made),
                         [f"{THERE}/p/coder/webhooks/widgets-fix", f"{THERE}/p/critic/webhooks/widgets-review"])
        self.assertTrue(all(hook["active"] for hook in made))
        self.assertIsNone(start_finish.unfinished("acme/widgets", "webhooks"), "nothing left to offer")
        self.assertEqual([hook["id"] for hook in made], [101, 102])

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
                wrong = hooks._ready(self.loop, self.after, self.reader)
                self.assertIn("acme/widgets already has webhooks for this loop's routes (9). This "
                              "part creates the webhooks it then answers for, and would delete "
                              "them to undo itself", wrong)
                self.assertIn(f"`hermes dk set --loop widgets --host {THERE} --ingress repo-hooks`, "
                              "then `hermes dk apply --loop widgets --hooks` and `hermes dk arm "
                              "--loop widgets`", wrong)
                self.assertEqual(self.writes(), [])

    def test_an_account_that_cannot_read_the_webhooks_is_told_what_it_takes(self):
        self.set_world(refuse=[self.reader])
        wrong = hooks._ready(self.loop, self.after, self.reader)
        self.assertIn(f"{self.reader} cannot read the webhooks of acme/widgets (", wrong)
        self.assertIn("a fine-grained token: Webhooks, read and write", wrong)
        self.assertIn("`hermes dk set --loop widgets --token LOGIN=/abs/path/to/its/token`, then "
                      f"`hermes dk start --webhook-host {THERE} --hook-admin LOGIN`", wrong)
        self.assertEqual(self.writes(), [])

    def test_an_account_the_loop_has_no_token_for_is_refused_before_github_is_asked(self):
        wrong = hooks._ready(self.loop, self.after, "stranger")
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

    def test_the_undo_deletes_the_hooks_it_is_given_and_names_any_other_at_this_address(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        left = undo.undo("widgets", self.shown, THERE, [102, 999], self.reader, self.verb)
        self.assertEqual([hook["id"] for hook in self.on_github()], [101])
        self.assertEqual(left, ["webhook 101 posts to this loop's address and is not one this part "
                                "created, so it was left. If it should not be there: `gh api -X "
                                "DELETE repos/acme/widgets/hooks/101`"])
        self.assertNotIn(["DELETE", "/repos/acme/widgets/hooks/999", self.reader],
                         self.on_github("calls"), "one that is already gone is not asked for")
        self.as_it_was()

    def test_a_loop_something_else_changed_meanwhile_is_not_set_back_and_its_hooks_still_go(self):
        for argv in (["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"],
                     ["apply", "--loop", "widgets", "--hooks"], ["set", "--loop", "widgets", "--cap", "7"]):
            rc, out = self.run_cli(argv)
            self.assertEqual(rc, 0, out)
        ran = []
        left = undo.undo("widgets", self.shown, THERE, [101, 102], self.reader,
                         lambda *a: ran.append(a))
        self.assertEqual((ran, self.on_github()), ([], []))
        self.assertEqual(len(left), 1)
        self.assertIn("the loop is no longer as this part left it, so it was not set back onto the "
                      "sweep. Look first (`hermes dk status --loop widgets`), then: `hermes dk set "
                      "--loop widgets --host https://gateway.example --ingress sweep`", left[0])
        self.assertEqual(json.loads(self.file.read_bytes())["cap"], 7)

    def test_where_the_loop_is_against_the_one_shown(self):
        self.assertEqual(undo.state("widgets", self.shown, THERE), "as it was")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(undo.state("widgets", self.shown, THERE), "moved")
        self.assertEqual(undo.state("widgets", self.shown, "https://else.example.test"), "other")
        self.file.write_text("{not json")
        self.assertEqual(undo.state("widgets", self.shown, THERE), "unknown")

    def test_webhooks_that_are_not_the_created_ones_are_not_proof(self):
        code, out = self.move()
        self.assertEqual(code, 0, out)
        fresh = {101: set(), 102: set()}
        self.assertEqual(hooks._proven("widgets", self.reader, fresh), "")
        self.assertEqual(hooks._proven("widgets", self.reader, {101: set(), 103: set()}),
                         "the loop's webhooks on the repository are not the ones this part "
                         "created (101, 102, not 101, 103)")
        self.set_world(hooks=self.on_github()[:1])
        self.assertIn("are not the ones this part created (101, not 101, 102)",
                      hooks._proven("widgets", self.reader, fresh))

    def test_the_desktop_page_does_not_show_the_part_yet(self):
        self.assertTrue(wizard_finish.lacks(self.loop, "webhooks"))
        self.assertNotIn("webhooks", desktop_finish.where(self.loop)["finish_lacks"])
        self.assertIn("webhooks", start_declined.PARTS)


class Found(Loop):
    """What a review found (#3487): each fails on the part as first written."""

    def test_a_loop_that_had_no_address_gets_none_back(self):                       # F1
        raw = json.loads(self.file.read_bytes())
        del raw["host"]
        self.file.write_text(json.dumps(raw))
        self.loop, self.shown = start_finish.unfinished("acme/widgets", "webhooks")
        self.assertNotIn("host", json.loads(self.shown))
        self.after = {**self.loop, "host": THERE, "ingress": "repo-hooks"}
        self.set_world(ping=None)
        code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn(UNDONE, out)
        self.assertEqual(self.on_github(), [])
        self.assertEqual(self.file.read_bytes(), self.shown, "the very bytes that were shown")
        self.as_it_was()

    def test_a_loop_with_no_address_that_works_names_no_address_to_go_back_to(self):
        raw = json.loads(self.file.read_bytes())
        del raw["host"]
        self.file.write_text(json.dumps(raw))
        self.loop, self.shown = start_finish.unfinished("acme/widgets", "webhooks")
        code, out = self.move()
        self.assertEqual(code, 0, out)
        self.assertIn("To go back: `hermes dk set --loop widgets --ingress sweep`", out)

    def test_the_address_is_taken_off_only_exactly_the_loop_set_left(self):
        raw = json.loads(self.shown)
        del raw["host"]
        shown = json.dumps(raw).encode()
        self.file.write_text(json.dumps({**raw, "host": THERE, "cap": 7}))
        self.assertFalse(undo._unhost("widgets", shown, THERE))
        self.assertEqual(json.loads(self.file.read_bytes())["cap"], 7)
        self.file.write_text(json.dumps({**raw, "host": THERE}))
        self.assertTrue(undo._unhost("widgets", shown, THERE))
        self.assertEqual(self.file.read_bytes(), shown)

    def test_ctrl_c_as_the_first_set_returns_puts_the_loop_back(self):             # F2
        real = setup_command._verb

        def verb(*argv):
            code = real(*argv)
            if "--ingress=repo-hooks" in argv:
                self.assertEqual(undo.state("widgets", self.shown, THERE), "moved")
                raise KeyboardInterrupt
            return code
        with mock.patch.object(setup_command, "_verb", side_effect=verb):
            code, out = self.move()
        self.assertEqual(code, "interrupted", out)
        self.assertIn("Webhooks were not set up: it was interrupted.\n" + UNDONE, out)
        self.assertEqual(self.writes(), [])
        self.as_it_was()

    def other_installs(self):
        self.theirs = {"id": 55, "active": True, "name": "web", "events": ["pull_request"],
                       "config": {"url": "https://other.example/webhooks/widgets-fix",
                                  "content_type": "json"}}
        self.set_world(hooks=[*self.on_github(), self.theirs], ping=None)

    def test_another_installs_hook_made_while_the_person_answers_is_never_touched(self):   # F3
        code, out = self.move(then=self.other_installs)
        self.assertEqual(code, 1, out)
        self.assertIn("a webhook for one of the loop's routes appeared on the repository "
                      "meanwhile (55), and this part does not start over one", out)
        self.assertEqual((self.on_github(), self.writes()), ([self.theirs], []))
        self.as_it_was()

    def test_one_made_in_the_instant_before_apply_is_refused_by_apply_and_left_alone(self):  # F3
        real, looks = hooks._taken, []

        def taken(*a):                      # it appears right after the part's second look
            found = real(*a)
            if looks:
                self.other_installs()
            looks.append(1)
            return found
        with mock.patch.object(hooks, "_taken", side_effect=taken):
            code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("refused: installed fixer hook 55 points at unexpected URL", out)
        self.assertIn("Webhooks were not set up: `apply --hooks` could not create them.\n"
                      + UNDONE, out)
        self.assertEqual((self.on_github(), self.writes()), ([self.theirs], []))
        self.as_it_was()

    def test_an_old_answered_ping_does_not_prove_a_new_one_nobody_saw(self):               # F4
        real = setup_command._verb

        def verb(*argv):
            code = real(*argv)
            if "--hooks" in argv:           # each new hook has an answered ping; arm's are lost
                self.set_world(ping=None, deliveries={
                    str(hook["id"]): [{"id": 9000 + hook["id"], "event": "ping", "status_code": 200,
                                       "delivered_at": "2026-12-26T00:00:00Z"}]
                    for hook in self.on_github()})
            return code
        with mock.patch.object(setup_command, "_verb", side_effect=verb):
            code, out = self.move()
        self.assertEqual(code, 1, out)
        self.assertIn("no ping delivery seen", out)                 # arm: silent, exit 0
        self.assertIn("GitHub's ping of webhook 101, 102 was not answered by the gateway", out)
        self.assertNotIn("Webhooks are in place", out)
        self.assertEqual(self.on_github(), [])
        self.as_it_was()


class Second(Loop):
    """What the second review found (#3487)."""

    def racing_post(self, outcome):
        """``gh.api`` whose second hook POST never reaches GitHub, while someone else makes a
        hook at that very address. ``outcome``: a status GitHub answered with, ``None`` for no
        answer, or ``KeyboardInterrupt``."""
        real, posts = gh.api, []

        def api(loop, path, method="GET", body=None, login=None):
            if method == "POST" and path.endswith("/hooks"):
                posts.append(body["config"]["url"])
                if len(posts) == 2:
                    self.theirs = {"id": 55, "active": True, "name": "web", "events": body["events"],
                                   "config": {"url": posts[-1], "content_type": "json"}}
                    self.set_world(hooks=[*self.on_github(), self.theirs])
                    if outcome is KeyboardInterrupt:
                        raise KeyboardInterrupt
                    gh._LAST.status, gh._LAST.error = outcome, "POST failed"
                    return None
            return real(loop, path, method, body, login)
        return mock.patch.object(gh, "api", api)

    def deleted(self) -> list:
        return [call[1].rsplit("/", 1)[1] for call in self.on_github("calls") if call[0] == "DELETE"]

    def test_a_hook_someone_made_at_this_address_during_a_failed_create_is_left_and_named(self):
        for outcome in (None, 502, 422, KeyboardInterrupt):         # F3
            with self.subTest(outcome):
                self.set_world(hooks=[], calls=[], deliveries={})
                with self.racing_post(outcome):
                    code, out = self.move()
                self.assertEqual(code, "interrupted" if outcome is KeyboardInterrupt else 1, out)
                self.assertEqual(self.on_github(), [self.theirs], "theirs is there, ours is not")
                self.assertEqual(self.deleted(), ["101"], "only the one GitHub confirmed to us")
                self.assertIn("webhook 55 posts to this loop's address and is not one this part "
                              "created, so it was left.", out)
                self.assertNotIn("It was undone", out)
                if outcome != 422:          # unanswered: the create itself says it cannot tell
                    self.assertIn("hook 55 appeared while a hook's creation went unanswered. It "
                                  "may be that hook or someone else's, so it was left: `gh api -X "
                                  "DELETE repos/acme/widgets/hooks/55`", out)
                self.as_it_was()

    def test_a_create_github_refused_guesses_nothing_for_any_caller(self):
        for argv in (["set", "--loop", "widgets", "--host", THERE, "--ingress", "repo-hooks"],):
            self.assertEqual(self.run_cli(argv)[0], 0)
        with self.racing_post(422):                                 # no recording: plain apply
            rc, out = self.run_cli(["apply", "--loop", "widgets", "--hooks"])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("created hooks removed", out)
        self.assertEqual((self.on_github(), self.deleted()), ([self.theirs], ["101"]))

    def test_a_change_between_the_undos_look_and_its_set_is_not_overwritten(self):   # F5
        code, out = self.move()
        self.assertEqual(code, 0, out)
        real, reads = as_seen.read, []

        def read(lid):
            found = real(lid)
            reads.append(lid)
            if len(reads) == 1:             # someone else's change, right after the undo looked
                with mock.patch.object(as_seen, "read", real):
                    rc, said = self.run_cli(["set", "--loop", "widgets", "--host",
                                             "https://concurrent.example"])
                self.assertEqual(rc, 0, said)
            return found
        with mock.patch.object(as_seen, "read", read):
            left = undo.undo("widgets", self.shown, THERE, [101, 102], self.reader, self.verb)
        now = json.loads(self.file.read_bytes())
        self.assertEqual((now["host"], now["ingress"]), ("https://concurrent.example", "repo-hooks"))
        self.assertEqual(len(left), 1, left)
        self.assertIn("the loop was not set back onto the sweep", left[0])


class Answered(unittest.TestCase):
    LOOP = {"id": "widgets", "repo": "acme/widgets", "read_token": "owner"}

    def ask(self, deliveries, before=(), error=""):
        calls = []

        def fetch(_loop, path, **kwargs):
            calls.append((kwargs.get("method", "GET"), path))
            return (None, error) if error else (deliveries, "")
        with mock.patch.object(hook_ping.gh, "fetch", side_effect=fetch):
            found = hook_ping.answered(self.LOOP, 101, None, set(before), wait=0)
            known = hook_ping.known(self.LOOP, 101, None)
        self.assertEqual({method for method, _path in calls}, {"GET"}, "it sends nothing")
        self.assertEqual(known, None if error else {item.get("id") for item in deliveries})
        return found

    def test_only_a_newest_new_ping_answered_2xx_is_a_yes(self):
        ping = {"id": 1, "event": "ping", "status_code": 200, "delivered_at": "2026-12-26T00:00:01Z"}
        late = {"id": 2, "event": "ping", "status_code": 401, "delivered_at": "2026-12-26T00:00:02Z"}
        self.assertTrue(self.ask([ping]))
        self.assertTrue(self.ask([{**late, "event": "pull_request"}, ping]))
        self.assertTrue(self.ask([ping, late], before={2}), "the refusal was there before")
        for none in ([], [late], [ping, late], [{**ping, "status_code": None}],
                     [{**ping, "event": "pull_request"}]):
            with self.subTest(none):
                self.assertFalse(self.ask(none))
        self.assertFalse(self.ask([ping], before={1}), "a delivery that was already there")
        pending = {**late, "status_code": None}                     # second review: newer, unanswered
        self.assertFalse(self.ask([ping, pending]), "an earlier 200 does not answer a newer ping")
        self.assertFalse(self.ask([pending, ping]))
        self.assertTrue(self.ask([ping, pending], before={2}))
        self.assertFalse(self.ask(None, error="HTTP 404"))


if __name__ == "__main__":
    unittest.main()
