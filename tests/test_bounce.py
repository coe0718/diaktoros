"""#2795: a fixer head that is not ready goes back to the fixer before its review.

The rule (``bounce``: no test changed in the PR, or a finding the fixer's answers mark not fixed;
at most two per verdict), the reviewer gate's step (``gate_reviewer.bounced``, through the real
``main``), the bounce turn (its role, prompt, launch and push scope), its end without a push,
which hands the head back to the reviewer gate, and what ``ready`` and ``explain`` say meanwhile.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import test_merge_check as tmc  # noqa: E402
from diaktoros import explain, ready  # noqa: E402
from diaktoros import bounce, config, gate, gh, prompts, review_kick, safe_push  # noqa: E402
from diaktoros import explain_next  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.run_supervisor import Supervisor, claims, turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from scripts import gate_reviewer  # noqa: E402

REPO = "acme/widgets"
HEAD, NEXT = "a" * 40, "b" * 40
CODE = [{"filename": "diaktoros/x.py"}, {"filename": "docs/x.md"}]
TESTED = CODE + [{"filename": "tests/test_x.py"}]
OPEN = {"F1": {"state": "open", "head": HEAD, "text": "x.py:1: off by one",
               "last_text": "x.py:1: off by one"},
        "F2": {"state": "open", "head": HEAD, "text": "no test", "last_text": "no test"}}


class Home(unittest.TestCase):
    """A loop with fixer pushes on, its state, and a host ledger of its own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.loop = config.normalize({
            "id": "widgets", "repo": REPO, "base": "main", "cap": 3, "fixers": ["fixer"],
            "reviewers": ["reviewer"], "read_token": "reader", "clone": str(self.root),
            "state_dir": str(self.root / "state"), "unattended_fixer_push": True,
            "seats": {"reviewer": {"profile": "rev", "route": "r", "login": "reviewer"},
                      "fixer": {"profile": "fix", "route": "f", "login": "fixer"}}})
        self.st = state_mod.state_for(self.loop)
        self.db = self.root / "runs.sqlite"
        self.sup = Supervisor(self.db)

    def add(self, head, key, state="pending", pushed=False):
        """A fixer row ``key`` at ``head``, in ``state``."""
        delivery = f"d-{head[:4]}-{key}"
        self.sup.enqueue(delivery, REPO, 8, head, "fixer", turn_key=key)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, push_confirmed=? WHERE delivery=?",
                        (state, 1.0 if pushed else None, delivery))
        return self.sup.get(delivery)

    def answered(self, statuses):
        """The fixer's posted answers at ``HEAD``, stating ``statuses`` (``finding_status``)."""
        row = self.add(HEAD, "t-answers", "succeeded", pushed=True)
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO fixer_answers(run_id,repo,pr,base,head,body,state,created,"
                        "updated,statuses) VALUES(?,?,8,?,?,'a','posted',0,0,?)",
                        (row["id"], REPO, HEAD, HEAD, json.dumps(statuses)))

    def files(self, files):
        return mock.patch.object(gh, "pr_files_read", return_value=(files, ""))


class Rule(Home):
    def test_code_with_no_test_is_untested_and_docs_or_tests_alone_are_not(self):
        self.assertEqual(bounce.untested(CODE), ["diaktoros/x.py"])
        for files in (TESTED, [{"filename": "docs/x.md"}, {"filename": "README.md"}],
                      [{"filename": "tests/test_x.py"}], []):
            with self.subTest(files=files):
                self.assertEqual(bounce.untested(files), [])

    def test_the_reason_names_what_is_unfinished(self):
        with self.files(CODE + [{"filename": "diaktoros/y.py"}]):
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db),
                             "the PR changes code (`diaktoros/x.py` and 1 more) but no test file")
        self.st.findings_put(8, {"findings": dict(OPEN), "last_head": HEAD})
        self.answered({"F1": "fixed", "F2": "not-fixed"})
        with self.files(TESTED):
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db),
                             "the fixer's answers mark F2 not fixed")

    def test_a_not_fixed_status_counts_only_while_its_finding_is_open(self):
        # A newer review closed F2 after the answers that marked it: nothing is sent back.
        self.answered({"F1": "fixed", "F2": "not-fixed"})
        self.st.findings_put(8, {"findings": {**OPEN, "F2": {**OPEN["F2"], "state": "fixed"}},
                                 "last_head": HEAD})
        with self.files(TESTED):
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db), "")

    def test_after_the_first_verdict_only_a_not_fixed_finding_sends_a_head_back(self):
        # The #2795 decision: later rounds are the status rule's, not the no-test rule's.
        with self.files(CODE):
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db, rounds=1), "")
            self.st.findings_put(8, {"findings": dict(OPEN), "last_head": HEAD})
            self.answered({"F1": "fixed", "F2": "not-fixed"})
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db, rounds=1),
                             "the fixer's answers mark F2 not fixed")
        self.assertEqual((bounce.round_of("bounce:3:1"), bounce.round_of("x")), (3, 0))

    def test_a_tested_pr_or_an_unreadable_file_list_is_not_sent_back(self):
        for read in ((TESTED, ""), (None, "HTTP 502")):
            with self.subTest(read=read), \
                    mock.patch.object(gh, "pr_files_read", return_value=read):
                self.assertEqual(bounce.reason(self.loop, 8, db=self.db), "")

    def test_the_setting_is_on_by_default_and_needs_fixer_pushes(self):
        self.assertTrue(config.bounce_before_review(self.loop))
        self.assertFalse(config.bounce_before_review({**self.loop, "bounce_before_review": False}))
        self.assertFalse(config.bounce_before_review({**self.loop,
                                                      "unattended_fixer_push": False}))
        self.assertTrue(bounce.bounces(self.loop, "Fixer"))
        self.assertFalse(bounce.bounces(self.loop, "someone"))
        self.assertFalse(bounce.bounces({**self.loop, "review_only": ["fixer"]}, "fixer"))


class Hold(Home):
    def hold(self, head=HEAD, rounds=0, files=CODE):
        queued = []

        def enqueue(loop, seat, number, head, *, turn_key=""):
            queued.append((seat, number, head, turn_key))
            self.add(head, turn_key)
            return "enqueued"
        with self.files(files), mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue):
            why = bounce.hold(self.loop, 8, head, "fixer", rounds, db=self.db)
        return why, queued

    def test_an_untested_head_is_queued_as_a_bounce_turn_instead_of_its_review(self):
        why, queued = self.hold()
        self.assertEqual(queued, [("fixer", 8, HEAD, "bounce:0:1")])
        self.assertEqual(why, f"head {HEAD[:7]} goes back to the fixer before its review: the PR "
                              "changes code (`diaktoros/x.py`) but no test file (bounce 1 of 2 "
                              "this round; no verdict spent)")

    def test_while_its_bounce_is_open_the_head_is_not_reviewed_and_once_ended_it_is(self):
        self.hold()
        why, queued = self.hold()
        self.assertEqual(queued, [])
        self.assertIn("is back with the fixer before its review", why)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='succeeded'")
        self.assertEqual(self.hold(), ("", []))

    def test_a_ledger_that_cannot_be_read_says_nothing_about_its_bounces(self):
        # #2795 review round 13: a locked or failing ledger is not "no bounce". Whether one is
        # open is unknown (None), the sweep's delivery mark is unknown, and `hold` queues
        # nothing; once the ledger reads, the open bounce is seen again.
        self.hold()                                     # a bounce turn, pending at HEAD
        locked = sqlite3.OperationalError("database is locked")
        with mock.patch.object(ledger, "connect", side_effect=locked), \
                mock.patch.object(gate, "enqueue_isolated") as queued:
            self.assertIsNone(bounce.open_at(self.loop, 8, HEAD, db=self.db))
            self.assertIsNone(bounce.delivery_mark(self.loop, 8, HEAD, db=self.db))
            with self.files(CODE), self.assertRaisesRegex(bounce.Unreadable, "database is locked"):
                bounce.hold(self.loop, 8, NEXT, "fixer", 0, db=self.db)
            with self.assertRaisesRegex(bounce.Unreadable, "database is locked"):
                bounce.reason(self.loop, 8, db=self.db)     # the fixer's statuses: unknown
        queued.assert_not_called()
        self.assertTrue(bounce.open_at(self.loop, 8, HEAD, db=self.db))

    def test_two_bounces_per_verdict_then_the_review_runs(self):
        self.add("c" * 40, "bounce:0:1", "succeeded", pushed=True)
        self.add("d" * 40, "bounce:0:2", "succeeded", pushed=True)
        self.assertEqual(self.hold(), ("", []))
        # An earlier round's bounces do not count against this one.
        self.st.findings_put(8, {"findings": dict(OPEN), "last_head": HEAD})
        self.answered({"F1": "fixed", "F2": "not-fixed"})
        why, queued = self.hold(rounds=1)
        self.assertEqual(queued, [("fixer", 8, HEAD, "bounce:1:1")])
        self.assertIn("(bounce 1 of 2 this round", why)

    def test_nothing_unfinished_or_the_setting_off_queues_nothing(self):
        self.assertEqual(self.hold(files=TESTED), ("", []))
        self.assertEqual(self.hold(rounds=1), ("", []))           # untested, but a later round
        self.loop["bounce_before_review"] = False
        self.assertEqual(self.hold(), ("", []))


BRANCH = "fix-8"
WHERE = bounce.source(REPO, BRANCH)


def payload(action, sender):
    return {"action": action, "number": 8, "sender": {"login": sender},
            "requested_reviewer": {"login": "reviewer"},
            "pull_request": {"number": 8, "state": "open", "draft": False,
                             "head": {"sha": HEAD, "ref": BRANCH, "repo": {"full_name": REPO}},
                             "base": {"ref": "main"},
                             "user": {"login": "fixer"}}}


UNTESTED = "the PR changes code but no test file"


@contextlib.contextmanager
def owed_record_fails(*ops):
    """The owed-delivery records (``review_kick.owe``) fail ``ops``: "write", "remove" and/or
    "read" raise ``OSError``, as a transient failure would; every other file works as usual."""
    write, unlink, read = state_mod._atomic_write, pathlib.Path.unlink, pathlib.Path.read_text

    def owed(path):
        return review_kick.OWED in pathlib.Path(path).parts

    def failing(op, real):
        def call(path, *args, **kw):
            if op in ops and owed(path):
                raise OSError(f"temporary {op} failure")
            return real(path, *args, **kw)
        return call
    with mock.patch.object(state_mod, "_atomic_write", side_effect=failing("write", write)), \
            mock.patch.object(pathlib.Path, "unlink", autospec=True,
                              side_effect=failing("remove", unlink)), \
            mock.patch.object(pathlib.Path, "read_text", autospec=True,
                              side_effect=failing("read", read)):
        yield


def through_gate(loop, st, event, why=UNTESTED, rounds=0, live=None, reviews=(), rows=(),
                 db=None):
    """``event`` through the real ``gate_reviewer.main``, GitHub (the live PR ``live``, by
    default the event's, and its ``reviews``), the PR's bounce ``rows`` (or, with ``db``, the
    real ones from that ledger) and the seat calls stubbed: its output, and the review,
    bounce-queue and seat-release stubs."""
    bounce_rows = (mock.patch.object(bounce, "rows", return_value=list(rows)) if db is None
                   else mock.patch.object(bounce.ci_fix, "db_path", return_value=db))
    st = mock.Mock(wraps=st)
    st.inflight.return_value = False
    st.human_hold.return_value = None
    st.release_if.return_value = True
    out = io.StringIO()
    with mock.patch.object(gate_reviewer.sys, "stdin", io.StringIO(json.dumps(event))), \
            contextlib.redirect_stdout(out), \
            mock.patch.object(gate_reviewer.gate, "context", return_value=(loop, st)), \
            mock.patch.object(gate_reviewer.gh, "pr", return_value=live or event["pull_request"]), \
            mock.patch.object(gate_reviewer.gate, "fetch_reviews", return_value=list(reviews)), \
            mock.patch.object(gate_reviewer.gate, "drain_seat"), \
            mock.patch.object(gate_reviewer, "check_requester"), \
            mock.patch.object(gate_reviewer, "check_caps", return_value=rounds), \
            mock.patch.object(gate_reviewer.gate, "block_pr_agent") as review, \
            mock.patch.object(gate_reviewer.observer, "notify"), \
            mock.patch.object(bounce, "reason", **(
                {"side_effect": why} if isinstance(why, Exception) else {"return_value": why})), \
            bounce_rows, \
            mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as queued:
        try:
            gate_reviewer.main()
        except SystemExit as exc:
            if exc.code != 0:
                raise AssertionError(f"the gate exited {exc.code}") from None
    return out.getvalue(), review, queued, st.release_if


class Gate(Home):
    """The real ``gate_reviewer.main``, GitHub and the seat calls stubbed."""

    def run_gate(self, action, sender, why=UNTESTED, **extra):
        out, review, queued, self.release = through_gate(
            self.loop, self.st, payload(action, sender), why, extra.get("rounds", 0))
        return out, review, queued

    def test_the_fixers_handoff_of_an_unfinished_head_queues_the_fixer_not_the_review(self):
        out, review, queued = self.run_gate("review_requested", "fixer")
        review.assert_not_called()
        queued.assert_called_once_with(self.loop, "fixer", 8, HEAD, turn_key="bounce:0:1")
        self.release.assert_called_with("fixer", gate.seat_key(self.loop, 8))
        self.assertIn("[SILENT]", out)

    def test_a_ready_head_is_reviewed_as_before(self):
        _out, review, queued = self.run_gate("review_requested", "fixer", why="")
        review.assert_called_once()
        queued.assert_not_called()

    def test_only_the_fixers_handoff_is_sent_back_never_an_opened_or_ready_pr(self):
        # The fixer may still be working on an opened PR; its request comes once it is done.
        for action in ("opened", "reopened", "ready_for_review"):
            with self.subTest(action=action):
                _out, review, queued = self.run_gate(action, "fixer")
                queued.assert_not_called()
                review.assert_called_once()

    def test_another_fixers_request_is_not_the_authors_handoff(self):
        # #2795 review round 2: with several fixers, one's request on another's PR is reviewed.
        # Round 10: nor does it free the fixer seat the author may still hold, at a head ready
        # or not; the author's own request does.
        self.loop["fixers"] = ["fixer", "other"]
        _out, review, queued = self.run_gate("review_requested", "other")
        queued.assert_not_called()
        review.assert_called_once()
        self.release.assert_not_called()
        _out, review, queued = self.run_gate("review_requested", "fixer")   # the author's own
        queued.assert_called_once()
        review.assert_not_called()
        self.release.assert_called_with("fixer", gate.seat_key(self.loop, 8))
        for sender, freed in (("other", False), ("fixer", True)):
            with self.subTest(ready=True, sender=sender):
                _out, review, _queued = self.run_gate("review_requested", sender, why="")
                review.assert_called_once()
                self.assertEqual(self.release.called, freed)

    def test_a_recovered_delivery_is_owed_until_the_gate_answers_it(self):
        # #2832: the gate's answer, whatever it is, ends a recovered delivery's debt
        # (``review_kick.owe``). Not a crash, nor an answer whose removal of it fails (round 1,
        # F2): the sweep delivers those again. An earlier delivery's answer leaves a later one's.
        pr = payload("review_requested", "fixer")["pull_request"]
        bounce.record_handoff(self.loop, WHERE, HEAD)     # its statuses are read: so it can crash
        owed = lambda: review_kick.owed(self.loop, 8, HEAD)   # noqa: E731
        delivery = lambda: review_kick.review_requested(   # noqa: E731
            self.loop, pr, HEAD, "fixer", review_kick.owe(self.loop, 8, HEAD))
        event = delivery()
        with self.assertRaises(RuntimeError):
            through_gate(self.loop, self.st, event, why=RuntimeError("the gate crashed"), live=pr)
        self.assertTrue(owed(), "a crash answers nothing")
        with owed_record_fails("write", "remove"):
            _out, review, _queued, _release = through_gate(self.loop, self.st, event, why="",
                                                          live=pr)
        review.assert_called_once()
        self.assertTrue(owed(), "answered, but not recorded as answered")
        later = delivery()
        through_gate(self.loop, self.st, event, why="", live=pr)
        self.assertTrue(owed(), "the later delivery is still owed")
        through_gate(self.loop, self.st, later, why="", live=pr)
        self.assertFalse(owed())

    def test_one_prs_owed_delivery_is_never_rewritten_by_anothers(self):
        # #2834 review F3: recording PR 9's delivery reads and rewrites nothing of PR 8's, so
        # PR 8's debt survives a failed read, and a malformed record of it stays owed, a pair
        # that is not two non-empty strings included (F4). PR 8's own next delivery replaces it,
        # and only that well-formed record of another head is not owed at this one.
        owed = lambda: review_kick.owed(self.loop, 8, HEAD)   # noqa: E731
        path = review_kick._owed_path(self.loop, 8)
        malformed = ("[\"" + HEAD, "{}", "7", "[null, null]", '["", ""]', f'["{NEXT}", 5]',
                     f'["{NEXT}"]', f'["{NEXT}", "t", "u"]', '[5, "t"]')     # F4: pairs too
        for record in (None, *malformed):                     # owed, then malformed ones
            with self.subTest(record=record):
                if record is None:
                    review_kick.owe(self.loop, 8, HEAD)
                else:
                    path.write_text(record)
                before = path.read_text()
                with owed_record_fails("read"):
                    review_kick.owe(self.loop, 9, NEXT)
                self.assertTrue(owed())
                self.assertEqual(path.read_text(), before, "as it was")
        review_kick.owe(self.loop, 8, NEXT)          # a well-formed record of another head
        self.assertEqual((owed(), review_kick.owed(self.loop, 8, NEXT)), (False, True))

    def test_a_request_the_host_recovered_is_reviewed_not_sent_back(self):
        # #2795 review round 3: the sweep's or an unstick's request names the author as its
        # sender by stand-in. Marked recovered, it is reviewed; the same request unmarked, the
        # author's own handoff, is sent back.
        # Unmarked, or marked but with the fixer's own handoff of the head on record (a broker
        # request whose delivery was lost), it is that handoff: sent back, and the seat freed.
        pr = payload("review_requested", "fixer")["pull_request"]
        for recovered, on_record, handoff in ((True, False, False), (False, False, True),
                                              (True, True, True)):
            with self.subTest(recovered=recovered, on_record=on_record):
                if on_record:
                    bounce.record_handoff(self.loop, WHERE, HEAD)
                event = review_kick.review_requested(self.loop, pr, HEAD, "fixer", recovered)
                _out, review, queued, release = through_gate(self.loop, self.st, event, live=pr)
                self.assertEqual((queued.called, review.called), (handoff, not handoff))
                self.assertEqual(release.called, handoff, "a fixer seat freed")

    def test_a_handoff_on_record_is_spent_by_the_gate_or_by_a_review_since(self):
        # #2795 review round 5: the record proves the next event at that head only. A recovered
        # request after the gate acted on the handoff, or after a review of that head, may be a
        # maintainer's: reviewed, never sent back, no seat freed.
        pr = payload("review_requested", "fixer")["pull_request"]
        event = review_kick.review_requested(self.loop, pr, HEAD, "fixer", True)
        bounce.record_handoff(self.loop, WHERE, HEAD)
        _out, review, queued, release = through_gate(self.loop, self.st, event, live=pr)
        queued.assert_called_once()                     # the handoff itself
        _out, review, queued, release = through_gate(self.loop, self.st, event, live=pr)
        self.assertEqual((queued.called, review.called, release.called), (False, True, False))
        bounce.record_handoff(self.loop, WHERE, HEAD)
        later = {"commit_id": HEAD, "state": "COMMENTED", "user": {"login": "coe"},   # no verdict
                 "submitted_at": "2099-01-01T00:00:00Z", "id": 5}
        _out, review, queued, release = through_gate(self.loop, self.st, event, live=pr,
                                                     reviews=[later])
        self.assertEqual((queued.called, review.called, release.called), (False, True, False))

    def test_an_issue_fixs_opened_pr_is_its_handoff(self):
        # #2795 review round 5: the issue fixer's push is recorded before its PR is opened, so
        # the PR's `opened` (an App reviewer's only event) is held like a request. Any other
        # opened PR is not.
        pr = payload("opened", "fixer")["pull_request"]
        for on_record in (True, False):
            with self.subTest(on_record=on_record):
                if on_record:
                    bounce.record_handoff(self.loop, WHERE, HEAD)
                _out, review, queued, _release = through_gate(
                    self.loop, self.st, payload("opened", "fixer"), live=pr)
                self.assertEqual((queued.called, review.called), (on_record, not on_record))

    def test_a_handoff_on_record_proves_nothing_on_another_pr_at_the_same_commit(self):
        # #2795 review round 11: PR 8's handoff is on record; PR 9, on another branch, points at
        # the same commit. A recovered request for PR 9, or its `opened`, is reviewed: not sent
        # back, no seat freed, and PR 8's record left to it. Round 12: so is PR 9 from a fork,
        # on a branch of the same name.
        cases = [(action, repo, ref) for action in ("review_requested", "opened")
                 for repo, ref in ((REPO, "fix-9"), ("someone/widgets", BRANCH))]
        for action, repo, ref in cases:
            other = {**payload("review_requested", "fixer")["pull_request"], "number": 9,
                     "head": {"sha": HEAD, "ref": ref, "repo": {"full_name": repo}}}
            with self.subTest(action=action, repo=repo, ref=ref):
                bounce.record_handoff(self.loop, WHERE, HEAD)
                event = (review_kick.review_requested(self.loop, other, HEAD, "fixer", True)
                         if action == "review_requested"
                         else {**payload("opened", "fixer"), "number": 9, "pull_request": other})
                _out, review, queued, release = through_gate(self.loop, self.st, event,
                                                             live=other)
                self.assertEqual((queued.called, review.called, release.called),
                                 (False, True, False))
                self.assertTrue(bounce.handed_off(self.loop, WHERE, HEAD, []), "still PR 8's")
        pr = payload("review_requested", "fixer")["pull_request"]
        own = review_kick.review_requested(self.loop, pr, HEAD, "fixer", True)
        _out, review, queued, release = through_gate(self.loop, self.st, own, live=pr)
        self.assertEqual((queued.called, review.called, release.called), (True, False, True))

    def test_while_a_bounce_is_open_at_the_head_no_request_queues_its_review(self):
        # #2795 review round 12: the head is with the fixer, its bounce queued, paced or running.
        # Another fixer's request, a maintainer's, one the host recovered of unknown origin, and
        # the author's own wait: no review queued, nothing sent back, no seat freed. Once the
        # bounce has ended, each is reviewed.
        self.loop["fixers"] = ["fixer", "other"]
        pr = payload("review_requested", "fixer")["pull_request"]
        events = {"another fixer": payload("review_requested", "other"),
                  "a maintainer": payload("review_requested", "coe"),
                  "recovered": review_kick.review_requested(self.loop, pr, HEAD, "fixer", True),
                  "the author": payload("review_requested", "fixer")}
        for state in ("pending", "waiting", "running"):
            row = {"head": HEAD, "state": state, "turn_key": "bounce:0:1", "push_confirmed": 0}
            for who, event in events.items():
                with self.subTest(state=state, who=who):
                    out, review, queued, release = through_gate(
                        self.loop, self.st, event, live=pr, rows=[row])
                    self.assertEqual((review.called, queued.called, release.called),
                                     (False, False, False))
                    self.assertIn("[SILENT]", out)
        ended = {"head": HEAD, "state": "succeeded", "turn_key": "bounce:0:1", "push_confirmed": 0}
        for who, event in events.items():
            with self.subTest(state="succeeded", who=who):
                _out, review, queued, _release = through_gate(
                    self.loop, self.st, event, live=pr, rows=[ended])
                self.assertEqual((review.called, queued.called), (True, False))

    def test_a_bounce_ledger_that_cannot_be_read_queues_no_review_until_it_can(self):
        # #2795 review round 13: a pending bounce at the head, in the real ledger, read by the
        # real gate. While the ledger is locked, another fixer's request queues no review, sends
        # nothing back and frees no seat; once it reads, the open bounce holds the request, and
        # once the bounce has ended, it is reviewed.
        self.loop["fixers"] = ["fixer", "other"]
        row = self.add(HEAD, "bounce:0:1")
        event, pr = payload("review_requested", "other"), payload("opened", "fixer")["pull_request"]
        locked = sqlite3.OperationalError("database is locked")
        with mock.patch.object(ledger, "connect", side_effect=locked):
            out, review, queued, release = through_gate(self.loop, self.st, event, live=pr,
                                                        db=self.db)
        self.assertEqual((review.called, queued.called, release.called), (False, False, False))
        self.assertIn("[SILENT]", out)
        _out, review, queued, release = through_gate(self.loop, self.st, event, live=pr,
                                                     db=self.db)
        self.assertEqual((review.called, queued.called, release.called), (False, False, False))
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='succeeded' WHERE id=?", (row["id"],))
        _out, review, queued, _release = through_gate(self.loop, self.st, event, live=pr,
                                                      db=self.db)
        self.assertEqual((review.called, queued.called), (True, False))

    def test_a_ledger_that_fails_after_the_wait_leaves_the_handoff_and_the_seat(self):
        # #2795 review round 15: the gate's first ledger read (the wait) succeeds, then a later
        # one fails: the bounce rows `hold` reads, or the fixer's statuses `reason` reads. The
        # author's own handoff then decides nothing: no review, no bounce, no seat freed, and its
        # record kept. Once the ledger reads, the recovered request is sent back as the handoff.
        pr = payload("review_requested", "fixer")["pull_request"]
        connect = ledger.connect
        for fails in ("rows", "statuses"):
            with self.subTest(fails=fails):
                bounce.record_handoff(self.loop, WHERE, HEAD)
                calls = []

                def second_fails(*args, calls=calls, fails=fails, **kw):     # the statuses' read: `reason`, below
                    calls.append(args)
                    if fails == "rows" and len(calls) > 1:
                        raise sqlite3.OperationalError("database is locked")
                    return connect(*args, **kw)
                why = (UNTESTED if fails == "rows"
                       else bounce.Unreadable("OperationalError: database is locked"))
                with mock.patch.object(ledger, "connect", side_effect=second_fails):
                    _out, review, queued, release = through_gate(
                        self.loop, self.st, payload("review_requested", "fixer"), why=why,
                        live=pr, db=self.db)
                self.assertEqual(len(calls), 2, "the wait's read, then `hold`'s")
                self.assertEqual((review.called, queued.called, release.called),
                                 (False, False, False))
                self.assertTrue(bounce.handed_off(self.loop, WHERE, HEAD, []), "kept")
                later = review_kick.review_requested(self.loop, pr, HEAD, "fixer", True)
                _out, review, queued, release = through_gate(self.loop, self.st, later, live=pr,
                                                             db=self.db)
                self.assertEqual((review.called, queued.called, release.called),
                                 (False, True, True), "the handoff, sent back")
                self.assertFalse(bounce.handed_off(self.loop, WHERE, HEAD, []), "spent")

    def test_the_handoff_record_keeps_the_heads_handed_over_last(self):
        self.assertFalse(bounce.handed_off(self.loop, WHERE, HEAD, []))
        bounce.record_handoff(self.loop, WHERE, HEAD)
        self.assertTrue(bounce.handed_off(self.loop, WHERE, HEAD, []))
        earlier = {"commit_id": HEAD, "submitted_at": "2000-01-01T00:00:00Z"}
        self.assertTrue(bounce.handed_off(self.loop, WHERE, HEAD, [earlier]), "a review before it")
        self.assertFalse(bounce.handed_off(self.loop, WHERE, HEAD, [{"commit_id": HEAD}]),
                         "a review with no readable time proves nothing")
        with mock.patch.object(bounce, "HANDOFFS_KEPT", 2):
            bounce.record_handoff(self.loop, WHERE, NEXT)
            bounce.record_handoff(self.loop, WHERE, "c" * 40)
        self.assertFalse(bounce.handed_off(self.loop, WHERE, HEAD, []), "the oldest goes first")
        self.assertTrue(bounce.handed_off(self.loop, WHERE, NEXT, []))
        bounce.forget_handoff(self.loop, WHERE, NEXT)
        self.assertFalse(bounce.handed_off(self.loop, WHERE, NEXT, []))

    def test_a_maintainers_request_is_reviewed_whatever_the_head(self):
        self.loop["triage"] = {"maintainers": ["coe"]}
        _out, review, queued = self.run_gate("review_requested", "coe")
        review.assert_called_once()
        queued.assert_not_called()


class Turn(Home):
    def test_a_bounce_turn_runs_its_own_prompt(self):
        row = self.add(HEAD, "bounce:0:1")
        self.assertEqual(turns._turn_role(row), "bounce")
        self.assertTrue(prompts.revision("bounce"))
        self.assertEqual(explain_next.turn_name("bounce:0:1"),
                         "the bounce (sent back before review) fixer turn")

    def launch(self, files=CODE, key="bounce:0:1"):
        row = self.add(HEAD, key)
        turn = turns._Turn(row["id"], "w", 60, row=row, loop=self.loop)
        sup = Supervisor(self.db)
        with self.files(files), mock.patch.object(sup, "_policy_hold", return_value=False), \
                mock.patch.object(gh, "pr_url", return_value="https://x/8"), \
                mock.patch("diaktoros.issue_facts.section", return_value=""):
            return sup._prepare_bounce_launch(turn, {"ref": "fix-8"})

    def test_its_launch_names_why_and_the_open_findings_and_needs_no_verdict(self):
        self.st.findings_put(8, {"findings": dict(OPEN), "last_head": HEAD})
        self.answered({"F1": "fixed", "F2": "not-fixed"})
        launch = self.launch(TESTED)
        self.assertTrue(launch.scope.bounce)
        self.assertFalse(launch.scope.ci_fix)
        self.assertIn("goes back to you before its review", launch.prompt)
        self.assertIn("## Why this head came back (from the host)\n\nthe fixer's answers mark F2 "
                      "not fixed", launch.prompt)
        self.assertIn('- **F1** (fixed): "x.py:1: off by one"', launch.prompt)
        self.assertIn('- **F2** (not fixed): "no test"', launch.prompt)

    def test_a_head_with_nothing_left_to_send_back_runs_nothing(self):
        for files, key in ((TESTED, "bounce:0:1"), (CODE, "bounce:1:1")):   # a later round
            with self.subTest(key=key), self.assertRaises(ValueError) as caught:
                self.launch(files, key)
            self.assertEqual(str(caught.exception), bounce.NOTHING_LEFT)

    def live_pr(self, head=HEAD):
        return {"number": 8, "state": "open", "draft": False, "user": {"login": "fixer"},
                "head": {"sha": head, "ref": "fix-8"}, "base": {"ref": "main"}}

    def test_its_claim_needs_no_verdict_and_a_moved_head_supersedes_it(self):
        row = self.add(HEAD, "bounce:0:1")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET push_admitted=1 WHERE id=?", (row["id"],))
        row = self.sup.get(row["delivery"])
        for head, superseded in ((HEAD, None), (NEXT, turns.run_supervisor.FIX_VERDICT_SUPERSEDED)):
            with self.subTest(head=head[:4]), \
                    mock.patch.object(config, "by_repo", return_value=self.loop), \
                    mock.patch.object(gh, "api", return_value=self.live_pr(head)), \
                    mock.patch.object(gh, "reviews", side_effect=AssertionError("no verdict read")), \
                    mock.patch("diaktoros.merge_only.leads_to", return_value=True):
                read = turns._ClaimRead()
                self.sup._claim_read_fixer(row, read)
                self.assertEqual((read.superseded, read.read_error, read.retry_read),
                                 (superseded, "", False))

    def test_its_launch_is_the_bounce_launch(self):
        row = self.add(HEAD, "bounce:0:1")
        turn = turns._Turn(row["id"], "w", 60, row=row, loop=self.loop)
        with mock.patch.object(gh, "api", return_value=self.live_pr()), \
                mock.patch.object(Supervisor, "_prepare_bounce_launch",
                                  return_value="bounce launch") as launch:
            self.assertEqual(self.sup._prepare_pr_launch(turn), "bounce launch")
        launch.assert_called_once_with(turn, self.live_pr()["head"])

    def test_its_push_is_handed_to_safe_push_as_a_bounce(self):
        # safe_push asks ``authorize`` for no verdict for it, and keeps the scope lock
        # (test_scope_lock); a CI fix's ``ci_fix`` would drop that lock.
        for flag in (True, False):
            with self.subTest(bounce=flag):
                server = object.__new__(broker_ipc.RunBroker)
                server.scope = broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b", "run", "db",
                                                   bounce=flag)
                sup = mock.Mock()
                with mock.patch.object(safe_push, "push", return_value={"new_head": NEXT}) as push:
                    server._push_under_intent(sup, self.loop, {"manifest": {}})
                self.assertIs(push.call_args.kwargs["bounce"], flag)
                self.assertIs(push.call_args.kwargs["ci_fix"], False)
        self.assertFalse(broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b").bounce)


class Ended(Home):
    def pr(self, head=HEAD):
        return {"number": 8, "head": {"sha": head}, "user": {"login": "fixer"}}

    def after(self, row, state="succeeded", head=HEAD):
        with mock.patch.object(gh, "api", return_value=self.pr(head)), \
                mock.patch.object(review_kick, "kick", return_value=True) as kick:
            handed = bounce.after_turn(self.loop, row, state, db=self.db)
        return handed, kick

    def test_the_sweeps_delivery_mark_changes_with_each_bounce_ended_at_the_head(self):
        # #2795 review round 2: the sweep's once-per-head record is owed again after a bounce.
        mark = lambda: bounce.delivery_mark(self.loop, 8, HEAD, db=self.db)   # noqa: E731
        self.assertEqual(mark(), HEAD)
        self.add(HEAD, "bounce:0:1", "running")
        self.assertEqual(mark(), HEAD, "not while it is open")
        self.add(NEXT, "bounce:0:2", "failed")
        self.assertEqual(mark(), HEAD, "another head's bounce")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='failed' WHERE turn_key='bounce:0:1'")
        self.assertEqual(mark(), f"{HEAD}:bounce:0:1")

    def test_a_bounce_that_ended_without_a_push_hands_its_head_to_the_reviewer_gate(self):
        for state in bounce.ENDED:
            with self.subTest(state=state):
                row = self.add(HEAD, f"bounce:0:{state}", state)
                handed, kick = self.after(row, state)
                self.assertTrue(handed)
                kick.assert_called_once_with(self.loop, self.pr(), HEAD, "fixer",
                                             "bounce-ended-8")

    def test_nothing_is_handed_after_a_push_a_wait_a_moved_head_or_another_turn(self):
        pushed = self.add(HEAD, "bounce:0:1", "succeeded", pushed=True)
        waiting = self.add(HEAD, "bounce:0:2", "waiting")
        plain = self.add(HEAD, "", "succeeded")
        for row, state, head in ((pushed, "succeeded", HEAD), (waiting, "waiting", HEAD),
                                 (self.add(HEAD, "bounce:0:3", "failed"), "failed", NEXT),
                                 (plain, "succeeded", HEAD)):
            with self.subTest(key=row["turn_key"], state=state, head=head[:4]):
                handed, kick = self.after(row, state, head)
                self.assertFalse(handed)
                kick.assert_not_called()

    def test_a_bounce_whose_claim_read_failed_for_good_hands_its_head_on(self):
        # #2795 review F5: no worker ever starts it, so its end is the claim's.
        limit = turns.run_supervisor.MAX_RETRIES
        for key, retries, handed in (("bounce:0:1", limit - 2, False),     # backed off
                                     ("bounce:0:2", limit - 1, True),      # failed for good
                                     ("plain", limit - 1, False)):         # not a bounce
            with self.subTest(key=key):
                row = self.add(HEAD, key)
                with ledger.connect(self.db) as con:
                    con.execute("UPDATE runs SET retries=? WHERE id=?", (retries, row["id"]))
                read = turns._ClaimRead()
                read.read_error = "PR unreadable (GitHub read failed)"
                with mock.patch.object(config, "by_repo", return_value=self.loop), \
                        mock.patch.object(self.sup, "_refresh_check"), \
                        mock.patch.object(bounce, "after_turn") as after:
                    self.assertIsNone(self.sup._claim_commit(self.sup.get(row["delivery"]), read))
                self.assertEqual(self.sup.get(row["delivery"])["state"],
                                 "failed" if retries == limit - 1 else "waiting")
                if handed:
                    after.assert_called_once()
                    self.assertEqual(after.call_args.args[2:], ("failed", self.db))
                else:
                    after.assert_not_called()

    def test_the_workers_end_of_a_bounce_turn_asks_for_it(self):
        row = self.add(HEAD, "bounce:0:1", "running")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET owner='w', launch_intent=1 WHERE id=?", (row["id"],))
        row = self.sup.get(row["delivery"])
        turn = turns._Turn(row["id"], "w", 60, rc=1, error="boom", row=row, loop=self.loop)
        with mock.patch.object(self.sup, "failure_notice"), \
                mock.patch.object(self.sup, "_refresh_check"), \
                mock.patch.object(self.sup, "recover"), \
                mock.patch.object(claims, "release_seat"), \
                mock.patch.object(bounce, "after_turn") as after:
            self.sup._production_finish(turn)
        after.assert_called_once()
        loop, got, state, db = after.call_args.args
        self.assertEqual((got["id"], state, db), (row["id"], "failed", self.sup.db))


sys.path.insert(0, str(ROOT / "tests"))
import test_fixer_answers as answers_base  # noqa: E402


class Answers(answers_base.Base):
    """The real broker on a real socket (``test_fixer_answers``' harness)."""

    def test_a_bounce_turn_with_nothing_to_change_posts_its_answers_and_is_done(self):
        import dataclasses
        self.scope = dataclasses.replace(self.scope, bounce=True)
        with ledger.connect(self.db) as con:            # the row's own key, as the gate wrote it
            con.execute("UPDATE runs SET turn_key='bounce:0:1'")
        with self.serving() as server:
            result = self.send(server, {"operation": "request_review",
                                        "body": answers_base.ANSWERS})
            self.assertEqual(result, {"ok": True, "result": {"accepted": True, "answers": "posted"}})
            self.assertTrue(server.completed)
        self.assertEqual([p.rsplit("/", 1)[1] for p, _, _ in self.fake.posts()], ["comments"])

    def test_any_other_fixer_turn_must_still_push_first(self):
        with self.serving() as server:
            result = self.send(server, {"operation": "request_review",
                                        "body": answers_base.ANSWERS})
            self.assertFalse(result["ok"])
            self.assertIn("confirmed push", result["error"])
        self.assertEqual(self.fake.posts(), [])

    def test_the_answers_ledger_takes_it_only_from_a_bounce_row(self):
        # The scope is host-built; the ledger checks the row's own key too, as for a dispute.
        import dataclasses
        self.scope = dataclasses.replace(self.scope, bounce=True)
        with self.serving() as server:
            result = self.send(server, {"operation": "request_review",
                                        "body": answers_base.ANSWERS})
            self.assertFalse(result["ok"])
            self.assertIn("answers comment unrecorded", result["error"])
        self.assertEqual(self.fake.posts(), [])


class Broker(unittest.TestCase):
    def test_a_bounce_turn_may_answer_with_nothing_pushed(self):
        server = object.__new__(broker_ipc.RunBroker)
        server.scope = broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b", bounce=True)
        with mock.patch.object(broker_ipc.RunBroker, "_partial_view", return_value=""):
            self.assertTrue(server._may_answer_only())
            server.scope = broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b")
            self.assertFalse(server._may_answer_only())

class Shown(tmc.KindsBase):
    """#2795 review F4: while a bounce is open, ``ready`` and ``explain`` say the head went back
    to the fixer, not that no review was started."""

    def bounce_row(self, state):
        return mock.patch.object(bounce, "rows", return_value=[{
            "head": tmc.HEAD, "state": state, "turn_key": "bounce:0:1", "push_confirmed": None}])

    def test_ready_says_the_head_was_sent_back_while_its_bounce_is_open(self):
        sent = (f"not approved at head {tmc.HEAD[:7]}: sent back to the fixer before its review;"
                " the review runs once that turn ends")
        for state, said in (("pending", sent), ("running", sent),
                            ("succeeded", f"not approved at head {tmc.HEAD[:7]}")):
            with self.subTest(state=state), self.bounce_row(state):
                self.assertIn((ready.PENDING, said), self.kinds(reviews=[]))

    def test_explain_says_it_in_place_of_a_review_the_gate_did_not_start(self):
        pr = {**self.pr, "state": "open", "requested_reviewers": [{"login": "rev"}]}
        facts = {"pr": pr, "reviews": [], "armed": True, "read_at": 0, "shadow_hold": ("", "")}
        for state, sent in (("running", True), ("succeeded", False)):
            with self.subTest(state=state), self.bounce_row(state):
                blockers = explain.explain(self.loop, self.st, 7, facts)["blockers"]
                self.assertEqual(any("was sent back to the fixer before its review" in b
                                     for b in blockers), sent, blockers)
                self.assertEqual(any("the reviewer gate did not start one" in b
                                     for b in blockers), not sent, blockers)


if __name__ == "__main__":
    unittest.main()
