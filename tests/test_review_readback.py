"""#1927: a review POST whose answer did not confirm it is read back from GitHub.

A 5xx (or no answer) used to leave the run uncertain, the head unreviewable and the reviewer seat
held until an operator settled it, whether or not the review had landed; so did a read-back by ID
that GitHub answered 404 for a moment after the POST. The read-back confirms what it finds and
never posts again in the turn; what it can't find is the watchdog's (``test_review_settle``).
Offline: ``review_receipt_fixture``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import re
import sqlite3
import unittest
from unittest import mock

from diaktoros import attribution, review_readback, review_receipt
from diaktoros.broker import ipc as broker_ipc
from diaktoros.run_supervisor import Supervisor, review_posts
from diaktoros.state import ledger
from review_receipt_fixture import HEAD, REPO, ReceiptFixture


def earlier(body):
    """``body`` as an earlier attempt sent it: the same words under another attempt's mark."""
    return re.sub(r'review-attempt [0-9a-f]{16}', 'review-attempt ' + 'f' * 16, body)


class ReadbackTests(ReceiptFixture):
    def test_a_5xx_with_the_review_absent_keeps_its_claim_and_never_posts_again(self):
        # The maintainer's decision on #3140, F5: three minutes of empty reads prove nothing.
        self.mode, self.listed = 'post-5xx', []
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed) as caught:
            self.submit()
        self.assertIn('HTTP 500', caught.exception.reason)
        self.assertIn('do not show it yet', caught.exception.reason)
        self.assertEqual(self.list_reads, len(review_readback.LISTED_WAITS))
        self.assertEqual(self.receipt(), ('claimed', None))
        with self.assertRaises(sqlite3.IntegrityError):        # the claim is spent
            self.submit('again')
        self.assertEqual(self.posts, 1)

    def test_an_absent_review_ends_the_turn_uncertain_holding_only_its_pr(self):
        self.mode, self.listed = 'post-5xx', []
        self.assertEqual(self.turn(), 'uncertain')
        error = self.run_row()['error']
        self.assertTrue(error.startswith(review_posts.UNKNOWN))
        self.assertIn('review outcome uncertain: the review POST failed (HTTP 500)', error)
        self.assertEqual(self.seat_used(), [])                 # no reviewer slot
        with mock.patch.object(Supervisor, '_spawn'):          # but its own head, still
            again = Supervisor(self.sup.db, fixture_mode=True)
            self.assertEqual(again.submit('d2', REPO, 7, HEAD, 'reviewer'), 'duplicate uncertain')
        self.assertEqual(self.posts, 1)

    def test_a_404_cleared_by_a_read_again_ends_the_turn_succeeded_with_the_slot_free(self):
        self.unserved = 2                                       # #3117, #3136
        self.assertEqual(self.turn(), 'succeeded')
        self.assertEqual((self.by_id_reads, self.list_reads), (3, 0))
        self.assertEqual(self.receipt(), ('confirmed', 19))
        self.assertEqual(self.seat_used(), [])

    def test_an_unconfirmed_post_ends_the_turn_uncertain_holding_only_its_pr(self):
        self.mode = 'lost-post'                                 # reviews unreadable
        self.assertEqual(self.turn(), 'uncertain')
        self.assertIn('review outcome uncertain', self.run_row()['error'])
        self.assertEqual(self.seat_used(), [])

    def test_a_worker_that_may_still_be_alive_keeps_its_slot(self):
        # Only a stopped worker's unknown review post frees its slot (maintainer, #3140).
        self.mode = 'lost-post'
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET owner='owner' WHERE id=?", (self.run_id,))
        self.assertEqual(self.sup.complete_uncertain(self.run_id, 'owner', None, 'lease lost',
                                                     stopped=False), 'uncertain')
        self.assertEqual(self.run_row()['error'], 'lease lost')
        self.assertEqual([r['id'] for r in self.seat_used()], [self.run_id])

    def test_a_5xx_after_the_review_landed_confirms_it_and_never_posts_twice(self):
        self.mode, self.listings = 'post-5xx', [[]]             # missing from the first read
        self.on_post = lambda body: [self.review(body)]
        self.assertEqual(self.submit(), {'id': 19})
        self.assertEqual((self.posts, self.list_reads), (1, 2))
        self.assertEqual(self.receipt(), ('confirmed', 19))
        with self.assertRaises(sqlite3.IntegrityError):        # the claim is spent
            self.submit('again')
        self.assertEqual(self.posts, 1)

    def test_a_read_by_id_that_keeps_failing_falls_back_to_the_review_list(self):
        self.unserved = len(review_readback.BY_ID_WAITS)
        self.listed = [self.review('anything', review_id=19)]
        self.assertEqual(self.submit(), {'id': 19})
        self.assertEqual(self.receipt(), ('confirmed', 19))

    def test_a_named_review_missing_from_both_reads_is_never_called_absent(self):
        # The POST named its ID: it was created, whatever the reads say.
        self.unserved, self.listed = 99, []
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        self.assertEqual(self.receipt(), ('claimed', None))

    def test_absent_needs_every_read_to_answer(self):
        # Vex, round 3, F6: a failed read in the middle of the window, not only the last one.
        reads = len(review_readback.LISTED_WAITS)
        for failed in range(reads):
            with self.subTest(failed=failed):
                self.setUp()
                self.mode = 'post-5xx'
                self.listings = [None if i == failed else [] for i in range(reads)]
                with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
                    self.submit()
                self.assertEqual((self.receipt(), self.posts), (('claimed', None), 1))

    def test_only_this_reviewers_review_at_this_head_with_this_body_counts(self):
        others = {'another head': lambda body: [self.review(body, head='c' * 40)],
                  'another reviewer': lambda body: [self.review(body, user_id=9)],
                  'another body': lambda body: [self.review(body + ' more')]}
        for name, landed in others.items():
            with self.subTest(name):
                self.setUp()
                self.mode, self.on_post = 'post-5xx', landed
                with self.assertRaises(review_receipt.ReviewPostUnconfirmed) as caught:
                    self.submit()
                self.assertIn('do not show it yet', caught.exception.reason)
                self.assertEqual(self.receipt(), ('claimed', None))

    def test_a_dismissed_copy_of_the_review_is_never_called_absent(self):
        self.mode = 'post-5xx'
        self.on_post = lambda body: [self.review(body, state='DISMISSED')]
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        self.assertEqual(self.receipt(), ('claimed', None))


    def test_an_earlier_review_with_the_same_words_is_never_taken_for_this_one(self):
        # Vex, round 1, F1, and round 2, F1: the same reviewer, head and words, from an earlier
        # attempt that GitHub listed only after this POST failed.
        self.mode = 'post-5xx'
        self.on_post = lambda body: [self.review(earlier(body), review_id=11)]
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        self.assertEqual(self.posts, 1)
        self.assertEqual(self.receipt(), ('claimed', None))

    def test_a_new_review_beside_an_earlier_copy_is_this_one(self):
        self.mode = 'post-5xx'
        self.on_post = lambda body: [self.review(earlier(body), review_id=11),
                                     self.review(body, review_id=12)]
        self.assertEqual(self.submit(), {'id': 12})
        self.assertEqual(self.receipt(), ('confirmed', 12))

    def test_every_post_carries_a_mark_of_its_own_that_the_history_drops(self):
        self.mode, self.listed = 'post-5xx', []
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        first, kept = self.sent, self.attempt()
        self.assertTrue(first.split('\n\n---\n')[0].endswith(kept))   # the receipt keeps it
        self.setUp()                                           # another turn's attempt
        self.mode, self.listed = 'post-5xx', []
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        self.assertNotEqual(first, self.sent)
        self.assertEqual(earlier(first), earlier(self.sent))
        self.assertEqual(review_readback.unmark(attribution.unsign(first)), 'reviewed')
        self.assertEqual(review_readback.unmark('reviewed'), 'reviewed')

    def test_a_body_sent_with_no_mark_is_never_matched_by_its_words(self):
        want = {'state': 'APPROVED', 'head': HEAD, 'principal_id': 2, 'login': 'review',
                'body': 'reviewed', 'marked': False}
        self.assertEqual(review_readback._whose(self.review('reviewed'), want, None),
                         review_readback.UNKNOWN)

    def test_a_listed_review_that_cannot_be_told_apart_is_never_proof_of_absence(self):
        # Vex, round 1, F2: nothing readable rules it out, and what would decide it is missing.
        def without(*keys, user=()):
            def landed(body):
                review = self.review(body)
                for key in keys:
                    review.pop(key)
                for key in user:
                    review['user'].pop(key)
                return [review]
            return landed
        unknown = {'no body': without('body'), 'no head': without('commit_id'),
                   'no ID': without('id'), 'no reviewer': without('user'),
                   'no reviewer ID': without(user=('id',)), 'not a review': lambda b: ['x']}
        for name, landed in unknown.items():
            with self.subTest(name):
                self.setUp()
                self.mode, self.on_post = 'post-5xx', landed
                with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
                    self.submit()
                self.assertEqual(self.receipt(), ('claimed', None))
        with self.subTest('another reviewer, no body'):         # a readable field rules it out
            self.setUp()
            self.mode = 'post-5xx'
            self.on_post = lambda body: [{**self.review(body, user_id=9), 'body': None}]
            with self.assertRaises(review_receipt.ReviewPostUnconfirmed) as caught:
                self.submit()
            self.assertIn('do not show it yet', caught.exception.reason)


class BrokerAnswerTests(unittest.TestCase):
    def test_an_uncertain_post_is_the_runs_refusal(self):
        b = object.__new__(broker_ipc.RunBroker)
        b._loop, b._used, b.retry_reason, b.completed, b.refusal = {}, True, '', False, ''
        b.scope = mock.Mock(ledger_db='db', run_id='r', generation='g')
        why = 'exact-ID readback failed'
        with mock.patch.object(review_receipt, 'ReceiptLedger'), \
                mock.patch.object(review_receipt, 'submit',
                                  side_effect=review_receipt.ReviewPostUnconfirmed(why)):
            with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
                b._submit_review('APPROVE', 'body')
        self.assertEqual(b.refusal, 'review outcome uncertain: ' + why)


if __name__ == '__main__':
    unittest.main()
