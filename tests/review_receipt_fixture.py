"""The offline GitHub and ledger behind a receipted review (test_review_receipt, test_review_readback).

Never contacts GitHub: ``gh.api`` and ``gh.reviews_read`` are answered here, and the read-back's
waits (``review_readback``) are cut to nothing.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import copy
import os
from types import SimpleNamespace
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from diaktoros import gh, review_readback, review_receipt, run_supervisor, seat_holds, trusted_turn
from diaktoros.state import ledger
from diaktoros.broker import ipc as broker_ipc
from diaktoros.run_supervisor import Supervisor

HEAD = 'a' * 40
BASE = 'b' * 40
REPO = 'acme/widgets'


class ReceiptFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        tokens = {}
        for login in ('read', 'review', 'fix'):
            p = root / (login + '.pat')
            p.write_text('dummy-' + login)
            tokens[login] = str(p)
        self.loop = {'repo': REPO, 'base': 'main', 'state_dir': str(root),
                     'tokens': tokens, 'read_token': 'read', 'reviewer_seat': 'review',
                     'seats': {'reviewer': {'login': 'review'}, 'fixer': {'login': 'fix'}}}
        self.pr = {'number': 7, 'state': 'open', 'draft': False,
                   'base': {'ref': 'main', 'sha': BASE, 'repo': {'full_name': REPO}},
                   'head': {'ref': 'fix-7', 'sha': HEAD, 'repo': {'full_name': REPO}}}
        self.sup = Supervisor(root / 'runs.sqlite')
        self.sup.enqueue('d', REPO, 7, HEAD, 'reviewer')
        self.generation = review_receipt.generation_for(self.pr, self.loop, 7, HEAD)
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET state='running', generation=?", (self.generation,))
            self.run_id = con.execute('SELECT id FROM runs').fetchone()[0]
        self.scope = broker_ipc.RunScope(REPO, 7, HEAD, 'reviewer', 'fix-7',
                                         self.run_id, str(self.sup.db), self.generation)
        self.ledger = review_receipt.ReceiptLedger(str(self.sup.db), self.run_id,
                                                    self.generation)
        self.posts = 0
        self.mode = None
        # The PR's review list as read back (#1927): None is unreadable. ``listings``, when set,
        # answers the reads in turn (each a list, or None), and ``listed`` after them.
        self.listed, self.listings, self.list_reads = None, [], 0
        self.on_post = None        # post-5xx: the review list the POST leaves, from its body
        self.unserved = 0          # reads by ID answered 404 before the review is served
        self.by_id_reads = 0
        for name in ('BY_ID_WAITS', 'LISTED_BY_ID_WAITS', 'LISTED_WAITS'):
            waits = mock.patch.object(review_readback, name,
                                      (0,) * len(getattr(review_readback, name)))
            waits.start()
            self.addCleanup(waits.stop)
        for target, answer in ((gh, 'reviews_read'), (gh, 'last_status')):
            patch = mock.patch.object(target, answer, side_effect=getattr(self, answer))
            patch.start()
            self.addCleanup(patch.stop)

    def last_status(self):
        return 500 if self.mode == 'post-5xx' else None

    def review(self, body, review_id=19, state='APPROVED', head=HEAD, user_id=2):
        return {'id': review_id, 'state': state, 'commit_id': head, 'body': body,
                'user': {'id': user_id, 'login': 'review'}}

    def reviews_read(self, loop, number, login=None):
        self.assertEqual((number, login), (7, 'read'))
        self.list_reads += 1
        found = self.listings.pop(0) if self.listings else self.listed
        return (None, 'review page 1: HTTP 503') if found is None else (list(found), '')

    def api(self, loop, path, method='GET', body=None, login=None):
        if path == '/user':
            return {'login': login, 'id': {'read': 1, 'review': 2, 'fix': 3}[login]}
        if path == f'/repos/{REPO}/pulls/7':
            if self.mode == 'stale-before-post' and self.posts == 0:
                pr = copy.deepcopy(self.pr)
                pr['base']['sha'] = 'c' * 40
                return pr
            if self.mode == 'stale-after-post' and self.posts:
                pr = copy.deepcopy(self.pr)
                pr['base']['sha'] = 'c' * 40
                return pr
            # The PR leaving the eligible set while the write is in flight.
            # Separate modes: `generation_for` refuses state and draft the same
            # way, but they are not the same event -- a draft can be marked
            # ready again and a close cannot.
            if self.mode == 'closed-after-post' and self.posts:
                pr = copy.deepcopy(self.pr)
                pr['state'] = 'closed'
                return pr
            if self.mode == 'retarget-after-post' and self.posts:
                pr = copy.deepcopy(self.pr)
                pr['base']['ref'] = getattr(self, 'new_ref', 'develop')
                return pr
            if self.mode == 'closed-before-post' and not self.posts:
                pr = copy.deepcopy(self.pr)
                pr['state'] = 'closed'
                return pr
            if self.mode == 'draft-after-post' and self.posts:
                pr = copy.deepcopy(self.pr)
                pr['draft'] = True
                return pr
            return self.pr
        if path == f'/repos/{REPO}/pulls/7/reviews' and method == 'POST':
            self.posts += 1
            self.assertEqual(body['commit_id'], HEAD)
            self.sent = body['body']
            if self.mode == 'lost-post':
                raise TimeoutError('response lost')
            if self.mode == 'post-5xx':
                if self.on_post is not None:             # what GitHub kept of the POST
                    self.listed = self.on_post(body['body'])
                return None                              # gh.api's answer to an HTTP 500
            return {'id': 19}
        if path == f'/repos/{REPO}/pulls/7/reviews/19':
            self.by_id_reads += 1
            if self.mode == 'readback-failed':
                raise TimeoutError('exact review unreadable')
            if self.by_id_reads <= self.unserved:
                return None                              # gh.api's answer to an HTTP 404
            return {'id': 20 if self.mode == 'wrong-id' else 19,
                    'state': 'APPROVED', 'commit_id': HEAD,
                    'user': {'id': 2, 'login': 'review'}}
        raise AssertionError(path)

    def submit(self, body='reviewed'):
        with mock.patch.object(gh, 'api', side_effect=self.api):
            return review_receipt.submit(self.loop, self.scope, self.ledger, 'APPROVE', body)

    def turn(self, body='reviewed'):
        """The seat's review through the broker, and the turn's end as the worker records it
        (``trusted_turn._require_published``, ``complete_uncertain``): the run's state."""
        b = object.__new__(broker_ipc.RunBroker)
        b._loop, b.scope, b._used, b.completed, b.requests = self.loop, self.scope, True, False, 1
        b.retry_reason = b.refusal = ''
        error, retry = None, False
        with mock.patch.object(gh, 'api', side_effect=self.api), \
                mock.patch.object(broker_ipc.RunBroker, '_write_done',
                                  lambda self, *a: setattr(self, 'completed', True)):
            try:
                b._submit_review('APPROVE', body)
            except broker_ipc.ProtocolError:
                pass                                     # the seat ends its turn here
            except review_receipt.ReviewPostUnconfirmed:
                pass
        try:
            trusted_turn._require_published(SimpleNamespace(returncode=0), b)
        except Exception as exc:
            error, retry = str(exc), run_supervisor.retryable(exc)
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET owner='owner' WHERE id=?", (self.run_id,))
        return self.sup.complete_uncertain(self.run_id, 'owner', 0, error, retry=retry)

    def run_row(self):
        with ledger.connect(self.sup.db) as con:
            row = con.execute('SELECT state, error, retry_at FROM runs WHERE id=?',
                              (self.run_id,)).fetchone()
        return dict(zip(('state', 'error', 'retry_at'), row, strict=False))

    def seat_used(self):
        return seat_holds.occupants(self.sup.db, REPO, 'reviewer')

    def attempt(self):
        with ledger.connect(self.sup.db) as con:
            return con.execute('SELECT attempt FROM review_receipts').fetchone()[0]

    def receipt(self):
        with ledger.connect(self.sup.db) as con:
            return con.execute('SELECT state,review_id FROM review_receipts').fetchone()
