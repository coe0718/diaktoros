"""#2709 through the watchdog: a run on a closed issue leaves the views on the next sweep.

Real sweeps, full and quiet (``test_watch_quiet``'s fixture), over a run ledger and watch state
in a temporary HERMES_HOME; only GitHub's answers are faked. Each sweep checks the issues behind
the listed issue runs and saves the record; ``status``'s and the Desktop's view read it.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_watch_quiet as twq  # noqa: E402
from diaktoros import config, gh, triage_sweep  # noqa: E402
from diaktoros.run_supervisor import Supervisor, views  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

HEAD = "a" * 40


class ClosedIssueSweep(twq.Quiet):
    def setUp(self):
        super().setUp()
        self.db = config.host_path("ledger")
        Supervisor(self.db, fixture_mode=True, fixture_command=["true"])._spawn = lambda: None
        self.issues: dict[int, str | None] = {}         # each issue's state; None: no node
        self.failing = False                             # the whole query fails
        self.read: list[int] = []
        self.overrun = False                             # each issue read overruns the budget
        real = gh.fetch

        def fetch(loop, path, method="GET", body=None, login=None):
            if path != "/graphql" or "issue(number:" not in str((body or {}).get("query")):
                return real(loop, path, method, body, login)
            asked = [int(n) for n in re.findall(r"i(\d+): issue", body["query"])]
            self.read.extend(asked)
            if self.overrun:
                raise gh.GateBudgetExceeded(f"POST {path} did not finish within the time budget")
            if self.failing:
                return None, "HTTP 502"
            return {"data": {"repository": {
                f"i{n}": {"state": self.issues[n].upper()} if self.issues.get(n) else None
                for n in asked}}}, ""
        patch = mock.patch.object(gh, "fetch", side_effect=fetch)
        patch.start()
        self.addCleanup(patch.stop)

    def run_row(self, number, seat, state):
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,turn_key,state,error,"
                        "created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (f"r{number}{seat}", f"d{number}{seat}", self.loop["repo"], number, HEAD,
                         seat, f"k{number}{seat}", state, "turn exited with status 3",
                         time.time() - 100, time.time() - 100))

    def listed(self):
        """(the issues of the runs ``status`` lists, of those it calls history), as the CLI and
        the Desktop read them: with the saved listing, in SQL before the cap and in Python."""
        listing = views.fresh_listing(views.open_listing(self.loop))
        live, history, _unknown = views.split_history(
            views.read_only_view(self.db, self.loop["repo"]), self.loop)
        desk = views.read_only_view(self.db, self.loop["repo"], listing=listing)
        self.assertEqual(sorted(r["id"] for r in desk), sorted(r["id"] for r in live))
        return sorted(r["pr"] for r in live), sorted(r["pr"] for r in history)

    def test_a_closed_issues_run_leaves_the_views_on_the_next_sweep_full_or_quiet(self):
        self.run_row(20, "issue_fixer", "failed")         # closed: leaves
        self.run_row(21, "triage", "failed")              # open, closes before the quiet pass
        self.run_row(22, "issue_fixer", "uncertain")      # closed, but uncertain: stays
        self.run_row(23, "issue_fixer", "failed")         # GitHub gives no node: stays
        self.issues = {20: "closed", 21: "open", 22: "closed", 23: None}
        self.assertEqual(self.listed(), ([20, 21, 22, 23], []), "no sweep yet: nothing hidden")
        prs = [twq.pr(7)]
        self.assertTrue(self.run_once(prs), "a full sweep")
        self.assertEqual(sorted(set(self.read)), [20, 21, 23])
        self.assertEqual(self.listed(), ([21, 22, 23], [20]))
        self.issues[21] = "closed"
        self.assertFalse(self.run_once(prs), "a quiet pass")
        self.assertEqual(self.listed(), ([22, 23], [20, 21]))
        self.issues[21] = "open"                          # reopened
        self.assertFalse(self.run_once(prs))
        self.assertEqual(self.listed(), ([21, 22, 23], [20]))
        self.failing = True                               # round 2, F5: a failed read
        self.assertFalse(self.run_once(prs))
        self.assertEqual(self.listed(), ([20, 21, 22, 23], []), "unknown: none hidden")

    def test_a_slow_issue_read_never_stops_the_recovery(self):
        # #3307 review, F2: the check comes after the recovery, and its overrun is its own.
        self.run_row(20, "issue_fixer", "failed")
        self.issues, self.overrun = {20: "closed"}, True
        with mock.patch.object(triage_sweep, "sweep", wraps=triage_sweep.sweep) as triage:
            self.assertTrue(self.run_once([twq.pr(7)]))
        self.assertEqual((self.read, triage.call_count), ([20], 1))
        saved = self.st.watch()
        self.assertEqual(saved["open_issues"], {"at": saved["open_prs"]["at"], "closed": [],
                                                "next": 0, "until": 0, "whole": False,
                                                "checked": [20]}, "saved")
        self.assertEqual(self.listed(), ([20], []))


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the borrowed fixture's run in test_watch_quiet."""
    suite = unittest.TestSuite()
    for name in sorted(vars(ClosedIssueSweep)):
        if name.startswith("test_"):
            suite.addTest(ClosedIssueSweep(name))
    return suite


if __name__ == "__main__":
    unittest.main()
