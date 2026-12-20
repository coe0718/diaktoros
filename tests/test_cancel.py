"""Issue #1148: `hermes dk cancel` stops a queued, blocked, waiting or running isolated run.

Real SQLite ledger and real fixture child processes; the worker runs in-process (a thread for
a running turn) so the test controls time. Nothing here launches Hermes, a sandbox or a
network call.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from diaktoros import cancel_action, contained, retry_action, run_supervisor
from diaktoros.state import ledger
from diaktoros.run_supervisor import views
from diaktoros.run_supervisor import OPERATOR_CANCEL, OPERATOR_STOPPED, Supervisor

HEAD = 'a' * 40
OLD = 'b' * 40
REPO = 'o/r'
LOOP = {'id': 'loop', 'repo': REPO}
# A child that writes its pid, optionally records a write-ahead receipt, then runs until killed
# (or exits with the given code after a short while).
CHILD = r'''
import os, sqlite3, sys, time
db, mode, code = sys.argv[1], sys.argv[2], int(sys.argv[3])
with open(db + '.launches', 'a') as f:
    f.write('%d\n' % os.getpid())
con = sqlite3.connect(db, timeout=10)
row = None
for _ in range(1000):
    row = con.execute("SELECT id FROM runs WHERE state='running'").fetchone()
    if row:
        break
    time.sleep(0.01)
if mode == 'wrote':
    # What the broker commits after a confirmed review POST.
    con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created) "
                "VALUES(?,?,?,?,?)", (row[0], 'confirmed', 'g', 1, 0))
    con.commit()
con.close()
time.sleep(60 if mode != 'quick' else 0.3)
sys.exit(code)
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'ledger.sqlite'
        (self.root / 'child.py').write_text(CHILD)
        env = patch.dict(os.environ, {'HERMES_HOME': str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def sup(self, mode='run', code=0):
        # A short lease makes the heartbeat (and so the cancel read) beat every second.
        sup = Supervisor(self.db, fixture_mode=True, lease_seconds=3, fixture_command=[
            sys.executable, str(self.root / 'child.py'), str(self.db), mode, str(code)])
        sup._spawn = lambda: None          # the test drives the worker in-process
        return sup

    def launched(self):
        path = Path(str(self.db) + '.launches')
        return [int(pid) for pid in path.read_text().split()] if path.exists() else []

    def wait_for(self, sup, delivery, states, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if sup.get(delivery)['state'] in states:
                return sup.get(delivery)
            time.sleep(0.05)
        self.fail(f"run never reached {states}: {sup.get(delivery)['state']}")

    def running(self, sup, delivery='d', seat='reviewer'):
        """Submit a run and start its worker in a thread; return once its turn is running."""
        sup.submit(delivery, REPO, 1, HEAD, seat)
        worker = threading.Thread(target=sup._run_one, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 30)
        self.wait_for(sup, delivery, ('running',))
        deadline = time.monotonic() + 10
        while not self.launched() and time.monotonic() < deadline:
            time.sleep(0.05)
        return worker

    def set_state(self, delivery, state, **extra):
        with ledger.connect(self.db) as con:
            sets = ', '.join(['state=?'] + [f'{k}=?' for k in extra])
            con.execute(f"UPDATE runs SET {sets} WHERE delivery=?",
                        (state, *extra.values(), delivery))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie (exited, not yet reaped by a parent other than us) is not a live turn.
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().split(')')[-1].split()[0] != 'Z'
    except OSError:
        if sys.platform == 'darwin':
            status = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'stat='],
                                    capture_output=True, text=True, check=False).stdout.strip()
            return bool(status) and not status.startswith('Z')
        return False


class NotStarted(Base):
    def test_a_waiting_run_is_cancelled_and_no_redelivery_or_sweep_rearms_it(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        self.set_state('d', 'waiting', retry_at=0, error='turn exited with status 3')
        run_id = sup.get('d')['id']
        self.assertEqual(sup.cancel(run_id), {'was': 'waiting', 'state': 'cancelled'})
        row = sup.get('d')
        self.assertEqual((row['state'], row['error'], row['retry_at']),
                         ('cancelled', OPERATOR_CANCEL, None))
        # A redelivered event for the same head, and the sweep, leave it cancelled.
        outcome = sup.submit('redelivery', REPO, 1, HEAD, 'reviewer')
        self.assertTrue(outcome.startswith('duplicate cancelled: cancelled by an operator'), outcome)
        sup.recover()
        self.assertEqual(sup.get('d')['state'], 'cancelled')
        sup._run_one()
        self.assertEqual(self.launched(), [], 'a cancelled run never launches')
        # A new head still queues normally.
        self.assertEqual(sup.submit('new-head', REPO, 1, OLD, 'reviewer'), 'enqueued')
        # And `retry` re-arms it on purpose.
        self.assertEqual(sup.retry(run_id), 'pending')

    def test_a_waiting_run_with_a_write_ahead_record_is_quarantined_not_cancelled(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        run_id = sup.get('d')['id']
        self.set_state('d', 'waiting')
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created) "
                        "VALUES(?,?,?,?,?)", (run_id, 'confirmed', 'g', 1, 0))
        self.assertEqual(sup.cancel(run_id), {'was': 'waiting', 'state': 'uncertain'})
        self.assertIn('after it may have written (review receipt confirmed)', sup.get('d')['error'])

    def test_a_blocked_run_with_a_write_ahead_record_is_quarantined_not_cancelled(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        run_id = sup.get('d')['id']
        self.set_state('d', 'blocked')
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created) "
                        "VALUES(?,?,?,?,?)", (run_id, 'confirmed', 'g', 1, 0))
        self.assertEqual(sup.cancel(run_id), {'was': 'blocked', 'state': 'uncertain'})
        self.assertIn('after it may have written', sup.get('d')['error'])

    def test_the_docs_name_the_uncertain_exception_for_a_not_started_run(self):
        root = Path(__file__).resolve().parents[1]
        section = (root / 'docs' / 'commands.md').read_text().split('### cancel', 1)[1]
        bullet = section.split('- **Launching or running:**', 1)[0]
        self.assertIn('write-ahead record', bullet)
        self.assertIn('uncertain', bullet)
        self.assertIn('write-ahead record', cancel_action.__doc__)
        self.assertIn('uncertain', cancel_action.__doc__.split('A launching', 1)[0])

    def test_the_docs_name_every_write_ahead_record_kind(self):
        # #1672: the quarantine covers every kind ``write_records`` checks, not only the three
        # PR-seat records. A kind added there without a phrase here fails the first assert.
        phrases = {'runs': 'a push intent or confirmation', 'review_receipts': 'a review receipt',
                   'rulings': 'a ruling', 'disputes': 'a dispute',
                   'declines': 'a CI-fix or conflict-resolution decline',
                   'fixer_answers': "a fixer's answers comment",
                   'triage_results': 'a triage result', 'issue_fixes': 'an issue fix',
                   'filed_issues': 'a reviewer-filed issue whose outcome is unknown'}
        doc = run_supervisor.write_records.__doc__
        tables = set(re.findall(r'^\s*- ``(\w+)``', doc, re.M))
        self.assertEqual(tables, set(phrases))
        root = Path(__file__).resolve().parents[1]
        section = (root / 'docs' / 'commands.md').read_text().split('### cancel', 1)[1]
        bullet = section.split('- **Launching or running:**', 1)[0]
        retry = (root / 'docs' / 'operations.md').read_text().split('`--seat` restricts', 1)[1]
        texts = {'commands.md': bullet, 'cancel_action': cancel_action.__doc__,
                 'operations.md': retry.split('\n\n', 1)[0]}
        for name, text in texts.items():
            flat = ' '.join(text.split())
            for phrase in phrases.values():
                self.assertIn(phrase, flat, name)

    def test_a_pending_run_is_cancelled(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        self.assertEqual(sup.cancel(sup.get('d')['id'])['state'], 'cancelled')
        sup._run_one()
        self.assertEqual(self.launched(), [])

    def test_a_blocked_run_is_cancelled(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        self.set_state('d', 'blocked')
        self.assertEqual(sup.cancel(sup.get('d')['id']), {'was': 'blocked', 'state': 'cancelled'})
        sup._run_one()
        self.assertEqual(self.launched(), [])

    def test_the_docs_and_docstring_list_every_state_cancelled_at_once(self):
        root = Path(__file__).resolve().parent.parent
        listing = ', '.join(run_supervisor.CANCEL_AT_ONCE)
        self.assertIn(f'**Not started yet** ({listing})', (root / 'docs' / 'commands.md').read_text())
        doc = ' '.join(cancel_action.__doc__.split())
        self.assertIn(f'has not started ({listing}) is cancelled at once', doc)

    def test_every_summary_sentence_names_the_blocked_state(self):
        root = Path(__file__).resolve().parent.parent
        import argparse
        from diaktoros.cli import operations
        import contextlib
        import io
        parent = argparse.ArgumentParser(prog='dk')
        sub = parent.add_subparsers()
        operations.add_cancel(sub)
        helps = {a.dest: a.help for a in sub._choices_actions}
        self.assertIn('blocked', helps['cancel'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            parent.parse_args(['cancel', '--help'])
        self.assertIn('blocked', ' '.join(out.getvalue().split()))
        self.assertIn('blocked', ' '.join(operations.cmd_cancel.__doc__.split()).split('(#')[0])
        # The capability table moved from README.md to the documentation map (#3255).
        readme = [ln for ln in (root / 'docs' / 'README.md').read_text().splitlines()
                  if '`hermes dk cancel`' in ln]
        self.assertTrue(readme)
        self.assertTrue(all('blocked' in ln for ln in readme), readme)
        text = (root / 'docs' / 'commands.md').read_text()
        row = [ln for ln in text.splitlines() if ln.endswith('[`cancel`](#cancel) |')]
        self.assertEqual(len(row), 1)
        self.assertIn('blocked', row[0])
        section = text.split('### cancel\n', 1)[1].split('\n\n', 1)[0]
        self.assertIn('blocked', section)

    def test_module_docstring_names_the_blocked_state(self):
        first = ' '.join(sys.modules[__name__].__doc__.split()).split(' isolated run')[0]
        self.assertIn('blocked', first)

    def test_a_claimed_run_is_cancelled_and_its_worker_never_launches_it(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        claim = sup._claim()
        self.assertIsNotNone(claim)
        self.assertEqual(sup.cancel(claim[0]), {'was': 'claimed', 'state': 'cancelled'})
        # The worker carries on from its claim: the launch finds the claim gone.
        with patch.object(sup, '_claim', return_value=claim):
            sup._run_one()
        self.assertEqual(self.launched(), [])
        self.assertEqual(sup.get('d')['state'], 'cancelled')

    def test_a_finished_run_is_refused_with_its_state(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        for state in ('succeeded', 'failed', 'cancelled', 'uncertain'):
            self.set_state('d', state)
            with self.assertRaises(ValueError) as caught:
                sup.cancel(sup.get('d')['id'])
            self.assertIn(f'run is {state}', str(caught.exception))
            self.assertEqual(sup.get('d')['state'], state)

    def test_status_lists_it_as_an_operator_cancel_with_the_retry(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        sup.cancel(sup.get('d')['id'])
        [row] = sup.status(REPO, 1)
        self.assertEqual((row['state'], row['error']), ('cancelled', OPERATOR_CANCEL))
        step = views.next_step(row, 'loop')
        self.assertIn('cancelled by an operator', step)
        self.assertIn('hermes dk retry --loop loop --pr 1 --seat reviewer', step)
        self.assertNotIn('failed', views.describe_run(row, 'loop').split(' — ')[0])

    def test_the_retry_named_for_an_operator_cancel_re_arms_that_row(self):
        # #2786: a newer failed run at another head is what an unpinned retry would pick, so
        # the step `status` and `explain` give names the cancelled row's own run.
        sup = self.sup()
        sup.submit('d', REPO, 1, OLD, 'reviewer')
        cancelled = sup.get('d')['id']
        sup.cancel(cancelled)
        sup.submit('e', REPO, 1, HEAD, 'reviewer')
        self.set_state('e', 'failed', error='boom')
        with sup._connect() as con:      # the view scoped to the cancelled row's head
            [row] = views.runs_view(con, REPO, 1, head=OLD)
            self.assertIn(f'--seat reviewer --run {cancelled}', views.next_step(row, 'loop'))
            unpinned = retry_action.plan(con, REPO, 1, 'reviewer')['rearmable']
            pinned = retry_action.plan(con, REPO, 1, 'reviewer', run_id=cancelled)['rearmable']
        self.assertEqual([r['id'] for r in unpinned], [sup.get('e')['id']])
        self.assertEqual([r['id'] for r in pinned], [cancelled])

    def test_retry_rearms_an_operator_cancel_and_clears_the_stop_request(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        run_id = sup.get('d')['id']
        sup.cancel(run_id)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (run_id,))
        with sup._connect() as con:
            self.assertEqual([r['id'] for r in retry_action.plan(con, REPO, 1)['rearmable']],
                             [run_id])
        self.assertEqual(sup.retry(run_id), 'pending')
        self.assertIsNone(sup.get('d')['cancel_requested'])


class Running(Base):
    def test_a_running_turn_is_stopped_and_the_run_cancelled(self):
        sup = self.sup()
        worker = self.running(sup)
        [pid] = self.launched()
        self.assertTrue(alive(pid))
        self.assertEqual(sup.cancel(sup.get('d')['id']), {'was': 'running', 'state': 'stopping'})
        row = self.wait_for(sup, 'd', ('cancelled', 'uncertain', 'failed', 'waiting', 'succeeded'))
        worker.join(10)
        self.assertEqual((row['state'], row['error']), ('cancelled', OPERATOR_STOPPED))
        self.assertFalse(alive(pid), 'the turn\'s process was stopped')
        self.assertIsNone(row['retry_at'])
        # A redelivery never re-arms the stopped run.
        self.assertIn('cancelled by an operator', sup.submit('again', REPO, 1, HEAD, 'reviewer'))

    def test_a_running_turn_with_a_write_ahead_record_becomes_uncertain(self):
        sup = self.sup(mode='wrote')
        worker = self.running(sup)
        sup.cancel(sup.get('d')['id'])
        row = self.wait_for(sup, 'd', ('cancelled', 'uncertain', 'failed', 'waiting', 'succeeded'))
        worker.join(10)
        self.assertEqual(row['state'], 'uncertain')
        self.assertIn('after it may have written (review receipt confirmed)', row['error'])
        self.assertIn('never replayed', row['error'])

    def test_a_turn_that_fails_on_its_own_after_the_request_is_cancelled_not_retried(self):
        # The turn ends (non-zero) before the heartbeat reads the request: still the operator's.
        sup = self.sup(mode='quick', code=3)
        with patch.object(sup, '_heartbeat', lambda *a: None):
            sup.submit('d', REPO, 1, HEAD, 'reviewer')
            worker = threading.Thread(target=sup._run_one, daemon=True)
            worker.start()
            self.wait_for(sup, 'd', ('running',))
            sup.cancel(sup.get('d')['id'])
            worker.join(20)
        row = sup.get('d')
        self.assertEqual((row['state'], row['error'], row['retry_at']),
                         ('cancelled', OPERATOR_STOPPED, None))

    def test_a_turn_that_succeeds_before_the_stop_stays_succeeded(self):
        sup = self.sup(mode='quick', code=0)
        with patch.object(sup, '_heartbeat', lambda *a: None):
            sup.submit('d', REPO, 1, HEAD, 'reviewer')
            worker = threading.Thread(target=sup._run_one, daemon=True)
            worker.start()
            self.wait_for(sup, 'd', ('running',))
            sup.cancel(sup.get('d')['id'])
            worker.join(20)
        self.assertEqual(sup.get('d')['state'], 'succeeded')


class LostWorker(Base):
    """#1461: a stop request on a run whose worker is gone is ended by recover()."""

    def dead_pid(self):
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        child.wait()
        return child.pid

    def lost(self, pid=None, seat='reviewer', turn_key='', **extra):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, seat, turn_key=turn_key)
        if pid is None:
            # A launch stamp, as _run_one writes it: the attempt a claim or marker names.
            pid = self.dead_pid()
            extra.setdefault('launch_intent', time.time() - 120)
        self.set_state('d', 'running', owner='gone', pid=pid, lease=time.time() - 60, **extra)
        run_id = sup.get('d')['id']
        self.assertEqual(sup.cancel(run_id), {'was': 'running', 'state': 'stopping'})
        return sup, run_id

    def test_recover_cancels_a_lost_run_with_no_write_record(self):
        sup, run_id = self.lost()
        sup.recover()
        row = sup.get('d')
        self.assertEqual((row['state'], row['error']), ('cancelled', OPERATOR_CANCEL))
        self.assertIsNotNone(row['finished'])
        self.assertIn('cancelled by an operator', views.next_step(sup.status(REPO, 1)[0], 'loop'))
        self.assertEqual(sup.retry(run_id), 'pending')

    def test_recover_names_the_cancel_when_a_lost_run_has_a_write_record(self):
        sup, run_id = self.lost()
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created) "
                        "VALUES(?,?,?,?,?)", (run_id, 'confirmed', 'g', 1, 0))
        sup.recover()
        row = sup.get('d')
        self.assertEqual(row['state'], 'uncertain')
        self.assertIn(OPERATOR_CANCEL, row['error'])
        self.assertIn('review receipt confirmed', row['error'])

    def test_recover_keeps_the_push_quarantine_for_a_lost_run_with_a_push_intent(self):
        sup, _ = self.lost(push_intent='x')
        sup.recover()
        row = sup.get('d')
        self.assertEqual(row['state'], 'uncertain')
        self.assertTrue(row['error'].startswith('post-write push quarantine: '))

    def test_recover_still_quarantines_a_lost_run_nobody_cancelled(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        self.set_state('d', 'running', owner='gone', pid=self.dead_pid(), lease=time.time() - 60)
        sup.recover()
        self.assertEqual((sup.get('d')['state'], sup.get('d')['error']),
                         ('uncertain', 'worker lost after launch intent'))

    def test_recover_keeps_the_quarantine_while_the_lost_runs_process_is_alive(self):
        # The heartbeat can fail while the turn runs: an expired lease is not a stopped child.
        live = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                start_new_session=True)
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        sup, run_id = self.lost(pid=live.pid)
        sup.recover()
        row = sup.get('d')
        self.assertEqual((row['state'], row['error']), ('uncertain', 'worker lost after launch intent'))
        self.assertIsNone(live.poll())
        with self.assertRaises(ValueError):
            sup.retry(run_id)

    def test_recover_keeps_the_quarantine_when_no_process_was_recorded(self):
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        self.set_state('d', 'launching', owner='gone', lease=time.time() - 60)
        sup.cancel(sup.get('d')['id'])
        sup.recover()
        self.assertEqual(sup.get('d')['state'], 'uncertain')

    def test_recover_leaves_a_live_cancelled_run_to_its_worker(self):
        sup, _ = self.lost()
        self.set_state('d', 'running', lease=time.time() + 60)
        sup.recover()
        self.assertEqual(sup.get('d')['state'], 'running')

    def loop_state(self, **extra):
        """A configured loop for REPO, with its state files under the test's directory."""
        from diaktoros import config, state as state_mod
        loop = dict(LOOP, state_dir=str(self.root / 'state'), **extra)
        by_repo = patch.object(config, 'by_repo', return_value=loop)
        by_repo.start()
        self.addCleanup(by_repo.stop)
        return state_mod.state_for(loop)

    def test_recover_frees_the_seat_claim_of_a_lost_run_it_cancels(self):
        # #1767: the worker frees its claim at the end of its turn; a lost one never gets there.
        from diaktoros.run_supervisor import claims
        st = self.loop_state()
        sup, run_id = self.lost()
        claim = claims.claim_seat(st.loop, sup.get('d'), 600.0)
        self.assertIsNotNone(claim)
        self.assertIn(f'{REPO}#1', st.live_locks('reviewer'))
        self.assertTrue(st.inflight(f'review:1:{HEAD}'))
        sup.recover()
        self.assertEqual(sup.get('d')['state'], 'cancelled')
        self.assertNotIn(f'{REPO}#1', st.live_locks('reviewer'))
        self.assertFalse(st.inflight(f'review:1:{HEAD}'))

    def test_recover_keeps_the_claim_of_a_lost_run_it_quarantines(self):
        # A write record makes it uncertain: the claim stays until an operator reconciles it.
        from diaktoros.run_supervisor import claims
        st = self.loop_state()
        sup, run_id = self.lost()
        claims.claim_seat(st.loop, sup.get('d'), 600.0)
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created) "
                        "VALUES(?,?,?,?,?)", (run_id, 'confirmed', 'g', 1, 0))
        sup.recover()
        self.assertEqual(sup.get('d')['state'], 'uncertain')
        self.assertIn(f'{REPO}#1', st.live_locks('reviewer'))

    def breach_marker(self, st):
        """An ``awaiting-adjudication`` marker for PR 1 at HEAD, round 3."""
        import json
        st.dir.mkdir(parents=True, exist_ok=True)
        st.breach.write_text(json.dumps({f'{REPO}#1': {
            'pr': 1, 'head': HEAD, 'rounds': 3, 'status': 'awaiting-adjudication'}}))

    @staticmethod
    def launch(st, row, start=True):
        """What a worker's launch of ``row`` holds, as ``_production_turn`` and
        ``_prepare_verdict_launch`` take them: its seat claim, then (unless it dies before,
        ``start=False``) the marker, both stamped with this launch's attempt."""
        from diaktoros.run_supervisor import claims
        claim = claims.claim_seat(st.loop, row, 600.0)
        started = (st.breach_start(row['pr'], row['head'], 3,
                                   attempt=claims.attempt_of(row['id'], row['launch_intent']))
                   if start else None)
        return claim, started

    def test_recover_hands_back_the_breach_marker_of_a_lost_adjudicator_it_cancels(self):
        # #1767: the ruling was marked 'adjudicating' before launch; a cancelled lost turn made
        # none, so its retry must be able to start the marker again.
        st = self.loop_state()
        self.breach_marker(st)
        sup, run_id = self.lost(seat='adjudicator', turn_key='breach:3')
        claim, started = self.launch(st, sup.get('d'))
        self.assertIsNotNone(started)
        sup.recover()
        self.assertEqual((sup.get('d')['state'], sup.get('d')['error']),
                         ('cancelled', OPERATOR_CANCEL))
        self.assertEqual(st.breach_get(1)['status'], 'awaiting-adjudication')
        self.assertNotIn(f'{REPO}#1', st.live_locks('adjudicator'))
        self.assertEqual(sup.retry(run_id), 'pending')
        self.assertIsNotNone(st.breach_start(1, HEAD, 3))     # the retried turn's launch step

    def test_recover_late_cleanup_keeps_a_retried_attempts_claim_and_marker(self):
        # Review F1 on #2600: recover() cleans up after its COMMIT, so the operator's retry can
        # relaunch the same run id first. The late cleanup must leave the retry's claim and its
        # 'adjudicating' marker alone. Deterministic: recover's cleanup is paused at its
        # call, the retry is relaunched, then the real cleanup runs. The lost attempt took its
        # seat (turns.py, _production_turn) and died before breach_start, as in the review.
        from diaktoros.run_supervisor import workers
        st = self.loop_state()
        self.breach_marker(st)
        sup, run_id = self.lost(seat='adjudicator', turn_key='breach:3')
        self.assertIsNotNone(self.launch(st, sup.get('d'), start=False)[0])
        real = workers._end_lost_cancel
        retried = {}

        def retry_first(row):
            self.assertEqual(sup.retry(run_id), 'pending')
            self.set_state('d', 'running', owner='w2', pid=os.getpid(),
                           launch_intent=time.time(), lease=time.time() + 600)
            retried['claim'], retried['started'] = self.launch(st, sup.get('d'))
            real(row)

        with patch.object(workers, '_end_lost_cancel', retry_first):
            sup.recover()
        self.assertIsNotNone(retried['claim'])
        self.assertIsNotNone(retried['started'])
        self.assertEqual(sup.get('d')['state'], 'running')
        self.assertEqual(st.breach_get(1)['status'], 'adjudicating',
                         "the retry's ruling is out: its marker is not handed back")
        self.assertIsNone(st.breach_start(1, HEAD, 3), 'no second adjudication can start')
        self.assertEqual(st.live_locks('adjudicator').get(f'{REPO}#1', {}).get('run'), run_id,
                         "the retry's seat claim is kept")
        # And the retry's own end still frees what it holds.
        from diaktoros.run_supervisor import claims
        claims.release_seat(retried['claim'], 'failed')
        self.assertNotIn(f'{REPO}#1', st.live_locks('adjudicator'))

    def test_recover_leaves_a_marker_the_lost_attempt_never_started(self):
        # Review F2 on #2600: the lost worker died before its breach_start, and another actor
        # (a legacy gateway route, or another launch) started the marker. Recovery must not
        # hand that actor's ruling back.
        st = self.loop_state()
        self.breach_marker(st)
        sup, run_id = self.lost(seat='adjudicator', turn_key='breach:3')
        self.assertIsNotNone(st.breach_claim(1, HEAD))        # the gateway's claim
        sup.recover()
        self.assertEqual(sup.get('d')['state'], 'cancelled')
        self.assertEqual(st.breach_get(1)['status'], 'adjudicating')
        self.assertIsNone(st.breach_start(1, HEAD, 3), 'no second adjudication can start')

    def test_recover_leaves_a_marker_another_launch_started(self):
        # F2, the isolated-run side: another launch stamped the marker as its own.
        st = self.loop_state()
        self.breach_marker(st)
        sup, run_id = self.lost(seat='adjudicator', turn_key='breach:3')
        self.assertIsNotNone(st.breach_start(1, HEAD, 3, attempt='other@1.0'))
        sup.recover()
        self.assertEqual(sup.get('d')['state'], 'cancelled')
        self.assertEqual(st.breach_get(1)['status'], 'adjudicating')
        self.assertIsNone(st.breach_start(1, HEAD, 3), 'no second adjudication can start')

    def retry_after_release(self, st, sup, run_id, retried, via_retry=True):
        """Patch ``LoopState.release_if`` so that, the first time a release returns, the run is
        relaunched (its new claim and in-flight mark taken, after an operator's ``retry`` when
        ``via_retry``) before the caller goes on: the review's interleaving (F3 on #2600),
        between the release and the mark's clear."""
        from diaktoros import state as state_mod
        real = state_mod.LoopState.release_if

        def release_then_retry(this, *a, **kw):
            released = real(this, *a, **kw)
            if not retried:
                retried['released'] = released
                if via_retry:
                    self.assertEqual(sup.retry(run_id), 'pending')
                self.set_state('d', 'running', owner='w2', pid=os.getpid(),
                               launch_intent=time.time() + 1, lease=time.time() + 600)
                retried['claim'] = self.launch(st, sup.get('d'), start=False)[0]
                retried['marked'] = st.inflight(retried['claim'][4])
            return released
        return patch.object(state_mod.LoopState, 'release_if', release_then_retry)

    def check_late_cleanup_keeps_the_retrys_mark(self, seat):
        """Review F3 on #2600: the old attempt's release and its mark's clear were two lock
        holds, so a retry that claimed and marked the head between them lost its new mark, the
        one the gates read to refuse a duplicate launch. Driven through ``recover()``."""
        st = self.loop_state(unattended_fixer_push=True)     # a fixer's retry needs the opt-in
        sup, run_id = self.lost(seat=seat)
        self.assertIsNotNone(self.launch(st, sup.get('d'), start=False)[0])
        retried = {}
        with self.retry_after_release(st, sup, run_id, retried):
            sup.recover()
        mark = retried['claim'][4]
        self.assertEqual(mark, f"{'review' if seat == 'reviewer' else 'fix'}:1:{HEAD}")
        self.assertTrue(retried['released'], "the lost attempt's claim was released")
        self.assertTrue(retried['marked'])
        self.assertEqual(st.live_locks(seat).get(f'{REPO}#1', {}).get('attempt'),
                         retried['claim'][6], "the retry's claim is kept")
        self.assertTrue(st.inflight(mark), "the retry's in-flight mark is kept")

    def test_recover_late_cleanup_keeps_a_retried_reviewers_in_flight_mark(self):
        self.check_late_cleanup_keeps_the_retrys_mark('reviewer')

    def test_recover_late_cleanup_keeps_a_retried_fixers_in_flight_mark(self):
        self.check_late_cleanup_keeps_the_retrys_mark('fixer')

    def test_a_workers_late_release_keeps_its_retrys_in_flight_mark(self):
        # F3, the worker's own end (claims.release_seat, turns.py _production_finish): the
        # same split release had the same window.
        from diaktoros.run_supervisor import claims
        st = self.loop_state()
        sup, run_id = self.lost()
        old = self.launch(st, sup.get('d'), start=False)[0]
        retried = {}
        with self.retry_after_release(st, sup, run_id, retried, via_retry=False):
            claims.release_seat(old, 'failed')
        self.assertTrue(retried['released'])
        self.assertTrue(st.inflight(f'review:1:{HEAD}'), "the retry's in-flight mark is kept")
        self.assertIn(f'{REPO}#1', st.live_locks('reviewer'))


class Selection(Base):
    def test_pr_and_seat_pick_only_that_seats_run(self):
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        sup.submit('f', REPO, 1, HEAD, 'fixer')
        result = cancel_action.perform(LOOP, pr=1, seat='fixer', ledger=self.db)
        self.assertEqual([(e['seat'], e['state']) for e in result['cancelled']],
                         [('fixer', 'cancelled')])
        self.assertEqual(sup.get('r')['state'], 'pending')
        self.assertEqual(sup.get('f')['state'], 'cancelled')

    def test_pr_alone_cancels_every_open_run_at_the_current_head_and_lists_them(self):
        sup = self.sup()
        sup.submit('old', REPO, 1, OLD, 'reviewer')
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        sup.submit('s', REPO, 1, HEAD, 'shadow')
        sup.submit('done', REPO, 1, HEAD, 'fixer')
        self.set_state('done', 'succeeded')
        result = cancel_action.perform(LOOP, pr=1, ledger=self.db, resolve_head=lambda: HEAD)
        self.assertEqual(sorted(e['seat'] for e in result['cancelled']), ['reviewer', 'shadow'])
        self.assertEqual([(e['seat'], e['head7']) for e in result['left']],
                         [('reviewer', OLD[:7])])
        self.assertEqual(sup.get('old')['state'], 'pending')
        self.assertEqual(sup.get('done')['state'], 'succeeded')
        printed = '\n'.join(cancel_action.lines(result))
        self.assertIn(f'reviewer #1 @ {HEAD[:7]} cancelled (was pending)', printed)
        self.assertIn('hermes dk retry --loop loop --pr 1 --seat shadow', printed)
        self.assertIn('left alone', printed)

    def test_a_run_id_from_another_repo_or_a_finished_run_is_refused(self):
        sup = self.sup()
        sup.submit('d', 'x/y', 1, HEAD, 'reviewer')
        result = cancel_action.perform(LOOP, run_id=sup.get('d')['id'], ledger=self.db)
        self.assertIn('no run', result['message'])
        self.assertEqual(sup.get('d')['state'], 'pending')
        sup.submit('e', REPO, 2, HEAD, 'reviewer')
        self.set_state('e', 'succeeded')
        result = cancel_action.perform(LOOP, run_id=sup.get('e')['id'], ledger=self.db)
        self.assertFalse(result['ok'])
        self.assertIn('run is succeeded', result['refused'][0]['reason'])

    def test_a_confirmation_that_no_longer_matches_cancels_nothing(self):
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        with sup._connect() as con:
            shown = cancel_action.snapshot(cancel_action.plan(con, REPO, 1))
        sup.submit('f', REPO, 1, HEAD, 'fixer')          # a new run since the preview
        result = cancel_action.perform(LOOP, pr=1, ledger=self.db, expected=shown)
        self.assertIn('changed since you confirmed', result['message'])
        self.assertEqual((sup.get('r')['state'], sup.get('f')['state']), ('pending', 'pending'))

    def test_a_cancel_is_recorded_as_an_operator_step(self):
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        cancel_action.perform(LOOP, pr=1, ledger=self.db)
        with ledger.connect(self.db) as con:
            actions = [r[0] for r in con.execute("SELECT action FROM operator_actions")]
        self.assertEqual(actions, ['cancel'])


class Cli(Base):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                patch('diaktoros.config.load_id', return_value=LOOP), \
                patch('diaktoros.cli.operations._ledger_path', return_value=self.db), \
                patch('diaktoros.gh.pr', return_value={'head': {'sha': HEAD}}):
            from diaktoros.cli import operations
            args = SimpleNamespace(loop='loop', run=None, pr=None, seat=None)
            for key, value in zip(argv[::2], argv[1::2], strict=True):   # a name with no value:
                setattr(args, key, value)                                # refused, not dropped
            code = operations.cmd_cancel(args)
        return code, out.getvalue()

    def test_the_helper_refuses_a_name_given_no_value(self):
        """``run_cli('pr')`` used to run the command with no ``pr`` at all and report its
        answer for that: a test that forgot a value tested something else (review of #3144)."""
        for argv in (("pr",), ("pr", 7, "seat")):
            with self.assertRaises(ValueError), \
                    patch('diaktoros.cli.operations.cmd_cancel') as command:
                self.run_cli(*argv)
            command.assert_not_called()

    def test_the_command_cancels_and_says_how_to_rearm(self):
        sup = self.sup()
        sup.submit('r', REPO, 7, HEAD, 'reviewer')
        code, out = self.run_cli('pr', 7)
        self.assertEqual(code, 0)
        self.assertIn(f'[loop] reviewer #7 @ {HEAD[:7]} cancelled (was pending)', out)
        self.assertIn('hermes dk retry --loop loop --pr 7 --seat reviewer', out)

    def test_the_command_prints_the_write_evidence_for_a_not_started_run_it_quarantines(self):
        sup = self.sup()
        sup.submit('r', REPO, 7, HEAD, 'reviewer')
        run_id = sup.get('r')['id']
        self.set_state('r', 'blocked', error='blocked: waiting on something else')
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created) "
                        "VALUES(?,?,?,?,?)", (run_id, 'confirmed', 'g', 1, 0))
        code, out = self.run_cli('run', run_id)
        self.assertIn('stopped (was blocked) but it may have written: ', out)
        self.assertIn('after it may have written (review receipt confirmed)', out)
        self.assertNotIn('waiting on something else', out)

    def test_the_command_refuses_a_finished_run_by_state(self):
        sup = self.sup()
        sup.submit('r', REPO, 7, HEAD, 'reviewer')
        self.set_state('r', 'succeeded')
        code, out = self.run_cli('run', sup.get('r')['id'])
        self.assertEqual(code, 2)
        self.assertIn('not cancelled: run is succeeded', out)

    def test_the_command_waits_for_a_running_turn_and_prints_how_it_ended(self):
        # #1460: cmd_cancel's bounded wait (cancel_action._final) reads the worker's end back.
        sup = self.sup()
        worker = self.running(sup)
        [pid] = self.launched()
        code, out = self.run_cli('pr', 1)
        worker.join(10)
        self.assertEqual(code, 0)
        self.assertIn(f'[loop] reviewer #1 @ {HEAD[:7]} cancelled (was running); re-arm it on '
                      'purpose: hermes dk retry --loop loop --pr 1 --seat reviewer '
                      f"--run {sup.get('d')['id']}", out)      # pinned to this run (#2786)
        self.assertNotIn('stop requested', out)
        self.assertEqual(sup.get('d')['state'], 'cancelled')
        self.assertFalse(alive(pid), 'the turn\'s process was stopped')

    def test_the_wait_is_bounded_when_the_worker_never_stops_the_turn(self):
        # #1460: a running run with no worker to stop it stays `stopping`; the wait still ends.
        sup = self.sup()
        sup.submit('d', REPO, 1, HEAD, 'reviewer')
        self.set_state('d', 'running')
        with patch.object(cancel_action, 'STOP_WAIT_S', 1.0):
            started = time.monotonic()
            code, out = self.run_cli('pr', 1)
            elapsed = time.monotonic() - started
        # It waited (cmd_cancel passes STOP_WAIT_S), and the wait ended at its bound.
        self.assertGreaterEqual(elapsed, 1.0)
        self.assertLess(elapsed, 10)
        self.assertEqual(code, 0)
        self.assertIn(f'[loop] reviewer #1 @ {HEAD[:7]} stop requested (was running): the worker '
                      'has not stopped the turn yet; `hermes dk explain --loop loop --pr 1` '
                      'follows it', out)
        self.assertEqual(sup.get('d')['state'], 'running')

    def test_the_parser_has_cancel(self):
        import argparse
        from diaktoros.cli import operations
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers()
        operations.add_cancel(sub)
        args = parser.parse_args(['cancel', '--loop', 'l', '--pr', '3', '--seat', 'shadow'])
        self.assertEqual((args.pr, args.seat, args.func), (3, 'shadow', operations.cmd_cancel))


class Sandbox(unittest.TestCase):
    """The production stop: contained's wait kills the sandbox's process group (#1148)."""

    def test_a_set_stop_kills_the_process_group_and_raises_stopped(self):
        with tempfile.TemporaryDirectory() as home:
            pidfile = Path(home) / 'pid'
            argv = [sys.executable, '-c',
                    f"import os,time; open({str(pidfile)!r},'w').write(str(os.getpid())); "
                    "print('working', flush=True); time.sleep(60)"]
            stop = threading.Event()
            threading.Timer(0.5, stop.set).start()
            started = time.monotonic()
            with patch.object(contained, 'command', lambda **kw: argv), \
                    self.assertRaises(contained.Stopped) as caught:
                contained._run(timeout=60, stop=stop, home=home)
            self.assertLess(time.monotonic() - started, 10)
            self.assertIn(b'working', caught.exception.output)
            self.assertFalse(alive(int(pidfile.read_text())))

    def test_without_stop_it_runs_to_completion(self):
        with tempfile.TemporaryDirectory() as home:
            with patch.object(contained, 'command',
                              lambda **kw: [sys.executable, '-c', 'print("ok")']):
                result = contained._run(timeout=30, home=home)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'ok'))


class ProductionTurn(Base):
    """The worker's production path ends a stopped turn as cancelled and hands back a breach."""

    def test_a_stopped_production_turn_is_cancelled_and_hands_the_breach_back(self):
        sup = self.sup()
        sup.production_config = self.root / 'unused'
        sup.submit('d', REPO, 1, HEAD, 'adjudicator')
        breach = SimpleNamespace(resumed=[])
        breach.breach_resume = lambda pr, head, rounds, attempt=None: breach.resumed.append(
            (pr, head, rounds))

        def turn(t):
            with sup._connect() as con:
                t.row = con.execute("SELECT * FROM runs WHERE id=?", (t.run_id,)).fetchone()
                con.execute("UPDATE runs SET state='running' WHERE id=?", (t.run_id,))
                con.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (t.run_id,))
            t.loop, t.breach = LOOP, (breach, 2, 'attempt')
            raise contained.Stopped()

        with patch.object(sup, '_claim_read_live', lambda row, read: None), \
                patch.object(sup, '_production_turn', turn), \
                patch.object(sup, 'failure_notice', lambda *a: None):
            sup._run_one()
        row = sup.get('d')
        self.assertEqual((row['state'], row['error']), ('cancelled', OPERATOR_STOPPED))
        self.assertEqual(breach.resumed, [(1, HEAD, 2)])

    def test_the_turn_is_not_launched_once_the_stop_is_set(self):
        # The check sits before the sandbox starts, and the count is made by the launch hook
        # run_turn calls once the sandbox is about to start (#1378).
        source = Path(run_supervisor.turns.__file__).read_text()
        check = source.index("raise run_supervisor.TurnCancelled(run_supervisor.OPERATOR_STOPPED)")
        launch = source.index("turn.rc = trusted_turn.run_turn(")
        count = source.index("on_launch=lambda: pacing.count_turn(loop['id']")
        self.assertLess(check, launch)
        self.assertLess(launch, count)
        self.assertIn("stop=cancel,", source[launch:launch + 3000])


class Desktop(Base):
    """The Desktop's confirmed cancel goes through the same code path (#1148, every path #323)."""

    def setUp(self):
        super().setUp()
        for target, value in (('diaktoros.run_supervisor.production_ledger', lambda: self.db),
                              ('diaktoros.gh.pr', lambda loop, pr: {'head': {'sha': HEAD}})):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_confirmed_cancel_cancels_exactly_what_was_previewed(self):
        from diaktoros import one_shot_action
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        sup.submit('f', REPO, 1, HEAD, 'fixer')
        offer = one_shot_action.public_plan(one_shot_action.plan(LOOP, 'cancel', pr=1, seat='reviewer'))
        self.assertTrue(offer['eligible'], offer)
        self.assertIn('reviewer pending', offer['reason'])
        self.assertNotIn('snapshot', offer, 'the run ids never cross the page boundary')
        result = one_shot_action.confirmed_perform(LOOP, 'cancel', offer['confirmation'], pr=1,
                                                   seat='reviewer')
        self.assertEqual(result['status'], 'verified', result)
        self.assertEqual((sup.get('r')['state'], sup.get('f')['state']), ('cancelled', 'pending'))

    def test_a_run_that_appears_after_the_preview_makes_it_stale(self):
        from diaktoros import one_shot_action
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        offer = one_shot_action.plan(LOOP, 'cancel', pr=1)
        sup.submit('f', REPO, 1, HEAD, 'fixer')
        result = one_shot_action.confirmed_perform(LOOP, 'cancel', offer['confirmation'], pr=1)
        self.assertEqual(result['status'], 'stale')
        self.assertEqual((sup.get('r')['state'], sup.get('f')['state']), ('pending', 'pending'))

    def test_a_running_turn_answers_partial_until_its_worker_stops_it(self):
        from diaktoros import one_shot_action
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        self.set_state('r', 'running')
        offer = one_shot_action.plan(LOOP, 'cancel', pr=1)
        result = one_shot_action.confirmed_perform(LOOP, 'cancel', offer['confirmation'], pr=1)
        self.assertEqual(result['status'], 'partial')
        self.assertIsNotNone(sup.get('r')['cancel_requested'])

    def test_a_quarantined_run_is_not_reported_as_a_stop_request(self):
        # A not-started run holding a write-ahead record ends uncertain at once: no turn is
        # running and no stop was requested (#1376).
        from diaktoros import one_shot_action
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        run_id = sup.get('r')['id']
        self.set_state('r', 'waiting')
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created) "
                        "VALUES(?,?,?,?,?)", (run_id, 'confirmed', 'g', 1, 0))
        offer = one_shot_action.plan(LOOP, 'cancel', pr=1)
        result = one_shot_action.confirmed_perform(LOOP, 'cancel', offer['confirmation'], pr=1)
        self.assertEqual(sup.get('r')['state'], 'uncertain')
        self.assertEqual(result['status'], 'unknown', result)
        self.assertFalse(result['ok'])
        self.assertNotIn('stop requested', result['reason'])
        self.assertIn('may have written; inspect and reconcile', result['reason'])

    def test_nothing_open_offers_nothing(self):
        from diaktoros import one_shot_action
        sup = self.sup()
        sup.submit('r', REPO, 1, HEAD, 'reviewer')
        self.set_state('r', 'succeeded')
        offer = one_shot_action.plan(LOOP, 'cancel', pr=1)
        self.assertEqual((offer['eligible'], offer['confirmation'], offer['reason']),
                         (False, '', 'nothing open to cancel'))

    def test_the_page_endpoint_validates_the_cancel_target(self):
        from diaktoros import desktop_api
        with patch.object(desktop_api, '_hooks_loop', return_value=LOOP):
            self.assertEqual(desktop_api._action_target('loop', 'cancel', 1, None), LOOP)
            self.assertEqual(desktop_api._action_target('loop', 'cancel', 1, 'shadow'), LOOP)
            for pr, seat in ((None, None), (0, None), (1, 'nobody')):
                with self.assertRaises(desktop_api.BadRequest):
                    desktop_api._action_target('loop', 'cancel', pr, seat)


if __name__ == '__main__':
    unittest.main()
