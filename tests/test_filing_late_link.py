"""#2814: two filings from one PR that may be the same finding, posted while each other's POST was
still under way, get the host's late link.

The first filing's ledger row had no issue number while the second went out, so the second's body
names no issue; the first's went out before the second existed. Whichever finishes last comments
on its own issue, as the reader, naming the other, and never waits for it. A band issue numbered
before a filing went out is named in its body already, and gets no comment.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import broker, filing_match, gh, shadow_issues  # noqa: E402
from diaktoros.broker import filing as broker_filing  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
import test_filed_issues as reviewer  # noqa: E402
import test_filing_match as matching  # noqa: E402
import test_shadow_issues as shadows  # noqa: E402

TITLE, CITE, AGAIN, AGAIN_CITE, _ = matching.PAIRS[(2742, 2746)]     # a "band" pair
LINK = "May be the same finding as #"


PLACE = filing_match.place(matching.body(CITE))


def reviewer_row(db, *, issue=None, at, place=PLACE):
    """The reviewer's filing of ``TITLE`` at ``CITE``, recorded at ``at``; ``issue`` when posted."""
    with ledger.connect(db) as con:
        con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                    "created,updated) VALUES('r','dr',?,7,?,'reviewer','succeeded',0,'',1,1)",
                    (shadows.REPO, shadows.HEAD))
        con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,depth,state,"
                    "issue_number,created,updated,place) VALUES('r',1,?,7,?,?,?,1,?,?,?,?,?)",
                    (shadows.REPO, shadows.HEAD, TITLE, filing_match.key(TITLE),
                     "posted" if issue else "recorded", issue, at, at, place))


def numbered(db, run, issue, clock=None):
    """``run``'s filing posted as ``issue``, by the ledger's own write; ``clock``: what
    ``time.time`` reads meanwhile (a write that waited on the lock sampled it earlier, #2825)."""
    with mock.patch("time.time", return_value=clock) if clock else mock.MagicMock():
        Supervisor(db).filed_issue_status(run, 1, "posted", issue_number=issue)


def before_the_body(db, run, issue):
    """``related_in`` with ``run``'s filing numbered first: after this filing's row was reserved,
    before its body was built (review of #2824, F1)."""
    real = filing_match.related_in

    def related_in(*args, **kwargs):
        numbered(db, run, issue)
        return real(*args, **kwargs)
    return mock.patch.object(filing_match, "related_in", side_effect=related_in)


class ShadowLast(unittest.TestCase):
    """The shadow's request is filed while the reviewer's own POST is under way."""
    setUp = shadows.FilePending.setUp
    recorded = shadows.FilePending.recorded
    state = shadows.FilePending.state

    def file(self, during=None, comment=({"id": 9}, "")):
        """One sweep; ``during()`` runs inside the shadow's issue POST."""
        writes = []

        def write(loop, path, method, body, login):
            writes.append((path, body, login))
            if path.endswith("/comments"):
                return comment
            if during:
                during()
            return {"number": 2746, "labels": [{"name": x} for x in body["labels"]]}, ""
        with mock.patch.object(gh, "reviews", return_value=shadows.APPROVED), \
                mock.patch.object(gh, "pr", return_value={"number": 7, "head": {
                    "sha": shadows.HEAD, "ref": "fix-7"}}), \
                mock.patch.object(broker, "_write", side_effect=write), \
                mock.patch.object(broker, "_audit"):
            filed = shadow_issues.file_pending(self.loop, db=self.db, log=[].append)
        return filed, writes

    def ask(self):
        run = self.recorded(AGAIN)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE shadow_issues SET body=? WHERE run_id=?",
                        (matching.body(AGAIN_CITE), run))
        return run

    def test_one_numbered_while_its_post_was_under_way_is_linked_by_a_comment(self):
        reviewer_row(self.db, at=time.time() - 5)            # the reviewer's POST is under way
        run = self.ask()
        filed, writes = self.file(during=lambda: numbered(self.db, "r", 2742))
        self.assertEqual((filed, self.state(run)), ([2746], "posted"))
        [(_, issue, _), (path, comment, login)] = writes
        self.assertNotIn(LINK, issue["body"])        # the reviewer's had no number yet
        self.assertEqual((path, login), (f"/repos/{shadows.REPO}/issues/2746/comments", "reader"))
        self.assertIn(f"{LINK}2742 (same place:", comment["body"])
        self.assertIn(broker_filing.LATE_LINK_NOTE, comment["body"])

    def test_one_numbered_before_it_went_out_is_named_in_its_body_and_gets_no_comment(self):
        reviewer_row(self.db, issue=2742, at=time.time() - 5)
        self.ask()
        filed, writes = self.file()
        self.assertEqual(filed, [2746])
        [(path, issue, _)] = writes
        self.assertIn(f"{LINK}2742", issue["body"])
        self.assertFalse(path.endswith("/comments"))

    def test_one_numbered_after_its_row_but_before_its_body_is_named_there_with_no_comment(self):
        reviewer_row(self.db, at=time.time() - 5)
        self.ask()
        with before_the_body(self.db, "r", 2742):
            filed, writes = self.file()
        [(path, issue, _)] = writes
        self.assertEqual(filed, [2746])
        self.assertIn(f"{LINK}2742", issue["body"])
        self.assertFalse(path.endswith("/comments"))

    def test_the_order_is_the_ledgers_not_the_clock(self):
        # #2825: the reviewer's write waited on the lock, so its clock reads before the shadow's
        # row was reserved, yet its number landed after the shadow's body was built.
        reviewer_row(self.db, at=time.time() - 5)
        self.ask()
        filed, writes = self.file(during=lambda: numbered(self.db, "r", 2742, clock=1.0))
        self.assertEqual(filed, [2746])
        self.assertIn(f"{LINK}2742 (same place:", writes[-1][1]["body"])

    def test_one_still_under_way_when_it_is_filed_waits_for_nothing(self):
        reviewer_row(self.db, at=time.time() - 5)            # never settles
        self.ask()
        filed, writes = self.file()
        self.assertEqual((filed, len(writes)), ([2746], 1))

    def test_another_place_gets_no_comment(self):
        reviewer_row(self.db, at=time.time() - 5, place="elsewhere.py:1")
        self.ask()
        filed, writes = self.file(during=lambda: numbered(self.db, "r", 2742))
        self.assertEqual((filed, len(writes)), ([2746], 1))

    def test_a_refused_comment_leaves_the_issue_filed(self):
        reviewer_row(self.db, at=time.time() - 5)
        run = self.ask()
        with mock.patch("sys.stderr") as err:
            filed, writes = self.file(during=lambda: numbered(self.db, "r", 2742),
                                      comment=(None, "HTTP 403"))
        self.assertEqual((filed, self.state(run), len(writes)), ([2746], "posted", 2))
        self.assertIn("late link not posted on #2746", "".join(
            c.args[0] for c in err.write.call_args_list))


class ReviewerLast(reviewer.Base):
    """The reviewer's own filing, while a shadow's copy at the same place is posted."""

    def file(self, during):
        writes = []
        api = gh.api.side_effect

        def wrapped(loop, path, method="GET", body=None, login=None):
            if method == "POST" and path.endswith("/comments"):
                writes.append((path, body, login))
                return {"id": 9}
            if method == "POST" and path == f"/repos/{reviewer.REPO}/issues":
                during()
            return api(loop, path, method, body, login)
        gh.api.side_effect = wrapped
        _, run_id = self.run_row()
        answer = self.send(self.broker(run_id), title=TITLE, body=matching.body(CITE),
                           labels=["bug"])
        return answer, writes

    def shadow_posted(self):
        self.shadow_reserved()
        numbered(self.db, "s", 2746)

    def shadow_reserved(self):
        now = time.time()
        Supervisor(self.db)
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES('s','ds',?,7,?,'shadow','succeeded',0,'',1,1)",
                        (reviewer.REPO, reviewer.HEAD))
            con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,depth,"
                        "state,created,updated,place) VALUES('s',1,?,7,?,?,?,1,'recorded',?,?,?)",
                        (reviewer.REPO, reviewer.HEAD, AGAIN, filing_match.key(AGAIN), now, now,
                         filing_match.place(matching.body(AGAIN_CITE))))

    def test_a_shadow_copy_posted_meanwhile_is_linked_by_a_comment_as_the_reader(self):
        answer, writes = self.file(during=self.shadow_posted)
        self.assertEqual(answer, {"ok": True, "result": {"accepted": True, "issue": 301}})
        [(payload, login)] = self.posts
        self.assertNotIn(LINK, payload["body"])
        [(path, comment, by)] = writes
        self.assertEqual((path, by), (f"/repos/{reviewer.REPO}/issues/301/comments", "read"))
        self.assertIn(f"{LINK}2746 (same place:", comment["body"])

    def test_a_shadow_copy_numbered_before_its_body_is_named_there_with_no_comment(self):
        self.shadow_reserved()
        with before_the_body(self.db, "s", 2746):
            answer, writes = self.file(during=lambda: None)
        [(payload, _)] = self.posts
        self.assertIn(f"{LINK}2746", payload["body"])
        self.assertEqual(writes, [])


if __name__ == "__main__":
    unittest.main()
