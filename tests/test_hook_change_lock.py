"""One hook change of a loop at a time (#2124 review round 4, F1).

A pause that superseded the onboarding record first and changed the hooks last left a later
arm's ``passed`` over paused hooks: the generation token caught a change that began *after* an
arm, not one that began *before* it and finished after. Every hook changing path now holds the
loop's hook-change lock from its supersede through its writes, fresh read and record. These
tests replay the reverse interleaving through the real commands: an arm started inside a pause,
a hook creation and an uninstall, and an arm while another process holds the lock.
Disposable config/state only.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import errno
import fcntl
import os
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch

from diaktoros import arm_action, config, gh, onboarding, onboarding_record
from diaktoros.cli import common as cli_common
from diaktoros.cli import setup_command

import test_arm_verify as av

BUSY = "another hook change for loop widgets is in progress"
# Another process holds the lock until its stdin closes: the test lets go when it chooses, not
# after a sleep, and the file is closed on the way out (a child's leak fails the run).
HOLD = ("import fcntl, sys\n"
        "with open(sys.argv[1], 'a+b') as fd:\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "    print('held', flush=True)\n"
        "    sys.stdin.read()\n")


class CreatingGitHub(av.FakeGitHub):
    """``FakeGitHub`` that also creates hooks (POST), as ``_install_hooks`` does."""

    def fetch(self, loop, path, method="GET", body=None, login=None):
        if method == "POST" and path.endswith("/hooks"):
            self.calls.append((method, path, login))
            hook_id = max(self.hooks, default=0) + 1
            self.hooks[hook_id] = {"id": hook_id, "active": body["active"],
                                   "events": body["events"],
                                   "config": {"url": body["config"]["url"],
                                              "content_type": "json"}}
            return dict(self.hooks[hook_id]), ""
        return super().fetch(loop, path, method=method, body=body, login=login)


class HookChangeLockTests(unittest.TestCase):
    setUp = av.ArmVerifyTests.setUp
    write_registry = av.ArmVerifyTests.write_registry
    arm = av.ArmVerifyTests.arm
    stored = av.ArmRecordsOnboardingTests.stored
    reader_blind = av.ArmRecordsOnboardingTests.reader_blind
    onboard_rows = av.ArmRecordsOnboardingTests.onboard_rows
    blind_arm = av.ArmRecordsOnboardingTests.blind_arm

    def assert_never_passed_over_inactive(self, fake):
        """The invariant the finding broke: no `passed` while a loop hook is inactive."""
        loop_hooks = [fake.hooks[1]["active"], fake.hooks[2]["active"]]
        if not all(loop_hooks):
            self.assertNotEqual(self.stored().get("armed", {}).get("status"), onboarding.PASSED,
                                (loop_hooks, self.stored()))

    def test_an_arm_started_inside_a_pause_after_its_supersede_changes_nothing(self):
        """Vex's probe: a real arm injected at the start of the pause's perform, after the
        pause superseded the record. The arm is refused before it supersedes or writes, the
        pause finishes, and the record is `failed`: onboard names `arm`, setup arms."""
        fake = self.blind_arm()
        real, nested = arm_action.perform, []

        def perform(loop, arm, *args, **kwargs):
            if not arm and not nested:
                calls = len(fake.calls)
                nested.append(self.arm(fake, admin_token="owner"))
                nested.append([c for c in fake.calls[calls:] if c[0] != "GET"])
            return real(loop, arm, *args, **kwargs)
        with patch.object(arm_action, "perform", perform):
            rc, out = self.arm(fake, pause=True, admin_token="owner")
        (nested_rc, nested_out), writes = nested
        self.assertEqual(rc, 0, out)
        self.assertEqual(nested_rc, 1, nested_out)
        self.assertIn(BUSY, nested_out)
        self.assertEqual(writes, [])                       # the nested arm wrote no hook
        self.assertEqual([fake.hooks[1]["active"], fake.hooks[2]["active"]], [False, False])
        self.assert_never_passed_over_inactive(fake)
        entry = self.stored()["armed"]
        self.assertEqual(entry["status"], onboarding.FAILED, entry)
        self.assertIn("superseded: `arm --pause` changed the hooks", entry["summary"])
        rows, (stage, command, _) = self.onboard_rows(fake)
        self.assertFalse(rows["armed"].get("unverified"), rows["armed"])
        self.assertEqual(stage, "armed")
        self.assertIn("hermes dk arm --loop widgets", command)
        self.assertFalse(setup_command._armed_current(rows))

    def test_an_arm_started_inside_a_desktop_pause_changes_nothing(self):
        """The same probe through Desktop's confirmed pause."""
        fake = self.blind_arm()
        loop = config.load_id("widgets")
        real, nested = arm_action.perform, []

        def perform(lp, arm, *args, **kwargs):
            if not arm and not nested:
                nested.append(self.arm(fake, admin_token="owner"))
            return real(lp, arm, *args, **kwargs)

        def as_owner(lp, login=None, _plan=arm_action.plan):
            return _plan(lp, "owner")
        with patch.object(gh, "fetch", fake.fetch), \
                patch.object(cli_common, "_ping_loop_hooks", lambda *a, **k: True), \
                patch.object(arm_action, "plan", as_owner), \
                patch.object(arm_action, "perform", perform):
            confirmation = arm_action.plan(loop)["confirmation"]
            answer = arm_action.confirmed_perform(loop, "pause", confirmation)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(nested[0][0], 1, nested[0][1])
        self.assertIn(BUSY, nested[0][1])
        self.assert_never_passed_over_inactive(fake)
        self.assertEqual(self.stored()["armed"]["status"], onboarding.FAILED)

    def test_an_arm_started_inside_a_hook_creation_changes_nothing(self):
        """Hook creation (init, a route repair) supersedes, then POSTs paused hooks. An arm
        begun before the first POST is refused, so its `passed` can't sit over the new
        paused hooks."""
        fake = CreatingGitHub(av.hooks(False))
        rc, out = self.arm(fake, admin_token="owner")
        self.assertEqual((rc, self.stored()["armed"]["status"]), (0, onboarding.PASSED), out)
        nested = []

        def fetch(loop, path, method="GET", body=None, login=None):
            if method == "POST" and not nested:
                nested.append(self.arm(fake, admin_token="owner"))
            return fake_fetch(loop, path, method=method, body=body, login=login)
        fake_fetch = fake.fetch
        with patch.object(gh, "fetch", fetch):
            lines = cli_common._install_hooks(config.load_id("widgets"), "owner",
                                              seats=["reviewer"])
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(nested[0][0], 1, nested[0][1])
        self.assertIn(BUSY, nested[0][1])
        self.assertFalse(fake.hooks[4]["active"])                   # created paused
        entry = self.stored()["armed"]
        self.assertEqual(entry["status"], onboarding.FAILED, entry)
        self.assertIn("superseded: hooks were created", entry["summary"])

    def no_flock(self):
        """The hook-change lock's ``flock`` fails as on a filesystem without it (ENOLCK)."""
        def flock(fd, op):
            raise OSError(errno.ENOLCK, "No locks available")
        fake_fcntl = types.SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB)
        return patch.object(onboarding_record, "fcntl", fake_fcntl)

    def test_a_lock_that_cannot_be_taken_changes_nothing(self):
        """#2124 review round 5, F1: a lock error other than another holder used to be taken as
        the lock, so a pause that superseded first could land after a later arm's `passed`.
        Now every hook change refuses before it supersedes or writes: Vex's interleaving (an
        arm inside a pause) leaves both refused, the hooks and the record as they were."""
        fake = self.blind_arm()
        stored, active = self.stored(), [h["active"] for h in fake.hooks.values()]
        real, nested = arm_action.perform, []

        def perform(loop, arm, *args, **kwargs):
            if not arm and not nested:
                nested.append(self.arm(fake, admin_token="owner"))
            return real(loop, arm, *args, **kwargs)
        fake.calls.clear()
        with self.no_flock(), patch.object(arm_action, "perform", perform):
            pause_rc, pause_out = self.arm(fake, pause=True, admin_token="owner")
            arm_rc, arm_out = self.arm(fake, admin_token="owner")
        for rc, out in ((pause_rc, pause_out), (arm_rc, arm_out)):
            self.assertEqual(rc, 1, out)
            self.assertIn("hook-change lock for loop widgets could not be taken", out)
            self.assertIn("No locks available", out)
        self.assertEqual(nested, [])                         # the pause never reached its perform
        self.assertEqual([c for c in fake.calls if c[0] != "GET"], [])
        self.assertEqual(self.stored(), stored)
        self.assertEqual([h["active"] for h in fake.hooks.values()], active)
        self.assert_never_passed_over_inactive(fake)

    def test_a_desktop_change_without_the_lock_is_refused(self):
        """Desktop's confirmed pause refuses the same way, before anything changes."""
        fake = self.blind_arm()
        loop = config.load_id("widgets")
        stored = self.stored()

        def as_owner(lp, login=None, _plan=arm_action.plan):
            return _plan(lp, "owner")
        with patch.object(gh, "fetch", fake.fetch), \
                patch.object(arm_action, "plan", as_owner):
            confirmation = arm_action.plan(loop)["confirmation"]
            fake.calls.clear()
            with self.no_flock(), self.assertRaises(onboarding_record.HookChangeUnlocked):
                arm_action.confirmed_perform(loop, "pause", confirmation)
        self.assertEqual([c for c in fake.calls if c[0] != "GET"], [])
        self.assertEqual(self.stored(), stored)

    def lock_unopenable(self, where: str):
        """The lock file can't be opened (ENOSPC), or its state directory can't be made."""
        if where == "open":
            def no_space(*_a, **_k):
                raise OSError(errno.ENOSPC, "No space left on device")
            return patch.object(onboarding_record, "os", types.SimpleNamespace(
                open=no_space, close=os.close, O_CREAT=os.O_CREAT, O_RDWR=os.O_RDWR))

        def denied(*_a, **_k):
            raise PermissionError(errno.EACCES, "Permission denied")
        return patch.object(onboarding_record.hostdirs, "ensure", denied)

    def test_a_lock_that_cannot_be_opened_is_a_refusal_everywhere(self):
        """#2124 review round 6, F5: ENOSPC opening the lock file, or EACCES making the state
        directory, used to escape as a raw OSError. Every caller now gets the no-change
        refusal: the CLI arm and pause exit 1, Desktop answers HookChangeUnlocked (409),
        hook creation raises it (a ConfigError init reports), and nothing is written."""
        for where in ("open", "state directory"):
            with self.subTest(where):
                fake = self.blind_arm()
                stored = self.stored()
                active = [h["active"] for h in fake.hooks.values()]
                loop = config.load_id("widgets")

                def as_owner(lp, login=None, _plan=arm_action.plan):
                    return _plan(lp, "owner")
                with patch.object(gh, "fetch", fake.fetch), \
                        patch.object(arm_action, "plan", as_owner):
                    confirmation = arm_action.plan(loop)["confirmation"]
                fake.calls.clear()
                with self.lock_unopenable(where):
                    for pause in (False, True):
                        rc, out = self.arm(fake, pause=pause, admin_token="owner")
                        self.assertEqual(rc, 1, out)
                        self.assertIn("hook-change lock for loop widgets could not be taken", out)
                    with patch.object(gh, "fetch", fake.fetch), \
                            patch.object(arm_action, "plan", as_owner), \
                            self.assertRaises(onboarding_record.HookChangeUnlocked):
                        arm_action.confirmed_perform(loop, "pause", confirmation)
                    with patch.object(gh, "fetch", fake.fetch), \
                            self.assertRaises(config.ConfigError):
                        cli_common._install_hooks(loop, "owner")
                self.assertEqual([c for c in fake.calls if c[0] != "GET"], [])
                self.assertEqual(self.stored(), stored)
                self.assertEqual([h["active"] for h in fake.hooks.values()], active)

    def hold(self) -> subprocess.Popen:
        """Another process holding widgets' hook-change lock until ``release``."""
        loop = config.load_id("widgets")
        lock = config.state_dir(loop) / onboarding_record.HOOK_CHANGE_LOCK
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c", HOLD, str(lock)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.release, holder)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        holder.stdout.close()
        return holder

    @staticmethod
    def release(holder: subprocess.Popen) -> None:
        """Let the holder go (it unlocks and exits); kill it only if it doesn't."""
        if not holder.stdin.closed:
            holder.stdin.close()
        try:
            holder.wait(timeout=30)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait()

    def test_an_arm_waits_for_another_processes_change_then_refuses(self):
        """Past ``HOOK_CHANGE_WAIT_S`` an arm refuses before any write: no supersede, no PATCH,
        exit 1 with the reason."""
        fake = self.blind_arm()
        fake.hooks[1]["active"] = False
        stored = self.stored()
        self.hold()
        fake.calls.clear()
        started = time.monotonic()
        with patch.object(onboarding_record, "HOOK_CHANGE_WAIT_S", 0.4):
            rc, out = self.arm(fake, admin_token="owner")
        self.assertGreaterEqual(time.monotonic() - started, 0.4)
        self.assertEqual(rc, 1, out)
        self.assertIn(BUSY, out)
        self.assertIn("still running after 0.4s", out)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.stored(), stored)

    def test_an_arm_waits_for_another_processes_change_to_finish(self):
        """A change that lets go in time is waited for, not refused: the arm is seen waiting
        on the held lock having written nothing, and once the holder lets go it arms."""
        fake = av.FakeGitHub(av.hooks(False))
        holder = self.hold()
        waiting, result = threading.Event(), []

        def sleep(seconds):                 # ``_take``'s retry: the lock was found held
            waiting.set()
            time.sleep(seconds)
        clock = types.SimpleNamespace(monotonic=time.monotonic, sleep=sleep)
        with patch.object(onboarding_record, "time", clock):
            arm = threading.Thread(
                target=lambda: result.append(self.arm(fake, admin_token="owner")))
            arm.start()
            try:
                self.assertTrue(waiting.wait(30), "the arm never found the lock held")
                self.assertEqual([c for c in fake.calls if c[0] != "GET"], [])
                self.assertNotEqual(self.stored().get("armed", {}).get("status"),
                                    onboarding.PASSED)
            finally:
                self.release(holder)
                arm.join(60)
        self.assertFalse(arm.is_alive(), "the arm never finished after the lock was let go")
        [(rc, out)] = result
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.stored()["armed"]["status"], onboarding.PASSED, out)
        self.assertTrue(fake.hooks[1]["active"] and fake.hooks[2]["active"], fake.hooks)

if __name__ == "__main__":
    unittest.main()
