"""#3951: a head the adjudicator accepted no longer waits for its ruling.

The escalation's marker stays ``adjudicating`` once the ruling lands, so a conflict turn at an
accepted, approved head was cancelled at every claim, and ``update_behind`` never merged the base
into one. Both are driven through their entry points here (``Supervisor._claim``,
``base_merge.update``) on a real ledger.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_base_merge as tbm  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import base_merge, config, gate, gh, merge_only, state as state_mod  # noqa: E402
from diaktoros import pr_hold, run_supervisor, watch_conflicts  # noqa: E402
from diaktoros.run_supervisor import CONFLICT_KEY, Supervisor, production_ledger, views  # noqa: E402

RETIRED = "escalated to adjudication at this head"
KEY = f"{CONFLICT_KEY}{'b' * 40}"


def escalate(st, repo, head, *, rounds=2, status="adjudicating", by="operator"):
    marker = {"pr": 7, "head": head, "rounds": rounds, "cap": 3, "reason": "r", "at": "now",
              "status": status, "escalated": {"by": by, "at": "now", "reason": "r"}}
    st.breach.parent.mkdir(parents=True, exist_ok=True)
    state_mod._atomic_write(st.breach, {f"{repo}#7": marker})


def rule(repo, head, verdict="ACCEPT", *, rounds=2, run="r1", at=None):
    at = time.time() if at is None else at
    with closing(sqlite3.connect(production_ledger())) as con, con:
        con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,updated) "
                    "VALUES(?,?,7,?,?,?,'because',?,?)",
                    (run, repo, head, f"breach:{rounds}", verdict, at, at))


def review(review_id, login, state, head=fg.HEAD, repo=fg.REPO):
    return {"id": review_id, "user": {"login": login}, "state": state, "commit_id": head,
            "submitted_at": f"2026-01-01T00:00:{review_id:02d}Z",
            "pull_request_url": f"https://api.github.com/repos/{repo}/pulls/7"}


DISMISSED = review(5, "reviewer", "DISMISSED")
APPROVED = [DISMISSED, review(6, "judge", "APPROVED")]


class Claim(fg.Base):
    """The supervisor's claim of a fixer or reviewer row at an escalated head."""

    def setUp(self):
        super().setUp()
        off = mock.patch.object(merge_only, "lookup", return_value="")
        off.start()
        self.addCleanup(off.stop)
        raw = fg.raw_loop(True)
        raw["seats"]["adjudicator"] = {"login": "judge"}
        raw["tokens"] = {}
        for login in ("fixer", "reviewer", "judge", "reader"):
            token = self.root / f"token-{login}"
            token.write_text(f"not-a-real-token-{login}")
            token.chmod(0o600)
            raw["tokens"][login] = str(token)
        raw["read_token"] = "reader"
        (config.config_dir() / "one.json").write_text(json.dumps(
            {**raw, "adjudicator_approves": True, "state_dir": str(self.root / "state")}))
        self.loop = config.load_id("one")
        self.st = state_mod.state_for(self.loop)
        settings = self.root / "runtime.json"
        settings.write_text("{}")
        settings.chmod(0o600)
        self.sup = Supervisor(production_ledger(), production_config=settings,
                              hermes_home=self.root / "home")
        escalate(self.st, fg.REPO, fg.HEAD)

    def submit(self, key=KEY, seat="fixer"):
        """The sweep's enqueue: a new row, or a cancelled one re-armed."""
        with mock.patch.object(self.sup, "_spawn"):
            return self.sup.submit(f"d:{seat}:{key}", fg.REPO, 7, fg.HEAD, seat, turn_key=key,
                                   require_push_admission=seat == "fixer")

    def claim(self, reviews=APPROVED, key=KEY, seat="fixer"):
        with mock.patch.object(gh, "api", return_value=dict(fg.LIVE)), \
                mock.patch.object(pr_hold, "read", return_value=(None, "")), \
                mock.patch.object(gh, "reviews", return_value=reviews):
            self.sup._claim()
        row = self.sup.get(f"d:{seat}:{key}")
        return row["state"], row["error"]

    def assert_retired(self, reviews=APPROVED, **row):
        self.submit(**row)
        self.assertEqual(self.claim(reviews, **row), ("cancelled", RETIRED))

    def test_a_conflict_turn_at_an_accepted_approved_head_is_claimed(self):
        rule(fg.REPO, fg.HEAD)
        self.submit()
        self.assertEqual(self.claim()[0], "claimed")

    def test_a_turn_cancelled_before_the_ruling_starts_when_a_sweep_rearms_it(self):
        self.assert_retired()
        rule(fg.REPO, fg.HEAD)
        self.assertEqual(self.submit(), "rearmed")          # same head, same base
        self.assertEqual(self.claim()[0], "claimed")

    def test_it_is_retired_with_no_ruling_or_a_reject(self):
        self.assert_retired()
        rule(fg.REPO, fg.HEAD, "REJECT")
        self.assert_retired()

    def test_it_is_retired_when_the_approval_is_gone_or_was_never_posted(self):
        rule(fg.REPO, fg.HEAD)
        for reviews in ([DISMISSED, review(6, "judge", "DISMISSED")],
                        [review(5, "reviewer", "CHANGES_REQUESTED")], []):
            with self.subTest(reviews=reviews):
                self.assert_retired(reviews)

    def test_it_is_retired_when_the_ruling_cannot_be_read(self):
        rule(fg.REPO, fg.HEAD)
        self.submit()
        # The report readers' connection fails; the claim's own (``Supervisor._connect``) works.
        with mock.patch.object(views, "read_only_connect",
                               side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertEqual(self.claim(), ("cancelled", RETIRED))
        self.assertEqual(self.submit(), "rearmed")          # readable again: it starts
        self.assertEqual(self.claim()[0], "claimed")

    def test_it_is_retired_when_the_head_was_escalated_again_after_the_accept(self):
        # The reviewer's own approval stands throughout, so only the escalation can hold it.
        approved = [review(5, "reviewer", "APPROVED")]
        rule(fg.REPO, fg.HEAD)
        for status in ("delivery-pending", "awaiting-adjudication", "adjudicating"):
            with self.subTest(status=status):
                escalate(self.st, fg.REPO, fg.HEAD, rounds=3, status=status)
                self.assert_retired(approved)
        rule(fg.REPO, fg.HEAD, rounds=3, run="r2", at=time.time() + 1)
        self.submit()
        self.assertEqual(self.claim(approved)[0], "claimed")

    def test_it_is_retired_when_the_escalation_has_not_reached_adjudication(self):
        # Same round as the ACCEPT, and approved: only the marker's status can hold it.
        rule(fg.REPO, fg.HEAD)
        for status in ("delivery-pending", "awaiting-adjudication"):
            with self.subTest(status=status):
                escalate(self.st, fg.REPO, fg.HEAD, status=status)
                self.assert_retired()

    def test_it_is_retired_when_a_later_ruling_at_another_head_voids_the_accept(self):
        rule(fg.REPO, fg.HEAD)
        rule(fg.REPO, "c" * 40, run="r2", at=time.time() + 1)
        self.assert_retired([review(5, "reviewer", "APPROVED")])

    def test_it_is_retired_when_a_newer_shadow_dissent_has_no_ruling(self):
        escalate(self.st, fg.REPO, fg.HEAD, by=gate.SHADOW_ESCALATION)
        rule(fg.REPO, fg.HEAD)
        approved = [review(5, "reviewer", "APPROVED")]
        later = time.time() + 5
        with closing(sqlite3.connect(production_ledger())) as con, con:
            con.execute("INSERT INTO shadow_reviews(run_id,repo,pr,head,model,verdict,body,"
                        "authorized,denial,held,created) VALUES('s1',?,7,?,'m','REQUEST_CHANGES',"
                        "'F1',1,'',0,?)", (fg.REPO, fg.HEAD, later))
        self.assert_retired(approved)
        with closing(sqlite3.connect(production_ledger())) as con, con:
            con.execute("DELETE FROM shadow_reviews")
        self.submit()
        self.assertEqual(self.claim(approved)[0], "claimed")

    def test_unreadable_reviews_are_retried_not_retired(self):
        rule(fg.REPO, fg.HEAD)
        self.submit()
        state, error = self.claim(None)
        self.assertEqual(state, "waiting")
        self.assertIn(run_supervisor.CLAIM_READ_FAILED, error)

    def test_an_ordinary_fix_or_review_at_an_accepted_head_is_retired_as_before(self):
        rule(fg.REPO, fg.HEAD)
        self.assert_retired([review(5, "reviewer", "CHANGES_REQUESTED")], key="")
        self.submit(key="")                       # approved: its verdict is superseded as well
        self.assertEqual(self.claim(key="")[0], "cancelled")
        # The adjudicator's approval ends the wait for a conflict turn, so only the turn's kind
        # retires these. (The reviewer's own approval would retire a review as "already reviewed".)
        with mock.patch("diaktoros.review_receipt.generation_for", return_value="g"):
            for seat, key in (("fixer", "bounce:x"), ("reviewer", ""),
                              ("reviewer", "reconsider:1"), ("reviewer", "retarget:1")):
                with self.subTest(seat=seat, key=key):
                    self.assert_retired(APPROVED, key=key, seat=seat)


class Behind(tbm.Base):
    """``update_behind`` at an escalated head, through ``base_merge.update``."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)
        self.loop["seats"]["adjudicator"] = {"login": "adj"}
        self.loop["adjudicator_approves"] = True
        production_ledger().parent.mkdir(parents=True)
        Supervisor(production_ledger())
        self.reviews = [tbm.approval(self.head, state="DISMISSED"),
                        tbm.approval(self.head, review_id=21, login="adj", at="2026-11-10T02:00:00Z")]
        escalate(self.st, tbm.REPO, self.head)

    def test_an_accepted_head_that_is_behind_is_updated(self):
        rule(tbm.REPO, self.head)
        new = self.update()
        self.assertTrue(new)
        self.assertEqual(self.remote_head(), new)
        self.assertEqual(self.carried(new)["review"], 21)

    def test_a_head_still_waiting_for_its_ruling_is_not(self):
        # The reviewer's own approval stands, so only the escalation can hold the head.
        self.reviews = [tbm.approval(self.head)]
        for verdict in (None, "REJECT"):
            with self.subTest(verdict=verdict):
                if verdict:
                    rule(tbm.REPO, self.head, verdict)
                self.assertEqual(base_merge._waits(self.loop, self.st, 7, self.head, self.live,
                                                   self.reviews), "the head is escalated")
                self.assertEqual(self.update(), "")
                self.assertEqual(self.remote_head(), self.head)

    def test_an_approval_dismissed_while_the_merge_is_built_stops_the_push(self):
        rule(tbm.REPO, self.head)
        gone = [self.reviews[0], {**self.reviews[1], "state": "DISMISSED"}]
        real = base_merge.TurnHold.take

        def take(hold, *push):
            real(hold, *push)
            self.reviews = gone                      # after the sweep's read, before the second
        with mock.patch.object(base_merge.TurnHold, "take", take):
            self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)


class Sweep(Behind):
    """The sweep's own queueing at an escalated head (``watch_conflicts._queue_turn``)."""

    def queue(self, reviews):
        self.reviews = reviews
        with mock.patch.object(gh, "reviews", return_value=reviews), \
                mock.patch.object(watch_conflicts.gate, "enqueue_isolated",
                                  return_value="queued") as enqueue:
            said = watch_conflicts._queue_turn(self.loop, self.st, 7, self.head, "c" * 40)
        return said, enqueue

    def test_an_accepted_approved_head_is_queued(self):
        rule(tbm.REPO, self.head)
        said, enqueue = self.queue(self.reviews)
        enqueue.assert_called_once()
        self.assertEqual(said, "")

    def test_an_approval_the_retarget_filter_drops_queues_nothing(self):
        rule(tbm.REPO, self.head)
        stale = [self.reviews[0], {**self.reviews[1], "state": "DISMISSED"}]
        said, enqueue = self.queue(stale)
        enqueue.assert_not_called()
        self.assertIn("ruling was ACCEPT", said)
        self.assertIn("operator's", said)

    def test_a_reject_is_named_and_the_merge_is_the_operators(self):
        rule(tbm.REPO, self.head, "REJECT")
        said, enqueue = self.queue(self.reviews)
        enqueue.assert_not_called()
        self.assertIn("ruling was REJECT", said)
        self.assertNotIn("waits for the ruling", said)

    def test_no_ruling_yet_waits_for_it(self):
        said, enqueue = self.queue(self.reviews)
        enqueue.assert_not_called()
        self.assertIn("waits for the ruling", said)


if __name__ == "__main__":
    unittest.main()
