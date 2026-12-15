"""#3034: one full watchdog sweep reads each open PR's GitHub readiness data once.

The ready-set notice (``ready.sweep``) and the ``diaktoros/review`` merge check
(``merge_check.refresh``) judge the same open PRs from the same four reads (reviews, the single-PR
read, changed files, CI). Driven through ``watchdog._best_effort_sweeps`` (the enforcing entry
point) against stubbed GitHub readers that count every call, with each feature on, off, or both.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import collections
import contextlib
import pathlib
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import ci, gate, gh, merge_check, protection, ready, state as state_mod  # noqa: E402
from scripts import watchdog  # noqa: E402

OBSERVER = {"route": "r", "deliver": "telegram", "profile": "p"}
KINDS = ("listing", "reviews", "detail", "files", "ci")


def head(number, version=0):
    return f"{number:x}{version:x}".ljust(40, "0")


class Fixture(unittest.TestCase):
    """Three open PRs (#6 stacked on #5), every one approved, green and clean."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.loop = {"id": "w", "repo": "acme/widgets", "base": "main", "cap": 3,
                     "read_token": "rev", "reviewers": ["rev"], "reviewer_seat": "rev",
                     "fixers": ["fix"], "review_only": [], "required_checks": ["tests"],
                     "state_dir": str(pathlib.Path(tmp.name) / "state"), "cooldown_h": 6,
                     "seats": {"reviewer": {"route": "w-review"}, "fixer": {"route": "w-fix"}}}
        self.st = state_mod.state_for(self.loop)
        self.prs = {n: self.open_pr(n, base="b5" if n == 6 else "main") for n in (5, 6, 7)}
        self.approved = {5: True, 6: True, 7: True}
        self.failing: set = set()          # (kind, number): that read fails, once
        self.red: set = set()              # PR numbers whose CI is failing now
        self.dirty: set = set()            # PR numbers GitHub says no longer merge cleanly
        self.calls: collections.Counter = collections.Counter()
        self.by_pr: collections.Counter = collections.Counter()
        self.listings: list = []           # what each listing returns, in turn (default: self.prs)
        self.posted: list = []
        self.notices: list = []
        self.between = lambda: None        # what the ruling reconcile step does

    @staticmethod
    def open_pr(number, base="main", version=0, at="2026-12-10T10:00:00Z"):
        return {"number": number, "title": f"pr {number}", "draft": False,
                "user": {"login": "fix"}, "base": {"ref": base}, "updated_at": at,
                "head": {"sha": head(number, version), "ref": f"b{number}"}}

    def count(self, kind, number):
        self.calls[kind] += 1
        self.by_pr[(kind, number)] += 1
        if (kind, number) in self.failing:
            self.failing.discard((kind, number))
            return True
        return False

    def stubs(self):
        def listing(_loop, *_a, **_k):
            self.calls["listing"] += 1
            if self.listings:
                prs = self.listings.pop(0)
                prs = prs() if callable(prs) else prs
                return (None, "HTTP 502") if prs is None else (prs, "")
            return [dict(p) for p in self.prs.values()], ""

        def reviews(_loop, number, *_a, **_k):
            if self.count("reviews", number):
                return None, "HTTP 502"
            sha = self.current(number)["head"]["sha"]
            return ([{"id": number, "state": "APPROVED", "commit_id": sha,
                      "submitted_at": "2026-01-01T00:00:00Z", "user": {"login": "rev", "id": 7}}]
                    if self.approved.get(number, True) else []), ""

        def fetch(_loop, path, *_a, **_k):
            number = int(path.rstrip("/").rsplit("/", 1)[1])
            if self.count("detail", number):
                return None, "HTTP 502"
            pr = self.current(number)
            clean = number not in self.dirty
            return {"number": number, "state": "open", "draft": False, "mergeable": clean,
                    "mergeable_state": "clean" if clean else "dirty",
                    "head": {"sha": pr["head"]["sha"]},
                    "base": {"ref": pr["base"]["ref"]}}, ""

        def files(_loop, number, *_a, **_k):
            return (None, "HTTP 502") if self.count("files", number) else (
                [{"filename": f"f{number}.py"}], "")

        def ci_read(_loop, sha, *_a, **_k):
            number = int(sha[0], 16)
            if self.count("ci", number):
                return None
            return ci.CIState(failed=["tests"]) if number in self.red else ci.CIState(passed=["tests"])

        def post(_loop, number, sha, state, summary, run_id=None):
            self.posted.append((number, sha, state, summary))
            return None, ""
        return (mock.patch.object(gh, "open_prs_read", side_effect=listing),
                mock.patch.object(gh, "reviews_read", side_effect=reviews),
                mock.patch.object(gh, "fetch", side_effect=fetch),
                mock.patch.object(gh, "pr_files_read", side_effect=files),
                mock.patch.object(ci, "read", side_effect=ci_read),
                mock.patch.object(merge_check, "post", side_effect=post),
                mock.patch.object(protection, "read",
                                  return_value=protection.Protection(sources=[1])),
                mock.patch.object(ready.gate_failures, "open_for", return_value=[]),
                mock.patch.object(gate.shadows, "shadow_state", return_value=("", "", "")),
                mock.patch.object(watchdog.observer, "notify",
                                  side_effect=lambda *a, **k: self.notices.append((a, k))))

    def current(self, number):
        return self.prs[number]

    def loop_with(self, notices: bool, check: bool) -> dict:
        loop = dict(self.loop)
        if notices:
            loop["observer"] = OBSERVER
        if check:
            loop["merge_check"] = "on"
        return loop

    def sweep(self, notices=True, check=True, loop=None):
        """One run of the watchdog's best-effort sweeps; returns this run's call counts."""
        loop = loop or self.loop_with(notices, check)
        c = types.SimpleNamespace(loop=loop, st=self.st, prs=list(self.prs.values()),
                                  watch=self.st.watch())
        self.calls.clear()
        self.by_pr.clear()
        with contextlib.ExitStack() as stack:
            for patch in self.stubs() + (
                    mock.patch.object(watchdog.ci_fix, "sweep"),
                    mock.patch.object(watchdog.stale_approval, "sweep"),
                    mock.patch.object(watchdog.ruled_approval, "sweep"),
                    mock.patch.object(watchdog.main_check, "sweep"),
                    mock.patch.object(watchdog.ruling_reconcile, "sweep",
                                      side_effect=lambda *a, **k: self.between()),
                    mock.patch.object(watchdog.conflict_person, "prune"),
                    mock.patch.object(watchdog.escalate_pending, "prune", return_value=[]),
                    mock.patch.object(watchdog.review_kick, "prune", return_value=[])):
                stack.enter_context(patch)
            watchdog._best_effort_sweeps(c)
        return {kind: self.calls[kind] for kind in KINDS}

    def ready_sets(self):
        return [k["outcome"] for a, k in self.notices if a[2] == "ready_set"]


def counts(listing, each, live=None):
    """Calls per kind: ``live`` (CI and the single-PR read) defaults to ``each``."""
    live = each if live is None else live
    return {"listing": listing, "reviews": each, "files": each, "detail": live, "ci": live}


# Both consumers on: reviews and files read once per PR, CI and the single-PR read once for each
# consumer (never reused: review of #3128, F1).
SHARED = counts(2, 3, 6)


class CallCounts(Fixture):
    """The acceptance check's measurement: every reader's calls in one full sweep."""

    def test_both_consumers_on_read_each_pr_once(self):
        # Before #3034: two listings and every PR's four reads twice (6 each for 3 PRs).
        self.assertEqual(self.sweep(notices=True, check=True), SHARED)
        self.assertEqual(len(self.posted), 3)

    def test_each_consumer_alone_reads_each_pr_once(self):
        self.assertEqual(self.sweep(notices=True, check=False), counts(1, 3))
        self.assertEqual(self.posted, [])
        self.assertEqual(self.sweep(notices=False, check=True), counts(1, 3))
        self.assertEqual(len(self.posted), 3)

    def test_both_off_read_nothing(self):
        self.assertEqual(self.sweep(notices=False, check=False), counts(0, 0))
        muted = {**self.loop_with(True, False), "observer": {**OBSERVER, "events": ["stall"]}}
        self.assertEqual(self.sweep(loop=muted), counts(0, 0))

    def test_a_second_sweep_reads_again(self):
        # Kept for one sweep only: nothing carries the reads to the next one.
        self.sweep()
        self.assertEqual(self.sweep(), SHARED)


class WhatIsReadAgain(Fixture):
    """Only reads that are still the same are reused: the merge check's own listing decides."""

    def relisted(self, *changed):
        """The ready notice's listing as it is; the merge check's with ``changed`` PRs in it."""
        later = {**self.prs, **{p["number"]: p for p in changed}}
        self.listings = [[dict(p) for p in self.prs.values()], [dict(p) for p in later.values()]]
        return later

    def test_a_new_head_is_read_and_judged_at_that_head(self):
        moved = self.open_pr(7, version=1)
        self.between = lambda: self.prs.update({7: moved})      # pushed between the two
        self.relisted(moved)
        self.sweep()
        self.assertEqual([self.by_pr[(kind, 7)] for kind in KINDS[1:]], [2, 2, 2, 2])
        self.assertEqual([self.by_pr[(kind, 5)] for kind in KINDS[1:]], [1, 2, 1, 2])
        self.assertEqual({(n, sha) for n, sha, _s, _t in self.posted},
                         {(5, head(5)), (6, head(6)), (7, head(7, 1))})
        self.assertNotIn(head(7), [sha for _n, sha, _s, _t in self.posted], "no verdict on 7's "
                         "old head from its old reads")

    def test_changed_approvals_are_read_again(self):
        def withdrawn():
            self.approved[5] = False                             # a new review dismissed it
        self.between = withdrawn
        self.relisted(self.open_pr(5, at="2026-12-10T10:09:00Z"))   # a review bumps updated_at
        self.sweep()
        self.assertEqual(self.by_pr[("reviews", 5)], 2)
        self.assertEqual(self.by_pr[("reviews", 7)], 1)
        state = {n: st for n, _sha, st, _t in self.posted}
        self.assertEqual(state[5], merge_check.PENDING)
        self.assertEqual(state[6], merge_check.PENDING, "stacked on #5, which is no longer ready")
        self.assertEqual(state[7], merge_check.SUCCESS)

    def test_an_approval_withdrawn_in_the_listings_own_second_is_read_again(self):
        """Both listings identical: the dismissal shared #5's last ``updated_at`` second."""
        just_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.prs[5] = self.open_pr(5, at=just_now)
        def withdrawn():
            self.approved[5] = False
        self.between = withdrawn
        self.sweep()
        self.assertEqual(self.by_pr[("reviews", 5)], 2, "a stamp not yet settled keeps nothing")
        self.assertEqual(self.by_pr[("reviews", 7)], 1, "settled stamps are still shared")
        state = {n: st for n, _sha, st, _t in self.posted}
        self.assertEqual(state[5], merge_check.PENDING, "never a stale green")
        self.assertEqual(state[6], merge_check.PENDING)

    def test_a_stamp_missing_or_unparseable_keeps_nothing(self):
        for number, stamp in ((5, None), (7, "yesterday")):
            self.prs[number] = {**self.open_pr(number), "updated_at": stamp}
        self.sweep()
        self.assertEqual([self.by_pr[("reviews", n)] for n in (5, 6, 7)], [2, 1, 2])
        self.assertEqual([self.by_pr[("files", n)] for n in (5, 6, 7)], [2, 1, 2])

    def test_a_ruling_reconciled_between_the_two_is_judged_afresh(self):
        link = "https://github.com/acme/widgets/pull/7#issuecomment-991"
        found = {"link": ""}
        self.between = lambda: found.update(link=link)          # the comment found: posted
        with mock.patch.object(ready.gate, "escalated", side_effect=lambda _m, sha: sha == head(7)), \
                mock.patch.object(ready.explain, "_ruled", return_value="ACCEPT"), \
                mock.patch.object(ready.explain, "ruling_link",
                                  side_effect=lambda *a, **k: found["link"]):
            self.assertEqual(self.sweep(), SHARED, "the reads are still shared")
        [summary] = [t for n, _sha, _st, t in self.posted if n == 7]
        self.assertIn(f"{ready.RULING_LINK}{link}", summary)

    def test_ci_gone_red_under_an_unchanged_listing_is_never_posted_green(self):
        # Review of #3128, F1: nothing in the listing changes when a check fails.
        self.between = lambda: self.red.add(7)
        self.sweep()
        state = {n: st for n, _sha, st, _t in self.posted}
        self.assertNotEqual(state[7], merge_check.SUCCESS, "a false green from the notice's CI")
        self.assertEqual(state[5], merge_check.SUCCESS)
        self.assertEqual(self.by_pr[("ci", 7)], 2)

    def test_a_merge_conflict_under_an_unchanged_listing_is_never_posted_green(self):
        # The base moved: mergeability changes in the single-PR read, not in the listing.
        self.between = lambda: self.dirty.add(7)
        self.sweep()
        state = {n: st for n, _sha, st, _t in self.posted}
        self.assertNotEqual(state[7], merge_check.SUCCESS, "a false green from the notice's read")
        self.assertEqual(self.by_pr[("detail", 7)], 2)

    def test_a_partial_read_is_read_again(self):
        self.failing = {("reviews", 6), ("ci", 7)}
        self.sweep()
        self.assertEqual([self.by_pr[(kind, 6)] for kind in KINDS[1:]], [2, 2, 2, 2])
        self.assertEqual([self.by_pr[(kind, 7)] for kind in KINDS[1:]], [1, 2, 1, 2],
                         "its reviews and files answered: only CI and the PR read again")
        self.assertEqual([self.by_pr[(kind, 5)] for kind in KINDS[1:]], [1, 2, 1, 2])
        self.assertEqual({st for _n, _sha, st, _t in self.posted}, {merge_check.SUCCESS},
                         "what failed for the notice answered for the check")

    def test_a_failed_listing_in_either_one_costs_only_that_one(self):
        self.listings = [None]                                   # the notice's listing fails
        self.assertEqual(self.sweep(), counts(2, 3))
        self.assertEqual(len(self.posted), 3)
        self.assertEqual(self.ready_sets(), [])
        self.posted.clear()
        self.st.kv_set(self.st.dir / merge_check.FILE, {})
        self.listings = [[dict(p) for p in self.prs.values()], None]   # now the check's
        self.assertEqual(self.sweep(), counts(2, 3))
        self.assertEqual(self.posted, [], "an unreadable listing writes nothing")

    def test_concurrent_check_updates_are_neither_repeated_nor_lost(self):
        self.sweep()
        self.assertEqual(len(self.posted), 3)
        self.posted.clear()
        self.assertEqual(self.sweep(), SHARED)
        self.assertEqual(self.posted, [], "unchanged: nothing posted again")
        path = self.st.dir / merge_check.FILE

        def gate_marks_while_listing():      # another writer lands as the check lists
            memory = self.st.kv_get(path, {})
            memory["7"] = {**memory["7"], "state": "pending", "digest": "x"}
            memory["9"] = {"head": head(9), "state": "pending", "digest": "y", "at": 1.0}
            self.st.kv_set(path, memory)
            return [dict(p) for p in self.prs.values()]
        self.listings = [[dict(p) for p in self.prs.values()], gate_marks_while_listing]
        self.assertEqual(self.sweep(), SHARED)
        self.assertEqual([n for n, *_ in self.posted], [7], "7's new mark is replaced, not trusted")
        self.assertIn("9", self.st.kv_get(path, {}), "a mark made after the snapshot is kept")


class ReadyNotice(Fixture):
    """The ready-set notice itself is unchanged by the sharing."""

    def test_order_first_run_silence_dedupe_and_change(self):
        self.sweep()
        self.assertEqual(self.ready_sets(), [], "the first set is recorded silently")
        self.sweep()
        self.assertEqual(self.ready_sets(), [], "an unchanged set is no news")
        self.approved[7] = False
        self.sweep()
        self.assertEqual(self.ready_sets(), ["ready to merge, in order: #5, #6"])
        self.approved[7] = True
        self.sweep()
        self.assertEqual(self.ready_sets()[-1], "ready to merge, in order: #5, #7, #6")

    def test_a_failing_notice_still_leaves_the_check_its_reads(self):
        with mock.patch.object(ready, "build", side_effect=RuntimeError("boom")):
            self.assertEqual(self.sweep(), SHARED)
        self.assertEqual(len(self.posted), 3)
        self.posted.clear()
        self.st.kv_set(self.st.dir / merge_check.FILE, {})
        with mock.patch.object(merge_check, "_blocked_counts", side_effect=RuntimeError("boom")):
            self.sweep()
            self.sweep()
        self.assertEqual(self.posted, [])
        self.approved[7] = False
        with mock.patch.object(merge_check, "_blocked_counts", side_effect=RuntimeError("boom")):
            self.sweep()
        self.assertEqual(self.ready_sets(), ["ready to merge, in order: #5, #6"],
                         "a failing check never costs the notice")

    def test_reads_are_never_lent_to_another_loop(self):
        reads = ready.SweepReads(self.loop)
        with contextlib.ExitStack() as stack:
            for patch in self.stubs():
                stack.enter_context(patch)
            prs = list(self.prs.values())
            reads.read(self.loop, prs)
            reads.read({**self.loop, "id": "other"}, prs)
            reads.read({**self.loop, "repo": "acme/other"}, prs)
            reads.read(self.loop, prs)
        self.assertEqual(self.calls["reviews"], 9)


class OnlyParents(Fixture):
    """``collect_kinds(only=...)`` walks the stacked parents once, not once per listed PR."""

    def collect(self, prs, only):
        with contextlib.ExitStack() as stack:
            for patch in self.stubs():
                stack.enter_context(patch)
            self.listings = [prs]
            walk = stack.enter_context(mock.patch.object(ready, "_with_parents",
                                                         wraps=ready._with_parents))
            listed, kinds, error = ready.collect_kinds(self.loop, self.st, only)
        return listed, kinds, error, walk.call_count

    def test_stacked_parents_are_walked_once(self):
        prs = [self.open_pr(1), self.open_pr(2, base="b1"), self.open_pr(3, base="b2"),
               self.open_pr(4), self.open_pr(5)]
        self.prs = {p["number"]: p for p in prs}
        listed, kinds, error, walks = self.collect(prs, {3})
        self.assertEqual((sorted(kinds), error, walks), ([1, 2, 3], "", 1))
        self.assertEqual([p["number"] for p in listed], [1, 2, 3, 4, 5], "the whole listing")
        self.assertEqual(sorted(n for (kind, n) in self.by_pr if kind == "reviews"), [1, 2, 3])

    def test_a_cycle_is_walked_once_and_ends(self):
        prs = [self.open_pr(1, base="b2"), self.open_pr(2, base="b1"), self.open_pr(3)]
        self.prs = {p["number"]: p for p in prs}
        _listed, kinds, _error, walks = self.collect(prs, {1})
        self.assertEqual((sorted(kinds), walks), ([1, 2], 1))


if __name__ == "__main__":
    unittest.main()
