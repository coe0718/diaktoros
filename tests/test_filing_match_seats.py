"""#2809 review: the shared rule between a ruling and its own shadow review, and the number a
dropped copy keeps.

F1: a ruling's follow-up and the shadow review it ruled over were matched at one head on the
place alone, so #2775/#2776 (two findings at one place) lost the second in both directions. They
now use the same rule as against any filed issue (``filing_match.same_finding``). F2: a copy
dropped as a ``duplicate`` of a filed issue now keeps that issue's number, on the drop and on the
claim that finds it taken; a copy dropped only on a possibly filed one keeps none.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_filing_match as fm  # noqa: E402
import test_ruling_shadow_dedup as dedup  # noqa: E402
import test_shadow_ruled_fallback as fallback  # noqa: E402
from diaktoros import filing_match, shadow_issues  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

REPO, HEAD = dedup.REPO, dedup.HEAD


class OneHead(unittest.TestCase):
    """A ruling over a shadow review, and that shadow review, asking at one PR and head."""
    setUp = dedup.FilePending.setUp
    recorded, file, state = dedup.FilePending.recorded, dedup.FilePending.file, dedup.FilePending.state
    ruled_over_shadow = dedup.FilePending.ruled_over_shadow
    shadow_sweep = fallback.RuledFallback.shadow_sweep
    shadow_state = fallback.RuledFallback.shadow_state

    def titled(self, run, shadow_title, ruling_title):
        with ledger.connect(self.db) as con:
            for rid, title in (("s1", shadow_title), (run, ruling_title)):
                con.execute("UPDATE shadow_issues SET title=?, title_key=? WHERE run_id=?",
                            (title, filing_match.key(title), rid))

    def shadow_posted(self, title, cite, issue):
        """The shadow's own request, filed: its ``filed_issues`` row, as the real filing leaves."""
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,depth,"
                        "state,issue_number,created,updated,place) VALUES('s1',1,?,7,?,?,?,1,"
                        "'posted',?,1,1,?)", (REPO, HEAD, title, filing_match.key(title), issue,
                                              filing_match.place(fm.body(cite))))

    def ruling_after_shadow(self, pair):
        title, cite, again, again_cite, _ = fm.PAIRS[pair]
        run = self.ruled_over_shadow(fm.body(again_cite), fm.body(cite), shadow_state="posted")
        self.titled(run, title, again)
        self.shadow_posted(title, cite, pair[0])
        return run

    def test_a_different_finding_at_the_shadows_place_is_filed_with_the_link(self):
        for pair in sorted(fm.DIFFERENT):
            with self.subTest(pair):
                self.setUp()
                run = self.ruling_after_shadow(pair)
                filed, posts = self.file()
                self.assertEqual((len(filed), self.state(run)), (1, "posted"))
                self.assertIn(f"May be the same finding as #{pair[0]}", posts[0][1]["body"])

    def test_the_same_finding_is_still_dropped_and_names_the_shadows(self):
        run = self.ruling_after_shadow((2731, 2733))
        self.assertEqual(self.file(), ([], []))
        self.assertEqual(self.state(run), "duplicate")
        with ledger.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT issue_number FROM shadow_issues WHERE run_id=?",
                                         (run,)).fetchone()[0], 2731)

    def test_the_other_way_round_the_shadows_different_finding_is_filed(self):
        # The ruling's fallback is filed while the loop files no shadow's; turned back on, the
        # shadow's own request at that place is another finding (#2603's ruled_copy).
        for pair in sorted(fm.DIFFERENT) + [(2731, 2733)]:
            title, cite, again, again_cite, outcome = fm.PAIRS[pair]
            with self.subTest(pair):
                self.setUp()
                run = self.ruled_over_shadow(fm.body(again_cite), fm.body(cite))
                self.titled(run, title, again)
                self.loop["shadow"] = {"profile": "p"}                 # shadow filing off
                self.assertEqual(len(self.file()[1]), 1)
                if outcome == "duplicate":
                    self.assertEqual(self.shadow_sweep(), [])
                    self.assertEqual(self.shadow_state(), "duplicate")
                    continue
                self.assertEqual(self.shadow_sweep(), [title])
                self.assertEqual(self.shadow_state(), "posted")


    def test_a_shadow_copy_is_never_matched_in_place_of_the_issue_it_copies(self):
        # Review of #2812, F3: likeness is not transitive. B was rightly dropped as A's copy;
        # C is like B, not like A, so it is another finding and is filed. D is like A: dropped,
        # keeping A's number (F2).
        a, b, c, d = "abcdefghij", "abcde12345", "12345zzzzz", "abcdefghij again"
        cite = "diaktoros/history.py:48"
        ratios = [filing_match.ratio(x, y) for x, y in ((a, b), (b, c), (a, c))]
        self.assertEqual([r >= filing_match.SAME_PLACE for r in ratios], [True, True, False])
        for title, filed in ((c, True), (d, False)):
            with self.subTest(title):
                self.setUp()
                run = self.ruled_over_shadow(fm.body(cite), fm.body(cite), shadow_state="duplicate")
                self.titled(run, b, title)
                dedup.copied(self.db, title=a, body=fm.body(cite))         # A, filed as #41
                with ledger.connect(self.db) as con:
                    con.execute("UPDATE shadow_issues SET issue_number=41 WHERE run_id='s1'")
                found, posts = self.file()
                self.assertEqual(len(posts), int(filed))
                with ledger.connect(self.db) as con:
                    got = con.execute("SELECT state, issue_number FROM shadow_issues WHERE "
                                      "run_id=?", (run,)).fetchone()
                self.assertEqual(tuple(got), ("posted", found[0]) if filed else ("duplicate", 41))

class KeptNumber(unittest.TestCase):
    """A ruling's second copy of #2731, at a second head, dropped as #2733 was (Vex's probe)."""
    setUp = fm.Ruling.setUp
    recorded, file, state, ask = fm.Ruling.recorded, fm.Ruling.file, fm.Ruling.state, fm.Ruling.ask

    def number(self, run):
        with ledger.connect(self.db) as con:
            return con.execute("SELECT issue_number FROM shadow_issues WHERE run_id=?",
                               (run,)).fetchone()[0]

    def twice(self, uncertain=False, claimed=False):
        title, cite, again, again_cite, _ = fm.PAIRS[(2731, 2733)]
        first = self.ask(title, cite, fm.rulings.HEAD)
        (issue,), _ = self.file()
        if uncertain:
            with ledger.connect(self.db) as con:
                con.execute("UPDATE filed_issues SET state='uncertain' WHERE run_id=?", (first,))
        later = self.ask(again, again_cite, fm.LATER)
        # ``claimed``: the sweep read the PR before the first was filed, so the claim finds it.
        with mock.patch.object(shadow_issues, "_filed", return_value=None) if claimed \
                else contextlib.nullcontext():
            self.assertEqual(self.file(), ([], []))
        self.assertEqual(self.state(later), "duplicate")
        return issue, later

    def test_dropped_it_keeps_the_first_ones_number(self):
        issue, later = self.twice()
        self.assertEqual(self.number(later), issue)

    def test_dropped_at_its_claim_it_keeps_the_first_ones_number(self):
        issue, later = self.twice(claimed=True)
        self.assertEqual(self.number(later), issue)

    def test_dropped_on_one_that_may_have_been_filed_it_keeps_none(self):
        for claimed in (False, True):
            with self.subTest(claimed=claimed):
                self.setUp()
                _, later = self.twice(uncertain=True, claimed=claimed)
                self.assertIsNone(self.number(later))



class InFlight(fm.reviewer.Base):
    """Review of #2812, F4: a shadow's POST still under way never refuses the reviewer's own
    finding under another title, since it may yet be refused; the reviewer never waits on it."""

    def claimed(self, title, cite):
        """A shadow's claim, its POST under way: its ``filed_issues`` row, ``recorded``."""
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES('s1','ds',?,7,?,'shadow','succeeded',0,'',1,1)",
                        (fm.reviewer.REPO, fm.reviewer.HEAD))
            con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,depth,"
                        "state,created,updated,place) VALUES('s1',1,?,7,?,?,?,1,'recorded',1,1,?)",
                        (fm.reviewer.REPO, fm.reviewer.HEAD, title, filing_match.key(title),
                         filing_match.place(fm.body(cite))))

    def test_the_reviewers_finding_is_filed_and_stands_whatever_the_shadows_outcome(self):
        title, cite, again, again_cite, _ = fm.PAIRS[(2731, 2733)]
        for outcome in ("refused", "never settles"):
            with self.subTest(outcome):
                self.setUp()
                sup, run_id = self.run_row()
                self.claimed(title, cite)
                answer = self.send(self.broker(run_id), title=again, body=fm.body(again_cite),
                                   labels=["bug"])
                self.assertTrue(answer["ok"], answer)
                if outcome == "refused":
                    sup.release_shadow_filing("s1", 1)
                self.assertEqual([post[0]["title"] for post in self.posts], [again])
                with ledger.connect(self.db) as con:
                    self.assertEqual(con.execute("SELECT issue_number FROM filed_issues WHERE "
                                                 "run_id=?", (run_id,)).fetchone()[0], 301)

    def test_one_under_its_own_title_still_holds_it_as_before(self):
        title, cite, _, _, _ = fm.PAIRS[(2731, 2733)]
        _, run_id = self.run_row()
        self.claimed(title, cite)
        answer = self.send(self.broker(run_id), title=title, body=fm.body(cite), labels=["bug"])
        self.assertFalse(answer["ok"])
        self.assertEqual(self.posts, [])

if __name__ == "__main__":
    unittest.main()
