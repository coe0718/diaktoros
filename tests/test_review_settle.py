"""#1927, the maintainer's decision on #3140 (F5): the watchdog settles an unknown review post.

A review POST the turn could not confirm is never sent again in the turn. Its run ends
``uncertain``, holding only its PR and head, never a reviewer slot; each watchdog sweep
(``watchdog.retire_stale_runs`` → ``review_settle``) reads the PR's reviews back: found, the run
is confirmed; absent for 30 minutes with every read answering, it is re-armable; a failed read
keeps it held. Every other uncertain run keeps its slot. Offline: ``review_receipt_fixture``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import dataclasses
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from diaktoros import config, finding_status, gh, merge_check, review_receipt, run_supervisor
from diaktoros import findings as findings_mod, state as state_mod
from diaktoros.run_supervisor import Supervisor, review_posts, workers
from diaktoros.state import ledger
from review_receipt_fixture import BASE, HEAD, REPO, ReceiptFixture
from scripts import watchdog

LOOP = {'id': 'widgets', 'repo': REPO, 'read_token': 'read'}   # base: the fixture's loop


class SweepTests(ReceiptFixture):
    def setUp(self):
        super().setUp()
        host_path = config.host_path
        self.refreshes = []
        for patch in (mock.patch.object(gh, 'api', side_effect=self.api),
                      mock.patch.object(merge_check, 'refresh_quietly',
                                        side_effect=lambda loop, n=None: self.refreshes.append(n)),
                      mock.patch.object(workers.sys, 'platform', 'linux'),
                      mock.patch.object(workers, 'process_state', return_value='gone'),
                      mock.patch.object(config, 'host_path', side_effect=lambda name: Path(
                          self.sup.db) if name == 'ledger' else host_path(name))):
            patch.start()
            self.addCleanup(patch.stop)

    def ended_unknown(self, body='reviewed'):
        """A turn whose POST failed and whose three minutes of reads were all empty."""
        self.mode, self.listed = 'post-5xx', []
        self.assertEqual(self.turn(body), 'uncertain')
        with ledger.connect(self.sup.db) as con:     # its worker, recorded and now gone
            con.execute('UPDATE runs SET pid=4242, launch_intent=1 WHERE id=?', (self.run_id,))

    def sweep(self):
        lines = []
        watchdog.retire_stale_runs({**self.loop, **LOOP}, [{'number': 7, 'head': {'sha': HEAD}}],
                                   lines)
        return lines

    def absent_for(self, seconds):
        with ledger.connect(self.sup.db) as con:
            con.execute('UPDATE review_receipts SET absent_since=?, created=? WHERE run_id=?',
                        (time.time() - seconds, time.time() - seconds - 200, self.run_id))

    def test_a_review_listed_after_the_window_is_confirmed_later_and_never_posted_again(self):
        self.ended_unknown()
        self.listed = [self.review(self.sent, review_id=23)]  # GitHub lists it only now
        lines = self.sweep()
        self.assertEqual(self.run_row()['state'], 'succeeded')
        self.assertEqual(self.receipt(), ('confirmed', 23))
        self.assertEqual(self.posts, 1)
        self.assertIn('is on the PR (review 23)', lines[0])
        self.assertEqual(review_receipt.confirmed_receipts(str(self.sup.db), REPO, 7, HEAD,
                                                           'main').keys(), {23})

    def findings(self):
        return state_mod.state_for({**self.loop, **LOOP}).findings_get(7)

    def test_a_found_review_records_its_findings_and_refreshes_the_merge_check_once(self):
        self.ended_unknown('Blocking.\n\nF1: the buffer is fixed-size\nF2: no test covers it\n'
                           '\nNot verified: nothing')
        self.listed = [self.review(self.sent, review_id=23)]
        self.assertIn('is on the PR (review 23)', self.sweep()[0])
        found = self.findings()['findings']
        self.assertEqual({k: (v['state'], v['review']) for k, v in found.items()},
                         {'F1': ('open', 23), 'F2': ('open', 23)})
        self.assertEqual(self.findings()['last_head'], HEAD)
        # Enforced afterwards like any recorded review: a fixer's status may name F1, not F9.
        self.assertEqual(finding_status.refusal({'F1': 'fixed'}, self.findings()), '')
        self.assertIn('F9', finding_status.refusal({'F9': 'fixed'}, self.findings()))
        self.assertEqual(self.refreshes, [7])
        self.assertEqual(self.sweep(), [])                    # settled: nothing done twice
        self.assertEqual((self.refreshes, self.posts), ([7], 1))

    def test_an_interrupted_settle_is_finished_by_the_next_sweep_without_recording_twice(self):
        self.ended_unknown('Blocking.\n\nF1: the buffer is fixed-size\n\nNot verified: nothing')
        self.listed = [self.review(self.sent, review_id=23)]
        settle, applied = review_posts.settle, []
        real_apply = findings_mod.apply

        def interrupted(*args, **kwargs):            # the sweep dies before the ledger commits
            raise RuntimeError('interrupted')
        with mock.patch.object(findings_mod, 'apply',
                               side_effect=lambda *a, **k: applied.append(1) or real_apply(*a, **k)):
            with mock.patch.object(review_posts, 'settle', side_effect=interrupted):
                self.sweep()
            self.assertEqual((self.run_row()['state'], self.receipt()), ('uncertain', ('claimed', None)))
            self.assertEqual(self.findings()['findings']['F1']['review'], 23)
            self.assertIn('is on the PR (review 23)', self.sweep()[0])    # the next sweep
        self.assertIs(review_posts.settle, settle)
        self.assertEqual((self.run_row()['state'], self.receipt()), ('succeeded', ('confirmed', 23)))
        self.assertEqual((applied, self.refreshes, self.posts), ([1], [7], 1))

    def test_a_failed_findings_record_leaves_the_run_for_the_next_sweep(self):
        self.ended_unknown('Blocking.\n\nF1: the buffer is fixed-size\n\nNot verified: nothing')
        self.listed = [self.review(self.sent, review_id=23)]
        with mock.patch.object(findings_mod, 'record_once', side_effect=OSError('disk full')):
            self.assertEqual(self.sweep(), [])
        self.assertEqual((self.run_row()['state'], self.receipt()), ('uncertain', ('claimed', None)))
        self.assertIn('is on the PR (review 23)', self.sweep()[0])
        self.assertEqual(self.findings()['findings']['F1']['state'], 'open')

    def test_a_later_review_of_the_pr_keeps_its_findings_record(self):
        self.ended_unknown('Blocking.\n\nF1: the buffer is fixed-size\n\nNot verified: nothing')
        with ledger.connect(self.sup.db) as con:              # a review at a newer head since
            con.execute("INSERT INTO runs (id,delivery,repo,pr,head,seat,state,created,updated) "
                        "VALUES ('later','d9',?,7,?,'reviewer','succeeded',0,0)", (REPO, 'c' * 40))
            con.execute("INSERT INTO review_receipts (run_id,principal_id,generation,state,"
                        "created) VALUES ('later',2,'g','confirmed',?)", (time.time() + 5,))
        self.listed = [self.review(self.sent, review_id=23)]
        self.assertIn('is on the PR (review 23)', self.sweep()[0])
        self.assertNotIn('F1', self.findings().get('findings') or {})
        self.assertEqual(self.refreshes, [7])

    def changed_under_it(self, mode):
        self.ended_unknown()
        self.mode = mode
        self.listed = [self.review(self.sent, review_id=23)]
        lines = self.sweep()
        row = self.run_row()
        self.assertEqual(row['state'], 'failed')
        self.assertTrue(row['error'].startswith(run_supervisor.REVIEWED_PR_INELIGIBLE))
        self.assertEqual(self.receipt(), ('posted', 23))       # on GitHub, never trusted
        self.assertEqual(review_receipt.confirmed_receipts(str(self.sup.db), REPO, 7, HEAD,
                                                           'main'), {})
        self.assertEqual((self.refreshes, self.findings().get('findings')), ([], None))
        with mock.patch.object(Supervisor, '_spawn'):          # final: never re-armed
            again = Supervisor(self.sup.db, fixture_mode=True)
            self.assertNotEqual(again.submit('d2', REPO, 7, HEAD, 'reviewer'), 'rearmed')
            self.assertIsNone(again._claim())
        self.assertEqual(self.posts, 1)
        return lines[0]

    def test_a_found_review_on_a_closed_pr_is_not_confirmed(self):
        self.assertIn('no longer as reviewed (closed)', self.changed_under_it('closed-after-post'))

    def test_a_found_review_on_a_draft_pr_is_not_confirmed(self):
        self.assertIn('(draft)', self.changed_under_it('draft-after-post'))

    def test_a_found_review_on_a_retargeted_pr_is_not_confirmed(self):
        self.assertIn('retargeted to "develop"', self.changed_under_it('retarget-after-post'))

    def test_a_found_review_whose_base_moved_since_its_claim_is_not_confirmed(self):
        self.assertIn('changed after the review was claimed',
                      self.changed_under_it('stale-after-post'))

    def test_a_found_review_on_a_configured_base_of_any_branch_name_is_confirmed(self):
        self.loop['base'] = self.pr['base']['ref'] = 'release+prod'   # a name git allows
        self.generation = review_receipt.generation_for(self.pr, self.loop, 7, HEAD)
        with ledger.connect(self.sup.db) as con:
            con.execute('UPDATE runs SET generation=?', (self.generation,))
        self.scope = dataclasses.replace(self.scope, generation=self.generation)
        self.ledger = review_receipt.ReceiptLedger(str(self.sup.db), self.run_id, self.generation)
        self.ended_unknown()
        self.listed = [self.review(self.sent, review_id=23)]
        self.assertIn('is on the PR (review 23)', self.sweep()[0])
        self.assertEqual((self.run_row()['state'], self.receipt(), self.posts),
                         ('succeeded', ('confirmed', 23), 1))

    def test_a_found_review_on_a_pr_retargeted_to_any_branch_name_is_not_confirmed(self):
        self.new_ref = 'release+prod'                         # not shown by name, still a branch
        self.assertIn('retargeted to a branch whose name is not shown',
                      self.changed_under_it('retarget-after-post'))

    def test_a_found_review_is_not_settled_while_the_pr_cannot_be_read_whole(self):
        self.ended_unknown()
        self.listed = [self.review(self.sent, review_id=23)]
        pr = self.pr
        partial = {'number': 7, 'state': 'open', 'draft': False}
        no_shas = {**pr, 'base': {'ref': 'main', 'repo': {'full_name': REPO}},
                   'head': {'ref': 'fix-7', 'sha': 'not a sha'}}
        no_state = {k: v for k, v in pr.items() if k != 'state'}  # read as closed by
        no_draft = {k: v for k, v in pr.items() if k != 'draft'}  # ineligibility, as a draft
        odd = [{**pr, 'state': None}, {**pr, 'draft': 'false'}, {**pr, 'base': {'sha': BASE}},
               *({**pr, 'base': {**pr['base'], 'ref': ref}} for ref in ('', ' ', 'a b', 'a..b', '/x', None))]
        # The read fails, or shows no state, draft flag, base or generation plainly.
        for self.pr in (None, partial, no_shas, no_state, no_draft, *odd):
            with self.subTest(pr=self.pr):
                self.assertEqual(self.sweep(), [])
                self.assertEqual((self.run_row()['state'], self.receipt()),
                                 ('uncertain', ('claimed', None)))
                self.assertEqual((self.refreshes, self.posts), ([], 1))
        self.pr = pr                                          # read whole on a later sweep
        self.assertIn('is on the PR (review 23)', self.sweep()[0])
        self.assertEqual(self.receipt(), ('confirmed', 23))

    def test_absent_for_thirty_minutes_of_answered_reads_rearms_and_a_later_request_posts_once(self):
        self.ended_unknown()
        self.assertEqual(self.sweep(), [])                    # the first absent read
        self.assertEqual(self.run_row()['state'], 'uncertain')
        self.absent_for(review_posts.SETTLE_AFTER_S - 60)
        self.assertEqual(self.sweep(), [])
        self.absent_for(review_posts.SETTLE_AFTER_S + 60)
        self.assertIn('never showed up on the PR', self.sweep()[0])
        row = self.run_row()
        self.assertEqual(row['state'], 'failed')
        self.assertTrue(row['error'].startswith(review_posts.SETTLED_ABSENT))
        self.assertIsNone(self.receipt())
        with mock.patch.object(Supervisor, '_spawn'):          # the next request at this head
            again = Supervisor(self.sup.db, fixture_mode=True)
            self.assertEqual(again.submit('d2', REPO, 7, HEAD, 'reviewer'), 'rearmed')
            self.assertEqual(again._claim()[0], self.run_id)
        with ledger.connect(self.sup.db) as con:
            con.execute("UPDATE runs SET state='running', generation=? WHERE id=?",
                        (self.generation, self.run_id))
        self.mode, self.posts = None, 0
        self.assertEqual(self.turn(), 'succeeded')
        self.assertEqual((self.posts, self.receipt()), (1, ('confirmed', 19)))

    def test_a_failed_read_keeps_the_run_held_and_starts_the_thirty_minutes_again(self):
        self.ended_unknown()
        self.sweep()
        self.absent_for(review_posts.SETTLE_AFTER_S + 60)
        self.listed = None                                    # this sweep's read fails
        self.assertEqual(self.sweep(), [])
        self.listed = []
        self.assertEqual(self.sweep(), [])                    # absent again, but only just
        self.assertEqual(self.run_row()['state'], 'uncertain')
        self.assertEqual(self.receipt(), ('claimed', None))

    def test_a_worker_not_known_gone_is_never_read_or_settled(self):
        self.ended_unknown()
        self.listed = [self.review(self.sent)]
        with mock.patch.object(workers, 'process_state', return_value='alive'):
            self.assertEqual(self.sweep(), [])
        self.assertEqual((self.run_row()['state'], self.list_reads), ('uncertain', 5))

    def test_a_review_with_the_mark_but_not_as_sent_is_left_to_the_operator(self):
        self.ended_unknown()
        self.listed = [self.review(self.sent, state='DISMISSED')]
        self.absent_for(review_posts.SETTLE_AFTER_S + 60)
        self.assertEqual(self.sweep(), [])
        self.assertEqual((self.run_row()['state'], self.receipt()), ('uncertain', ('claimed', None)))


class SlotTests(unittest.TestCase):
    """The maintainer's second comment on #3140: only runs whose review post outcome is unknown
    free their slot; every other uncertain run keeps it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'ledger.sqlite'
        self.sup = Supervisor(self.db, fixture_mode=True, fixture_command=['true'],
                              capacity={'reviewer': 2, 'fixer': 1})

    def run_at(self, pr, state='pending', error=None):
        with mock.patch.object(self.sup, '_spawn'):
            self.sup.enqueue(f'd{pr}', 'o/r', pr, f'{pr:x}'.rjust(40, 'a'), 'reviewer')
        with ledger.connect(self.db) as con:
            con.execute('UPDATE runs SET state=?, error=? WHERE delivery=?', (state, error, f'd{pr}'))
            return con.execute('SELECT id FROM runs WHERE delivery=?', (f'd{pr}',)).fetchone()[0]

    def claimed(self):
        claim = self.sup._claim()
        return claim[0] if claim else None

    def test_review_posts_of_unknown_outcome_in_every_slot_leave_room_for_another_pr(self):
        for pr in (1, 2):
            self.run_at(pr, 'uncertain', review_posts.UNKNOWN + 'review outcome uncertain')
        queued = self.run_at(3)
        self.assertEqual(self.claimed(), queued)

    def test_any_other_uncertain_run_keeps_its_slot_beside_a_review_post(self):
        self.run_at(1, 'uncertain', review_posts.UNKNOWN + 'review outcome uncertain')
        self.run_at(2, 'uncertain', 'launch outcome unknown: no exit proof')
        third = self.run_at(3)
        self.assertEqual(self.claimed(), third)               # 1 of 2: the launch only
        with ledger.connect(self.db) as con:                  # a worker that may be alive
            con.execute("UPDATE runs SET state='uncertain', error='lease lost' WHERE id=?",
                        (third,))
        self.run_at(4)
        self.assertIsNone(self.claimed())                     # 2 of 2, the review post aside

if __name__ == '__main__':
    unittest.main()
