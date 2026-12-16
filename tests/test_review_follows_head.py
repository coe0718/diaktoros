"""A review dropped by a head move is asked for again at the new head (#2468).

A reviewer turn queued at one head is cancelled when the head moves before it starts
(``run_supervisor.REVIEW_HEAD_MOVED``). The fixer's own push requests the next review; nobody
else's does (a review-only author's push, a base merge by the host or by "Update branch"), and the
reviewer gate ignores pushes. So the watchdog delivers it for the new head, once per head, as it
delivers an unannounced pending request (#532). And the review-only update does not push its
base merge under a turn of the PR that is queued or running, as ``update_behind`` does not.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_merge_only_heads as tmo  # noqa: E402
from diaktoros import base_merge, bounce, gate, gh, review_only_conflict, run_supervisor  # noqa: E402
from diaktoros import watch_conflicts, watch_mode  # noqa: E402
from diaktoros.run_supervisor import merge_hold, turns, views  # noqa: E402
from scripts import watchdog  # noqa: E402

OLD = "c" * 40
REPO = fg.REPO


def new_ledger(case) -> Path:
    """A real run ledger, as the host prepares it, in a temp dir the test removes."""
    temp = tempfile.TemporaryDirectory()
    case.addCleanup(temp.cleanup)
    db = Path(temp.name) / "runs.sqlite"
    run_supervisor.Supervisor(db)
    return db


_QUEUED = [0]                      # rows queued so far, in every test: each gets its own id


def queue(db, state="pending", seat="reviewer", pr=7, head=None):
    """A turn of the PR in ``state``; its row, as a claim reads it."""
    n = _QUEUED
    n[0] += 1
    now = time.time()
    with contextlib.closing(sqlite3.connect(db)) as con, con:
        con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, attempts, error, "
                    "created, updated, turn_key, push_admitted, retries) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, '', 0, 0)",
                    (f"q{n[0]}", f"dq{n[0]}", REPO, pr, head or fg.HEAD, seat, state, now, now))
    return read_row(db, f"q{n[0]}")


def read_row(db, run_id):
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.row_factory = sqlite3.Row
        return con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()


def claim(db, row):
    """The worker's claim transaction (``_claim_commit``) for ``row``, its reads all clear."""
    return run_supervisor.Supervisor(db)._claim_commit(row, turns._ClaimRead())


class MovedReview(unittest.TestCase):
    """``views.moved_review`` reads the PR's newest reviewer turn from the ledger."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "runs.sqlite"
        run_supervisor.Supervisor(self.db)
        self.n = 0

    def row(self, head, state, error="", seat="reviewer", pr=7, age=0.0):
        self.n += 1
        when = time.time() - 1000 + self.n - age
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, attempts, "
                        "error, created, updated, turn_key, push_admitted, retries) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, '', 0, 0)",
                        (f"r{self.n}", f"d{self.n}", REPO, pr, head, seat, state, error, when, when))

    def moved(self, head=fg.HEAD):
        return views.moved_review(self.db, REPO, 7, head)

    def test_a_review_cancelled_by_a_head_move_names_its_head(self):
        self.row(OLD, "cancelled", run_supervisor.REVIEW_HEAD_MOVED)
        self.assertEqual(self.moved(), OLD)

    def test_only_the_newest_reviewer_row_counts(self):
        self.row(OLD, "cancelled", run_supervisor.REVIEW_HEAD_MOVED)
        self.row(fg.HEAD, "waiting")                   # queued at the new head: it answers
        self.assertIsNone(self.moved())
        self.row("d" * 40, "succeeded")                # a later review that ran
        self.assertIsNone(self.moved())

    def retire(self, n):
        # The worker's sweep of waiting rows cancels an old turn late: its update time is now.
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='cancelled', error=?, updated=? WHERE id=?",
                        (run_supervisor.REVIEW_HEAD_MOVED, time.time(), f"r{n}"))

    def test_a_turn_retired_late_is_not_the_newest(self):
        self.row(OLD, "waiting")
        self.row("d" * 40, "succeeded")                # a newer review ran meanwhile
        self.retire(1)
        self.assertIsNone(self.moved())

    def test_a_live_turn_at_the_head_still_answers_after_a_late_retirement(self):
        self.row(OLD, "waiting")
        self.row(fg.HEAD, "waiting")
        self.retire(1)
        self.assertIsNone(self.moved())

    def test_other_cancellations_and_other_seats_do_not_count(self):
        self.row(OLD, "cancelled", "PR closed before the review started")
        self.assertIsNone(self.moved())
        self.row(OLD, "cancelled", run_supervisor.REVIEW_HEAD_MOVED, seat="fixer")
        self.assertIsNone(self.moved())
        self.row(OLD, "cancelled", run_supervisor.REVIEW_HEAD_MOVED, pr=8)
        self.assertIsNone(self.moved())

    def test_a_cancellation_at_the_head_itself_is_not_a_move_to_it(self):
        self.row(fg.HEAD, "cancelled", run_supervisor.REVIEW_HEAD_MOVED)
        self.assertIsNone(self.moved())

    def test_a_missing_ledger_is_none(self):
        self.assertIsNone(views.moved_review(self.db.parent / "absent.sqlite", REPO, 7, fg.HEAD))

    def test_both_writers_use_the_one_reason(self):
        # The claim's read and the worker's sweep of waiting rows write the reason the check
        # reads: one constant, so the wording cannot drift from what ``moved_review`` matches.
        root = Path(__file__).resolve().parents[1] / "diaktoros" / "run_supervisor"
        for name in ("claim_reads.py", "workers.py"):
            text = (root / name).read_text()
            self.assertIn("run_supervisor.REVIEW_HEAD_MOVED", text, name)
            self.assertNotIn("'PR head moved before the review started'", text, name)


class SweepDeliversIt(fg.Base):
    """The watchdog's sweep, as ``test_stall_live_turn`` drives it."""

    def setUp(self):
        super().setUp()
        self.set_push(True)
        self.kicks = []
        self.moved = None

    def sweep(self, reviews, grace_s=None, fire=None):
        """One sweep; ``fire``, when given, stands in for the gateway and the real
        ``review_kick.kick`` runs, else the kick is recorded in ``self.kicks``."""
        def kick(_loop, pr, head, sender, tag, recovered=False):
            self.kicks.append((pr["number"], head, tag))
            return True
        with mock.patch.object(watch_mode, "TEST", grace_s is None), \
                mock.patch.object(watchdog.config, "stall_grace_s", return_value=grace_s or 0), \
                mock.patch.object(gate, "hooks_armed", return_value=True), \
                mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
                mock.patch.object(gh, "open_prs", return_value=[fg.LIVE]), \
                mock.patch.object(gh, "reviews", return_value=reviews), \
                mock.patch.object(views, "turn_state", return_value=None), \
                mock.patch.object(views, "moved_review", side_effect=lambda *a: self.moved), \
                (contextlib.nullcontext() if fire else
                 mock.patch.object(watchdog.review_kick, "kick", side_effect=kick)), \
                mock.patch.object(watchdog, "retry_pending_breaches"), \
                mock.patch.object(watchdog.routes, "fire", side_effect=fire), \
                mock.patch.object(watchdog.observer, "notify"), \
                mock.patch.object(watchdog.observer, "retry", return_value=0), \
                mock.patch.object(watchdog.observer, "flush"):
            return "\n".join(watchdog.sweep_loop(self.loop, self.st))

    def arm(self, grace_s=None):
        """The first sweep records the head; the next one judges it."""
        self.sweep([], grace_s=grace_s)
        self.assertEqual(self.kicks, [])

    def observed_long_ago(self):
        # A head seen after the loop armed: both clocks start when it was seen.
        watch = self.st.watch()
        watch["heads"]["7"]["observed_at"] = watch["heads"]["7"]["first_seen_at"] = time.time() - 36000
        self.st.watch_save(watch)

    def test_a_review_the_head_move_cancelled_is_delivered_for_the_new_head_once(self):
        self.arm()
        self.moved = OLD
        self.sweep([])
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])
        self.sweep([])
        self.assertEqual(len(self.kicks), 1, "once per head")

    def test_without_a_cancelled_review_nothing_is_delivered(self):
        # fg.LIVE has no pending requested reviewer and the reviewer is not an App: the #532
        # path stays quiet too, as before.
        self.arm()
        self.sweep([])
        self.assertEqual(self.kicks, [])

    def test_a_review_owed_at_a_head_nobody_requested_is_delivered_on_a_hooked_loop(self):
        # Review on #3068 (F7): the open-behind step records the review owed at the merged head
        # before it asks. A request it could not deliver is the sweep's, though GitHub shows no
        # requested reviewer there and the reviewer is no App; once decided, nothing more.
        from diaktoros import review_kick
        self.arm()
        self.observed_long_ago()
        token = review_kick.owe(self.loop, 7, fg.HEAD)
        self.sweep([])
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])
        review_kick.concluded(self.loop, 7, fg.HEAD, token)
        self.sweep([])
        self.assertEqual(len(self.kicks), 1, "decided: not delivered again")

    def carried_sweep(self, parent=OLD, marked=True, fire=None, age=0.0):
        """One sweep after the open-behind step merged the base into OLD (the PR is now at
        ``fg.HEAD``, a merge whose first parent is ``parent``) and could not record the review
        owed there: the only debt is the gate's, at OLD."""
        from diaktoros import open_behind
        real_api = gh.api

        def api(loop, path, *a, **k):
            if path.endswith(f"/commits/{fg.HEAD}"):
                return {"sha": fg.HEAD, "parents": [{"sha": parent}, {"sha": "b" * 40}]}
            return real_api(loop, path, *a, **k)
        if marked:
            open_behind._mark(self.st, 7, OLD)
            marks = self.st.kv_get(self.st.dir / open_behind.MARKS, {})
            marks["7"]["at"] -= age
            self.st.kv_set(self.st.dir / open_behind.MARKS, marks)
        with mock.patch.object(gh, "api", side_effect=api):
            return self.sweep([], fire=fire)

    def test_a_review_the_merge_step_could_not_record_is_delivered_at_the_merged_head(self):
        # Review on #3068 (round 4, F7): every write of the merged head's debt failed, so only
        # the gate's debt at the head handed over remains. Once a delivery can be recorded the
        # sweep reads it as owed at the merged head, with no requested reviewer on a hooked loop;
        # the delivery records it there, and once decided nothing more is delivered.
        from diaktoros import review_kick
        self.arm()
        self.observed_long_ago()
        review_kick.owe(self.loop, 7, OLD)
        fired = []
        self.carried_sweep(fire=lambda *a, **k: fired.append(a) or True)
        self.assertEqual(len(fired), 1)
        self.assertEqual(review_kick.owed_head(self.loop, 7), fg.HEAD)
        # The gate decides that delivery: nothing is owed or carried, so nothing more is sent.
        token = self.st.kv_get(review_kick._owed_path(self.loop, 7), None)[1]
        review_kick.concluded(self.loop, 7, fg.HEAD, token)
        self.carried_sweep(fire=lambda *a, **k: fired.append(a) or True)
        self.assertEqual(len(fired), 1, "decided: not delivered again")

    def test_a_mark_a_day_old_still_delivers_at_the_merged_head(self):
        # #3078: no sweep could record a delivery for over a day; the review is still owed at
        # the merged head and delivered once, not lost.
        from diaktoros import review_kick
        self.arm()
        self.observed_long_ago()
        review_kick.owe(self.loop, 7, OLD)
        fired = []
        self.carried_sweep(fire=lambda *a, **k: fired.append(a) or True, age=86401.0)
        self.assertEqual(len(fired), 1)
        self.assertEqual(review_kick.owed_head(self.loop, 7), fg.HEAD)

    def test_an_old_debt_is_carried_only_over_the_hosts_own_merge_of_a_handed_over_head(self):
        # Controls: a debt at a head this module never handed over, and a head that did not come
        # from a merge onto the one handed over (an author's push), are read as before.
        from diaktoros import review_kick
        for parent, marked in ((OLD, False), ("d" * 40, True)):
            with self.subTest(parent=parent, marked=marked):
                self.kicks.clear()
                self.st.kv_set(self.st.dir / "open-behind.json", {})
                self.arm()
                self.observed_long_ago()
                review_kick.owe(self.loop, 7, OLD)
                self.carried_sweep(parent=parent, marked=marked)
                self.assertEqual(self.kicks, [])

    def test_a_sweep_only_loop_delivers_the_carried_review_too(self):
        from diaktoros import review_kick
        self.loop["ingress"] = "sweep"
        self.arm()
        self.kicks.clear()
        review_kick.owe(self.loop, 7, OLD)
        self.carried_sweep()
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])

    def test_a_merge_only_head_after_a_change_request_is_not_asked_again(self):
        # #2743 (#2700): the change request at the head before still stands at a head that only
        # merged the base, so the fixer owes the answer and no review is delivered to repeat it.
        from diaktoros import merge_only
        self.arm()
        self.moved = OLD
        asked = {**fg.verdict(), "commit_id": OLD}
        # A readable lookup (review round 3, F6): the carry itself must hold the review back.
        with mock.patch.object(merge_only, "lookup",
                               side_effect=lambda loop, head: OLD if head == fg.HEAD else ""):
            self.sweep([asked])
        self.assertEqual(self.kicks, [])

    def test_a_change_request_then_two_base_merges_then_a_sweep_delivers_nothing(self):
        # #2700's whole sequence (#2743 review of #2771, F3): changes requested at OLD, then two
        # merges of the base (OLD -> MID -> HEAD), each leaving the PR's diff as it was. The
        # change request carries over both, so the sweep delivers no review at HEAD.
        from diaktoros import merge_only
        self.arm()
        self.moved = OLD
        mid = "9" * 40
        asked = {**fg.verdict(), "commit_id": OLD}
        links = {fg.HEAD: mid, mid: OLD}
        with mock.patch.object(merge_only, "lookup",
                               side_effect=lambda loop, head: links.get(head, "")):
            self.sweep([asked])
        self.assertEqual(self.kicks, [])

    def test_a_merge_only_read_that_recovers_mid_sweep_delivers_nothing(self):
        # Review round 3, F5: GitHub failing, then recovering, inside one sweep of the PR.
        from diaktoros import merge_only
        self.arm()
        self.moved = OLD
        asked = {**fg.verdict(), "commit_id": OLD}
        answers = iter([merge_only.UNKNOWN])

        def decide(loop, head):
            return next(answers, OLD) if head == fg.HEAD else ""
        with mock.patch.object(merge_only, "_decide", side_effect=decide):
            self.sweep([asked])
        self.assertEqual(self.kicks, [])

    def test_no_merge_only_answer_stands_for_the_next_sweep(self):
        # Review round 4, F2: a carry this sweep read is not the next sweep's answer; once the
        # head reads as not merge-only, the review the head move cancelled is delivered.
        from diaktoros import merge_only
        self.arm()
        self.moved = OLD
        asked = {**fg.verdict(), "commit_id": OLD}
        answers = iter([OLD])

        def decide(loop, head):
            return next(answers, "") if head == fg.HEAD else ""
        with mock.patch.object(merge_only, "_decide", side_effect=decide):
            self.sweep([asked])
            self.assertEqual(self.kicks, [])
            self.sweep([asked])
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])

    def test_an_unordered_verdict_before_the_merge_is_not_asked_over(self):
        # Review of #2757, F8: the head merged from has an undated change request, so nothing
        # proves it answered; no review is delivered. Approved there since: it is delivered.
        from diaktoros import merge_only
        self.arm()
        self.moved = OLD
        undated = {**fg.verdict(), "commit_id": OLD, "submitted_at": None}
        merged_from = lambda loop, head: OLD if head == fg.HEAD else ""  # noqa: E731
        with mock.patch.object(merge_only, "lookup", side_effect=merged_from):
            self.sweep([undated])
            self.assertEqual(self.kicks, [])
            asked = {**fg.verdict(), "commit_id": OLD}
            approved = {**fg.verdict(6, "APPROVED"), "commit_id": OLD,
                        "submitted_at": "2026-01-02T00:00:00Z"}
            self.sweep([asked, approved])
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])

    def test_an_unordered_verdict_at_the_last_link_is_not_asked_over(self):
        # Review of #2757, round 7: the head CHAIN_MAX merge-only links back is read as well.
        from diaktoros import merge_only
        self.arm()
        self.moved = OLD
        far = tmo.lookups(tmo.chain(fg.HEAD, OLD, merge_only.CHAIN_MAX))
        with mock.patch.object(merge_only, "lookup", side_effect=far):
            self.sweep([{**fg.verdict(), "commit_id": OLD, "submitted_at": None}])
        self.assertEqual(self.kicks, [])

    def test_an_undecided_merge_only_head_is_not_asked_this_sweep(self):
        # #2757 review F5: a failed merge-only read decides nothing, so no review is delivered
        # that the carried change request may already answer; the next sweep reads again.
        from diaktoros import merge_only
        self.arm()
        self.moved = OLD
        asked = {**fg.verdict(), "commit_id": OLD}
        with mock.patch.object(merge_only, "lookup",
                               side_effect=lambda loop, head: merge_only.UNKNOWN):
            self.sweep([asked])
        self.assertEqual(self.kicks, [])

    def test_a_head_back_with_the_fixer_is_delivered_only_once_its_bounce_ends(self):
        # #2795 review F5: a pending request (#532) at a head a bounce turn holds is neither
        # delivered nor called a stall while the bounce is open. Once it has ended without a
        # push, and its own hand-off did not get through, the next sweep delivers it.
        self.arm()
        self.observed_long_ago()
        state = ["running"]

        def rows(repo, number, db=None):
            return [{"head": fg.HEAD, "state": state[0], "turn_key": "bounce:0:1",
                     "push_confirmed": None}]
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True), \
                mock.patch.object(bounce, "rows", side_effect=rows):
            out = self.sweep([])
            self.assertEqual(self.kicks, [])
            self.assertNotIn("reviewer never posted", out)
            state[0] = "failed"
            out = self.sweep([])
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])
        self.assertIn("reviewer never posted", out)

    def test_a_bounce_ledger_that_cannot_be_read_is_not_delivered_past_until_it_reads(self):
        # #2795 review round 13: an unreadable ledger says nothing about the head's bounce. The
        # sweep neither delivers the pending request nor calls it a stall, and records no
        # delivery; the next sweep that reads the ledger (no bounce open) delivers it.
        self.arm()
        self.observed_long_ago()
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True):
            with mock.patch.object(bounce, "rows",
                                   side_effect=bounce.Unreadable("database is locked")):
                out = self.sweep([])
            self.assertEqual(self.kicks, [])
            self.assertNotIn("reviewer never posted", out)
            with mock.patch.object(bounce, "rows", return_value=[]):
                self.sweep([])
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])

    def test_a_request_the_sweep_delivered_before_its_bounce_is_delivered_again_once_it_ends(self):
        # #2795 review round 2: the sweep delivers a pending request, the gate sends the head
        # back, and the bounce ends without a push while its own hand-off fails. The earlier
        # delivery does not count for it: the next sweep delivers once, and once per bounce.
        self.arm()
        self.observed_long_ago()
        bounces = []

        def rows(repo, number, db=None):
            return [{"head": fg.HEAD, "state": state, "turn_key": key, "push_confirmed": None}
                    for key, state in bounces]
        sent = [(7, fg.HEAD, "sweep-review-7")]
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True), \
                mock.patch.object(bounce, "rows", side_effect=rows):
            self.sweep([])
            self.assertEqual(self.kicks, sent)
            bounces.append(("bounce:0:1", "queued"))          # the gate sent the head back
            self.sweep([])
            self.assertEqual(self.kicks, sent)
            bounces[0] = ("bounce:0:1", "failed")              # ended; its own kick failed
            self.sweep([])
            self.assertEqual(self.kicks, sent * 2)
            self.sweep([])
            self.assertEqual(self.kicks, sent * 2, "once per ended bounce")
            bounces.append(("bounce:0:2", "cancelled"))       # sent back again, then ended
            self.sweep([])
        self.assertEqual(self.kicks, sent * 3)

    def test_the_request_it_recovers_reaches_the_gate_marked_so_it_is_reviewed(self):
        # #2795 review round 3: the sweep's delivery names the author as sender by stand-in
        # (the request may be another fixer's, or a maintainer's). Through the real gate, it
        # is reviewed, not sent back; the author's own handoff (``test_bounce``) is.
        from test_bounce import through_gate
        self.arm()
        self.observed_long_ago()
        fired = []

        def fire(route, event, body, tag, host=None, **kw):
            fired.append(body)
            return True
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True), \
                mock.patch.object(bounce, "rows", return_value=[]):
            self.sweep([], fire=fire)
        event, = [body for body in fired if body.get("action") == "review_requested"]
        self.assertEqual(event["sender"]["login"], "fixer")
        _out, review, queued, release = through_gate(self.loop, self.st, event, live=fg.LIVE)
        queued.assert_not_called()
        review.assert_called_once()
        release.assert_not_called()                       # nor is the fixer's seat freed

    def test_the_fixers_own_handoff_it_recovers_is_still_sent_back(self):
        # #2795 review round 4: the broker asked for the review (its handoff on record), but its
        # delivery to the gate failed. The sweep recovers it; through the real gate, the untested
        # head goes back to the fixer, as the delivered handoff would have.
        from test_bounce import through_gate
        self.arm()
        self.observed_long_ago()
        bounce.record_handoff(self.loop, bounce.source(REPO, "fix-7"), fg.HEAD)   # as the broker
        fired = []

        def fire(route, event, body, tag, host=None, **kw):
            fired.append(body)
            return True
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True), \
                mock.patch.object(bounce, "rows", return_value=[]):
            self.sweep([], fire=fire)
        event, = [body for body in fired if body.get("action") == "review_requested"]
        live = {**fg.LIVE, "head": {**fg.LIVE["head"], "repo": {"full_name": REPO}}}
        _out, review, queued, release = through_gate(self.loop, self.st, event, live=live)
        queued.assert_called_once()
        self.assertEqual(queued.call_args.kwargs["turn_key"], "bounce:0:1")
        review.assert_not_called()
        release.assert_called()

    def test_the_fixers_own_handoff_deferred_by_a_locked_ledger_is_still_sent_back(self):
        # #2795 review round 14: the author's own request reaches the real gate while the
        # ledger is locked. The gate decides nothing, and so leaves the fixer's handoff record.
        # Once the ledger reads, the sweep recovers the request, and the real gate sends the
        # untested head back to the fixer and frees its seat, as the request itself would have.
        import sqlite3
        from diaktoros.state import ledger
        from test_bounce import through_gate
        self.arm()
        self.observed_long_ago()
        where = bounce.source(REPO, "fix-7")
        bounce.record_handoff(self.loop, where, fg.HEAD)          # as the broker does
        live = {**fg.LIVE, "head": {**fg.LIVE["head"], "repo": {"full_name": REPO}}}
        own = {"action": "review_requested", "number": 7, "sender": {"login": "fixer"},
               "requested_reviewer": {"login": self.loop["reviewer_seat"]}, "pull_request": live}
        db, locked = new_ledger(self), sqlite3.OperationalError("database is locked")
        with mock.patch.object(ledger, "connect", side_effect=locked):
            _out, review, queued, release = through_gate(self.loop, self.st, own, live=live,
                                                         db=db)
        self.assertEqual((review.called, queued.called, release.called), (False, False, False))
        self.assertTrue(bounce.handed_off(self.loop, where, fg.HEAD, []), "kept for the sweep")
        fired = []

        def fire(route, event, body, tag, host=None, **kw):
            fired.append(body)
            return True
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True), \
                mock.patch.object(bounce, "rows", return_value=[]):
            self.sweep([], fire=fire)
        event, = [body for body in fired if body.get("action") == "review_requested"]
        _out, review, queued, release = through_gate(self.loop, self.st, event, live=live)
        self.assertEqual((review.called, queued.called), (False, True), "sent back")
        release.assert_called()
        self.assertFalse(bounce.handed_off(self.loop, where, fg.HEAD, []), "spent")

    def set_aside_then_delivered_again(self, fails_at, crowd=0, writes_fail=False,
                                       other_reads_fail=False, record=None):
        """#2832: the sweep reads the ledger and delivers the fixer's pending request; by the time
        it reaches the real gate, the ledger is locked from its ``fails_at``-th connection (1:
        the gate's wait; 2: the bounce decision's later read). The gate decides nothing and keeps
        the handoff. The sweep had recorded that delivery, but the delivery is still owed a
        decision (``review_kick.owe``), so the next sweep delivers it again, and the real gate,
        the ledger readable, sends the untested head back to the fixer. That answer ends the
        debt: the sweep after delivers nothing. ``crowd``: that many other PRs' deliveries are
        owed too (round 1, F1). ``writes_fail``: the owed record cannot be written or removed
        while the gate sets the event aside (F2). ``other_reads_fail``: then PR 8's delivery is
        recorded while the owed records cannot be read (round 2, F3). ``record``: then PR 7's
        owed record holds that, malformed (round 3, F4)."""
        import sqlite3
        from diaktoros import review_kick
        from diaktoros.state import ledger
        from test_bounce import owed_record_fails, through_gate
        live = {**fg.LIVE, "head": {**fg.LIVE["head"], "repo": {"full_name": REPO}}}
        where, connect = bounce.source(REPO, "fix-7"), ledger.connect
        self.arm()
        self.observed_long_ago()
        bounce.record_handoff(self.loop, where, fg.HEAD)          # as the broker does
        db, fired, calls = new_ledger(self), [], []

        def fire(route, event, body, tag, host=None, **kw):
            fired.append(body)
            return True

        def locked(*args, **kw):
            calls.append(args)
            if len(calls) >= fails_at:
                raise sqlite3.OperationalError("database is locked")
            return connect(*args, **kw)
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True):
            self.sweep([], fire=fire)
            first, = [b for b in fired if b.get("action") == "review_requested"]
            for other in range(100, 100 + crowd):
                review_kick.owe(self.loop, other, fg.HEAD)
            with mock.patch.object(ledger, "connect", side_effect=locked), \
                    owed_record_fails(*(("write", "remove") if writes_fail else ())):
                _out, review, queued, release = through_gate(self.loop, self.st, first,
                                                             live=live, db=db)
            if other_reads_fail:
                with owed_record_fails("read"):
                    review_kick.owe(self.loop, 8, fg.HEAD)
            if record is not None:
                review_kick._owed_path(self.loop, 7).write_text(record)
            self.assertEqual(len(calls), fails_at)
            self.assertEqual((review.called, queued.called, release.called),
                             (False, False, False))
            self.assertTrue(bounce.handed_off(self.loop, where, fg.HEAD, []), "kept")
            self.sweep([], fire=fire)
        again = [b for b in fired if b.get("action") == "review_requested"]
        self.assertEqual(len(again), 2, "delivered once more")
        _out, review, queued, release = through_gate(self.loop, self.st, again[-1], live=live,
                                                     db=db)
        self.assertEqual((review.called, queued.called), (False, True), "sent back")
        release.assert_called()
        self.assertFalse(bounce.handed_off(self.loop, where, fg.HEAD, []), "spent")
        self.assertFalse(review_kick.owed(self.loop, 7, fg.HEAD), "decided")
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True):
            self.sweep([], fire=fire)
        self.assertEqual(len([b for b in fired if b.get("action") == "review_requested"]), 2)

    def test_a_delivery_the_gate_set_aside_at_its_wait_is_delivered_again(self):
        self.set_aside_then_delivered_again(fails_at=1)

    def test_a_delivery_the_gate_set_aside_at_its_bounce_decision_is_delivered_again(self):
        self.set_aside_then_delivered_again(fails_at=2)

    def test_a_set_aside_delivery_stays_owed_however_many_others_are(self):
        # Round 1, F1: the debt is no bounded count a crowd of other PRs can evict and recreate.
        self.set_aside_then_delivered_again(fails_at=1, crowd=300)

    def test_a_set_aside_delivery_is_delivered_again_when_state_writes_fail(self):
        # Round 1, F2: setting the event aside writes nothing, so no failed write can lose it.
        self.set_aside_then_delivered_again(fails_at=2, writes_fail=True)

    def test_a_set_aside_delivery_survives_another_prs_delivery_recorded_unread(self):
        # Round 2, F3: PR 8's delivery, recorded while the owed records cannot be read, leaves
        # PR 7's alone.
        self.set_aside_then_delivered_again(fails_at=1, other_reads_fail=True)

    def test_a_set_aside_delivery_whose_record_is_a_malformed_pair_is_delivered_again(self):
        # Round 3, F4: a pair that is not two non-empty strings is no record of another head.
        self.set_aside_then_delivered_again(fails_at=2, record="[null, null]")

    def test_a_delivery_not_recorded_as_owed_is_not_made_until_it_is(self):
        # #2832: a recovered delivery is made only once it is recorded as owed: unrecorded, a
        # gate that set it aside would leave it undelivered for good. Not made, it is no
        # delivery either: the next sweep makes it.
        import json
        from diaktoros import review_kick
        from test_bounce import owed_record_fails
        self.arm()
        self.observed_long_ago()
        fired = []

        def fire(route, event, body, tag, host=None, **kw):
            fired.append(body)
            return True
        with mock.patch.object(watchdog.review_kick, "already_requested", return_value=True):
            with owed_record_fails("write"):
                self.sweep([], fire=fire)
            self.assertEqual(fired, [], "not recorded: not delivered")
            self.sweep([], fire=fire)
        delivered, = fired
        record = json.loads(review_kick._owed_path(self.loop, 7).read_text())
        self.assertEqual(record, [fg.HEAD, delivered[review_kick.DELIVERY]], "owed")

    def test_a_head_with_a_verdict_is_not_asked_again(self):
        self.arm()
        self.moved = OLD
        self.sweep([fg.verdict(state="APPROVED")])
        self.assertEqual(self.kicks, [])

    def test_it_waits_one_sweep_interval_after_the_head_is_seen(self):
        self.arm(grace_s=3600)
        self.moved = OLD
        self.sweep([], grace_s=3600)
        self.assertEqual(self.kicks, [], "a head just seen may still move again")
        self.observed_long_ago()
        self.sweep([], grace_s=3600)
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])

    def first_seen_long_ago(self):
        watch = self.st.watch()
        watch["heads"]["7"]["first_seen_at"] = time.time() - 36000
        self.st.watch_save(watch)

    def test_a_head_already_there_when_the_loop_armed_is_delivered_too(self):
        # The head the first sweep found has no observed_at: the #532 path passes it over. The
        # ledger's cancellation is the proof a review was asked for; one interval after the loop
        # first saw the head, it is delivered, once.
        self.arm(grace_s=3600)
        self.assertIsNone(self.st.watch()["heads"]["7"]["observed_at"])
        self.moved = OLD
        self.sweep([], grace_s=3600)
        self.assertEqual(self.kicks, [])
        self.first_seen_long_ago()
        self.sweep([], grace_s=3600)
        self.sweep([], grace_s=3600)
        self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])

    def test_a_head_record_from_before_first_seen_at_is_delivered_from_arming(self):
        # Watchdog state written before first_seen_at existed, or with an unreadable clock: the
        # interval runs from arming instead (as ``ready``'s grace does), so it still ends.
        for legacy in (None, "not a clock"):
            with self.subTest(first_seen_at=legacy):
                self.setUp()
                self.arm(grace_s=3600)
                watch = self.st.watch()
                if legacy is None:
                    del watch["heads"]["7"]["first_seen_at"]
                else:
                    watch["heads"]["7"]["first_seen_at"] = legacy
                self.st.watch_save(watch)
                self.moved = OLD
                self.sweep([], grace_s=3600)
                self.assertEqual(self.kicks, [], "armed just now: the interval has not run")
                watch = self.st.watch()
                watch["armed_since"] = time.time() - 36000
                self.st.watch_save(watch)
                self.sweep([], grace_s=3600)
                self.sweep([], grace_s=3600)
                self.assertEqual(self.kicks, [(7, fg.HEAD, "sweep-review-7")])

    def test_a_head_already_there_without_a_cancelled_review_stays_untouched(self):
        self.arm(grace_s=3600)
        self.first_seen_long_ago()
        self.sweep([], grace_s=3600)
        self.assertEqual(self.kicks, [])


class ReviewOnlyUpdateWaits(fg.Base):
    """``watch_conflicts._review_only_next`` with ``review_only_update`` on."""

    def setUp(self):
        super().setUp()
        self.set_push(True)
        self.loop = {**self.loop, "review_only": ["tuck"], "review_only_update": True}
        self.pushed = []
        self.reviews = []                  # GitHub's reviews, as read before the merge's push

    def next_step(self, busy, state="behind", merged=None):
        facts = {"number": 7, "head": fg.HEAD, "branch": "fix-7", "fork": False, "merged": [],
                 "conflicted": [], "workflows": False, "error": "", "clean": True}

        def update(_loop, number, head, _facts):
            self.pushed.append((number, head))
            return "e" * 40, ""
        with mock.patch.object(base_merge, "in_flight", return_value=busy), \
                mock.patch.object(base_merge.gh, "reviews",
                                  side_effect=lambda *_a, **_k: list(self.reviews)), \
                mock.patch.object(review_only_conflict, "assess", return_value=facts), \
                mock.patch.object(review_only_conflict, "update", side_effect=update), \
                mock.patch.object(watch_conflicts.observer, "notify"):
            return watch_conflicts._review_only_next(
                self.loop, self.st, 7, fg.HEAD, "tuck", "b" * 40,
                {7: {**fg.LIVE, "mergeable_state": state}}, merged=merged)

    def test_no_merge_is_pushed_under_a_queued_or_running_turn(self):
        self.assertIsNone(self.next_step("a reviewer turn is waiting"))
        self.assertEqual(self.pushed, [])

    def test_the_merge_is_pushed_once_nothing_is_in_flight(self):
        self.assertIsNone(self.next_step(""))
        self.assertEqual(self.pushed, [(7, fg.HEAD)])

    def test_the_head_it_pushed_is_handed_back_to_a_caller_that_asks(self):
        # #3015, review on #3068 (F7): the open-behind step asks for the review at that head,
        # whether or not GitHub can be read after the push; nothing pushed hands back nothing.
        merged = []
        self.assertIsNone(self.next_step("", merged=merged))
        self.assertEqual(merged, ["e" * 40])
        merged = []
        self.next_step("a reviewer turn is waiting", merged=merged)
        self.assertEqual(merged, [])

    def test_a_turn_queued_during_the_dry_merge_stops_the_push(self):
        # Idle at the first look; a reviewer turn is queued while ``assess`` runs. The push takes
        # its hold only where no turn is in flight, so it sees the turn and pushes nothing.
        db = new_ledger(self)
        facts = {"number": 7, "head": fg.HEAD, "branch": "fix-7", "fork": False, "merged": [],
                 "conflicted": [], "workflows": False, "error": "", "clean": True}

        def assess(*_a, **_kw):
            queue(db)
            return facts

        def update_branch(_loop, *, number, head, before_push=None, **_kw):
            if before_push is not None:
                before_push("e" * 40, "b" * 40, "")
            self.pushed.append((number, head))
            return {"new_head": "e" * 40}
        with mock.patch("diaktoros.run_supervisor.production_ledger", return_value=db), \
                mock.patch.object(review_only_conflict, "assess", side_effect=assess), \
                mock.patch.object(review_only_conflict.safe_push, "update_branch",
                                  side_effect=update_branch), \
                mock.patch.object(watch_conflicts.observer, "notify"):
            watch_conflicts._review_only_next(self.loop, self.st, 7, fg.HEAD, "tuck", "b" * 40,
                                              {7: {**fg.LIVE, "mergeable_state": "behind"}})
        self.assertEqual(self.pushed, [])

    def test_the_hosts_merge_carries_only_the_merged_heads_unspent_grant(self):
        # #2401: a maintainer granted one more round at HEAD, and the host's merge moved the head
        # before a verdict landed there. The round they granted holds at the merged head; a grant
        # held at any other head is not the merged head's to carry.
        rounds, new, other = int(self.loop["cap"]), "e" * 40, "f" * 40
        self.st.review_cap_grant(7, other, rounds)
        self.assertIsNone(self.next_step(""))
        self.assertTrue(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))
        self.assertTrue(self.st.review_cap_granted(7, other, rounds))
        self.st.review_cap_grant(7, fg.HEAD, rounds)
        self.assertTrue(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))
        self.assertIsNone(self.next_step(""))
        self.assertEqual(self.pushed, [(7, fg.HEAD), (7, fg.HEAD)])
        self.assertFalse(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))
        # The author's own push from HEAD to ``other`` ran no host merge: the cap stands there.
        self.assertTrue(gate.review_cap_hit(self.loop, self.st, 7, other, rounds, "tuck"))

    def test_a_grant_any_verdict_at_the_old_head_spent_is_not_carried(self):
        # Review of #2543, F1: a grant is given at a head with no verdict, so a verdict there
        # spent it. An approval does not move the round count, so the count alone can't tell.
        rounds, new = int(self.loop["cap"]), "e" * 40
        for state in ("APPROVED", "CHANGES_REQUESTED"):
            with self.subTest(state=state):
                self.st.review_cap_grant(7, fg.HEAD, rounds)
                self.reviews = [fg.verdict(20, state)]              # at HEAD, by the reviewer
                self.assertIsNone(self.next_step(""))
                self.assertTrue(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))
                self.assertTrue(self.st.review_cap_granted(7, fg.HEAD, rounds))
        # Review of #2543, F5: the same merge with no verdict at HEAD does carry the grant, so
        # the exclusion above is the verdict's doing, not a carry that never happens.
        self.reviews = []
        self.assertIsNone(self.next_step(""))
        self.assertFalse(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))

    def test_a_grant_made_while_the_merge_is_pushed_still_carries(self):
        # Review of #2543, F6: no grant was held when the merge began, so no reviews were read
        # before the push; a maintainer grants the still-live head while the merge is pushed.
        # The carry reads the reviews after the push instead, so the round is not stranded.
        rounds, new = int(self.loop["cap"]), "e" * 40
        facts = {"number": 7, "head": fg.HEAD, "branch": "fix-7", "fork": False, "merged": [],
                 "conflicted": [], "workflows": False, "error": "", "clean": True}

        def update_granted_meanwhile(_loop, number, head, _facts):
            self.st.review_cap_grant(7, fg.HEAD, rounds)
            return new, ""

        def merge():
            with mock.patch.object(base_merge, "in_flight", return_value=""), \
                    mock.patch.object(base_merge.gh, "reviews",
                                      side_effect=lambda *_a, **_k: list(self.reviews)), \
                    mock.patch.object(review_only_conflict, "assess", return_value=facts), \
                    mock.patch.object(review_only_conflict, "update",
                                      side_effect=update_granted_meanwhile), \
                    mock.patch.object(watch_conflicts.observer, "notify"):
                watch_conflicts._review_only_next(
                    self.loop, self.st, 7, fg.HEAD, "tuck", "b" * 40,
                    {7: {**fg.LIVE, "mergeable_state": "behind"}})
        merge()
        self.assertFalse(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))
        # Control: had the granted verdict landed, as an approval GitHub then moved to the merged
        # head, the same race carries nothing.
        self.st.review_cap_grant(7, "f" * 40, rounds)            # reset to a grant elsewhere
        self.reviews = [{**fg.verdict(20, "APPROVED"), "commit_id": new}]
        merge()
        self.assertTrue(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))
        self.assertTrue(self.st.review_cap_granted(7, fg.HEAD, rounds))

    def test_a_verdict_landing_while_the_merge_is_pushed_spends_the_grant(self):
        # Review of #2543, F7: the reviewer finishes at HEAD after the merge began but before the
        # push: an approval (which GitHub then shows at the merged head, or not yet) or a change
        # request at HEAD. The reviews are read after the push, so each is seen, and the spent
        # grant stays where it was. Control: the same merge with no verdict carries it.
        rounds, new = int(self.loop["cap"]), "e" * 40
        facts = {"number": 7, "head": fg.HEAD, "branch": "fix-7", "fork": False, "merged": [],
                 "conflicted": [], "workflows": False, "error": "", "clean": True}

        def merge(landed):
            def update(_loop, number, head, _facts):
                self.reviews = list(landed)
                return new, ""
            self.reviews = []
            with mock.patch.object(base_merge, "in_flight", return_value=""), \
                    mock.patch.object(base_merge.gh, "reviews",
                                      side_effect=lambda *_a, **_k: list(self.reviews)), \
                    mock.patch.object(review_only_conflict, "assess", return_value=facts), \
                    mock.patch.object(review_only_conflict, "update", side_effect=update), \
                    mock.patch.object(watch_conflicts.observer, "notify"):
                watch_conflicts._review_only_next(
                    self.loop, self.st, 7, fg.HEAD, "tuck", "b" * 40,
                    {7: {**fg.LIVE, "mergeable_state": "behind"}})
        for label, landed in (
                ("approval, moved", [{**fg.verdict(20, "APPROVED"), "commit_id": new}]),
                ("approval, not yet moved", [fg.verdict(20, "APPROVED")]),
                ("change request", [fg.verdict(20, "CHANGES_REQUESTED")])):
            with self.subTest(label):
                self.st.review_cap_grant(7, fg.HEAD, rounds)
                merge(landed)
                self.assertTrue(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))
                self.assertTrue(self.st.review_cap_granted(7, fg.HEAD, rounds))
        merge([])
        self.assertFalse(gate.review_cap_hit(self.loop, self.st, 7, new, rounds, "tuck"))

    def test_a_newer_grant_made_during_the_carry_is_never_overwritten(self):
        # Review of #2543, F2: a maintainer grants a newer head between the carry's read and its
        # write. The carry swaps only the grant it read, under the lock, so the newer one stands.
        rounds, new, newer = int(self.loop["cap"]), "e" * 40, "f" * 40
        self.st.review_cap_grant(7, fg.HEAD, rounds)
        real = self.st.review_cap_entry

        def entry_then_a_grant(number):
            entry = real(number)
            self.st.review_cap_grant(7, newer, rounds + 1)
            return entry
        with mock.patch.object(self.st, "review_cap_entry", side_effect=entry_then_a_grant), \
                mock.patch.object(base_merge.gh, "reviews", return_value=[]):
            base_merge.carry_grant(self.loop, self.st, 7, fg.HEAD, new)
        self.assertTrue(self.st.review_cap_granted(7, newer, rounds + 1))
        self.assertFalse(self.st.review_cap_granted(7, new, rounds))

    def test_a_real_conflict_still_gets_its_notice_but_no_push_while_busy(self):
        message = self.next_step("a reviewer turn is running", state="dirty")
        self.assertEqual(self.pushed, [])
        self.assertTrue(message)


class MergeHold(unittest.TestCase):
    """``run_supervisor.merge_hold`` against the worker's own claim transaction, on a real ledger:
    the push and a claim are serialized by the ledger's writer lock, whichever comes first."""

    def setUp(self):
        self.db = new_ledger(self)

    def take(self):
        return merge_hold.take(self.db, REPO, 7, fg.HEAD, base_merge.IN_FLIGHT)

    def test_a_turn_admitted_after_the_hold_is_not_claimed_until_it_is_released(self):
        token, busy = self.take()
        self.assertTrue(token)
        self.assertEqual(busy, "")
        row = queue(self.db)                      # admitted after the push's last look
        self.assertIsNone(claim(self.db, row))
        waiting = read_row(self.db, row["id"])
        self.assertEqual((waiting["state"], waiting["error"]), ("waiting", merge_hold.WAITING))
        self.assertGreater(waiting["retry_at"], time.time())
        merge_hold.release(self.db, REPO, 7, token)
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='pending' WHERE id=?", (row["id"],))
        self.assertIsNotNone(claim(self.db, read_row(self.db, row["id"])))

    def test_a_turn_claimed_or_running_first_stops_the_push(self):
        for state in ("pending", "waiting", "claimed", "running"):
            with self.subTest(state=state):
                self.setUp()
                queue(self.db, state=state)
                self.assertEqual(self.take(), ("", f"a reviewer turn is {state}"))
        self.setUp()
        claimed = claim(self.db, queue(self.db))  # the claim wins the race
        self.assertIsNotNone(claimed)
        self.assertEqual(self.take(), ("", "a reviewer turn is claimed"))

    def test_another_live_hold_stops_a_second_push(self):
        self.assertTrue(self.take()[0])
        self.assertEqual(self.take(), ("", "another merge of the base is being pushed"))

    def test_a_stale_hold_holds_nothing_and_is_replaced(self):
        token, _ = self.take()
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE merge_holds SET created=?", (time.time() - merge_hold.HOLD_S - 1,))
        self.assertIsNotNone(claim(self.db, queue(self.db, pr=7)))
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM runs")
        fresh, busy = self.take()
        self.assertTrue(fresh)
        merge_hold.release(self.db, REPO, 7, token)          # the stale push's token: not ours
        self.assertEqual(self.take(), ("", "another merge of the base is being pushed"))

    def test_another_pr_is_not_held(self):
        self.take()
        self.assertIsNotNone(claim(self.db, queue(self.db, pr=8)))

    def claim_reads(self):
        """The worker's real ``_claim`` up to its commit: the row and the read it would commit."""
        sup, seen = run_supervisor.Supervisor(self.db), []
        with mock.patch.object(sup, "_claim_commit", side_effect=lambda *got: seen.append(got)):
            sup._claim()
        return sup, seen[0]

    def test_a_claim_whose_reads_the_push_held_waits_after_the_release(self):
        # Round 3: the reads (the old head) are made while the push holds the PR, and the claim
        # commits after the push landed and released it. The hold is gone; the read is stale.
        token, _ = self.take()
        queue(self.db)
        sup, (row, read) = self.claim_reads()
        self.assertEqual(read.fence, (1, True), "noted before the reads")
        merge_hold.release(self.db, REPO, 7, token)
        self.assertIsNone(sup._claim_commit(row, read))
        self.assertEqual(read_row(self.db, row["id"])["state"], "waiting")
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='pending' WHERE id=?", (row["id"],))
        sup, (row, read) = self.claim_reads()                 # reads after the release
        self.assertIsNotNone(sup._claim_commit(row, read))

    def test_a_hold_taken_and_released_during_the_reads_still_holds_them(self):
        # The generation: a hold taken after the fence was noted (here by a take that looks only
        # for claimed turns) and released before the commit is still one the reads spanned.
        queue(self.db)
        sup, (row, read) = self.claim_reads()
        self.assertEqual(read.fence, (0, False))
        token, _ = merge_hold.take(self.db, REPO, 7, fg.HEAD, ("claimed",))
        merge_hold.release(self.db, REPO, 7, token)
        self.assertIsNone(sup._claim_commit(row, read))
        self.assertEqual(read_row(self.db, row["id"])["state"], "waiting")


if __name__ == "__main__":
    unittest.main()
