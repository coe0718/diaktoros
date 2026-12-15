"""#1927: a review POST whose answer did not confirm it is read back from GitHub.

A 5xx (or no answer) used to leave the run uncertain, the head unreviewable and the reviewer seat
held until an operator settled it, whether or not the review had landed; so did a read-back by ID
that GitHub answered 404 for a moment after the POST. Offline: ``review_receipt_fixture``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import unittest
from unittest import mock

from diaktoros import broker, gh, review_readback, review_receipt
from diaktoros.broker import ipc as broker_ipc
from diaktoros.run_supervisor import Supervisor
from diaktoros.state import ledger
from review_receipt_fixture import HEAD, REPO, ReceiptFixture


class ReadbackTests(ReceiptFixture):
    def submit(self, body='reviewed'):
        with mock.patch.object(gh, 'api', side_effect=self.api):
            return review_receipt.submit(self.loop, self.scope, self.ledger, 'APPROVE', body)

    def end_turn(self):
        """The worker's own completion of the run, as a failed turn: its state, written."""
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET owner='owner' WHERE id=?", (self.run_id,))
        return self.sup.complete_uncertain(self.run_id, 'owner', 1, 'failed')

    def test_a_5xx_with_the_review_absent_releases_the_claim_and_rearms_the_head(self):
        self.mode, self.listed = 'post-5xx', []
        with self.assertRaises(review_readback.ReviewNotPosted) as caught:
            self.submit()
        self.assertIn('HTTP 500', caught.exception.reason)
        self.assertNotIsInstance(caught.exception, review_receipt.ReviewPostUnconfirmed)
        self.assertEqual(self.posts, 1)
        self.assertEqual(self.list_reads, len(review_readback.LISTED_WAITS))
        self.assertIsNone(self.receipt(), 'nothing stands written')
        self.assertEqual(self.end_turn(), 'failed')      # not uncertain: no seat held
        # A later review request at the same head starts a turn, where an uncertain run's
        # answer was ``duplicate uncertain``.
        with mock.patch.object(Supervisor, '_spawn'):
            again = Supervisor(self.sup.db, fixture_mode=True)
            self.assertEqual(again.submit('d2', REPO, 7, HEAD, 'reviewer'), 'rearmed')
        # The re-armed run claims and posts its review again.
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET state='running' WHERE id=?", (self.run_id,))
        self.mode = None
        self.assertEqual(self.submit(), {'id': 19})
        self.assertEqual((self.posts, self.receipt()), (2, ('confirmed', 19)))

    def test_a_5xx_after_the_review_landed_confirms_it_and_never_posts_twice(self):
        self.mode, self.listings = 'post-5xx', [[]]             # missing from the first read
        self.on_post = lambda body: [self.review(body)]
        self.assertEqual(self.submit(), {'id': 19})
        self.assertEqual((self.posts, self.list_reads), (1, 2))
        self.assertEqual(self.receipt(), ('confirmed', 19))
        with self.assertRaises(Exception):                     # the claim is spent
            self.submit('again')
        self.assertEqual(self.posts, 1)

    def test_a_404_on_the_read_by_id_just_after_the_post_is_tried_again(self):
        self.unserved = 2                                       # #3117, #3136
        self.assertEqual(self.submit(), {'id': 19})
        self.assertEqual((self.by_id_reads, self.list_reads), (3, 0))
        self.assertEqual(self.receipt(), ('confirmed', 19))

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

    def test_absent_needs_the_last_read_to_answer(self):
        self.mode = 'post-5xx'
        self.listings = [[]] * (len(review_readback.LISTED_WAITS) - 1) + [None]
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        self.assertEqual(self.receipt(), ('claimed', None))

    def test_only_this_reviewers_review_at_this_head_with_this_body_counts(self):
        others = {'another head': lambda body: [self.review(body, head='c' * 40)],
                  'another reviewer': lambda body: [self.review(body, user_id=9)],
                  'another body': lambda body: [self.review(body + ' more')]}
        for name, landed in others.items():
            with self.subTest(name):
                self.setUp()
                self.mode, self.on_post = 'post-5xx', landed
                with self.assertRaises(review_readback.ReviewNotPosted):
                    self.submit()
                self.assertIsNone(self.receipt())

    def test_a_dismissed_copy_of_the_review_is_never_called_absent(self):
        self.mode = 'post-5xx'
        self.on_post = lambda body: [self.review(body, state='DISMISSED')]
        with self.assertRaises(review_receipt.ReviewPostUnconfirmed):
            self.submit()
        self.assertEqual(self.receipt(), ('claimed', None))


class BrokerAnswerTests(unittest.TestCase):
    def test_a_review_read_back_as_absent_leaves_the_write_unspent_and_the_run_retryable(self):
        b = object.__new__(broker_ipc.RunBroker)
        b._loop, b._used, b.retry_reason, b.completed = {}, True, '', False
        b.scope = mock.Mock(ledger_db='db', run_id='r', generation='g')
        why = 'the review POST failed (HTTP 502) and the PR\'s reviews do not hold it'
        with mock.patch.object(review_receipt, 'ReceiptLedger'), \
                mock.patch.object(review_receipt, 'submit',
                                  side_effect=review_readback.ReviewNotPosted(why)):
            with self.assertRaises(broker_ipc.ProtocolError) as caught:
                b._submit_review('APPROVE', 'body')
        self.assertIn('review not published: ' + why, str(caught.exception))
        self.assertIn('your one write is unspent', broker_ipc._denial_message(caught.exception))
        self.assertFalse(b._used)
        self.assertTrue(b.retry_reason.startswith('review not posted, tried again later'))
        self.assertFalse(b.completed)
        self.assertFalse(isinstance(caught.exception, broker.BrokerDenied))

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
