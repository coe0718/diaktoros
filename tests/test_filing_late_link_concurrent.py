"""#2825: a number written while another writer holds the ledger's lock still gets its late link.

The reviewer's ``filed_issue_status`` reads the clock before its UPDATE waits for SQLite's write
lock. When the shadow's filing holds that lock while its body is built, the reviewer's number lands
after the body, but with an ``updated`` earlier than the shadow row's ``created``: a clock order
would miss it. Here the two run on two real connections, in two threads, and the write really
waits on the lock; the late link follows the ledger's write order (#2824).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import filing_match  # noqa: E402
from diaktoros.run_supervisor import Supervisor, records  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
import test_filing_match as matching  # noqa: E402

TITLE, CITE, AGAIN, AGAIN_CITE, _ = matching.PAIRS[(2742, 2746)]     # a "band" pair
REPO = "acme/widgets"
WAIT_S = 30                    # the bound: a writer that never lands fails the test, never hangs


class BlockedWriter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "ledger.db"
        self.sup = Supervisor(self.db)
        with ledger.connect(self.db) as con:
            for run, seat in (("r", "reviewer"), ("s", "shadow")):
                con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,"
                            "turn_key,created,updated) VALUES(?,?,?,7,'a',?,'succeeded',0,'',1,1)",
                            (run, "d" + run, REPO, seat))
            for run, title, cite, at in (("r", TITLE, CITE, 1.0), ("s", AGAIN, AGAIN_CITE, 2.0)):
                con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,"
                            "depth,state,created,updated,place) VALUES(?,1,?,7,'a',?,?,1,"
                            "'recorded',?,?,?)", (run, REPO, title, filing_match.key(title), at,
                                                  at, filing_match.place(matching.body(cite))))

    def test_a_number_written_behind_the_lock_is_linked_late(self):
        writer, errors = None, []

        def reviewer_posted():
            try:
                Supervisor(self.db).filed_issue_status("r", 1, "posted", issue_number=2742)
            except Exception as exc:                # noqa: BLE001  reported by the test below
                errors.append(exc)

        real = filing_match.related

        def related(*args, **kwargs):
            # Inside related_in's BEGIN IMMEDIATE: the shadow's body is being built, lock held.
            nonlocal writer
            writer = threading.Thread(target=reviewer_posted, daemon=True)
            writer.start()
            writer.join(0.5)
            self.assertTrue(writer.is_alive(), "the reviewer's write did not wait on the lock")
            return real(*args, **kwargs)
        clock = mock.Mock(time=mock.Mock(return_value=1.0))   # read before the lock is taken
        body = matching.body(AGAIN_CITE)
        with mock.patch.object(records, "time", clock), \
                mock.patch.object(filing_match, "related", side_effect=related):
            line = filing_match.related_in(self.sup, REPO, 7, AGAIN, body, skip=("s", 1))
            writer.join(WAIT_S)
        self.assertFalse(writer.is_alive(), "the reviewer's write never landed")
        self.assertEqual((line, errors), ("", []))        # the body could not name #2742
        with ledger.connect(self.db) as con:
            [(updated, created, numbered, seen)] = con.execute(
                "SELECT r.updated, s.created, r.numbered, s.seen FROM filed_issues r, "
                "filed_issues s WHERE r.run_id='r' AND s.run_id='s'").fetchall()
        self.assertLess(updated, created)                 # a clock order would miss it
        self.assertGreater(numbered, seen)
        link = filing_match.late(self.sup, REPO, 7, AGAIN, body, ("s", 1))
        self.assertIn("May be the same finding as #2742 (same place:", link)


if __name__ == "__main__":
    unittest.main()
