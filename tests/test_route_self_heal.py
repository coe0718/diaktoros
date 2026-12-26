"""Issue #1: the plugin's intent record, self-heal, and optimistic registry writes.

A hand edit or an older Hermes rewrites the shared webhook registry with no lock. Most tests here
play that native writer: plain ``write_text`` calls that ignore the lock entirely.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import fcntl
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import cli, doctor, prompts, route_intent, routes  # noqa: E402
from diaktoros import config  # noqa: E402
from diaktoros import watch_mode  # noqa: E402
from diaktoros.doctor import route_checks  # noqa: E402
from scripts import watchdog  # noqa: E402

HOST = "https://gateway.example"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.subs = root / "webhook_subscriptions.json"
        env = {"DIAKTOROS_SUBS": str(self.subs), "HERMES_HOME": str(root / "hermes"),
               "DIAKTOROS_CONFIG_DIR": str(root / "loops")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.loop = {"id": "widgets", "repo": "acme/widgets", "state_dir": str(root / "state"),
                     "seats": {"reviewer": {"route": "widgets-review", "profile": "rev"},
                               "fixer": {"route": "widgets-fix", "profile": "fix"}}}
        # Someone else's route, present from the start: nothing here may ever change it.
        self.subs.write_text(json.dumps({"other-plugin": {"secret": "theirs", "script": "x.py",
                                                          "prompt": "p", "events": ["push"]}}))

    def install(self, *, record=True):
        routes.new_route("widgets-review", profile="rev", prompt=prompts.REVIEWER,
                         events=["pull_request"], script="gate_reviewer.py", deliver="discord",
                         host=HOST)
        routes.new_route("widgets-fix", profile="fix", prompt=prompts.FIXER,
                         events=["pull_request_review"], script="gate_fixer.py",
                         deliver="discord", host=HOST)
        if record:
            route_intent.record_live(self.loop, ["widgets-review", "widgets-fix"], replace=True)
        return json.loads(self.subs.read_text())

    def native(self, mutate):
        """A hand edit or an older Hermes's write: read, edit, rewrite — no lock taken."""
        data = json.loads(self.subs.read_text())
        mutate(data)
        self.subs.write_text(json.dumps(data))

    def live(self):
        return json.loads(self.subs.read_text())


class IntentRecordTest(Fixture):
    def test_record_is_private_atomic_copy_with_secrets(self):
        before = self.install()
        target = route_intent.path(self.loop)
        self.assertEqual(target.parent, pathlib.Path(self.loop["state_dir"]))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        intent = route_intent.load(self.loop)
        self.assertEqual(intent["widgets-review"]["secret"], before["widgets-review"]["secret"])
        self.assertNotIn("other-plugin", intent)
        self.assertEqual([p.name for p in target.parent.iterdir() if p.name.startswith(".")], [])

    def test_malformed_record_heals_nothing_and_alerts(self):
        self.install()
        route_intent.path(self.loop).write_text("{broken")
        self.native(lambda d: d.pop("widgets-review"))
        before = self.subs.read_bytes()
        lines = route_intent.heal(self.loop)
        self.assertEqual(self.subs.read_bytes(), before)
        self.assertTrue(any("intent record unreadable" in line for line in lines), lines)

    def test_non_utf8_record_heals_nothing_and_alerts(self):
        """#1701: a record whose bytes are not UTF-8 is unreadable, not a traceback."""
        self.install()
        target = route_intent.path(self.loop)
        garbage = b'{"routes": {"\xff\xfe": {"secret": "s"}}}'
        target.write_bytes(garbage)
        self.native(lambda d: d.pop("widgets-review"))
        before = self.subs.read_bytes()
        with self.assertRaisesRegex(route_intent.IntentError, "is unreadable"):
            route_intent.load(self.loop)
        self.assertEqual(route_intent.load_or_empty(self.loop), {})
        lines = route_intent.heal(self.loop)
        self.assertEqual(self.subs.read_bytes(), before)
        self.assertEqual(target.read_bytes(), garbage)
        self.assertTrue(any("intent record unreadable" in line for line in lines), lines)


class SelfHealTest(Fixture):
    def test_erased_route_restored_with_same_secret_and_alert(self):
        before = self.install()
        self.native(lambda d: d.pop("widgets-review"))
        lines = route_intent.heal(self.loop)
        self.assertEqual(self.live()["widgets-review"], before["widgets-review"])
        self.assertIn("restored 1 route", lines[0])
        self.assertTrue(any("widgets-review: was missing" in line for line in lines), lines)
        self.assertFalse(any(before["widgets-review"]["secret"] in line for line in lines))
        self.assertEqual(route_intent.heal(self.loop), [])       # healed stays healed, silently

    def test_altered_secret_and_profile_restored(self):
        before = self.install()

        def alter(d):
            d["widgets-fix"].update(secret="rotated-by-dashboard", profile="elsewhere",
                                    deliver_only=True)
        self.native(alter)
        lines = route_intent.heal(self.loop)
        self.assertEqual(self.live()["widgets-fix"], before["widgets-fix"])
        joined = "\n".join(lines)
        for field in ("secret", "profile", "deliver_only"):
            self.assertIn(field, joined)
        self.assertNotIn("rotated-by-dashboard", joined)

    def test_unrelated_native_routes_and_edits_untouched(self):
        before = self.install()

        def native(d):
            d.pop("widgets-review")
            d["other-plugin"]["secret"] = "their-rotation"
            d["brand-new"] = {"secret": "n", "script": "y.py"}
            d["widgets-fix"]["description"] = "renamed in the dashboard"   # not watched
        self.native(native)
        route_intent.heal(self.loop)
        live = self.live()
        self.assertEqual(live["widgets-review"], before["widgets-review"])
        self.assertEqual(live["other-plugin"]["secret"], "their-rotation")
        self.assertEqual(live["brand-new"], {"secret": "n", "script": "y.py"})
        self.assertEqual(live["widgets-fix"]["description"], "renamed in the dashboard")

    def test_name_taken_by_foreign_script_is_reported_not_overwritten(self):
        self.install()
        self.native(lambda d: d.__setitem__("widgets-fix", {"secret": "s", "script": "theirs.py"}))
        lines = route_intent.heal(self.loop)
        self.assertEqual(self.live()["widgets-fix"], {"secret": "s", "script": "theirs.py"})
        self.assertTrue(any("widgets-fix NOT restored" in line for line in lines), lines)

    def test_malformed_registry_is_not_overwritten(self):
        self.install()
        for body in (b'{"widgets-review": {broken', b"[]"):
            self.subs.write_bytes(body)
            lines = route_intent.heal(self.loop)
            self.assertEqual(self.subs.read_bytes(), body)
            self.assertTrue(any("NOT" in line and "overwritten" in line for line in lines), lines)

    def test_routes_outside_this_loops_config_are_not_healed(self):
        self.install()
        moved = dict(self.loop, seats={"reviewer": {"route": "widgets-review"},
                                       "fixer": {"route": "widgets-fix-2"}})
        self.native(lambda d: d.pop("widgets-fix"))
        route_intent.heal(moved)
        self.assertNotIn("widgets-fix", self.live())

    def test_existing_install_is_adopted_then_protected(self):
        before = self.install(record=False)
        self.assertIsNone(route_intent.load(self.loop))
        self.assertEqual(route_intent.heal(self.loop), [])
        self.assertEqual(set(route_intent.load(self.loop)), {"widgets-review", "widgets-fix"})
        self.native(lambda d: d.pop("widgets-fix"))
        route_intent.heal(self.loop)
        self.assertEqual(self.live()["widgets-fix"], before["widgets-fix"])

    def test_adoption_refuses_a_route_that_does_not_prove_ownership(self):
        self.install(record=False)
        self.native(lambda d: d["widgets-fix"].update(prompt="something else"))
        route_intent.heal(self.loop)
        self.assertEqual(set(route_intent.load(self.loop)), {"widgets-review"})


class OperatorIntentTest(Fixture):
    def test_uninstall_through_the_plugin_is_not_undone(self):
        self.install()
        args = SimpleNamespace(loop="widgets", keep_config=True, keep_hooks=True)
        with mock.patch.object(config, "load_id", return_value=self.loop), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_uninstall(args), 0)
        self.assertEqual(set(self.live()), {"other-plugin"})
        self.assertEqual(route_intent.load(self.loop), {})
        self.assertEqual(route_intent.heal(self.loop), [])
        self.assertEqual(set(self.live()), {"other-plugin"})

    def test_plugin_rebind_updates_the_record(self):
        self.install()
        routes.new_route("widgets-fix", profile="fix-2", prompt=prompts.FIXER,
                         events=["pull_request_review"], script="gate_fixer.py",
                         deliver="discord", host=HOST)
        route_intent.record_live(self.loop, ["widgets-fix"])
        self.loop["seats"]["fixer"]["profile"] = "fix-2"     # `set` moves the config with it
        self.assertEqual(route_intent.heal(self.loop), [])
        self.assertEqual(self.live()["widgets-fix"]["profile"], "fix-2")


class WatchdogAndDoctorTest(Fixture):
    def test_armed_sweep_heals_even_when_pr_listing_fails(self):
        before = self.install()
        self.native(lambda d: d.pop("widgets-review"))
        st = mock.Mock()
        st.dir = pathlib.Path(self.tmp.name) / "state"   # the sweep lock lives here
        st.watch.return_value = {}
        with mock.patch.object(watchdog.gate, "hooks_read", return_value=(True, "")), \
                mock.patch.object(watchdog.gh, "auth_probe",
                                  return_value=watchdog.gh.Response({"login": "rev"}, "", 200, {})), \
                mock.patch.object(watch_mode, "TEST", False), \
                mock.patch.object(watchdog.gh, "open_prs", return_value=None):
            lines = watchdog.sweep_loop(self.loop, st)
        self.assertEqual(self.live()["widgets-review"], before["widgets-review"])
        self.assertTrue(any("restored 1 route" in line for line in lines), lines)
        self.assertTrue(any("could not list open PRs" in line for line in lines), lines)
        st.note.assert_called()

    def test_paused_sweep_does_not_heal(self):
        self.install()
        self.native(lambda d: d.pop("widgets-review"))
        with mock.patch.object(watchdog.gate, "hooks_read", return_value=(False, "reviewer, fixer")), \
                mock.patch.object(watchdog.gh, "auth_probe") as probe, \
                mock.patch.object(watch_mode, "TEST", False):
            st = mock.Mock()
            st.dir = pathlib.Path(self.tmp.name) / "state"
            self.assertEqual(watchdog.sweep_loop(self.loop, st), [])
        probe.assert_not_called()               # a confirmed pause reads nothing more
        self.assertNotIn("widgets-review", self.live())

    def test_doctor_reports_drift_without_writing(self):
        self.install()
        self.native(lambda d: d["widgets-review"].update(secret="rotated"))
        data = self.live()
        before = self.subs.read_bytes()
        checks = [doctor.Check("route:widgets-review", doctor.VERIFIED, "rev"),
                  doctor.Check("route:widgets-fix", doctor.VERIFIED, "fix")]
        out = route_checks._intent_overlay(self.loop, data, checks)
        self.assertEqual(out[0].status, doctor.MISMATCH)
        self.assertIn("secret", out[0].detail)
        self.assertIn("--repair", out[0].fix)
        self.assertEqual(out[1].status, doctor.VERIFIED)
        self.assertIn("matches intent record", out[1].detail)
        self.assertEqual(self.subs.read_bytes(), before)


class OptimisticWriteTest(Fixture):
    def test_native_write_between_read_and_replace_is_preserved(self):
        self.install()
        real = routes._identity
        injected = []

        def racing_identity(path):
            if not injected:                     # first pre-replace check: a native write lands
                injected.append(True)
                self.native(lambda d: d.__setitem__("native-new", {"secret": "n"}))
            return real(path)

        with mock.patch.object(routes, "_identity", side_effect=racing_identity):
            routes.new_route("widgets-observe", profile="default", prompt=prompts.OBSERVER,
                             events=["pull_request"], script="observe.py", deliver="telegram",
                             deliver_only=True, host=HOST)
        live = self.live()
        self.assertEqual(live["native-new"], {"secret": "n"})
        self.assertIn("widgets-observe", live)
        self.assertIn("other-plugin", live)
        self.assertEqual(stat.S_IMODE(self.subs.stat().st_mode), 0o600)

    def test_secret_is_stable_across_a_retry(self):
        real = routes._identity
        calls = []

        def racing_identity(path):
            calls.append(1)
            if len(calls) == 1:
                self.native(lambda d: d.__setitem__("native-new", {"secret": "n"}))
            return real(path)

        with mock.patch.object(routes, "_identity", side_effect=racing_identity):
            entry = routes.new_route("widgets-review", profile="rev", prompt=prompts.REVIEWER,
                                     events=["pull_request"], script="gate_reviewer.py",
                                     deliver="discord")
        self.assertEqual(self.live()["widgets-review"]["secret"], entry["secret"])

    def test_writer_that_never_settles_gets_bounded_retries_and_no_publish(self):
        self.install()
        n = [0]

        def always_changing(path):
            n[0] += 1
            self.native(lambda d: d.__setitem__("churn", n[0]))
            return routes._snapshot(path)[0]

        with mock.patch.object(routes, "_identity", side_effect=always_changing):
            with self.assertRaises(routes.RegistryConflictError):
                routes.remove_route("widgets-review")
        self.assertEqual(n[0], routes.CONFLICT_RETRIES)
        self.assertIn("widgets-review", self.live())
        self.assertEqual([p.name for p in self.subs.parent.iterdir() if p.name.startswith(".")],
                         [routes.CORE_LOCK])     # no temp file left behind

    def test_a_plugin_write_waits_for_hermes_own_registry_lock(self):
        """Hermes reads the registry, a plugin route is added, Hermes writes what it read: without
        its lock the plugin's route is gone. The child plays Hermes's writer (its lock file, its
        ``flock``); the plugin's write must land after it, on top of its edit."""
        child = subprocess.Popen([sys.executable, "-c", """
import fcntl, json, pathlib, sys
subs = pathlib.Path(sys.argv[1])
with open(subs.with_name(".webhook_subscriptions.lock"), "a+b") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    data = json.loads(subs.read_text())
    print("read", flush=True)
    sys.stdin.readline()
    data["hermes-new"] = {"secret": "h"}
    subs.write_text(json.dumps(data))
""", str(self.subs)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait, 10)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), "read")
        writer = threading.Thread(target=self.install, kwargs={"record": False})
        writer.start()
        writer.join(0.5)
        waited = writer.is_alive()
        child.communicate("go\n", timeout=10)
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertTrue(waited, "the plugin wrote while Hermes held its registry lock")
        self.assertEqual(set(self.live()),
                         {"other-plugin", "hermes-new", "widgets-review", "widgets-fix"})

    def test_a_registry_whose_own_lock_is_hermes_lock_file_does_not_wait_on_itself(self):
        """Review of #3482, F1: ``DIAKTOROS_SUBS`` naming ``.webhook_subscriptions`` makes both locks one
        file. A child does the write, so a lock taken twice is a timeout here and not a hung suite.
        The one lock is still held: the child waits while this test has it."""
        subs = self.subs.with_name(".webhook_subscriptions")
        self.assertEqual(subs.name + ".lock", routes.CORE_LOCK)
        subs.write_text("{}")
        lock = os.open(subs.with_name(routes.CORE_LOCK), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        child = subprocess.Popen([sys.executable, "-c", """
import pathlib, sys
from diaktoros import routes
def edit(data):
    data["added"] = {}
    return True, None
print("ready", flush=True)
routes._transact(pathlib.Path(sys.argv[1]), edit)
""", str(subs)], cwd=pathlib.Path(routes.__file__).resolve().parents[1], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait, 10)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), "ready")
        with self.assertRaises(subprocess.TimeoutExpired):
            child.wait(0.5)
        self.assertEqual(subs.read_text(), "{}")
        fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertEqual(child.wait(20), 0)
        self.assertEqual(set(json.loads(subs.read_text())), {"added"})

    def test_a_registry_that_is_hermes_lock_file_is_refused_and_left_as_it_was(self):
        """Review of #3482, F2: locking would make it an empty registry, and publishing would replace
        the file the lock is held on. Both writers refuse, with and without a file there."""
        for name in (routes.CORE_LOCK, routes.CORE_LOCK.upper()):
            subs = self.subs.with_name(name)
            with mock.patch.dict(os.environ, {"DIAKTOROS_SUBS": str(subs)}):
                for body in (None, b'{"kept": {}}'):
                    if body:
                        subs.write_bytes(body)
                    before = {p.name: p.stat().st_ino for p in subs.parent.iterdir()}
                    for write in (lambda: routes.new_route("x", profile="default", prompt="p", events=["push"],
                                                           script="s", deliver="log"),
                                  lambda: routes.remove_route("kept")):
                        with self.subTest(name=name, body=body), \
                                self.assertRaisesRegex(ValueError, "Hermes locks.*DIAKTOROS_SUBS"):
                            write()
                    self.assertEqual({p.name: p.stat().st_ino for p in subs.parent.iterdir()}, before)
                self.assertEqual(subs.read_bytes(), b'{"kept": {}}')

    def test_heal_racing_a_native_write_keeps_both(self):
        before = self.install()
        self.native(lambda d: d.pop("widgets-fix"))
        real = routes._identity
        injected = []

        def racing_identity(path):
            if not injected:
                injected.append(True)
                self.native(lambda d: d.__setitem__("native-new", {"secret": "n"}))
            return real(path)

        with mock.patch.object(routes, "_identity", side_effect=racing_identity):
            route_intent.heal(self.loop)
        live = self.live()
        self.assertEqual(live["widgets-fix"], before["widgets-fix"])
        self.assertEqual(live["native-new"], {"secret": "n"})


if __name__ == "__main__":
    unittest.main()


class PromptUpgrade(Fixture):
    """A version that rewords a gate prompt upgrades the installed routes in place (2026-10-28:
    #1389 reworded the adjudicator prompt, and every existing adjudicator route then failed
    doctor with "does not carry the adjudicator gate's prompt", which the heal could not fix)."""

    def old_install(self, record=True):
        """An install from before the reword: routes and record both carry the old prompt."""
        before = self.install(record=False)
        self.native(lambda data: data["widgets-review"].update(prompt="the previous reviewer prompt"))
        if record:
            route_intent.record_live(self.loop, ["widgets-review", "widgets-fix"], replace=True)
        return before

    def test_a_recorded_route_gets_this_versions_prompt_with_its_secret(self):
        before = self.old_install()
        lines = route_intent.heal(self.loop)
        live = self.live()["widgets-review"]
        self.assertEqual(live["prompt"], prompts.REVIEWER)
        self.assertEqual(live["secret"], before["widgets-review"]["secret"], "same secret")
        self.assertEqual(route_intent.load(self.loop)["widgets-review"]["prompt"], prompts.REVIEWER)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("widgets-review: its gate prompt was upgraded to this version's", lines[0])
        self.assertEqual(self.live()["other-plugin"]["prompt"], "p", "someone else's untouched")
        self.assertEqual(route_intent.heal(self.loop), [], "once")

    def test_an_unrecorded_route_with_another_prompt_is_never_taken_over(self):
        self.old_install(record=False)
        route_intent.heal(self.loop)
        self.assertEqual(self.live()["widgets-review"]["prompt"], "the previous reviewer prompt")
        self.assertNotIn("widgets-review", route_intent.load(self.loop) or {})

    def test_a_recorded_route_of_another_gate_is_not_upgraded(self):
        self.old_install()
        intent = route_intent.load(self.loop)
        intent["widgets-review"] = dict(intent["widgets-review"], script="something_else.py")
        route_intent.record(self.loop, {"widgets-review": intent["widgets-review"]})
        self.assertEqual(route_intent._upgrade_prompts(self.loop, route_intent.load(self.loop),
                                                       "[x]"), (set(), ""))

    def test_doctor_names_the_repair_for_a_recorded_route(self):
        from diaktoros.gate import shims as gate_shims
        self.old_install()
        self.loop["seats"]["reviewer"]["profile"] = "rev"
        fix = gate_shims.divergence(self.loop, contract=True).get("widgets-review")
        self.assertIsNotNone(fix)
        self.assertIn("--repair", fix[1])
        self.assertNotIn("remove that entry", fix[1])

    def test_a_rebind_during_the_upgrade_keeps_its_new_secret_and_profile(self):
        # #1418 review F1: the sweep read the record, then a rotation was recorded (registry and
        # record both) before the sweep wrote. Its first read returns that older snapshot.
        self.old_install()
        snapshot = route_intent.load(self.loop)
        self.native(lambda data: data["widgets-review"].update(secret="new-secret",
                                                              profile="new-profile"))
        route_intent.record_live(self.loop, ["widgets-review"])
        real, reads = route_intent.load, []

        def first_read_is_the_snapshot(loop):
            reads.append(1)
            return snapshot if len(reads) == 1 else real(loop)
        with mock.patch.object(route_intent, "load", side_effect=first_read_is_the_snapshot):
            route_intent.heal(self.loop)
        recorded = route_intent.load(self.loop)["widgets-review"]
        live = self.live()["widgets-review"]
        self.assertEqual((recorded["secret"], recorded["profile"]), ("new-secret", "new-profile"))
        self.assertEqual((live["secret"], live["profile"]), ("new-secret", "new-profile"))
        self.assertEqual(recorded["prompt"], prompts.REVIEWER, "and still upgraded")

    def test_an_unreadable_record_after_the_upgrade_is_an_alert_not_a_raise(self):
        # The re-read after a successful upgrade must keep heal's "never raises" contract
        # (doctor --repair calls heal bare). Nothing is restored from the older snapshot.
        self.old_install()
        self.native(lambda data: data["widgets-review"].update(secret="drifted"))
        real, reads = route_intent.load, []

        def third_read_fails(loop):
            reads.append(1)
            if len(reads) == 3:
                raise route_intent.IntentError("record replaced by garbage")
            return real(loop)
        with mock.patch.object(route_intent, "load", side_effect=third_read_fails):
            lines = route_intent.heal(self.loop)
        self.assertEqual(len(reads), 3, "the upgrade's re-read is the third read")
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("unreadable after a prompt upgrade", lines[0])
        self.assertIn("record replaced by garbage", lines[0])
        self.assertEqual(self.live()["widgets-review"]["secret"], "drifted", "nothing restored")

    def test_doctor_names_the_repair_that_refreshes_a_stale_recorded_profile(self):
        # #1418 review F2 named "remove, then --recreate-routes" here, because the repair then
        # restored the record's stale profile. Since #1446 the repair keeps the live (configured)
        # profile, refreshes the record and restores the prompt with the same secret, so it is
        # the fix to name (review of #2756, F5) — and following it works.
        from diaktoros.gate import shims as gate_shims
        # The record holds THIS version's prompt but a stale profile; the live route has the
        # configured profile and the old prompt.
        before = self.old_install()
        intent = route_intent.load(self.loop)
        route_intent.record(self.loop, {"widgets-review": dict(
            intent["widgets-review"], profile="old-profile", prompt=prompts.REVIEWER)})
        self.assertEqual(self.live()["widgets-review"]["profile"], "rev")
        fix = gate_shims.divergence(self.loop, contract=True).get("widgets-review")
        self.assertIsNotNone(fix)
        self.assertIn("--repair", fix[1])
        self.assertNotIn("--recreate-routes", fix[1])
        checks = [doctor.Check("route:widgets-review", doctor.VERIFIED, "rev")]
        overlay = route_checks._intent_overlay(self.loop, self.live(), checks)[0]
        self.assertIn(route_intent.STALE_PROFILE, overlay.detail)
        self.assertIn("--repair", overlay.fix)
        route_intent.heal(self.loop)
        live = self.live()["widgets-review"]
        self.assertEqual((live["profile"], live["prompt"], live["secret"]),
                         ("rev", prompts.REVIEWER, before["widgets-review"]["secret"]))
        self.assertEqual(route_intent.load(self.loop)["widgets-review"]["profile"], "rev")
        self.assertNotIn("widgets-review", gate_shims.divergence(self.loop, contract=True))

    def test_a_rebind_just_before_the_registry_restore_is_kept(self):
        # #1418 review round 2: a rebind (registry, then record) completes after the heal read
        # the record and right before it writes the registry. The record is re-read under the
        # registry lock, so the new secret and profile stand.
        self.old_install()
        self.native(lambda data: data["widgets-review"].update(secret="drifted"))  # a heal is due
        real = routes.heal_entries

        def rebind_then_heal(expected, fields, owned, **kwargs):
            self.native(lambda data: data["widgets-review"].update(secret="new-secret",
                                                                  profile="new-profile"))
            route_intent.record_live(self.loop, ["widgets-review"])
            return real(expected, fields, owned, **kwargs)
        with mock.patch.object(routes, "heal_entries", side_effect=rebind_then_heal):
            route_intent.heal(self.loop)
        live = self.live()["widgets-review"]
        self.assertEqual((live["secret"], live["profile"]), ("new-secret", "new-profile"))
