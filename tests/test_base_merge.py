"""#1785: the host merges the base into a loop PR that fell behind, and a clean merge keeps its
approval (``update_behind``).

Real Git, a local bare remote. The PR branch ``feat`` changes line 1 of ``a.py``; ``main`` then
moves: on ``c.py`` only (the merge touches nothing the PR changed), on line 10 of ``a.py`` (a
clean merge that touches the PR's file), or on line 1 of ``a.py`` (a conflict). Nothing here
reaches the network.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from diaktoros import base_merge, broker, ci, config, gate, gh, observer, ready  # noqa: E402
from diaktoros import ruled_approval, safe_push, watch_conflicts  # noqa: E402
from diaktoros import ci_fix, merge_only, pacing  # noqa: E402
from diaktoros.run_supervisor import production_ledger  # noqa: E402
from diaktoros.run_supervisor import views  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402
from diaktoros.doctor import identity_checks  # noqa: E402

REPO = "acme/widgets"
ENV = {**os.environ, "GIT_AUTHOR_NAME": "F", "GIT_AUTHOR_EMAIL": "f@example.org",
       "GIT_COMMITTER_NAME": "F", "GIT_COMMITTER_EMAIL": "f@example.org"}
LINES = "".join(f"line {n}\n" for n in range(1, 11))
GREEN = ci.CIState(passed=["tests"])


def git(*args):
    return subprocess.check_output(["git", *args], env=ENV, text=True).strip()


def approval(head, review_id=11, state="APPROVED", login="rev", number=7, at="2026-11-10T01:00:00Z"):
    return {"id": review_id, "user": {"login": login, "id": 9}, "state": state, "commit_id": head,
            "submitted_at": at, "pull_request_url": f"https://api.github.com/repos/{REPO}/pulls/{number}"}


class Base(unittest.TestCase):
    MAIN = "disjoint"           # what main changes after the PR branched: disjoint, same-file, conflict

    def setUp(self):
        # #2743: no head in these fixtures is a merge-only one; nothing reads GitHub for it.
        off = mock.patch.object(merge_only, "lookup", return_value="")
        off.start()
        self.addCleanup(off.stop)
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = src = self.root / "src"
        src.mkdir()
        git("init", "-q", "-b", "main", str(src))
        (src / "a.py").write_text(LINES)
        git("-C", str(src), "add", "-A")
        git("-C", str(src), "commit", "-qm", "base")
        git("-C", str(src), "checkout", "-qb", "feat")
        (src / "a.py").write_text(LINES.replace("line 1\n", "line one\n"))
        git("-C", str(src), "commit", "-qam", "the PR")
        self.head = git("-C", str(src), "rev-parse", "HEAD")
        git("-C", str(src), "checkout", "-q", "main")
        if self.MAIN == "disjoint":
            (src / "c.py").write_text("c\n")
        else:
            old, new = ("line 10\n", "line ten\n") if self.MAIN == "same-file" else ("line 1\n", "line 1!\n")
            (src / "a.py").write_text(LINES.replace(old, new))
        git("-C", str(src), "add", "-A")
        git("-C", str(src), "commit", "-qm", "Another (#430)")
        self.tip = git("-C", str(src), "rev-parse", "HEAD")
        self.remote = str(self.root / "remote.git")
        git("init", "-q", "--bare", self.remote)
        git("-C", str(src), "push", "-q", self.remote, "main", "feat")
        token = self.root / "token"
        token.write_text("not-a-real-token")
        self.loop = {"id": "w", "repo": REPO, "base": "main", "read_token": "read", "cap": 3,
                     "fixers": ["fix"], "reviewers": ["rev"], "review_only": ["owner"],
                     "tokens": {"fix": str(token), "read": str(token)},
                     "seats": {"fixer": {"login": "fix"}, "reviewer": {"login": "rev"}},
                     "update_behind": True, "unattended_fixer_push": True, "attribution": False,
                     "state_dir": str(self.root / "state")}
        (self.root / "state").mkdir()
        self.st = state_mod.LoopState(self.loop)
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/does/not/exist"})
        env.start()
        self.addCleanup(env.stop)
        self.live = {"number": 7, "state": "open", "draft": False, "user": {"login": "fix"},
                     "mergeable": True, "mergeable_state": "behind",
                     "base": {"ref": "main", "repo": {"full_name": REPO}},
                     "head": {"sha": self.head, "ref": "feat", "repo": {"full_name": REPO}}}
        self.reviews = [approval(self.head)]
        self.left = []                       # ``ready``'s reasons at the old head besides behind
        self.notices = []

    def api(self, loop, path, method="GET", body=None, login=None):
        if path == "/user":
            return {"login": login, "id": 5}
        if path.endswith("/pulls/7"):
            return self.live
        if "/git/ref/heads/" in path:
            return {"ref": "refs/heads/feat",
                    "object": {"sha": git("--git-dir", self.remote, "rev-parse", "feat")}}
        return {}

    def isolated(self, loop, login, ident, remote):
        return safe_push.__dict__["_isolated_orig"](loop, login, ident, self.remote)

    def update(self):
        kinds = [(ready.GITHUB, ready.BEHIND)] + [(ready.FAILURE, why) for why in self.left]
        with mock.patch.object(gh, "api", side_effect=self.api), \
                mock.patch.object(safe_push, "_isolated", side_effect=self.isolated), \
                mock.patch.object(gh, "reviews", side_effect=lambda *a, **kw: self.reviews and list(self.reviews)), \
                mock.patch.object(watch_conflicts, "base_tip", return_value=self.tip), \
                mock.patch.object(ci, "read", return_value=getattr(self, "ci_state", GREEN)), \
                mock.patch.object(ready, "assess_kinds", return_value=kinds), \
                mock.patch.object(observer, "notify",
                                  side_effect=lambda *a, **kw: self.notices.append((a, kw))):
            return base_merge.update(self.loop, self.st, 7, self.head, self.live)

    def remote_head(self):
        return git("--git-dir", self.remote, "rev-parse", "feat")

    def carried(self, head):
        return base_merge._records(self.loop).get(head)


# `_isolated` takes the remote through a seam; keep the real one reachable for the wrapper.
safe_push.__dict__.setdefault("_isolated_orig", safe_push._isolated)


class Carries(Base):
    def test_a_clean_merge_of_a_ready_approved_head_carries_its_approval(self):
        new = self.update()
        self.assertEqual(new, self.remote_head())
        parents = git("--git-dir", self.remote, "rev-list", "--parents", "-n1", new).split()
        self.assertEqual(parents[1:], [self.head, self.tip])
        self.assertEqual({k: self.carried(new)[k] for k in ("number", "from", "review", "base")},
                         {"number": 7, "from": self.head, "review": 11, "base": self.tip})
        (args, kw), = self.notices
        self.assertEqual((args[2], args[4]), ("updated", new))
        self.assertIn(f"the approval at {self.head[:7]} carries over", kw["outcome"])
        # Every reader sees it: the new head's verdict is the carried approval, so it is reviewed.
        latest = gate.latest_effective_review_at_head(self.reviews, self.loop, new)
        self.assertEqual((latest["id"], latest["commit_id"], latest["carried_from"]), (11, new, self.head))
        self.assertTrue(gate.reviewed_at_head(self.reviews, self.loop, new))
        self.assertIn(f"carried from {self.head[:7]}", base_merge.said(self.loop, latest))
        self.assertEqual(gate.verdicts(self.reviews, self.loop), [])     # no round spent

    def test_update_behind_carries_an_unspent_review_cap_grant(self):
        # #2401, update_behind's side: the host's merge moves a head that holds a grant and has
        # no verdict yet.
        self.reviews = []
        self.st.review_cap_grant(7, self.head, 4)
        new = self.update()
        self.assertTrue(self.st.review_cap_granted(7, new, 4))
        self.assertFalse(self.st.review_cap_granted(7, self.head, 4))

    def test_update_behind_carries_no_grant_an_approval_at_the_head_spent(self):
        # Review of #2543, F1: the approval at the head (this fixture's) is the granted verdict.
        self.st.review_cap_grant(7, self.head, 4)
        before = list(self.reviews)
        new = self.update()
        self.assertFalse(self.st.review_cap_granted(7, new, 4))
        self.assertTrue(self.st.review_cap_granted(7, self.head, 4))
        # F5: with that approval left out of the same pre-push reviews, the same grant carries.
        with mock.patch.object(gh, "reviews",
                               return_value=[r for r in before if r["state"] != "APPROVED"]):
            base_merge.carry_grant(self.loop, self.st, 7, self.head, new)
        self.assertTrue(self.st.review_cap_granted(7, new, 4))

    def test_ready_counts_the_carried_approval_at_the_new_head_and_still_needs_ci(self):
        new = self.update()
        pr = {**self.live, "head": {**self.live["head"], "sha": new}, "mergeable_state": "clean"}
        with mock.patch.object(gh, "api", return_value={}):
            green = ready.assess(self.loop, self.st, pr, self.reviews, GREEN, pr)
            red = ready.assess(self.loop, self.st, pr, self.reviews, ci.CIState(failed=["tests"]), pr)
        self.assertFalse([w for w in green if "approved" in w or "verdict" in w], green)
        self.assertTrue([w for w in red if "required checks not green" in w], red)

    def test_a_chain_of_carries_follows_back_and_a_cycle_ends(self):
        new = self.update()
        newer = "e" * 40
        base_merge._record(self.st, newer, {"number": 7, "from": new, "review": 11, "at": 1})
        latest = gate.latest_effective_review_at_head(self.reviews, self.loop, newer)
        self.assertEqual((latest["commit_id"], latest["carried_from"]), (newer, new))
        a, b = "a" * 40, "b" * 40
        base_merge._record(self.st, a, {"number": 7, "from": b, "review": 11, "at": 2})
        base_merge._record(self.st, b, {"number": 7, "from": a, "review": 11, "at": 3})
        self.assertIsNone(gate.latest_effective_review_at_head(self.reviews, self.loop, a))


class Neutral(Base):
    """#2743 part 2: the host's base merge is no turn: it counts against no seat's pacing, spends
    no CI fix of ``ci_fix_cap`` and no verdict of the cap, approved or not."""

    def runs(self):
        con = views.read_only_connect(production_ledger())
        if con is None:
            return []
        try:
            return con.execute("SELECT seat, turn_key FROM runs WHERE pr=7").fetchall()
        finally:
            con.close()

    def assert_neutral(self):
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertEqual({seat: pacing.turns_today("w", seat) for seat in ("fixer", "reviewer")},
                         {"fixer": 0, "reviewer": 0})
        self.assertEqual((self.runs(), ci_fix.rows(REPO, 7)), ([], []))
        self.assertEqual(gate.verdicts(self.reviews, self.loop), [])

    def test_a_host_merge_of_an_approved_head_spends_no_turn_ci_fix_or_verdict(self):
        self.assert_neutral()

    def test_a_host_merge_of_an_unreviewed_head_spends_none_either(self):
        self.reviews = []
        self.assert_neutral()


class ReadLive(Base):
    def setUp(self):
        super().setUp()
        self.new = self.update()

    def latest(self, reviews):
        return gate.latest_effective_review_at_head(reviews, self.loop, self.new)

    def test_nothing_carries_once_the_old_approval_is_dismissed_or_superseded(self):
        self.assertIsNotNone(self.latest(self.reviews))
        self.assertIsNone(self.latest([approval(self.head, state="DISMISSED")]))
        later = approval(self.head, review_id=12, state="CHANGES_REQUESTED", at="2026-11-10T02:00:00Z")
        self.assertIsNone(self.latest(self.reviews + [later]))
        self.assertFalse(gate.reviewed_at_head(self.reviews + [later], self.loop, self.new))

    def test_only_the_recorded_reviewers_approval_on_this_pr_carries(self):
        self.assertIsNone(self.latest([approval(self.head, review_id=13)]))        # another review
        self.assertIsNone(self.latest([approval(self.head, login="someone")]))     # not a reviewer
        self.assertIsNone(self.latest([approval(self.head, number=8)]))            # another PR

    def test_a_verdict_at_the_new_head_itself_wins_when_newer(self):
        mine = approval(self.new, review_id=14, state="CHANGES_REQUESTED", at="2026-11-10T03:00:00Z")
        self.assertEqual(self.latest(self.reviews + [mine])["id"], 14)


class NoCarry(Base):
    MAIN = "same-file"

    def test_the_base_touching_a_path_the_pr_changed_is_merged_and_reviewed_as_usual(self):
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertIsNone(self.carried(new))
        outcome = self.notices[0][1]["outcome"]
        self.assertIn("review resumes (no approval carried: a.py changed on both sides)", outcome)
        self.assertIsNone(gate.latest_effective_review_at_head(self.reviews, self.loop, new))
        self.assertFalse(gate.reviewed_at_head(self.reviews, self.loop, new))


class NotReady(Base):
    def test_an_unapproved_head_is_merged_but_nothing_carries(self):
        self.reviews = []
        new = self.update()
        self.assertTrue(new)
        self.assertIsNone(self.carried(new))
        self.assertIn("was not approved by the reviewer or on an ACCEPT ruling", self.notices[0][1]["outcome"])

    def test_a_head_held_by_anything_but_behind_carries_nothing(self):
        self.left = ["required checks not green — failed: tests"]
        new = self.update()
        self.assertIsNone(self.carried(new))
        self.assertIn("not ready to merge but for being behind: required checks not green",
                      self.notices[0][1]["outcome"])


class Conflict(Base):
    MAIN = "conflict"

    def test_a_conflict_is_never_pushed_nor_tried_twice_at_the_same_pair(self):
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)
        with mock.patch.object(safe_push, "update_branch") as push:
            self.assertEqual(self.update(), "")
        push.assert_not_called()
        self.assertEqual(self.notices, [])


class Waits(Base):
    def assert_waits(self):
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)

    def test_a_turn_in_flight_waits(self):
        db = self.root / "ledger.sqlite"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE runs (repo TEXT, pr INTEGER, head TEXT, seat TEXT, state TEXT)")
        con.execute("INSERT INTO runs VALUES (?, 7, ?, 'reviewer', 'running')", (REPO, self.head))
        con.commit()
        con.close()
        with mock.patch("diaktoros.run_supervisor.production_ledger", return_value=db):
            self.assertEqual(base_merge.in_flight(self.loop, 7), "a reviewer turn is running")
            self.assertEqual(base_merge.in_flight(self.loop, 8), "")
            self.assert_waits()

    def test_a_turn_queued_while_the_merge_is_built_stops_the_push(self):
        # #2468 review: idle at the sweep's look (``_waits``), a reviewer queued before the push.
        # The push's hold (``TurnHold.take``, its ``before_push``) is taken only where no turn is
        # in flight, so it sees the turn; nothing is pushed or carried, and nothing stays held.
        from diaktoros import run_supervisor
        db = self.root / "runs.sqlite"
        run_supervisor.Supervisor(db)
        now = time.time()
        with sqlite3.connect(db) as con:
            con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, created, "
                        "updated) VALUES ('r', 'd', ?, 7, ?, 'reviewer', 'pending', ?, ?)",
                        (REPO, self.head, now, now))
        con.close()
        with mock.patch("diaktoros.run_supervisor.production_ledger", return_value=db), \
                mock.patch.object(base_merge, "in_flight", return_value=""):
            self.assert_waits()
        self.assertIsNone(self.carried(self.remote_head()))
        with sqlite3.connect(db) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM merge_holds").fetchone()[0], 0)
        con.close()

    def test_a_change_request_at_the_head_or_unread_reviews_wait(self):
        # Whether the fixer owes it or a ruling does at the cap: the head must not move under it.
        self.reviews = [approval(self.head, state="CHANGES_REQUESTED")]
        self.st.breach_set(7, {"head": self.head, "status": "awaiting-adjudication"})
        self.assert_waits()
        self.reviews = None                              # unreadable is not idle
        self.assert_waits()

    def test_a_person_hold_or_pushes_off_waits(self):
        self.st.human_hold_set(7, self.head, "touches human_paths")
        self.assert_waits()
        self.setUp()
        self.loop["unattended_fixer_push"] = False
        self.assert_waits()


class RuledBase(Base):
    """#2364 (seen on #2354): the adjudicator's approval on its ACCEPT ruling (#905) at the head.
    The sweep approves, then dismisses the change request it overruled, both at that head; a merge
    in between stranded the change request, and the new head went for a second ruling."""

    def setUp(self):
        super().setUp()
        self.loop["seats"]["adjudicator"] = {"login": "adj"}
        self.loop["adjudicator_approves"] = True
        self.overruled = approval(self.head, review_id=11, state="CHANGES_REQUESTED")
        self.ruled = approval(self.head, review_id=21, login="adj", at="2026-11-10T02:00:00Z")
        self.reviews = [self.overruled, self.ruled]
        # The ruling came after the change request it overruled (01:00) and before the approval.
        self.ruled_at = datetime(2026, 11, 10, 1, 30, tzinfo=timezone.utc).timestamp()
        self.ruling = {"head": self.head, "verdict": "ACCEPT", "run_id": "r1",
                       "created": self.ruled_at}
        self.ruled_head = self.head
        self.rows, self.error = [{"ruling": "r1", "approve": "posted", "dismiss": "pending"}], ""
        # The record belongs to the head it was written at (#2375 review, F5): any other is blank.
        for name, read in (("ruling_row", lambda *a: self.ruling),
                           ("ruled_approvals", lambda db, repo, pr, head: (
                               self.rows if head == self.ruled_head else [], self.error))):
            patch = mock.patch.object(views, name, side_effect=read)
            patch.start()
            self.addCleanup(patch.stop)

    def settle(self):
        self.rows[0]["dismiss"] = "posted"
        self.reviews = [{**self.overruled, "state": "DISMISSED"}, self.ruled]


class Ruled(RuledBase):
    def test_the_merge_waits_until_the_approval_and_dismissal_are_settled(self):
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews),
                         "the adjudicator's ACCEPT is still being acted on (dismiss: pending)")
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)
        for state in ("posting", "uncertain"):
            self.rows[0]["dismiss"] = state
            self.assertEqual(self.update(), "")
        self.rows, self.error = [], "OperationalError: disk I/O error"   # unreadable is not settled
        self.assertIn("can't be read", ruled_approval.unsettled(self.loop, 7, self.head, self.reviews))
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)

    def test_once_settled_a_clean_merge_carries_the_ruled_approval(self):
        self.settle()
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertEqual(self.carried(new)["review"], 21)
        latest = gate.latest_effective_review_at_head(self.reviews, self.loop, new)
        # The watchdog reads an approved head here, so a spent cap raises no second breach.
        self.assertEqual((latest["id"], latest["carried_from"], gh.review_state(latest)),
                         (21, self.head, "APPROVED"))
        self.assertTrue(gate.reviewed_at_head(self.reviews, self.loop, new))
        self.assertIn("carries over", self.notices[0][1]["outcome"])

    def test_no_record_of_the_newest_ruling_yet_waits(self):
        # Review of #2375, F1: an approval posted by hand, before the sweep has recorded anything,
        # still has its dismissal to come.
        self.rows = []
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews),
                         "the adjudicator's ACCEPT has not been acted on yet")
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)

    def test_an_older_rulings_pending_step_waits_on_nothing(self):
        # F2: a superseded ruling's pending step is never acted on again; only its write on the
        # wire holds the head.
        self.ruling = {"head": self.head, "verdict": "ACCEPT", "run_id": "r2", "created": self.ruled_at}
        self.rows = [{"ruling": "r1", "approve": "posted", "dismiss": "pending"},
                     {"ruling": "r2", "approve": "none", "dismiss": "posted"}]
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews), "")
        self.rows[0]["dismiss"] = "posting"
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews),
                         "the adjudicator's ACCEPT is still being acted on (dismiss: posting)")

    def test_no_record_and_nothing_to_dismiss_waits_on_nothing(self):
        # F6: an approval posted by hand after the reviewer's request was already dismissed: the
        # sweep finds nothing it overruled and writes no record, so no wait could ever end.
        self.rows = []
        self.reviews = [{**self.overruled, "state": "DISMISSED"}, self.ruled]
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews), "")
        new = self.update()
        self.assertEqual(new, self.remote_head())

    def test_a_second_behind_update_follows_the_carried_approval(self):
        # F5: the carried approval was settled at the ruling's head; the merged head has no
        # record of its own, and the next merge must not wait for one.
        self.settle()
        first = self.update()
        (self.src / "d.py").write_text("d\n")
        git("-C", str(self.src), "add", "-A")
        git("-C", str(self.src), "commit", "-qm", "Yet another (#431)")
        git("-C", str(self.src), "push", "-q", self.remote, "main")
        self.tip = git("-C", str(self.src), "rev-parse", "HEAD")
        self.head = first
        self.live["head"]["sha"] = first
        second = self.update()
        self.assertEqual(second, self.remote_head())
        self.assertNotEqual(second, first)
        self.assertEqual(self.latest_id(second), 21)                 # carried along the chain
        self.assertEqual(self.carried(second)["from"], first)

    def test_an_older_rulings_write_on_the_wire_waits_even_with_no_newest_record(self):
        # F7: r1's approval may still land at this head; once the head moves nothing reconciles
        # it, and a late approval there would void the carry. Its pending steps still wait on
        # nothing.
        self.ruling = {"head": self.head, "verdict": "ACCEPT", "run_id": "r2", "created": self.ruled_at}
        self.reviews = [{**self.overruled, "state": "DISMISSED"}, self.ruled]  # nothing to dismiss
        self.rows = [{"ruling": "r1", "approve": "uncertain", "dismiss": "pending"}]
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews),
                         "the adjudicator's ACCEPT is still being acted on (approve: uncertain)")
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)
        self.rows = [{"ruling": "r1", "approve": "pending", "dismiss": "pending"}]
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews), "")

    def test_a_dismissal_on_the_wire_waits_when_the_reviewer_approved_since(self):
        # F8: the reviewer's own approval is now the head's latest verdict, but the dismissal may
        # still land; superseded pending work does not wait.
        self.reviews.append(approval(self.head, review_id=31, at="2026-11-10T03:00:00Z"))
        self.assertEqual(gate.latest_effective_review_at_head(self.reviews, self.loop, self.head)["id"], 31)
        self.rows[0]["dismiss"] = "posting"
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)
        self.rows[0]["dismiss"] = "pending"
        self.ruling = {"head": self.head, "verdict": "REJECT", "run_id": "r2", "created": self.ruled_at}
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews, ruled=False), "")
        self.assertEqual(self.update(), self.remote_head())

    def test_a_superseded_rulings_uncertain_write_is_read_back_and_the_merge_proceeds(self):
        # F9: the newest ruling is a REJECT, so the sweep acts on no ACCEPT here; it must still
        # read r1's uncertain approval back, or the merge's wait on it would never end. r1's
        # pending dismissal is never acted on.
        self.ruling = {"head": self.head, "verdict": "REJECT", "run_id": "r2", "created": self.ruled_at}
        self.rows = [{"ruling": "r1", "head": self.head, "approve": "uncertain", "dismiss": "pending",
                      "overruled": 11, "updated": 0}]
        self.reviews.append(approval(self.head, review_id=31, at="2026-11-10T03:00:00Z"))

        class Ledger:
            def ruled_approval_step(_, repo, number, head, run, step, state, **kw):
                row = next(r for r in self.rows if r["ruling"] == run)
                row[step] = state
                return True

        def sweep():
            with mock.patch.object(ruled_approval, "Supervisor", return_value=Ledger()), \
                    mock.patch.object(gh, "reviews", return_value=list(self.reviews)), \
                    mock.patch.object(config, "loop_pr", return_value=(7, self.head, "fix")), \
                    mock.patch("diaktoros.merge_check.refresh_quietly"):
                return ruled_approval.sweep(self.loop, self.st, [self.live])

        self.assertEqual(self.update(), "")                          # waits on the uncertain write
        self.assertEqual(sweep(), [7])                                # read back: nothing landed
        self.assertEqual((self.rows[0]["approve"], self.rows[0]["dismiss"]), ("denied", "pending"))
        self.assertEqual(sweep(), [])                                 # settled: nothing more
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertNotEqual(new, self.head)
        self.assertEqual(self.rows[0]["dismiss"], "pending")         # superseded: never acted on

    def test_a_denied_approval_leaves_nothing_to_wait_for(self):
        # F10: _act never takes the dismissal once the approval was denied (left for a person),
        # so a wait on it could not end; the reviewer's own approval since lets the merge go.
        # A dismissal _act still takes waits, after a posted approval or one given by hand.
        for approve in ("posted", "none"):
            self.rows = [{"ruling": "r1", "approve": approve, "dismiss": "pending"}]
            self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews),
                             "the adjudicator's ACCEPT is still being acted on (dismiss: pending)")
        self.rows = [{"ruling": "r1", "head": self.head, "approve": "denied", "dismiss": "pending"}]
        self.reviews = [self.overruled, approval(self.head, review_id=31, at="2026-11-10T03:00:00Z")]
        writes = []

        class Ledger:                                    # the sweep's view of the same records
            def ruled_approvals(_, repo, number, head):
                return [dict(row) for row in self.rows] if head == self.ruled_head else []

            def ruled_approval_step(_, *args, **kw):
                writes.append(args)
                return True

        with mock.patch.object(ruled_approval, "Supervisor", return_value=Ledger()), \
                mock.patch.object(gh, "reviews", return_value=list(self.reviews)), \
                mock.patch.object(config, "loop_pr", return_value=(7, self.head, "fix")), \
                mock.patch("diaktoros.merge_check.refresh_quietly"), \
                mock.patch.object(ruled_approval, "_wait_or_deny", return_value=("", "")):
            for _ in range(2):
                self.assertEqual(ruled_approval.sweep(self.loop, self.st, [self.live]), [])
        self.assertEqual(writes, [])                                   # the dismissal: never taken
        self.assertEqual(self.update(), self.remote_head())

    def test_with_adjudicator_approves_off_nothing_waits(self):
        # Nothing acts on the record or reads it back then (the sweep returns at once), so a wait
        # on a pending, uncertain or missing record could never end.
        self.loop["adjudicator_approves"] = False
        for rows in ([], [{"ruling": "r1", "approve": "uncertain", "dismiss": "pending"}]):
            self.rows = rows
            self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews), "")
        self.assertEqual(ruled_approval.sweep(self.loop, self.st, [self.live]), [])
        self.assertEqual(self.update(), self.remote_head())

    def latest_id(self, head):
        latest = gate.latest_effective_review_at_head(self.reviews, self.loop, head)
        return latest and latest["id"]

    def test_a_later_ruling_voids_the_carried_approval(self):
        self.settle()
        new = self.update()
        for ruling in ({"head": self.head, "verdict": "REJECT", "run_id": "r2"},
                       {"head": new, "verdict": "ACCEPT", "run_id": "r3"}):   # at the new head
            self.ruling = {"head": self.head, "verdict": "ACCEPT", "run_id": "r1"}
            self.assertEqual(self.latest_id(new), 21)       # carried, until the newer ruling
            self.ruling = ruling
            self.assertIsNone(self.latest_id(new))

    def test_the_watchdog_judges_the_carried_head_approved_and_raises_no_breach(self):
        # F4: at the cap, a head with no verdict is handed to adjudication again (#2354's second
        # ruling); the carried approval is what the sweep reads instead.
        self.judge(moved=False)

    def test_moved_by_github_the_watchdog_still_judges_the_head_approved(self):
        # #2402: the same, with the approval at the merged head as GitHub reports it.
        self.judge(moved=True)

    def moved(self, new):
        """The reviews as GitHub reports them after a clean base merge (#2402): every approval's
        ``commit_id`` moves to the merged head; a change request (dismissed or not) stays."""
        self.reviews = [{**r, "commit_id": new} if r["state"] == "APPROVED" else r
                        for r in self.reviews]

    def test_an_approval_github_moved_to_the_merged_head_still_counts_there(self):
        # #2402: the ruling stays at the old head and the approval reads at the new one, so
        # ``carried`` (the approval at the old head) and a ruling-at-this-head match both missed
        # it, and the merged head counted no verdict. The carry record links the two.
        self.settle()
        new = self.update()
        self.moved(new)
        self.assertEqual(gate.ruled_approvals(self.reviews, self.loop, new), [self.reviews[1]])
        latest = gate.latest_effective_review_at_head(self.reviews, self.loop, new)
        self.assertEqual((latest["id"], latest["commit_id"], gh.review_state(latest)),
                         (21, new, "APPROVED"))
        self.assertTrue(gate.reviewed_at_head(self.reviews, self.loop, new))
        self.assertEqual(ruled_approval.unsettled(self.loop, 7, new, self.reviews), "")
        # A second merge follows the chain back to the ruled head, the approval moving again.
        second = self.merge_again(new)
        self.assertEqual((self.carried(second)["from"], self.carried(second)["review"]), (new, 21))
        self.moved(second)
        self.assertEqual(self.latest_id(second), 21)

    def merge_again(self, new):
        """The base moves on again and the host merges it into ``new``: the next merged head."""
        (self.src / "d.py").write_text("d\n")
        git("-C", str(self.src), "add", "-A")
        git("-C", str(self.src), "commit", "-qm", "Yet another (#431)")
        git("-C", str(self.src), "push", "-q", self.remote, "main")
        self.tip = git("-C", str(self.src), "rev-parse", "HEAD")
        self.head = new
        self.live["head"]["sha"] = new
        return self.update()

    def test_a_verdict_left_at_the_old_head_after_the_approval_voids_it_where_it_moved(self):
        # #2503 review, F1: a change request submitted at the old head after the approval stays
        # there when GitHub moves the approval. At the old head it would have superseded the
        # approval, so the merged head must not read as approved either.
        self.settle()
        new = self.update()
        late = approval(self.head, review_id=30, state="CHANGES_REQUESTED", at="2026-11-10T03:00:00Z")
        self.reviews.append(late)
        self.moved(new)
        self.assertEqual(gate.ruled_approvals(self.reviews, self.loop, new), [])
        self.assertIsNone(self.latest_id(new))
        self.assertFalse(gate.reviewed_at_head(self.reviews, self.loop, new))
        # The adjudicator's own later change request there, or one whose order can't be told.
        for changed in ({"user": {"login": "adj", "id": 3}}, {"submitted_at": None}):
            self.reviews[-1] = {**late, **changed}
            self.assertIsNone(self.latest_id(new), changed)
        # Only a verdict after the approval: one before it, or a later comment, leaves it.
        for changed in ({"submitted_at": "2026-11-10T01:45:00Z"}, {"state": "COMMENTED"},
                        {"user": {"login": "someone", "id": 4}}):
            self.reviews[-1] = {**late, **changed}
            self.assertEqual(self.latest_id(new), 21, changed)

    def test_a_verdict_left_at_a_head_between_two_merges_voids_the_moved_approval(self):
        # The same at an intermediate link: after the second merge moved the approval on, a
        # request lands at the first merged head (a review that began before the merge).
        self.settle()
        new = self.update()
        self.moved(new)
        second = self.merge_again(new)
        self.assertEqual(self.carried(second)["from"], new)
        self.moved(second)
        self.assertEqual(self.latest_id(second), 21)
        self.reviews.append(approval(new, review_id=30, state="CHANGES_REQUESTED",
                                     at="2026-11-10T03:00:00Z"))
        self.assertEqual(gate.ruled_approvals(self.reviews, self.loop, second), [])
        self.assertFalse(gate.reviewed_at_head(self.reviews, self.loop, second))

    def test_a_moved_approval_counts_only_through_its_own_carry_record_and_ruling(self):
        self.settle()
        ruled_head, new = self.head, self.update()
        self.moved(new)
        # Another adjudicator approval at the merged head: not the one the record carried.
        other = {**self.reviews[1], "id": 22, "submitted_at": "2026-11-10T03:00:00Z"}
        self.assertEqual(gate.ruled_approvals([self.reviews[0], other], self.loop, new), [])
        # The record is another PR's.
        records = base_merge._records(self.loop)
        base_merge._record(self.st, new, {**records[new], "number": 8})
        self.assertIsNone(self.latest_id(new))
        base_merge._record(self.st, new, records[new])
        self.assertEqual(self.latest_id(new), 21)
        # A later ruling at the old head, or the newest ruling at an unrelated head, voids it.
        for ruling in ({"head": ruled_head, "verdict": "REJECT", "run_id": "r2"},
                       {"head": "f" * 40, "verdict": "ACCEPT", "run_id": "r2"}):
            self.ruling = ruling
            self.assertIsNone(self.latest_id(new))
        # No record at all: a merge the host didn't make (a person's) carries nothing.
        self.ruling = {"head": ruled_head, "verdict": "ACCEPT", "run_id": "r1"}
        self.assertEqual(gate.ruled_approvals(self.reviews, self.loop, "9" * 40), [])

    def moved_head(self, saw):
        """#2402 review, F2: the ruled head moved, the reviewer has no verdict at the new one, and
        an ACCEPT there overrules the reviewer's request still standing at the old head. Until
        the sweep approves, nothing names that request at this head."""
        self.reviews = [approval("e" * 40, review_id=11, state="CHANGES_REQUESTED")]
        self.rows = []                                # the sweep has not acted yet
        self.ruling["created"] = self.ruled_at = time.time() - 60      # ruled a minute ago
        patch = mock.patch.object(views, "ruling_saw", return_value=saw)
        patch.start()
        self.addCleanup(patch.stop)

    def test_at_a_moved_head_the_merge_waits_for_the_approval_the_accept_owes(self):
        # A behind merge now would strand the request again: update_behind waits.
        self.moved_head(frozenset({11}))
        with mock.patch.object(ci, "read", return_value=GREEN):
            self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews,
                                                      ruled=False),
                             "the adjudicator's ACCEPT has not been acted on yet")
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)

    def test_at_a_moved_head_red_ci_lets_the_merge_go_and_the_next_ruling_clears_it(self):
        # Review of #2544, F6: the owed approval waits for green CI, and the merge may be what
        # turns it green, so a wait on red could never end. Running CI still waits.
        self.moved_head(frozenset({11}))
        for state, waits in ((ci.CIState(pending=["tests"]), True),
                             (ci.CIState(failed=["tests"]), False),
                             (ci.CIState(cancelled=["tests"]), False)):
            with self.subTest(ci=state), mock.patch.object(ci, "read", return_value=state):
                self.assertEqual(bool(ruled_approval.unsettled(self.loop, 7, self.head,
                                                               self.reviews, ruled=False)), waits)
        self.ci_state = ci.CIState(failed=["tests"])
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertNotEqual(new, self.head)
        # Not stranded: the merged head has no verdict, so it goes for a ruling again, and an
        # ACCEPT there that saw the old request overrules it.
        found = ruled_approval.overruled(self.reviews, self.loop, new, self.ruled_at,
                                         frozenset({11}))
        self.assertEqual(found["id"], 11)

    def test_at_a_moved_head_ci_that_never_reports_or_finishes_holds_it_only_so_long(self):
        # Review of #2544, round 4, F6: a required check that never reports (missing) or never
        # finishes (pending) would hold the merge for good, since the approval waits for it too.
        # The wait ends CI_WAIT_MAX_S after the ruling; a failing optional check ends nothing.
        from diaktoros import run_supervisor
        self.moved_head(frozenset({11}))
        self.loop["required_checks"] = ["tests"]
        for label, state in (("missing", ci.CIState(passed=["lint"])),
                             ("pending", ci.CIState(pending=["tests"])),
                             ("optional red", ci.CIState(pending=["tests"], failed=["lint"]))):
            with self.subTest(label), mock.patch.object(ci, "read", return_value=state):
                self.ruling["created"] = time.time() - 60
                self.assertTrue(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews,
                                                         ruled=False))
                self.ruling["created"] = time.time() - run_supervisor.CI_WAIT_MAX_S - 1
                self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews,
                                                          ruled=False), "")
        # Through update_behind: held while young, merged once the bound has passed.
        self.ci_state = ci.CIState(passed=["lint"])                   # "tests" never reported
        self.ruling["created"] = time.time() - 60
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)
        self.ruling["created"] = time.time() - run_supervisor.CI_WAIT_MAX_S - 1
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertNotEqual(new, self.head)

    def test_at_a_moved_head_an_older_rulings_record_changes_nothing_about_the_wait(self):
        # Review of #2544, round 5, F6: an earlier ruling at this head left a settled (denied)
        # record; the newest ACCEPT has none yet. Its wait is the same bounded one: it holds on
        # fresh green CI, and red CI or the bound ends it.
        from diaktoros import run_supervisor
        self.moved_head(frozenset({11}))
        self.rows = [{"ruling": "r1", "approve": "denied", "dismiss": "pending"}]
        self.ruling = {**self.ruling, "run_id": "r2"}
        for label, state, age, waits in (
                ("green, fresh", GREEN, 60, True),
                ("red", ci.CIState(failed=["tests"]), 60, False),
                ("pending, past the bound", ci.CIState(pending=["tests"]),
                 run_supervisor.CI_WAIT_MAX_S + 1, False)):
            with self.subTest(label), mock.patch.object(ci, "read", return_value=state):
                self.ruling["created"] = time.time() - age
                self.assertEqual(bool(ruled_approval.unsettled(self.loop, 7, self.head,
                                                               self.reviews, ruled=False)), waits)
        self.ci_state = ci.CIState(failed=["tests"])
        self.ruling["created"] = time.time() - 60
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertNotEqual(new, self.head)

    def test_at_a_moved_head_with_nothing_it_can_overrule_the_wait_ends(self):
        # No launch record, or a request the ruling never saw: the sweep will act on nothing, so
        # nothing may wait for it.
        for saw in (None, frozenset({99})):
            with self.subTest(saw=saw):
                self.moved_head(saw)
                self.assertEqual(ruled_approval.unsettled(self.loop, 7, self.head, self.reviews,
                                                          ruled=False), "")
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertNotEqual(new, self.head)

    def test_a_dismissal_posted_on_red_ci_lets_the_base_merge_go(self):
        # #2402 (1): the sweep dismisses the overruled request without waiting for green
        # (test_ruled_approval_sweep), so the merge that may turn the head green isn't held. A
        # red head is not ready but for being behind: nothing carries, and the merged head is
        # reviewed as usual.
        self.assertEqual(self.update(), "")                 # the dismissal still pending: waits
        self.settle()
        self.left = ["required checks not green: tests"]
        new = self.update()
        self.assertEqual(new, self.remote_head())
        self.assertIsNone(self.carried(new))
        self.assertIn("review resumes", self.notices[-1][1]["outcome"])

    def judge(self, moved: bool):
        import watchdog
        self.loop["cap"] = 1
        self.loop["adjudicator"] = {"route": "adj"}    # a spent cap is handed off
        self.settle()
        new = self.update()
        if moved:
            self.moved(new)
        # The verdict that spent the cap, at the head before the one ruled on.
        self.reviews.insert(0, approval("e" * 40, review_id=5, state="CHANGES_REQUESTED",
                                        at="2026-11-09T01:00:00Z"))
        c = types.SimpleNamespace(loop=self.loop, st=self.st, alerts=[], pr_failures=[],
                                  unjudged=set(), conflicts=[], conflict_live={}, unknown=[],
                                  breach={}, current_heads={"7": {"observed_at": 1.0}},
                                  marker_grace=60, grace={"fixer": 60, "reviewer": 60},
                                  now=time.time(), due=lambda key: True)
        live = {**self.live, "mergeable_state": "clean", "head": {**self.live["head"], "sha": new}}
        with mock.patch.object(watchdog, "_held", return_value=False), \
                mock.patch.object(gh, "pr", return_value=live), \
                mock.patch.object(gh, "reviews", return_value=list(self.reviews)), \
                mock.patch.object(watchdog, "_approved") as approved, \
                mock.patch.object(gate, "breach", return_value="new") as breach:
            watchdog._judge_pr(c, {"title": "t"}, 7, new, "fix")
        breach.assert_not_called()
        approved.assert_called_once()
        self.assertEqual(c.alerts, [])


class Routing(Base):
    def test_only_a_loop_pr_that_is_behind_is_the_hosts_with_the_setting_on(self):
        behind, dirty = dict(self.live), {**self.live, "mergeable_state": "dirty"}
        self.assertEqual(watch_conflicts.mergeability(self.loop, behind, self.head, "fix"), "conflict")
        self.assertEqual(watch_conflicts.mergeability({**self.loop, "update_behind": False},
                                                      behind, self.head, "fix"), "")
        self.assertEqual(watch_conflicts.mergeability(self.loop, behind, self.head, "owner"), "")
        conflicts = [(7, self.head, "", "fix"), (8, "f" * 40, "", "fix"), (9, "9" * 40, "", "owner")]
        live = {7: behind, 8: dirty, 9: behind}
        with mock.patch.object(base_merge, "update") as update:
            rest = base_merge.act(self.loop, self.st, conflicts, live)
        self.assertEqual([c[0] for c in rest], [8, 9])
        self.assertEqual(update.call_args[0][2:4], (7, self.head))

    def test_the_branch_update_refuses_off_and_a_review_only_author(self):
        with self.assertRaisesRegex(broker.BrokerDenied, "behind updates disabled"):
            safe_push.update_branch({**self.loop, "update_behind": False}, repo=REPO, number=7,
                                    head=self.head, branch="feat", behind=True)
        self.live["user"] = {"login": "owner"}
        with mock.patch.object(gh, "api", side_effect=self.api), \
                mock.patch.object(safe_push, "_isolated", side_effect=self.isolated), \
                self.assertRaisesRegex(broker.BrokerDenied, "not a loop author"):
            safe_push.update_branch(self.loop, repo=REPO, number=7, head=self.head, branch="feat",
                                    behind=True)
        self.assertEqual(self.update(), "")             # the sweep logs it and pushes nothing
        self.assertEqual(self.remote_head(), self.head)


class Identity(Base):
    def test_a_merged_tree_that_is_not_base_plus_the_pr_diff_is_refused(self):
        with safe_push._isolated(self.loop, "read", {"name": "x", "email": "x@x"}, self.remote) as (g, url):
            tip = safe_push._fetch_pair(g, url, "feat", self.head, "main")
            merged = safe_push._dry(g, self.head, tip)
            self.assertEqual(safe_push.tree_identity(g, self.head, tip, merged), "")
            base_tree = git("--git-dir", self.remote, "rev-parse", "main^{tree}")
            self.assertEqual(safe_push.tree_identity(g, self.head, tip, {**merged, "tree": base_tree}),
                             "the merged tree is not the base plus the PR's diff")


class Setting(unittest.TestCase):
    RAW = {"repo": REPO, "fixers": ["fix"], "reviewers": ["rev"], "read_token": "reader",
           "tokens": {}, "seats": {"reviewer": {"profile": "r", "login": "rev", "route": "w-r"},
                                   "fixer": {"profile": "f", "login": "fix", "route": "w-f"}}}

    def test_off_by_default_strict_bool_and_on_the_form(self):
        self.assertIs(config.normalize(dict(self.RAW))["update_behind"], False)
        with self.assertRaises(config.ConfigError):
            config.normalize({**self.RAW, "update_behind": "yes"})
        got = settings_form.apply_settings(dict(self.RAW), {"update_behind": True})
        self.assertIs(got["update_behind"], True)
        text = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text()
        self.assertIn("  update_behind:", text)


class Doctor(Base):
    def check(self, push=True, strict=(True, ""), offline=False, **loop):
        with mock.patch.object(gh, "api", return_value={"permissions": {"push": push}}), \
                mock.patch("diaktoros.doctor.base_requires_up_to_date", return_value=strict):
            return identity_checks.check_update_behind({**self.loop, **loop}, offline)

    def test_each_state(self):
        from diaktoros import doctor
        self.assertIsNone(self.check(update_behind=False))
        self.assertEqual(self.check().status, doctor.VERIFIED)
        self.assertEqual(self.check(unattended_fixer_push=False).status, doctor.MISMATCH)
        self.assertEqual(self.check(push=False).status, doctor.MISMATCH)
        self.assertEqual(self.check(strict=(False, "")).status, doctor.UNKNOWN)
        self.assertEqual(self.check(offline=True).status, doctor.UNKNOWN)

    def test_an_unreadable_rule_says_it_cannot_confirm_not_that_nothing_merges_1167(self):
        # Reading classic protection needs admin: a 403 is normal on a base that does require
        # up-to-date branches, so the host may well merge. Only "can't confirm" is true.
        from diaktoros import doctor
        got = self.check(strict=(None, "classic branch protection: HTTP 403"))
        self.assertEqual(got.status, doctor.UNKNOWN)
        self.assertIn("can't be confirmed", got.detail)
        self.assertIn("HTTP 403", got.detail)
        for never in ("never reports", "merges nothing"):
            self.assertNotIn(never, got.detail)
        self.assertIn("merges nothing", self.check(strict=(False, "")).detail)


if __name__ == "__main__":
    unittest.main()
