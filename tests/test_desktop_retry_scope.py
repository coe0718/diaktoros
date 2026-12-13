"""#3033: the Desktop's Retry verdicts read only the PRs and issues the page shows.

``retry_action.page_targets`` used to read every non-shadow run the repo ever had and judge every
(PR, seat) group, and with no watchdog listing it tried that listing again once per group. The
page passes the numbers it shows; each of them keeps its whole history (every head and seat), so
the verdict is the one the unfiltered read gives. The listing is read once per page.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sqlite3
import time
from unittest import mock

from diaktoros import desktop_api, retry_action
from diaktoros.run_supervisor import views
from diaktoros.state import ledger
from test_desktop_retry import HEAD, OTHER, Fixture


class PageTargetsReadOnlyTheShownNumbers(Fixture):
    def history(self):
        """Visible: #356 (an older head and a newer one), issue-free. Hidden: three other PRs."""
        self.row("failed", pr=356, head=OTHER, created=time.time() - 7200)
        self.row("failed", pr=356, head=HEAD, error="turn exited with status 3")
        self.row("failed", pr=356, seat="fixer", head=HEAD)
        for pr in (10, 11, 12):
            self.row("succeeded", pr=pr, head=HEAD, updated=time.time() - 30 * 86400)

    def targets(self, numbers=None):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        try:
            return retry_action.page_targets(con, self.loop["repo"], self.loop, numbers)
        finally:
            con.close()

    def test_the_shown_numbers_get_the_verdicts_the_whole_ledger_gives(self):
        self.history()
        everything = self.targets()
        shown = self.targets({356})
        self.assertEqual(shown, {key: entry for key, entry in everything.items() if key[0] == 356})
        self.assertTrue(any(entry["eligible"] for entry in shown.values()))
        self.assertEqual({key[0] for key in everything}, {10, 11, 12, 356})

    def test_an_older_head_still_points_at_the_newest(self):
        self.history()
        shown = self.targets({356})
        older = [entry for key, entry in shown.items() if key[2] == OTHER[:7]]
        self.assertEqual(len(older), 1)
        self.assertFalse(older[0]["eligible"])
        self.assertIn("not the newest run", older[0]["reason"])

    def test_no_numbers_reads_nothing(self):
        self.history()
        con = mock.MagicMock()
        self.assertEqual(retry_action.page_targets(con, self.loop["repo"], self.loop, set()), {})
        con.execute.assert_not_called()

    def test_the_read_binds_the_numbers_and_never_reads_other_prs(self):
        self.history()
        seen = []
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        con.set_trace_callback(seen.append)
        try:
            retry_action.page_targets(con, self.loop["repo"], self.loop, {356})
        finally:
            con.close()
        runs_reads = [sql for sql in seen if sql.startswith("SELECT id,pr,seat,head")]
        self.assertEqual(len(runs_reads), 1)
        self.assertIn("pr IN (356)", runs_reads[0])


class TheListingIsReadOncePerPage(Fixture):
    def many_failed_groups(self):
        for pr in range(300, 320):
            self.row("failed", pr=pr, head=HEAD)

    def test_a_missing_listing_is_read_once_not_once_per_group(self):
        self.many_failed_groups()
        with mock.patch.object(views, "open_listing", return_value=None) as read:
            runs = desktop_api.now_view("widgets")["runs"]
        self.assertEqual(read.call_count, 1)
        self.assertEqual(len(runs), 20)
        self.assertTrue(all(run["retry"]["eligible"] for run in runs))

    def test_a_present_listing_is_read_once_and_still_refuses_a_closed_pr(self):
        self.many_failed_groups()
        listing = {"at": time.time(), "numbers": list(range(300, 310))}
        with mock.patch.object(views, "open_listing", return_value=listing) as read:
            runs = desktop_api.now_view("widgets")["runs"]
        self.assertEqual(read.call_count, 1)
        verdicts = {run["pr"]: run["retry"] for run in runs}
        self.assertTrue(all(verdicts[pr]["eligible"] for pr in range(300, 310)))
        for pr in range(310, 320):
            self.assertFalse(verdicts[pr]["eligible"])
            self.assertIn(f"PR #{pr} is not open", verdicts[pr]["reason"])

    def test_the_page_passes_only_the_numbers_it_shows(self):
        self.many_failed_groups()
        with mock.patch.object(retry_action, "page_targets",
                               wraps=retry_action.page_targets) as targets:
            runs = desktop_api.now_view("widgets")["runs"]
        self.assertEqual(targets.call_args.args[3], {run["pr"] for run in runs})

    def test_rows_past_the_page_are_not_judged(self):
        from diaktoros import stats
        for pr in range(1, stats.NOW_PAGE + 6):
            self.row("failed", pr=pr, head=HEAD, updated=time.time() - pr)
        with mock.patch.object(retry_action, "page_targets",
                               wraps=retry_action.page_targets) as targets:
            view = desktop_api.now_view("widgets")
        self.assertTrue(view["truncated"])
        self.assertEqual(len(targets.call_args.args[3]), stats.NOW_PAGE)
        self.assertTrue(all(run["retry"]["eligible"] for run in view["runs"]))


class LedgerUnchanged(Fixture):
    def test_the_unfiltered_caller_still_reads_every_number(self):
        for pr in (1, 2, 3):
            self.row("failed", pr=pr, head=HEAD)
        with ledger.connect(self.db) as con:
            con.row_factory = sqlite3.Row
            found = retry_action.page_targets(con, self.loop["repo"], self.loop)
        self.assertEqual({key[0] for key in found}, {1, 2, 3})
