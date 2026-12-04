"""Eventual disposal never substitutes for verified process completion."""
import _home_guard  # noqa: F401
from contextlib import redirect_stderr
import io
from pathlib import Path
import tempfile
import subprocess
import time
import os
import plistlib
import signal
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from diaktoros import native_cleanup, native_lifecycle, native_recovery, native_storage, run_supervisor


class CleanupPoolTests(unittest.TestCase):
    def test_observer_delivery_is_claimed_before_send_and_failure_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory, max_pending=1)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
            with self.assertRaises(native_cleanup.AdmissionRefused):
                pool.prepare(native_storage.Workspace(64, cleanup_manager=pool))
            def send(identity, message):
                import json
                record = json.loads((pool.root/native_recovery.JOURNAL).read_text())
                self.assertEqual(next(n['state'] for n in record['notices'] if n['id']==identity), 'uncertain')
                self.assertIn('native turns paused', message)
                raise RuntimeError('observer acknowledgement lost')
            with mock.patch.object(native_recovery, 'recover', return_value={'status':'pending'}):
                result = pool.sweep(notify_record=send)
                again = mock.Mock()
                pool.sweep(notify_record=again)
            again.assert_not_called()
            self.assertEqual(result['notice_delivery_uncertain'], 1)
            detail = native_cleanup.ledger_status(Path(directory)/'ledger.sqlite')
            self.assertIn('observer acknowledgement lost', detail['detail'])
            self.assertEqual(detail['uncertain_notices'], 1)

    def test_cleanup_observer_shares_destination_once_and_respects_muted_feeds(self):
        from diaktoros import config, observer, state
        loops = [{'id':name, 'repo':'owner/'+name, 'host':'https://gateway.example',
                  'observer':{'profile':'default', 'route':'shared'}} for name in ('one','two')]
        loops.append({**loops[0], 'id':'muted', 'observer':{'route':'other','mute':True}})
        with mock.patch.object(config, 'all_loops', return_value=loops), \
                mock.patch.object(state, 'state_for', return_value=mock.sentinel.state), \
                mock.patch.object(observer, 'notify', return_value=True) as notify:
            native_cleanup.observer_notice(Path('/private/pool'), 'transition-id', 'native turns resumed')
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[2:], ('held', None))
        self.assertTrue(notify.call_args.kwargs['identity'].endswith(':transition-id'))

    def test_worker_has_its_own_timeout_when_parent_no_longer_enforces_budget(self):
        code = native_cleanup._SWEEP_WORKER_CODE.replace('value = Manager',
                                                        'import time; time.sleep(60)\nvalue = Manager')
        with tempfile.TemporaryFile() as result:
            source = str(Path(native_cleanup.__file__).resolve().parent.parent)
            worker = subprocess.Popen([sys.executable, '-I', '-B', '-c', code, source,
                                       '/unused', str(result.fileno()), '0.1'],
                                      pass_fds=(result.fileno(),), start_new_session=True)
            try:
                self.assertEqual(worker.wait(timeout=5), -signal.SIGKILL)
            finally:
                if worker.poll() is None:
                    os.killpg(worker.pid, signal.SIGKILL)
                    worker.wait(timeout=2)

    def test_the_bounded_worker_gives_its_pass_its_budget(self):
        # #2826: the worker's pass bounds its disk commands by the budget bounded_sweep
        # kills it at; without it, a slow eject is killed before reporting.
        source = str(Path(native_cleanup.__file__).resolve().parent.parent)
        with tempfile.TemporaryFile() as result, \
                mock.patch.object(native_cleanup, 'Manager') as manager, \
                mock.patch.object(sys, 'argv', ['-c', source, '/pool', str(os.dup(result.fileno())), '30']), \
                mock.patch.object(sys, 'path', list(sys.path)), \
                mock.patch.object(signal, 'signal'), mock.patch.object(signal, 'setitimer'):
            manager.return_value.sweep.return_value = {'results': []}
            exec(native_cleanup._SWEEP_WORKER_CODE, {})
        self.assertEqual(manager.return_value.sweep.call_args.kwargs['seconds'], 30.0)

    def test_bounded_worker_completes_empty_inventory_in_a_fresh_process(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            pool.sweep()  # Establish control state without any image.
            result = native_cleanup.bounded_sweep(pool.root, seconds=5)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['results'], [])

    def test_watchdog_continues_ledger_recovery_after_cleanup_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            pool.sweep()
            sup = run_supervisor.Supervisor(Path(directory) / 'ledger.sqlite')
            timeout = {'status': 'timeout', 'results': [], 'reason': 'disposal unverified'}
            with mock.patch.object(run_supervisor.sys, 'platform', 'darwin'), \
                    mock.patch.object(native_cleanup, 'bounded_sweep', return_value=timeout) as sweep, \
                    mock.patch.object(native_recovery, 'startup', return_value=[]) as startup, \
                    redirect_stderr(io.StringIO()):
                self.assertIsInstance(sup.recover(), str)
            sweep.assert_called_once_with(sup.native_cleanup_parent)
            startup.assert_not_called()  # Only the ledger's bounded pool is swept.
            self.assertEqual(sup.native_cleanup_results, timeout)

    def test_stalled_worker_returns_with_receipt_intact_and_next_worker_recovers(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
            original = (w.root / native_recovery.JOURNAL).read_bytes()
            code = native_cleanup._SWEEP_WORKER_CODE.replace('value = Manager',
                'from diaktoros import native_storage\nimport time\n'
                'native_storage.Workspace._detach_owned = lambda self: time.sleep(60)\n'
                'value = Manager')
            started = time.monotonic()
            with mock.patch.object(native_cleanup, '_SWEEP_WORKER_CODE', code):
                result = native_cleanup.bounded_sweep(pool.root, seconds=1)
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(result['status'], 'timeout')
            self.assertTrue(result['worker_reaped'])
            self.assertEqual((w.root / native_recovery.JOURNAL).read_bytes(), original)
            self.assertTrue(w.image.exists())
            # A timed-out host lease must not prevent the next fresh sweep.
            code = native_cleanup._SWEEP_WORKER_CODE.replace('value = Manager',
                'from diaktoros import native_storage\n'
                'native_storage.Workspace._detach_owned = lambda self: None\n'
                'native_storage.Workspace._devices = lambda self: []\n'
                'value = Manager')
            with mock.patch.object(native_cleanup, '_SWEEP_WORKER_CODE', code):
                result = native_cleanup.bounded_sweep(pool.root, seconds=5)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['results'][0]['status'], 'removed')
            self.assertFalse(w.root.exists())

    def test_bounded_worker_failure_and_malformed_result_cannot_claim_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            for code in ('raise SystemExit(3)', 'import os,sys; os.write(int(sys.argv[3]), b"invalid")'):
                with self.subTest(code=code), mock.patch.object(native_cleanup, '_SWEEP_WORKER_CODE', code):
                    result = native_cleanup.bounded_sweep(Path(directory), seconds=5)
                self.assertEqual(result['status'], 'unverified')
                self.assertEqual(result['results'], [])

    def test_failed_creation_queues_partial_image_but_still_reports_setup_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = native_storage.Workspace(64, cleanup_manager=pool)
            def fail_create():
                w.image.write_bytes(b'partial')
                raise native_storage.StorageError('create failed - Resource busy')
            with mock.patch.object(native_storage.sys, 'platform', 'darwin'), \
                    mock.patch.object(native_recovery, 'boot_identity', return_value=None), \
                    mock.patch.object(Path, 'is_file', return_value=True), \
                    mock.patch.object(w, '_create_image', side_effect=fail_create), self.fail_eject():
                with self.assertRaisesRegex(native_storage.StorageError, 'create failed'):
                    w.__enter__()
            self.assertTrue(w.image.exists())
            self.assertEqual(w.pending_cleanup['status'], 'pending')
            with native_recovery.Record(w.root) as receipt:
                record = receipt.read()
                self.assertTrue(record['preparation_completed_no_turn'])
                self.assertEqual(record['state'], 'drained')
            with mock.patch.object(native_storage.Workspace, '_detach_owned'), \
                    mock.patch.object(native_storage.Workspace, '_verify_detached'):
                self.assertEqual(native_cleanup.Manager(pool.root, create=False).sweep()['results'][0]['status'], 'removed')
            self.assertFalse(w.root.exists())

    def test_failed_creation_without_backing_file_can_be_disposed_after_exact_absence(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = native_storage.Workspace(64, cleanup_manager=pool)
            receipt = pool.prepare(w)
            w.mount.mkdir()
            receipt.preparation_failed()
            receipt.close()
            with self.successful_eject():
                w._cleanup()
            self.assertFalse(w.root.exists())

    def test_timed_out_creation_retains_unverified_preparation(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = native_storage.Workspace(64, cleanup_manager=pool)
            with mock.patch.object(native_storage.sys, 'platform', 'darwin'), \
                    mock.patch.object(native_recovery, 'boot_identity', return_value=None), \
                    mock.patch.object(Path, 'is_file', return_value=True), \
                    mock.patch.object(w, '_create_image', side_effect=subprocess.TimeoutExpired('hdiutil', 120)), \
                    mock.patch.object(native_storage.Workspace, '_detach_owned') as detach:
                with self.assertRaises(native_storage.StorageError):
                    w.__enter__()
            detach.assert_not_called()
            with native_recovery.Record(w.root) as receipt:
                self.assertEqual(receipt.read()['state'], 'registered')
                self.assertNotIn('preparation_completed_no_turn', receipt.read())

    def test_preparation_proof_cannot_replace_a_running_turns_exit_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            w = self.workspace(self.pool(directory), drained=False)
            with native_recovery.Record(w.root) as receipt:
                with self.assertRaises(native_recovery.RecoveryError):
                    receipt.preparation_failed()
                self.assertEqual(receipt.read()['state'], 'running')

    def pool(self, directory, **limits):
        return native_cleanup.Manager(Path(directory).resolve() / 'native-cleanup',
                                      policy=native_cleanup.Policy(**limits))

    def workspace(self, pool, *, drained=True):
        w = native_storage.Workspace(64, cleanup_manager=pool)
        r = pool.prepare(w)
        w.image.write_bytes(b'fixture image')
        w.image.chmod(0o600)
        w.mount.mkdir(mode=0o700)
        r.update('created', image_identity=native_recovery._identity(w.image.lstat()))
        r.update('attached')
        r.update('armed')
        r.update('running')
        if drained:
            r.update('drained')
        r.close()
        return w

    def fail_eject(self):
        return mock.patch.object(native_storage.Workspace, '_detach_owned',
                                 side_effect=native_storage.StorageError('Resource busy'))

    def successful_eject(self):
        return mock.patch.object(native_storage.Workspace, '_devices', return_value=[])

    def test_busy_disposal_is_durable_before_context_completion_and_sweep_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
            self.assertEqual(w.pending_cleanup['status'], 'pending')
            with native_recovery.Record(w.root) as r:
                record = r.read()
                self.assertEqual(record['state'], 'drained')
                self.assertTrue(record['cleanup_pending'])
                self.assertEqual(record['cleanup_attempts'], 1)
            fresh = native_cleanup.Manager(pool.root, create=False)
            with mock.patch.object(native_storage.Workspace, '_detach_owned'), \
                    mock.patch.object(native_storage.Workspace, '_verify_detached'):
                self.assertEqual(fresh.sweep()['results'][0]['status'], 'removed')
            self.assertFalse(w.root.exists())

    def test_queue_write_failure_prevents_acknowledging_deferred_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            w = self.workspace(self.pool(directory))
            with self.fail_eject(), mock.patch.object(native_recovery.Record, 'write', side_effect=OSError('disk full')):
                with self.assertRaises(native_storage.StorageError):
                    w._cleanup()
            self.assertTrue(w.image.exists())

    def test_unverified_completion_cannot_enter_pending_disposal_or_admit_another_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = self.workspace(pool, drained=False)
            with self.fail_eject() as detach:
                with self.assertRaises(native_storage.StorageError):
                    w._cleanup()
            detach.assert_not_called()
            with self.assertRaises(native_cleanup.AdmissionRefused):
                pool.prepare(native_storage.Workspace(64, cleanup_manager=pool))
            self.assertEqual(len(list(pool.volumes.iterdir())), 1)

    def test_full_disk_refuses_before_workspace_or_image_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = native_storage.Workspace(64, cleanup_manager=pool)
            with mock.patch.object(native_cleanup.shutil, 'disk_usage', return_value=SimpleNamespace(free=1)):
                with self.assertRaises(native_cleanup.AdmissionRefused):
                    pool.prepare(w)
                self.assertTrue(pool.status()['paused'])
            self.assertIsNone(w.root)
            self.assertEqual(list(pool.volumes.iterdir()), [])

    def test_pending_count_limit_and_notices_survive_restart_without_repetition(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory, max_pending=1)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
                messages = []
                pool.sweep(notify=messages.append)
                pool.sweep(notify=messages.append)
            self.assertEqual(len(messages), 1)
            self.assertIn('native turns paused', messages[0])
            self.assertIn('Resource busy', messages[0])
            with self.assertRaises(native_cleanup.AdmissionRefused):
                pool.prepare(native_storage.Workspace(64, cleanup_manager=pool))
            fresh = native_cleanup.Manager(pool.root, create=False)
            with mock.patch.object(native_storage.Workspace, '_detach_owned'), \
                    mock.patch.object(native_storage.Workspace, '_verify_detached'):
                fresh.sweep(notify=messages.append)
                fresh.sweep(notify=messages.append)
            self.assertEqual(len(messages), 2)
            self.assertIn('native turns resumed', messages[1])

    def test_sweep_rotates_bounded_retries_past_a_busy_image(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory, sweep_limit=1)
            a = self.workspace(pool)
            with self.fail_eject():
                a._cleanup()
                b = self.workspace(pool)
                b._cleanup()
                first = pool.sweep()['results']
                second = native_cleanup.Manager(pool.root, create=False).sweep()['results']
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)
            self.assertNotEqual(first[0]['root'], second[0]['root'])

    FAST = {'info': 0.05, 'detach': 0.05, 'lsof': 0.1, 'force': 0.05}

    def timed_sweep(self, pool, w, seconds, *, cost=FAST, frees_at=None, attached=True,
                    force_frees=False):
        """Run the real sweep with the image's commands timed on a fake clock.

        Commands run through the real _run and holder listings. Each advances the clock
        by its cost, or by its timeout when it is slower. A forced detach stays busy, or with
        force_frees only until frees_at. Returns (result, clock, detaches).
        """
        clock, attached, detaches = [0.0], [attached], []
        original = subprocess.run

        def advance(seconds):
            clock[0] += seconds

        def run(argv, **kwargs):
            if argv[0] not in (native_storage.HDIUTIL, '/usr/sbin/lsof'):
                return original(argv, **kwargs)
            kind = ('lsof' if argv[0] == '/usr/sbin/lsof' else 'info' if argv[1] == 'info'
                    else 'force' if '-force' in argv else 'detach')
            if kind in ('detach', 'force'):
                detaches.append(kind)
            if cost[kind] > kwargs['timeout']:
                advance(kwargs['timeout'])
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            advance(cost[kind])
            if kind == 'info':
                return subprocess.CompletedProcess(argv, 0, plistlib.dumps({'images': [
                    {'image-path': str(w.image), 'system-entities': [{'dev-entry': '/dev/disk99'}]}]
                    if attached[0] else []}), b'')
            if kind == 'lsof':
                return subprocess.CompletedProcess(argv, 0, b'diskimage', b'')
            if kind == 'force' and not force_frees or frees_at is None or clock[0] < frees_at:
                return subprocess.CompletedProcess(
                    argv, 16, b'', b'hdiutil: couldn\'t eject "disk99" - Resource busy\n')
            attached[0] = False
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        with mock.patch.object(native_storage, 'time',
                               SimpleNamespace(monotonic=lambda: clock[0], sleep=advance)), \
                mock.patch.object(native_storage.subprocess, 'run', side_effect=run):
            result = native_cleanup.Manager(pool.root, create=False).sweep(seconds=seconds)
        return result['results'][0]['status'], clock[0], detaches

    def test_a_busy_image_ends_its_sweep_before_the_budget_whatever_its_commands_take(self):
        # #2826: a bounded sweep is killed at SWEEP_SECONDS, so every disk command in it
        # ends SWEEP_RESERVE before then, and normal attempts leave the forced one its
        # FORCE_RESERVE.
        fast, budget = self.FAST, native_cleanup.SWEEP_SECONDS
        # A budget shorter than the window: only FORCE_RESERVE leaves the forced attempt time.
        cases = (('every listing times out', {**fast, 'lsof': 60}, None, 'pending', budget),
                 ('a slow forced detach', {**fast, 'info': 0.4, 'force': 12}, None, 'pending', budget),
                 ('a forced detach that hangs', {**fast, 'force': 1000}, None, 'pending', budget),
                 ('a normal detach that hangs', {**fast, 'detach': 1000}, None, 'pending', budget),
                 ('it frees at 21.2 s', {**fast, 'lsof': 60}, 21.2, 'removed', budget),
                 ('a budget shorter than the window', fast, None, 'pending', 30))
        for name, cost, frees_at, status, seconds in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                pool = self.pool(directory)
                w = self.workspace(pool)
                with self.fail_eject():
                    w._cleanup()
                result, clock, detaches = self.timed_sweep(pool, w, seconds, cost=cost, frees_at=frees_at)
                self.assertEqual(result, status)
                self.assertLessEqual(clock, native_cleanup.disk_seconds(seconds))
                if frees_at is None:
                    self.assertEqual(detaches[-1], 'force')
                    self.assertTrue(w.image.exists())
                else:
                    self.assertNotIn('force', detaches)
                    self.assertFalse(w.root.exists())

    def test_a_sweep_makes_its_last_normal_attempt_before_the_force_cutoff(self):
        # #2849: with fast commands, the last pause slept right to the normal attempts'
        # cutoff, so the sixth normal attempt was refused and the image went to force at
        # 30 s although it freed at 21.2 s. Every normal attempt now runs, still leaving
        # the forced attempt its FORCE_RESERVE. #2864 review F1: the forced attempt still
        # waits for the cutoff, so an image that frees at 27 s is not forced at 25 s.
        fast, normal = {kind: 0.001 for kind in self.FAST}, ['detach'] * 6
        for frees_at, status, tried in ((21.2, 'removed', normal),
                                        (None, 'pending', normal + ['force']),
                                        (27, 'removed', normal + ['force'])):
            with self.subTest(frees_at=frees_at), tempfile.TemporaryDirectory() as directory:
                pool = self.pool(directory)
                w = self.workspace(pool)
                with self.fail_eject():
                    w._cleanup()
                seconds = native_cleanup.SWEEP_SECONDS
                result, clock, detaches = self.timed_sweep(pool, w, seconds, cost=fast,
                                                           frees_at=frees_at, force_frees=True)
                self.assertEqual((result, detaches), (status, tried))
                self.assertLessEqual(clock, native_cleanup.disk_seconds(seconds))

    def test_a_short_sweep_budget_still_leaves_its_disk_commands_time(self):
        # #2846 review F3: bounded_sweep takes any budget above zero. One of SWEEP_RESERVE
        # or less must still verify and dispose of a detached image, and one shorter than
        # FORCE_RESERVE must still make a normal attempt before the forced one.
        for seconds in (5, 2, 0.5):
            with self.subTest(detached=seconds), tempfile.TemporaryDirectory() as directory:
                pool = self.pool(directory)
                w = self.workspace(pool)
                with self.fail_eject():
                    w._cleanup()
                result, clock, detaches = self.timed_sweep(pool, w, seconds, attached=False)
                self.assertEqual((result, detaches), ('removed', []))
                self.assertFalse(w.root.exists())
                self.assertLessEqual(clock, native_cleanup.disk_seconds(seconds))
        for seconds in (15, 6):
            with self.subTest(busy=seconds), tempfile.TemporaryDirectory() as directory:
                pool = self.pool(directory)
                w = self.workspace(pool)
                with self.fail_eject():
                    w._cleanup()
                result, clock, detaches = self.timed_sweep(pool, w, seconds)
                self.assertEqual(result, 'pending')
                self.assertEqual((detaches[0], detaches[-1]), ('detach', 'force'))
                self.assertTrue(w.image.exists())
                self.assertLessEqual(clock, native_cleanup.disk_seconds(seconds))

    def test_unknown_orphan_blocks_admission_and_is_never_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            pool.sweep()  # Persist control ownership before introducing the orphan.
            orphan = pool.volumes / 'dk-volume-unregistered'
            orphan.mkdir(mode=0o700)
            (orphan / 'turn.dmg').write_bytes(b'unowned')
            with self.assertRaises(native_cleanup.AdmissionRefused):
                pool.prepare(native_storage.Workspace(64, cleanup_manager=pool))
            self.assertEqual(pool.sweep()['results'], [])
            self.assertTrue(orphan.exists())

    def test_status_is_read_only_and_active_preparation_blocks_concurrent_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = native_storage.Workspace(64, cleanup_manager=pool)
            r = pool.prepare(w)
            try:
                before = (pool.root / native_recovery.JOURNAL).read_bytes()
                self.assertEqual(pool.status()['active'], 1)
                self.assertEqual((pool.root / native_recovery.JOURNAL).read_bytes(), before)
                with self.assertRaises(native_cleanup.AdmissionRefused):
                    pool.prepare(native_storage.Workspace(64, cleanup_manager=pool))
                self.assertEqual(len(list(pool.volumes.iterdir())), 1)
            finally:
                r.close()
                import os
                os.close(w._disposal_lease)
                w._disposal_lease = None

    def test_uncertain_notification_delivery_is_retained_and_not_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory, max_pending=1)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
                pool.sweep(notify=mock.Mock(side_effect=OSError('delivery failed')))
                again = mock.Mock()
                pool.sweep(notify=again)
            again.assert_not_called()
            self.assertEqual(pool.status()['notices'][0]['state'], 'uncertain')

    def test_supervisor_sweeps_pool_before_ledger_recovery_host_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            pool = self.pool(directory)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
            sup = run_supervisor.Supervisor(root / 'ledger.sqlite')
            with mock.patch.object(run_supervisor.sys, 'platform', 'darwin'), \
                    mock.patch.object(native_cleanup, 'bounded_sweep',
                                      side_effect=lambda root: native_cleanup.Manager(root, create=False).sweep()), \
                    mock.patch.object(native_storage.Workspace, '_detach_owned'), \
                    mock.patch.object(native_storage.Workspace, '_verify_detached'), \
                    mock.patch.object(native_recovery, 'startup', return_value=[]), redirect_stderr(io.StringIO()):
                sup.recover()
            self.assertFalse(w.root.exists())
            self.assertEqual(sup.native_cleanup_results['results'][0]['status'], 'removed')

    def test_watchdog_pending_status_keeps_process_proof_distinct_from_disk_disposal(self):
        import json
        import os
        read, write = os.pipe()
        try:
            os.write(write, json.dumps({'returncode': 0, 'timeout': False, 'parent_lost': False,
                                       'group_drained': True, 'watchdog_lost': True,
                                       'storage_cleaned': False, 'storage_pending': True}).encode())
            os.close(write)
            write = None
            with self.assertRaises(native_lifecycle.StoragePending):
                native_lifecycle._completion(SimpleNamespace(returncode=0), read)
        finally:
            os.close(read)
            if write is not None:
                os.close(write)

    def test_live_host_retains_volume_after_group_drain_until_writes_are_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory)
            w = self.workspace(pool)
            with mock.patch.object(native_storage.Workspace, '_detach_owned') as detach:
                self.assertEqual(pool.sweep()['results'], [])
                self.assertEqual(native_recovery.recover(w.root)['status'], 'active')
            detach.assert_not_called()
            with self.fail_eject():
                w._cleanup()
            self.assertEqual(pool.status()['pending_images'], 1)

    def test_pending_byte_and_age_limits_refuse_new_creation(self):
        for limits in ({'max_pending_bytes': 64 * 1024 ** 2}, {'max_pending_age': 1}):
            with self.subTest(limits=limits), tempfile.TemporaryDirectory() as directory:
                pool = self.pool(directory, **limits)
                w = self.workspace(pool)
                with self.fail_eject():
                    w._cleanup()
                with native_recovery.Record(w.root) as r:
                    record = r.read()
                    record['pending_since'] -= 10
                    r.write(record)
                with self.assertRaises(native_cleanup.AdmissionRefused):
                    pool.prepare(native_storage.Workspace(64, cleanup_manager=pool))
                self.assertEqual(len(list(pool.volumes.iterdir())), 1)

    def test_status_resolves_parent_alias_but_rejects_a_linked_pool_root(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as target:
            root = Path(directory).resolve()
            pool = self.pool(directory)
            pool.sweep()
            alias = Path(target).resolve() / 'parent-alias'
            alias.symlink_to(root, target_is_directory=True)
            self.assertFalse(native_cleanup.ledger_status(alias / 'ledger.sqlite')['paused'])
            linked = Path(target).resolve() / 'native-cleanup'
            linked.symlink_to(pool.root, target_is_directory=True)
            self.assertTrue(native_cleanup.ledger_status(linked.parent / 'ledger.sqlite')['paused'])

    def test_missing_pool_state_refuses_existing_images_instead_of_resetting_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory, max_pending=1)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
            (pool.root / native_recovery.JOURNAL).unlink()
            with self.assertRaises(native_recovery.RecoveryError):
                native_cleanup.Manager(pool.root, create=False)
            self.assertTrue(w.image.exists())

    def test_doctor_reads_pending_pool_and_reports_pause_without_disposal(self):
        from diaktoros import doctor
        with tempfile.TemporaryDirectory() as directory:
            pool = self.pool(directory, max_pending=1)
            w = self.workspace(pool)
            with self.fail_eject():
                w._cleanup()
            before = (pool.root / native_recovery.JOURNAL).read_bytes()
            with mock.patch.object(sys, 'platform', 'darwin'), \
                    mock.patch.object(run_supervisor, 'production_ledger', return_value=Path(directory) / 'ledger.sqlite'), \
                    mock.patch.object(native_storage.Workspace, '_detach_owned') as detach:
                check = doctor.check_native_cleanup()
            self.assertEqual(check.status, doctor.MISMATCH)
            self.assertIn('images awaiting cleanup', check.detail)
            self.assertEqual((pool.root / native_recovery.JOURNAL).read_bytes(), before)
            detach.assert_not_called()


class NativeCleanupBoundary(unittest.TestCase):
    def setUp(self):
        import os
        from diaktoros import seatbelt
        reason = seatbelt.unavailable()
        if reason:
            if os.environ.get('DIAKTOROS_REQUIRE_NATIVE_STORAGE') == '1':
                self.fail(reason)
            self.skipTest(reason)

    def dispose(self, pool, root):
        for _ in range(5):
            if not root.exists():
                return
            pool.sweep()
        self.assertFalse(root.exists(), 'image remained after five verified cleanup sweeps')

    def test_real_turn_result_survives_busy_eject_and_fresh_pool_disposes(self):
        from test_native_recovery import NativeRecoveryBoundary
        with tempfile.TemporaryDirectory(prefix='dk-pool-', dir='/tmp') as directory:
            outer = Path(directory).resolve()
            pool = native_cleanup.Manager(outer / 'native-cleanup')
            w = native_storage.Workspace(64, cleanup_manager=pool).__enter__()
            root = w.root
            try:
                native_recovery.arm(w)
                argv = NativeRecoveryBoundary().command(w, outer)
                result = native_lifecycle.capture(argv, env={'PATH': '/usr/bin:/bin'}, timeout=10,
                                                  cwd=w.work, recovery_root=root)
                self.assertEqual(result.returncode, 7)
                # Seat completion does not permit racing the host's result recording.
                self.assertEqual(pool.sweep()['results'], [])
                (w.work / 'host-result').write_text(str(result.returncode))
                with mock.patch.object(native_storage.Workspace, '_detach_owned',
                                       side_effect=native_storage.StorageError('injected Resource busy')):
                    w._cleanup()
                self.assertEqual(w.pending_cleanup['status'], 'pending')
                self.assertEqual((w.work / 'host-result').read_text(), '7')
                fresh = native_cleanup.Manager(pool.root, create=False)
                self.dispose(fresh, root)
                self.assertEqual(fresh.status()['pending_images'], 0)
            finally:
                if w._disposal_lease is not None:
                    import os
                    os.close(w._disposal_lease)
                    w._disposal_lease = None
                if root.exists():
                    native_recovery.recover(root, defer=True)

    def test_real_watchdog_death_drains_group_then_queues_disposal_for_host_sweep(self):
        import os
        import select
        from contextlib import closing
        from test_native_recovery import NativeRecoveryBoundary
        from diaktoros import contained
        with tempfile.TemporaryDirectory(prefix='dk-pool-watchdog-', dir='/tmp') as directory, \
                closing(select.kqueue()) as events:
            outer = Path(directory).resolve()
            pool = native_cleanup.Manager(outer / 'native-cleanup')
            w = native_storage.Workspace(64, cleanup_manager=pool).__enter__()
            root = w.root
            boundary = NativeRecoveryBoundary()
            native_recovery.arm(w)
            argv = boundary.command(w, outer, bounded=True, descendants=True)
            trigger, helper = outer / 'kill-monitor', outer / 'helper.py'
            helper.write_text(
                'import os,sys,time\nfrom pathlib import Path\n'
                f'sys.path.insert(0,{str(Path(native_lifecycle.__file__).resolve().parent.parent)!r})\n'
                'from diaktoros import native_lifecycle as life\nlife.__file__=__file__\n'
                'if sys.argv[1] == "--sentinel":\n'
                '    deadline=time.monotonic()+20\n'
                f'    while not Path({str(trigger)!r}).exists() and time.monotonic()<deadline: time.sleep(.02)\n'
                '    os.kill(os.getpid(),9)\n'
                'else:\n    life._watch(*(int(value) for value in sys.argv[1:]))\n')
            original = contained.capture_process
            child = group = None
            def fail_monitor(guardian, **kwargs):
                nonlocal child, group
                child = boundary.ready(w)
                group = os.getpgid(child)
                boundary.observe(events, child)
                trigger.touch()
                return original(guardian, **kwargs)
            try:
                with mock.patch.object(native_lifecycle, '__file__', str(helper)), \
                        mock.patch.object(contained, 'capture_process', side_effect=fail_monitor):
                    with self.assertRaises(native_lifecycle.StoragePending):
                        native_lifecycle.capture(argv, env={'PATH': '/usr/bin:/bin'}, timeout=10,
                                                 cwd=w.work, recovery_root=root)
                self.assertTrue(any(e.ident == child for e in events.control(None, 1, 5)))
                self.assertFalse(native_lifecycle._group_members(group))
                self.assertTrue(root.exists())
                w._cleanup()  # Release the host result-recording lease; queue is durable.
                self.assertEqual(w.pending_cleanup['status'], 'pending')
                self.dispose(native_cleanup.Manager(pool.root, create=False), root)
            finally:
                if w._disposal_lease is not None:
                    os.close(w._disposal_lease)
                    w._disposal_lease = None
                if root.exists():
                    native_recovery.recover(root, defer=True)
