"""#2962: a ruled round's ``Fn: deferred "<title>"`` holds for any title the broker can give.

When an earlier review's filing from the PR has an unknown outcome, the duplicate guard refuses
the finding again and names that filing by its title in double quotes; the review closes the
finding with that text. The broker read the reason with ``#N`` first and the title up to its first
inner quote, so a title holding ``#123`` or a double quote was refused, leaving the reviewer no
APPROVE. It now reads the title from the first quote to the last (``ruled_scope.quoted_title``),
and the broker names it with its whitespace collapsed, so a line separator in it cannot split the
finding line it is copied into (#2994 review F1).
These run through the real filing and findings checks (``record_filed_issue``, ``_check_findings``).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import re
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ruled_round as rr  # noqa: E402
import test_ruled_round_scope as trs  # noqa: E402
from diaktoros import run_supervisor  # noqa: E402

TITLES = ("Retry loop never backs off", "Fix #123 regression", 'Handle "unknown" response',
          'Fix #123 "unknown" again', '"quoted" whole', "#9 first",
          "Fix\u2028#123 regression", "split\u2029here\x85too")     # #2994 F1: line separators


class Titles(rr.Base):
    check = trs.Deferred.check

    def setUp(self):
        super().setUp()
        from diaktoros import state as state_mod
        state_mod.state_for(self.loop).findings_put(7, {"last_head": fg.HEAD, "findings": {
            "F1": {"state": "open", "text": "x", "head": fg.HEAD},
            "F2": {"state": "open", "text": "y", "head": fg.HEAD}}})
        self.grant(key=self.key(self.rejected()))

    def review(self, n):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='succeeded' WHERE seat='reviewer'")
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated,launch_intent) VALUES(?,?,?,7,?,'reviewer','running',0,"
                        "?,0,0,1)", (f"v{n}", f"dv{n}", fg.REPO, trs.NEXT, f"round:{n}"))
        return f"v{n}"

    def given(self, title):
        """The name the broker gives an earlier review's filing of ``title`` whose outcome is
        unknown, when the live review tries to file it again."""
        sup = run_supervisor.Supervisor(self.db)
        seq = sup.record_filed_issue(self.review(1), fg.REPO, 7, trs.NEXT, title, 1, 3, body="b")
        sup.filed_issue_status("v1", seq, "uncertain", error="POST outcome unknown: 502")
        live = self.review(2)
        with self.assertRaises(ValueError) as caught:
            sup.record_filed_issue(live, fg.REPO, 7, trs.NEXT, title, 1, 3, body="b")
        return re.fullmatch(r"this finding was already filed from this PR as (.*), its number "
                            r"not known: name it instead", str(caught.exception)).group(1)

    def test_the_name_the_broker_gives_closes_the_finding_whatever_the_title(self):
        for title in TITLES:
            with self.subTest(title=title):
                with closing(sqlite3.connect(self.db)) as con, con:   # the last title's gone
                    con.execute("DELETE FROM filed_issues")
                    con.execute("DELETE FROM runs WHERE seat='reviewer'")
                given = self.given(title)
                self.assertEqual(self.check(f"F1: fixed\nF2: deferred {given}"), "")
                self.assertEqual(self.check(f"F1: fixed\nF2: deferred {given.upper()}"), "")
                self.assertIn("needs the number",            # another title is still refused
                              self.check(f'F1: fixed\nF2: deferred "{" ".join(title.split())} too"'))
                self.assertIn("needs the number", self.check("F1: fixed\nF2: deferred #123"))

    def test_the_reason_is_read_from_the_first_quote_to_the_last(self):
        from diaktoros.ruled_scope import quoted_title
        self.assertEqual(quoted_title('"Fix #123 "unknown" again"'), 'Fix #123 "unknown" again')
        self.assertEqual(quoted_title('"a" b'), "a")
        self.assertIsNone(quoted_title('#12 "a title"'))            # an issue named first
        self.assertIsNone(quoted_title("#12"))
        self.assertIsNone(quoted_title('"unclosed'))


if __name__ == "__main__":
    unittest.main()
