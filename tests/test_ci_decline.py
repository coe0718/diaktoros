"""#1526: a CI-fix turn that rightly does not push ends through the broker, not its summary.

The real RunBroker serves a real Unix socket (``test_fixer_answers``' harness: GitHub an in-memory
fake, the push a stub). A CI-fix turn declines with ``request_review --decline KIND``: one PR
comment, one ledger record, one urgent notice, and the broker's ``completed``, so the turn ends
succeeded and nothing retries it. Every other use is refused before anything is spent.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import dataclasses
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_answers as base  # noqa: E402
from diaktoros import broker_client, ci_decline, explain, observer, prompts  # noqa: E402
from diaktoros import conflict_person, watch_conflicts  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from diaktoros import run_supervisor  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402

HEAD, REPO = base.HEAD, base.REPO
WHY = ("`tests/file_sizes.py` fails: diaktoros/cli/apply_command.py::_apply is 352 units against "
       "its baseline 351. The only failure; the function grew by a docstring line.\n")


class Decline(base.Base):
    def setUp(self):
        super().setUp()
        self.scope = dataclasses.replace(self.scope, ci_fix=True)
        self.notices = []
        patch = mock.patch.object(observer, "notify",
                                  side_effect=lambda *a, **kw: self.notices.append((a, kw)))
        patch.start()
        self.addCleanup(patch.stop)

    def decline(self, server, kind="size-limit", body=WHY):
        return self.send(server, {"operation": "request_review", "body": body,
                                  "verdict": f"DECLINE:{kind}"})

    def declines(self):
        with ledger.connect(self.db) as con:
            return con.execute("SELECT run_id, pr, head, kind, body FROM declines").fetchall()

    def test_a_ci_fix_turn_cannot_use_the_conflict_fallback_after_a_refused_push(self):
        # F3: the fallback decline after a push that wrote nothing is for conflict turns only.
        ci_fix = dataclasses.replace(self.scope, ci_fix=True, merge=None)
        with mock.patch.object(self, "scope", ci_fix), \
                mock.patch.object(base.safe_push, "push",
                                  side_effect=base.safe_push.PreWrite("write denied: PR branch moved")), \
                self.serving() as server:
            self.assertFalse(self.send(server, {"operation": "push",
                                                "manifest": base.manifest()})["ok"])
            refused = self.decline(server)
            self.assertFalse(refused["ok"])
            self.assertIn("run capability already used", refused["error"])
            self.assertFalse(server.completed)
        self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))

    def test_a_ci_fix_that_declines_posts_once_records_once_and_ends_the_turn_done(self):
        with self.serving() as server:
            result = self.decline(server)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["result"]["answers"], "posted")
            self.assertTrue(server.completed)          # run_turn returns 0: the run succeeds
            self.assertFalse(self.decline(server)["ok"])   # one write per turn
        posts = self.fake.posts()
        self.assertEqual([p.rsplit("/", 1)[1] for p, _, _ in posts], ["comments"])
        text = posts[0][1]["body"]
        self.assertIn("CI fix declined (size-limit): no push.", text)
        self.assertIn("_apply is 352 units", text)
        self.assertIn(ci_decline.KINDS["size-limit"], text)
        self.assertEqual([tuple(r) for r in self.declines()],
                         [(self.run_id, 7, HEAD, "size-limit", WHY)])
        with Supervisor(self.db)._connect() as con:   # a write: never replayed, nor re-armed
            self.assertIsNotNone(run_supervisor.write_records(con, self.run_id))
        (args, kw), = self.notices
        self.assertEqual((args[2], args[3], args[4]), ("ci_declined", 7, HEAD))
        self.assertEqual((kw["identity"], kw["next_turn"]), (self.run_id, "you"))
        self.assertIn("declined (size-limit): `tests/file_sizes.py` fails", kw["outcome"])

    def test_not_this_pr_names_its_own_next_move(self):
        with self.serving() as server:
            self.assertTrue(self.decline(server, "not-this-pr", "The runner was shut down.")["ok"])
        self.assertIn(ci_decline.KINDS["not-this-pr"], self.fake.posts()[0][1]["body"])
        self.assertIn(ci_decline.KINDS["not-this-pr"], self.notices[0][1]["outcome"])

    def test_every_other_decline_is_refused_before_anything_is_spent(self):
        review_fix = dataclasses.replace(self.scope, ci_fix=False)
        with mock.patch.object(self, "scope", review_fix), self.serving() as server:
            refused = self.decline(server)
            self.assertFalse(refused["ok"])
            self.assertIn("only a CI-fix turn", refused["error"])
            self.assertFalse(server.completed)
        with self.serving() as server:
            for kind, body in (("flaky", WHY), ("size-limit", ""), ("size-limit", "  \n")):
                with self.subTest(kind=kind, body=body[:5]):
                    self.assertFalse(self.decline(server, kind, body)["ok"])
            self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))
            self.assertTrue(self.decline(server)["ok"])    # still unspent
        self.assertEqual(len(self.declines()), 1)

    def test_a_decline_after_a_push_is_refused(self):
        with self.serving() as server:
            self.assertTrue(self.send(server, {"operation": "push",
                                               "manifest": base.manifest()})["ok"])
            refused = self.decline(server)
            self.assertFalse(refused["ok"])
            self.assertIn("pushed nothing", refused["error"])
        self.assertEqual(self.declines(), [])

    def test_a_turn_that_never_calls_the_broker_is_still_unpublished(self):
        with self.serving() as server:
            self.assertEqual((server.requests, server.completed), (0, False))


CONFLICT_WHY = "a.py: main renamed parse() and this PR changed its contract; I cannot tell which.\n"
MERGE = {"base_ref": "main", "base_sha": "c" * 40, "tree": "d" * 40}


class ConflictDecline(Decline):
    """#2034: a conflict turn that cannot resolve a file declines as ``needs-a-person``."""
    def setUp(self):
        super().setUp()
        self.scope = dataclasses.replace(self.scope, ci_fix=False, merge=MERGE)

    def test_a_conflict_turn_that_declines_posts_records_notifies_once_and_ends_done(self):
        with self.serving() as server:
            result = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertTrue(result["ok"], result)
            self.assertTrue(server.completed)
            self.assertFalse(self.decline(server, "needs-a-person", CONFLICT_WHY)["ok"])
        posts = self.fake.posts()
        self.assertEqual(len(posts), 1)
        text = posts[0][1]["body"]
        self.assertIn("Conflict resolution declined (needs-a-person): no push.", text)
        self.assertIn("merge the base by hand", text)
        self.assertEqual([tuple(r) for r in self.declines()],
                         [(self.run_id, 7, HEAD, "needs-a-person", CONFLICT_WHY)])
        with Supervisor(self.db)._connect() as con:
            self.assertIsNotNone(run_supervisor.write_records(con, self.run_id))
        (args, kw), = self.notices
        self.assertEqual((args[2], args[3]), ("ci_declined", 7))
        self.assertIn("merge the base by hand", kw["outcome"])

    def test_kinds_are_refused_on_the_wrong_scope(self):
        with self.serving() as server:
            for kind in ("size-limit", "not-this-pr"):
                refused = self.decline(server, kind)
                self.assertFalse(refused["ok"])
                self.assertIn("only a CI-fix turn", refused["error"])
        for scope in (dataclasses.replace(self.scope, merge=None, ci_fix=True),
                      dataclasses.replace(self.scope, merge=None, ci_fix=False)):
            with mock.patch.object(self, "scope", scope), self.serving() as server:
                refused = self.decline(server, "needs-a-person", CONFLICT_WHY)
                self.assertFalse(refused["ok"])
                self.assertIn("only a conflict-resolution turn", refused["error"])
        self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))

    def person(self, head=HEAD):
        return conflict_person.get(state_mod.state_for(self.loop), 7, head)

    def sweep(self, tip):
        """The watchdog's conflict pass for #7 at HEAD against base tip ``tip``: the enqueue mock."""
        with mock.patch.object(watch_conflicts, "base_tip", return_value=tip), \
                mock.patch.object(watch_conflicts.config, "unattended_fixer_push_enabled",
                                  return_value=True), \
                mock.patch.object(watch_conflicts, "fix_owed", return_value=""), \
                mock.patch.object(watch_conflicts.gate, "enqueue_isolated",
                                  return_value="enqueued") as enqueue:
            watch_conflicts.act_on_conflicts(self.loop, state_mod.state_for(self.loop),
                                             [(7, HEAD, "b" * 40, "fixer")], {})
        return enqueue

    def test_a_declined_conflict_is_a_persons_until_it_lapses_or_a_new_head(self):
        self.sweep("e" * 40).assert_called_once()            # nothing declined yet: queued
        with self.serving() as server:
            self.assertTrue(self.decline(server, "needs-a-person", CONFLICT_WHY)["ok"])
        self.assertIn("the fixer declined to resolve it", self.person())
        self.sweep("f" * 40).assert_not_called()             # a later base tip: not requeued
        self.assertEqual(self.person("b" * 40), "")          # a new head is not held
        later = conflict_person.time.time() + conflict_person.WHOLE_FILE_RETRY_S + 1
        with mock.patch.object(conflict_person.time, "time", return_value=later):
            self.assertEqual(self.person(), "")              # lapses after a day (#1271)
            self.sweep("f" * 40).assert_called_once()

    def test_a_denied_conflict_decline_hands_nothing_to_a_person(self):
        with mock.patch.object(base.broker_ipc.broker, "authorize",
                               side_effect=base.broker_ipc.broker.BrokerDenied("not the fixer")), \
                self.serving() as server:
            refused = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertFalse(refused["ok"])
            self.assertIn("answers comment denied", refused["error"])
            self.assertFalse(server.completed)
        self.assertEqual(self.fake.posts(), [])
        self.assertEqual(self.person(), "")                  # the next sweep may queue a turn
        self.sweep("f" * 40).assert_called_once()

    def explained(self):
        """``explain``'s blockers for #7 at HEAD, read from this test's ledger."""
        c = types.SimpleNamespace(pr={}, state="open", repo=REPO, number=7, head=HEAD,
                                  short=HEAD[:7], blockers=[])
        with mock.patch.object(explain.config, "host_path", return_value=self.db), \
                mock.patch.multiple(explain, _read_blockers=mock.DEFAULT,
                                    _gate_blockers=mock.DEFAULT, _run_blockers=mock.DEFAULT):
            explain._blockers(c)
        return c.blockers

    def finish(self):
        """The worker's completion of the run after the turn: the broker never completed, so the
        turn raised ``TurnDenied`` (not ``retryable``): rc 0 with that error, no automatic retry."""
        sup = Supervisor(self.db)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET owner='w' WHERE id=?", (self.run_id,))
        state = sup.complete_uncertain(self.run_id, "w", 0, "agent exited without a confirmed "
                                       "scoped write", retry=False)
        with sup._connect() as con:
            return state, run_supervisor.write_records(con, self.run_id)

    def test_an_undelivered_decline_is_no_decline_notice_explain_or_record(self):
        """#2034 review 2 F1: a decline whose comment was definitely not posted (authorization
        denied; its answers record unwritable, so no POST) sends no notice, leaves no decline row
        for ``explain`` or the supervisor, and the run fails, never ending as declined."""
        denied = mock.patch.object(base.broker_ipc.broker, "authorize",
                                   side_effect=base.broker_ipc.broker.BrokerDenied("not the fixer"))
        unrecorded = mock.patch.object(Supervisor, "begin_answers",
                                       side_effect=RuntimeError("ledger busy"))
        for name, patch in (("denied", denied), ("unrecorded", unrecorded)):
            with self.subTest(outcome=name):
                self.setUp()
                with patch, self.serving() as server:
                    refused = self.decline(server, "needs-a-person", CONFLICT_WHY)
                    self.assertIn(f"answers comment {name}", refused["error"])
                    self.assertFalse(server.completed)
                self.assertEqual((self.fake.posts(), self.notices, self.declines()), ([], [], []))
                self.assertEqual(self.explained(), [])
                self.assertEqual(self.person(), "")
                # The run fails, never succeeds as declined. No POST was made, so a denied answers
                # row is no write record (#2320), nor is none (unrecorded): an operator `retry` or
                # a redelivery may re-arm it. A later base tip queues a new turn.
                state, records = self.finish()
                self.assertEqual((state, records), ("failed", None))
                self.sweep("f" * 40).assert_called_once()

    def test_an_uncertain_decline_is_still_a_decline(self):
        """A POST whose outcome is unknown may have landed: the decline stands (never replayed)."""
        with mock.patch.object(base.broker_ipc.broker, "post_fixer_answers",
                               side_effect=RuntimeError("connection reset")), \
                self.serving() as server:
            self.assertEqual(self.decline(server, "needs-a-person", CONFLICT_WHY)["result"]
                             ["answers"], "uncertain")
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(len(self.declines()), 1)
        self.assertIn("conflict resolution", self.explained()[0])
        self.assertIn("the fixer declined to resolve it", self.person())

    def test_a_ci_decline_records_no_conflict(self):
        ci_fix = dataclasses.replace(self.scope, ci_fix=True, merge=None)
        with mock.patch.object(self, "scope", ci_fix), self.serving() as server:
            self.assertTrue(self.decline(server, "size-limit")["ok"])
        self.assertEqual(self.person(), "")

    def test_a_conflict_decline_after_a_push_is_refused(self):
        with self.serving() as server:
            self.assertTrue(self.send(server, {"operation": "push",
                                               "manifest": base.manifest()})["ok"])
            refused = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertFalse(refused["ok"])
            self.assertIn("only a turn that pushed nothing may decline", refused["error"])
        self.assertEqual((self.declines(), self.notices), ([], []))
        self.assertEqual(self.person(), "")

    def test_a_temporary_push_refusal_does_not_open_the_conflict_fallback(self):
        # #4088: a PreWrite marked transient is not a conflict the turn may hand to a person.
        refusal = base.safe_push.PreWrite.of(TimeoutError("read timed out"))
        self.assertTrue(refusal.transient)
        with mock.patch.object(base.safe_push, "push", side_effect=refusal), \
                self.serving() as server:
            self.assertFalse(self.send(server, {"operation": "push",
                                                "manifest": base.manifest()})["ok"])
            refused = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertFalse(refused["ok"])
            self.assertIn("run capability already used", refused["error"])
            self.assertFalse(server.completed)
        self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))
        self.assertEqual(self.person(), "")
        self.sweep("f" * 40).assert_called_once()

    def test_failed_git_fetch_does_not_hand_conflict_to_a_person(self):
        def failed_fetch(*args, **kwargs):
            git = base.safe_push._Isolated(Path(tempfile.gettempdir()), {}, "file")
            try:
                git.run("--git-dir", "/nonexistent/objects.git", "fetch", "/nonexistent/remote")
            except base.safe_push.broker.BrokerDenied as exc:
                raise base.safe_push.PreWrite.of(exc) from exc

        with mock.patch.object(base.safe_push, "push", side_effect=failed_fetch), \
                self.serving() as server:
            self.assertFalse(self.send(server, {"operation": "push",
                                                "manifest": base.manifest()})["ok"])
            self.assertFalse(self.decline(server, "needs-a-person", CONFLICT_WHY)["ok"])
            self.assertFalse(server.completed)
        self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))
        self.assertEqual(self.person(), "")
        self.sweep("f" * 40).assert_called_once()

    def test_git_timeout_is_transient_only_for_fetch(self):
        git = base.safe_push._Isolated(Path(tempfile.gettempdir()), {}, "file")
        for command, transient in (("fetch", True), ("read-tree", False)):
            with self.subTest(command=command), \
                    mock.patch.object(base.safe_push.subprocess, "run",
                                      side_effect=base.safe_push.subprocess.TimeoutExpired("git", 90)):
                with self.assertRaises(base.safe_push.broker.BrokerDenied) as caught:
                    git.run("--git-dir", "/nonexistent/objects.git", command, "arg")
                self.assertEqual(base.safe_push.PreWrite.of(caught.exception).transient, transient)

    def test_a_denied_first_decline_spends_the_fallback_after_a_refused_push(self):
        # F2: the first decline reaches authorization and is denied; the fallback is spent.
        with mock.patch.object(base.safe_push, "push",
                               side_effect=base.safe_push.PreWrite("write denied: PR branch moved")), \
                mock.patch.object(base.broker_ipc.broker, "authorize",
                                  side_effect=base.broker_ipc.broker.BrokerDenied("not the fixer")), \
                self.serving() as server:
            self.assertFalse(self.send(server, {"operation": "push",
                                                "manifest": base.manifest()})["ok"])
            first = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertFalse(first["ok"])
            self.assertIn("answers comment denied", first["error"])
            second = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertFalse(second["ok"])
            self.assertIn("run capability already used", second["error"])
        self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))

    def test_a_conflict_decline_is_refused_when_a_push_failure_cannot_be_quarantined(self):
        # F1: when quarantine cannot be saved, a PushFailure still never opens the fallback.
        with mock.patch.object(base.safe_push, "push",
                               side_effect=base.safe_push.PushFailure("unknown")), \
                mock.patch.object(Supervisor, "quarantine_push",
                                  side_effect=RuntimeError("ledger busy")), \
                self.serving() as server:
            self.assertFalse(self.send(server, {"operation": "push",
                                                "manifest": base.manifest()})["ok"])
            refused = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertFalse(refused["ok"])
            self.assertIn("run capability already used", refused["error"])
        self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))

    def test_a_conflict_turn_can_decline_after_a_push_that_definitely_wrote_nothing(self):
        # #4066: a push refused by PreWrite or a ScopeHold wrote nothing and withdrew its
        # intent, so the conflict turn's prompt still reaches its decline comment.
        for refusal in (base.safe_push.PreWrite("write denied: PR branch moved"),
                        base.safe_push.scope_lock.ScopeHold("another turn holds this scope")):
            with self.subTest(refusal=type(refusal).__name__):
                self.setUp()
                with mock.patch.object(base.safe_push, "push", side_effect=refusal), \
                        self.serving() as server:
                    self.assertFalse(self.send(server, {"operation": "push",
                                                        "manifest": base.manifest()})["ok"])
                    result = self.decline(server, "needs-a-person", CONFLICT_WHY)
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["result"]["answers"], "posted")
                    self.assertTrue(server.completed)
                    self.assertFalse(self.decline(server, "needs-a-person", CONFLICT_WHY)["ok"])
                posts = self.fake.posts()
                self.assertEqual(len(posts), 1)
                self.assertIn("Conflict resolution declined (needs-a-person): no push.",
                              posts[0][1]["body"])
                self.assertEqual([tuple(r) for r in self.declines()],
                                 [(self.run_id, 7, HEAD, "needs-a-person", CONFLICT_WHY)])
                self.assertIsNone(Supervisor(self.db).get("fix")["push_intent"])

    def test_a_refused_decline_does_not_spend_the_fallback_after_a_push_that_wrote_nothing(self):
        # #4066: the fallback is spent only when the request passes validation, so an invalid
        # body leaves it available for the corrected decline.
        with mock.patch.object(base.safe_push, "push",
                               side_effect=base.safe_push.PreWrite("write denied: PR branch moved")), \
                self.serving() as server:
            self.assertFalse(self.send(server, {"operation": "push",
                                                "manifest": base.manifest()})["ok"])
            for bad in ("   \n", CONFLICT_WHY.replace("cannot tell", "cannot tell") + "\x00"):
                with self.subTest(bad=bad[:6]):
                    refused = self.decline(server, "needs-a-person", bad)
                    self.assertFalse(refused["ok"])
                    self.assertIn("nothing was written, resubmit", refused["error"])
            result = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertTrue(result["ok"], result)
            self.assertTrue(server.completed)
        self.assertEqual(len(self.fake.posts()), 1)

    def test_a_conflict_decline_is_refused_after_a_push_that_may_have_written(self):
        # A PushFailure crossed the attempt boundary and may have written: never unspent.
        with mock.patch.object(base.safe_push, "push",
                               side_effect=base.safe_push.PushFailure("git push failed after the attempt began")), \
                self.serving() as server:
            self.assertFalse(self.send(server, {"operation": "push",
                                                "manifest": base.manifest()})["ok"])
            refused = self.decline(server, "needs-a-person", CONFLICT_WHY)
            self.assertFalse(refused["ok"])
            self.assertIn("every write from this turn is refused", refused["error"])
        self.assertEqual((self.fake.posts(), self.declines(), self.notices), ([], [], []))
        self.assertTrue(Supervisor(self.db).post_write_hold(REPO, 7))

    def test_the_conflict_prompt_says_to_decline_not_just_summarize(self):
        text = " ".join(prompts.ISOLATED_CONFLICT.split())
        self.assertIn("--decline needs-a-person`", text)
        self.assertNotIn("do not push: say so in your summary", text)
        self.assertIn("when nothing was pushed, write why to `/tmp/why.md` and decline", text)
        self.assertNotIn("say plainly in your summary that nothing was published", text)


class Client(unittest.TestCase):
    def run_client(self, *argv):
        with tempfile.TemporaryDirectory() as tmp:
            why = Path(tmp) / "why.md"
            why.write_text(WHY)
            argv = [a.replace("WHY", str(why)) for a in argv]
            with mock.patch.object(broker_client, "call", return_value={"ok": True}) as call, \
                    mock.patch.object(sys, "argv", ["broker_client", *argv]), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                try:
                    broker_client.main()
                except SystemExit:
                    pass
            return call.call_args_list

    def test_the_client_sends_the_kind_as_the_verdict(self):
        self.assertEqual(self.run_client("request_review", "--answers-file", "WHY",
                                         "--decline", "size-limit"),
                         [mock.call("request_review", body=WHY, verdict="DECLINE:size-limit")])

    def test_the_client_refuses_a_decline_it_cannot_send(self):
        for argv in (("request_review", "--decline", "size-limit"),
                     ("request_review", "--answers-file", "WHY", "--dispute", "--decline",
                      "not-this-pr"),
                     ("request_review", "--answers-file", "WHY", "--decline", "flaky"),
                     ("review", "--answers-file", "WHY", "--decline", "size-limit")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_client(*argv), [])
        self.assertEqual(broker_client.DECLINE_KINDS, tuple(ci_decline.KINDS))


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the borrowed harness's classes run in test_fixer_answers."""
    suite = unittest.TestSuite()
    for cls in (Decline, ConflictDecline, Client):
        for name in sorted(vars(cls)):
            if name.startswith("test_"):
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
