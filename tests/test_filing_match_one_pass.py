"""Review of #2812, F5: the band edges against the PR history, and one pass's own filings.

Of the 59 same-place pairs filed from one PR in this repository's history, every pair one pass
filed (one seat at one head, seconds apart) was two findings, five of them at titles 0.5 alike or
more: #945/#946, #2648/#2649, #2221/#2222, #1408/#1409. So a run's own filings are held to the
title alone, as before #2809; the place rule is for a finding filed again by another pass. Each
case runs through its seat's real path: the reviewer's broker, a shadow's sweep, a ruling's.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_filing_match as fm  # noqa: E402
from diaktoros import filing_match  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

ONE_PASS = [   # filed by one pass, seconds apart: two findings each (titles as filed)
    ("triage --token strips the login but the --admin-token pre-check does not",
     "diaktoros/cli/settings.py:1582",
     'triage --token accepts an empty login and writes a tokens[""] entry',
     "diaktoros/cli/settings.py:1581-1597"),
    ("Qualify the site secret-scope claim for older Hermes", "docs/site/index.html:1086",
     "Qualify the site rate-limit wait claim", "docs/site/index.html:1086"),
    ("history: a UNC path (\\\\server\\share\\x.json) still names the layout",
     "diaktoros/history.py:52-54", "history: a doubled slash before the drive "
     "(//C:/Users/agent/x.json) still names the layout", "diaktoros/history.py:52-54"),
]


def second(db, run, title, cite):
    """A second request of one shadow or adjudicator run, beside its first (seq 1)."""
    now = time.time()
    with ledger.connect(db) as con:
        con.execute("UPDATE shadow_issues SET body=? WHERE run_id=? AND seq=1",
                    (fm.body(cite), run))
        row = con.execute("SELECT repo, pr, head FROM shadow_issues WHERE run_id=?", (run,)).fetchone()
        con.execute("INSERT INTO shadow_issues(run_id,seq,repo,pr,head,title,title_key,body,labels,"
                    "state,created,updated) VALUES(?,2,?,?,?,?,?,?,?,'recorded',?,?)",
                    (run, *row, title, filing_match.key(title), fm.body(cite),
                     json.dumps(["bug"]), now, now))


class Matcher(unittest.TestCase):
    def test_the_pairs_are_at_one_place_and_alike_enough_to_drop_from_another_pass(self):
        for title, cite, again, again_cite in ONE_PASS:
            with self.subTest(again):
                self.assertGreaterEqual(filing_match.ratio(title, again), filing_match.SAME_PLACE)
                keep = filing_match.duplicate_of(again, fm.body(again_cite), "mine")
                self.assertTrue(keep(filing_match.key(title), cite, "another"))
                self.assertFalse(keep(filing_match.key(title), cite, "mine"))
                self.assertTrue(keep(filing_match.key(again), cite, "mine"))   # a title: as before


class Reviewer(fm.reviewer.Base):
    def file(self, server, title, cite):
        return self.send(server, title=title, body=fm.body(cite), labels=["bug"])

    def filed_before(self, title, cite, issue=290):
        """The reviewer's issue from an earlier pass, at an earlier head."""
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,depth,"
                        "state,issue_number,created,updated,place) VALUES('r0',1,?,7,?,?,?,1,"
                        "'posted',?,1,1,?)", (fm.reviewer.REPO, fm.LATER, title,
                                               filing_match.key(title), issue,
                                               filing_match.place(fm.body(cite))))

    def test_one_found_by_an_earlier_pass_is_refused_and_names_it(self):
        title, cite, again, again_cite, _ = fm.PAIRS[(2731, 2733)]
        _, run_id = self.run_row()
        self.filed_before(title, cite)
        answer = self.file(self.broker(run_id), again, again_cite)
        self.assertFalse(answer["ok"])
        self.assertIn("already filed from this PR as #290", answer["error"])
        self.assertEqual(self.posts, [])

    def test_in_the_band_of_an_earlier_passs_it_is_filed_with_the_link(self):
        title, cite, again, again_cite, _ = fm.PAIRS[(2730, 2732)]
        _, run_id = self.run_row()
        self.filed_before(title, cite)
        self.assertTrue(self.file(self.broker(run_id), again, again_cite)["ok"])
        self.assertIn("May be the same finding as #290", self.posts[0][0]["body"])

    def test_one_pass_files_both_of_its_findings_at_one_place_unlinked(self):
        for title, cite, again, again_cite in ONE_PASS + [fm.PAIRS[(2731, 2733)][:4]]:
            with self.subTest(again):
                self.setUp()
                _, run_id = self.run_row()
                server = self.broker(run_id)
                self.assertTrue(self.file(server, title, cite)["ok"])
                self.assertTrue(self.file(server, again, again_cite)["ok"])
                self.assertEqual(len(self.posts), 2)
                self.assertNotIn("May be the same finding", self.posts[1][0]["body"])
                self.assertFalse(self.file(server, title, cite)["ok"])   # its own title: refused


    def test_a_title_alike_past_similar_is_refused_wherever_it_points(self):
        # Review of #2812, F7: the reviewer once refused only an exact title; now one at least
        # SIMILAR alike, at another place or none, is refused too, from an earlier pass or its own.
        title, again = "Lock leaks on retry when the claim is refused", \
            "Lock leaks on a retry when its claim is refused"
        self.assertGreaterEqual(filing_match.ratio(title, again), filing_match.SIMILAR)
        self.assertNotEqual(filing_match.key(title), filing_match.key(again))
        for earlier in ("pass", "run"):
            for cite in ("c/d.py:90", None):                  # never the first one's a/b.py:3
                with self.subTest(earlier=earlier, cite=cite):
                    self.setUp()
                    _, run_id = self.run_row()
                    server = self.broker(run_id)
                    if earlier == "pass":
                        self.filed_before(title, "a/b.py:3")
                    else:
                        self.assertTrue(self.file(server, title, "a/b.py:3")["ok"])
                    body = fm.body(cite) if cite else "No place cited."
                    answer = self.send(server, title=again, body=body, labels=["bug"])
                    self.assertFalse(answer["ok"])
                    self.assertIn("as #290" if earlier == "pass" else "as #301", answer["error"])
                    self.assertEqual(len(self.posts), 0 if earlier == "pass" else 1)


class Shadow(unittest.TestCase):
    setUp, recorded, file = fm.Shadow.setUp, fm.Shadow.recorded, fm.Shadow.file

    def test_one_run_files_both_of_its_findings_at_one_place_unlinked(self):
        for title, _cite, again, again_cite in ONE_PASS:
            with self.subTest(again):
                self.setUp()
                second(self.db, self.recorded(title), again, again_cite)
                filed, posts = self.file()
                self.assertEqual(len(filed), 2)
                self.assertNotIn("May be the same finding", posts[-1][1]["body"])


class Ruling(unittest.TestCase):
    setUp, recorded, file = fm.Ruling.setUp, fm.Ruling.recorded, fm.Ruling.file

    def test_one_ruling_files_both_of_its_findings_at_one_place_unlinked(self):
        for title, _cite, again, again_cite in ONE_PASS:
            with self.subTest(again):
                self.setUp()
                second(self.db, self.recorded(title), again, again_cite)
                filed, posts = self.file()
                self.assertEqual(len(filed), 2)
                self.assertNotIn("May be the same finding", posts[-1][1]["body"])


if __name__ == "__main__":
    unittest.main()
