"""#2025: a maintainer's comment on a loop PR re-arms the fix turn that ended at its head unpushed.

Through the real decision (``unstick.decide``), the real ``retry`` and a real run ledger, with
GitHub faked. Every delivery path counts (the decision after the REJECT on #2738): the watchdog
sweep with ``comment_webhook`` off, after a lost delivery or a failed PR read, and the webhook.
Each comment acts once: its claim is recorded before the re-arm, an unreadable record stops every
re-arm, and an intent a failure leaves is settled against the ledger.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import fcntl
import io
import json
import math
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fix_rescue as tfr  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import (config, fix_reply, gh, merge_only, pr_hold, pr_reply,  # noqa: E402
                       retry_action, util)

TIMEOUT = tfr.TIMEOUT
MAINT = "maint"


def comment(cid, login=MAINT, ago=60.0):
    return {"id": cid, "user": {"login": login},
            "created_at": util.iso_at(time.time() - ago), "body": "please try again"}


def listed(updated_ago=30.0, head=fg.HEAD):
    """PR 7 as the open PR listing shows it."""
    return {**fg.LIVE, "head": {**fg.LIVE["head"], "sha": head},
            "updated_at": util.iso_at(time.time() - updated_ago)}


class Base(tfr.Ledger):
    def setUp(self):
        super().setUp()
        self.set_push(True)
        self.comments, self.reads, self.read_prs, self.failing = [], 0, [], set()
        self.reviews = [fg.verdict()]
        self.hold = (None, "")
        self.pr = listed()
        patches = (mock.patch.object(config, "maintainers", return_value={MAINT}),
                   mock.patch.object(gh, "issue_comments_read", side_effect=self.read_comments),
                   mock.patch.object(gh, "reviews", side_effect=lambda loop, n: self.reviews),
                   mock.patch.object(gh, "pr", side_effect=lambda loop, n: self.pr),
                   mock.patch.object(pr_hold, "read", side_effect=lambda loop, n: self.hold),
                   mock.patch.object(merge_only, "lookup", side_effect=tfr.merged_from_old),
                   mock.patch.object(retry_action.gate, "resume_isolated", return_value=True))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def read_comments(self, loop, number):
        self.reads += 1
        self.read_prs.append(number)
        if self.comments is None or number in self.failing:
            return None, "HTTP 502"
        return self.comments, ""

    def ended_on(self, number, ago):
        """A fix turn of PR ``number`` that ended failed ``ago`` seconds ago."""
        run = self.ended(ago=ago)
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET pr=? WHERE id=?", (number, run))
        return run

    def clear(self):
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM runs")
        for name in (pr_reply.CLAIMS, pr_reply.READS):
            (self.st.dir / name).unlink(missing_ok=True)

    def ended(self, state="failed", ago=600.0, head=fg.HEAD, error=TIMEOUT):
        return self.turn(state, error, head=head, updated=time.time() - ago)

    def sweep(self, prs=None):
        lines: list[str] = []
        pr_reply.sweep(self.loop, self.st, [self.pr] if prs is None else prs, lines)
        return lines

    def claims(self):
        path = self.st.dir / pr_reply.CLAIMS
        return json.loads(path.read_text()) if path.exists() else {}

    def set_row(self, run_id, state, ago):
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state=?, updated=? WHERE id=?",
                        (state, time.time() - ago, run_id))

    def webhook(self):
        payload = {"action": "created", "sender": {"login": MAINT},
                   "issue": {"number": 7, "pull_request": {"url": "x"}}}
        decided = []
        with mock.patch.object(util, "_DECISION_RECORDER",
                               lambda reason, decision: decided.append((decision, reason))), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit):
            fix_reply.on_comment(self.loop, payload)
        return decided[-1]


class Sweep(Base):
    def test_with_the_webhook_off_a_comment_after_the_turn_ended_re_arms_it_once(self):
        self.assertFalse(config.comment_webhook(self.loop))
        run = self.ended()
        self.comments = [comment(41)]
        lines = self.sweep()
        self.assertEqual(self.state(run), "pending")
        self.assertIn("re-armed", lines[0])
        self.assertEqual(self.claims()["41"]["state"], "committed")
        # It fails again: the comment from before that end is not read as a new one.
        self.set_row(run, "failed", 5)
        self.pr = listed(updated_ago=1)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.state(run), "failed")

    def test_only_a_maintainers_comment_written_after_the_turn_ended_counts(self):
        for name, found in (("before it ended", comment(41, ago=1200)),
                            ("a seat's", comment(42, login="fixer")),
                            ("a stranger's", comment(43, login="someone"))):
            with self.subTest(name):
                run = self.ended()
                self.comments = [found]
                self.assertEqual(self.sweep(), [])
                self.assertEqual(self.state(run), "failed")
                self.assertEqual(self.claims(), {})
                with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("DELETE FROM runs")

    def test_a_pr_with_nothing_new_on_it_is_not_read(self):
        # Only a PR GitHub shows updated since the turn ended, at that head and still open,
        # costs a comment read.
        for name, prs, ago in (("not updated", [listed(updated_ago=1200)], 600),
                               ("head moved", [listed(head="c" * 40)], 600),
                               ("closed", [], 600)):
            with self.subTest(name):
                run = self.ended(ago=ago)
                self.comments, self.reads = [comment(41, ago=30)], 0
                self.assertEqual(self.sweep(prs), [])
                self.assertEqual((self.reads, self.state(run)), (0, "failed"))
                with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("DELETE FROM runs")

    def test_a_turn_that_ended_long_ago_is_re_armed_on_both_paths(self):
        # #2940 review F1: no age cutoff; unstick has none, and the comment re-arms what it would.
        for path in ("sweep", "webhook"):
            with self.subTest(path):
                run = self.ended(ago=15 * 86400)
                self.comments = [comment(41)]
                if path == "sweep":
                    self.sweep()
                else:
                    self.loop["comment_webhook"] = True
                    decision, reason = self.webhook()
                    self.assertEqual(decision, "accepted", reason)
                self.assertEqual(self.state(run), "pending")
                self.clear()

    def test_closed_or_unreadable_prs_never_starve_an_eligible_one(self):
        # #2940 review F2. Ten newer ended turns on PRs no longer open are not candidates at all.
        for number in range(100, 110):
            self.ended_on(number, ago=300)
        run = self.ended(ago=1200)
        self.comments = [comment(41)]
        self.sweep()
        self.assertEqual((self.state(run), self.read_prs), ("pending", [7]))
        self.clear()
        # Twelve newer open PRs whose comment reads keep failing: each sweep reads at most LIMIT,
        # the least recently tried first, so PR 7 is reached by the second sweep.
        others = list(range(100, 112))
        for number in others:
            self.ended_on(number, ago=300)
        run = self.ended(ago=1200)
        self.failing = set(others)
        prs = [self.pr] + [{**listed(), "number": n} for n in others]
        self.read_prs = []
        self.sweep(prs)
        self.assertEqual(len(self.read_prs), pr_reply.LIMIT)
        self.sweep(prs)
        self.assertEqual(self.state(run), "pending")
        self.assertEqual(sorted(set(self.read_prs)), sorted(others + [7]))

    def test_a_pr_read_with_nothing_new_is_read_again_only_once_it_changes(self):
        run = self.ended()
        self.comments, self.reads = [], 0
        self.sweep()
        self.sweep()
        self.assertEqual(self.reads, 1)
        self.pr = listed(updated_ago=10)                # a comment changes the update time
        self.comments = [comment(41, ago=10)]
        self.sweep()
        self.assertEqual((self.reads, self.state(run)), (2, "pending"))

    def test_a_pr_read_in_the_second_it_was_updated_is_read_again(self):
        # A comment later in that same second keeps the same update time.
        run = self.ended()
        self.comments, self.reads = [], 0
        self.pr = listed(updated_ago=0)
        self.sweep()
        self.comments = [comment(41, ago=0)]
        self.sweep()
        self.assertEqual((self.reads, self.state(run)), (2, "pending"))

    def test_a_comment_stamped_in_the_second_the_turn_ended_counts_on_both_paths(self):
        # #2940 review F3: GitHub's whole seconds against the ledger's fractions. The turn ended
        # at T+0.1; a comment at T+0.8 is stamped T, and so is the PR's update.
        for path in ("sweep", "webhook"):
            with self.subTest(path):
                second = math.floor(time.time()) - 100
                run = self.turn("failed", TIMEOUT, head=fg.HEAD, updated=second + 0.1)
                self.comments = [{**comment(41), "created_at": util.iso_at(second)}]
                self.pr = {**listed(), "updated_at": util.iso_at(second)}
                if path == "sweep":
                    self.sweep()
                else:
                    self.loop["comment_webhook"] = True
                    decision, reason = self.webhook()
                    self.assertEqual(decision, "accepted", reason)
                self.assertEqual(self.state(run), "pending")
                self.clear()

    def test_a_superseded_turn_at_an_old_head_never_hides_the_current_heads(self):
        # #2940 review F5: the old head's turn is cancelled (superseded) after the current head's
        # turn ended, so it is the PR's newest fixer row; the current head's still re-arms.
        for path in ("sweep", "webhook"):
            with self.subTest(path):
                run = self.ended(ago=600)
                self.turn("cancelled", "superseded: head moved", head=tfr.OLD,
                          updated=time.time() - 30)
                self.comments = [comment(41)]
                if path == "sweep":
                    self.sweep()
                else:
                    self.loop["comment_webhook"] = True
                    decision, reason = self.webhook()
                    self.assertEqual(decision, "accepted", reason)
                self.assertEqual(self.state(run), "pending")
                self.clear()

    def test_a_claim_that_could_not_be_written_is_read_again_without_a_new_update(self):
        # #2940 review F6: an unwritten claim is not a spent comment, so the PR is not marked read.
        run = self.ended()
        self.comments = [comment(41)]
        real = self.st.kv_set_strict

        def refuse(path, data):
            if path.name == pr_reply.CLAIMS:
                raise OSError("disk full")
            return real(path, data)
        with mock.patch.object(self.st, "kv_set_strict", side_effect=refuse):
            self.assertEqual(self.sweep(), [])
        self.assertEqual((self.state(run), self.claims()), ("failed", {}))
        self.sweep()                                    # writes work again; same PR update
        self.assertEqual((self.state(run), self.claims()["41"]["state"]), ("pending", "committed"))

    def test_what_unstick_would_not_re_arm_a_comment_does_not_either(self):
        capped = [{**fg.verdict(i), "submitted_at": f"2026-01-01T00:0{i}:00Z"} for i in (1, 2, 3)]
        for name, change in (("approved", lambda: setattr(self, "reviews",
                                                           [fg.verdict(6, "APPROVED")])),
                             ("cap spent", lambda: setattr(self, "reviews", capped)),
                             ("held", lambda: setattr(self, "hold", ({"by": MAINT}, ""))),
                             ("pushes off", lambda: self.set_push(False)),
                             ("superseded", None)):
            with self.subTest(name):
                self.reviews, self.hold = [fg.verdict()], (None, "")
                self.set_push(True)
                run = (self.ended("cancelled", error="fixer verdict superseded")
                       if change is None else self.ended())
                if change:
                    change()
                self.comments = [comment(41)]
                self.assertEqual(self.sweep(), [])
                self.assertIn(self.state(run), ("failed", "cancelled"))
                self.assertEqual(self.claims(), {})      # not spent: a later comment may act
                with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("DELETE FROM runs")

    def test_a_retry_refusal_does_not_spend_the_comment(self):
        run = self.ended()
        self.comments = [comment(41)]
        refused = {"rearmed": [], "refused": [{"reason": "it may have written"}], "message": ""}
        with mock.patch.object(retry_action, "perform", return_value=refused):
            self.assertEqual(self.sweep(), [])
        self.assertEqual((self.state(run), self.claims()), ("failed", {}))
        self.sweep()
        self.assertEqual(self.state(run), "pending")

    def test_unreadable_comments_wait_for_the_next_sweep(self):
        run = self.ended()
        self.comments = None
        self.assertEqual(self.sweep(), [])
        self.comments = [comment(41)]
        self.sweep()
        self.assertEqual(self.state(run), "pending")


class Watchdog(Base):
    def test_every_armed_sweep_with_a_full_listing_reads_them_even_with_issue_fixes_off(self):
        # Not inside fix_hold.sweep, which returns early without issue fixes: a PR's comment does
        # not depend on them. The sweep's own listing is what it reads heads and updates from.
        from types import SimpleNamespace
        from scripts import watchdog
        c = SimpleNamespace(loop=self.loop, st=self.st, prs=[self.pr], lines=[], watch={},
                            now=time.time())
        with mock.patch.object(watchdog, "retire_stale_runs"), \
                mock.patch.object(watchdog.fix_hold, "sweep", return_value=[]), \
                mock.patch.object(watchdog.triage_sweep, "sweep", return_value=[]), \
                mock.patch.object(watchdog.watch_stacked, "reconcile_stacked"), \
                mock.patch.object(watchdog.watch_stacked, "retry_fresh_reviews"), \
                mock.patch.object(watchdog.pr_reply, "sweep",
                                  side_effect=lambda loop, st, prs, lines:
                                  lines.append(("read", prs))):
            watchdog._recover(c)
        self.assertIn(("read", [self.pr]), c.lines)


class Webhook(Base):
    def setUp(self):
        super().setUp()
        self.loop["comment_webhook"] = True

    def test_the_comment_re_arms_at_once_and_a_redelivery_never_again(self):
        run = self.ended()
        self.comments = [comment(41)]
        decision, reason = self.webhook()
        self.assertEqual((decision, self.state(run)), ("accepted", "pending"), reason)
        # #2738 review F1: an operator cancels the re-armed turn; the same comment, delivered
        # again (or read by the sweep), re-arms nothing.
        self.set_row(run, "cancelled", 600)
        decision, reason = self.webhook()
        self.assertEqual((decision, self.state(run)), ("declined", "cancelled"), reason)
        self.assertIn("claimed", reason)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.state(run), "cancelled")

    def test_a_lost_delivery_or_a_failed_read_is_picked_up_by_the_sweep(self):
        run = self.ended()
        self.comments = [comment(41)]
        live, self.pr = self.pr, None                 # the webhook's PR read fails
        decision, reason = self.webhook()
        self.assertEqual((decision, self.state(run)), ("declined", "failed"), reason)
        self.pr = live
        self.sweep()
        self.assertEqual(self.state(run), "pending")

    def test_a_pr_comment_with_no_ended_turn_is_data_only(self):
        self.comments = [comment(41)]
        decision, reason = self.webhook()
        self.assertEqual(decision, "declined")
        self.assertIn("the seats read it in their next turn", reason)


class Claims(Base):
    def test_an_unreadable_record_stops_every_re_arm_and_is_never_overwritten(self):
        run = self.ended()
        self.comments = [comment(41)]
        path = self.st.dir / pr_reply.CLAIMS
        path.parent.mkdir(parents=True, exist_ok=True)
        for broken in ("{not json", "[]"):
            with self.subTest(broken=broken):
                path.write_text(broken)
                lines = self.sweep()
                self.assertIn("not acted on", lines[0])
                self.assertEqual((self.state(run), path.read_text()), ("failed", broken))
        self.loop["comment_webhook"] = True
        decision, _ = self.webhook()
        self.assertEqual((decision, self.state(run), path.read_text()),
                         ("declined", "failed", "[]"))

    def test_a_dangling_record_link_is_unreadable_and_kept_on_both_paths(self):
        # #2940 review F7: a link whose target is gone exists; it is never read as "no record".
        run = self.ended()
        self.comments = [comment(41)]
        path = self.st.dir / pr_reply.CLAIMS
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(self.st.dir / "gone.json")
        lines = self.sweep()
        self.assertIn("not acted on", lines[0])
        self.assertEqual((self.state(run), path.is_symlink(), path.exists()),
                         ("failed", True, False))
        self.loop["comment_webhook"] = True
        decision, _ = self.webhook()
        self.assertEqual((decision, self.state(run), path.is_symlink(), path.exists()),
                         ("declined", "failed", True, False))

    def test_a_re_arm_that_raises_before_it_lands_leaves_the_comment_unspent(self):
        run = self.ended()
        self.comments = [comment(41)]
        with mock.patch.object(retry_action, "perform", side_effect=OSError("worker")):
            self.sweep()
        self.assertEqual((self.state(run), self.claims()), ("failed", {}))
        self.sweep()                                   # recovers
        self.assertEqual(self.state(run), "pending")

    def test_a_re_arm_that_raises_after_it_landed_is_committed_and_not_replayed(self):
        run = self.ended()
        self.comments = [comment(41)]
        real = retry_action.perform

        def landed_then_raised(*args, **kwargs):
            real(*args, **kwargs)
            raise OSError("after the commit")
        with mock.patch.object(retry_action, "perform", side_effect=landed_then_raised):
            self.sweep()
        self.assertEqual((self.state(run), self.claims()["41"]["state"]), ("pending", "committed"))
        self.set_row(run, "cancelled", 600)            # as if it never ran: still not replayed
        self.sweep()
        self.assertEqual(self.state(run), "cancelled")

    def test_an_intent_a_crash_left_is_settled_against_the_ledger(self):
        for name, touched, settled in (("re-arm landed", True, "committed"),
                                       ("re-arm never ran", False, None)):
            with self.subTest(name):
                run = self.ended(ago=1200)
                if touched:
                    self.set_row(run, "failed", 600)    # written after the intent
                self.st.kv_set_strict(self.st.dir / pr_reply.CLAIMS, {
                    "41": {"pr": 7, "run": run, "state": "intent", "at": time.time() - 900}})
                # Old enough that this sweep records the update as read (#2955 review): what a
                # slow run did by chance, every time.
                self.comments, self.pr = [], listed(updated_ago=3)
                self.sweep()
                self.assertEqual((self.claims().get("41") or {}).get("state"), settled)
                if not touched:                         # dropped: the comment acts again
                    # A comment is a PR update too, so the next sweep reads the PR again.
                    self.comments, self.pr = [comment(41, ago=0)], listed(updated_ago=0)
                    self.set_row(run, "failed", 600)
                    self.sweep()
                    self.assertEqual(self.state(run), "pending")
                self.clear()

    def test_an_attempt_still_running_keeps_its_intent_whatever_its_age(self):
        # #2940 review F4: while one attempt is between its claim and its record, another sweep
        # or delivery settles nothing and re-arms nothing; the first then commits, once.
        run = self.ended()
        self.comments = [comment(41)]
        real, seen = retry_action.perform, {}

        def delayed(*args, **kwargs):
            if not seen:
                entry = self.claims()["41"]
                self.st.kv_set_strict(self.st.dir / pr_reply.CLAIMS,
                                      {"41": {**entry, "at": entry["at"] - 3600}})   # aged
                seen["sweep"] = self.sweep()
                self.loop["comment_webhook"] = True
                seen["webhook"] = self.webhook()
                seen["state"], seen["claims"] = self.state(run), self.claims()
            return real(*args, **kwargs)
        with mock.patch.object(retry_action, "perform", side_effect=delayed):
            lines = self.sweep()
        self.assertEqual((seen["sweep"], seen["state"], seen["claims"]["41"]["state"]),
                         ([], "failed", "intent"))
        self.assertEqual(seen["webhook"][0], "declined")
        self.assertIn("busy", seen["webhook"][1])
        self.assertIn("re-armed", lines[0])
        self.assertEqual((self.state(run), self.claims()["41"]["state"]), ("pending", "committed"))

    def test_an_intent_is_settled_only_once_its_attempt_is_gone(self):
        run = self.ended()
        self.st.kv_set_strict(self.st.dir / pr_reply.CLAIMS, {
            "41": {"pr": 7, "run": run, "state": "intent", "at": time.time()}})
        self.comments = [comment(41)]
        fd = os.open(self.st.dir / pr_reply.LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)              # its attempt, still running
            self.sweep()
            self.assertEqual((self.state(run), self.claims()["41"]["state"]), ("failed", "intent"))
        finally:
            os.close(fd)                                # it ends without re-arming
        self.sweep()
        self.assertEqual((self.state(run), self.claims()["41"]["state"]), ("pending", "committed"))

if __name__ == "__main__":
    unittest.main()
