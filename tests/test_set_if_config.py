"""``set --adjudicator-profile ... --if-config SHA256`` (#3378): adjudication is turned on only
on the loop that was shown. The wizard's last step shows a loop, waits for a yes, and then runs
this; ``set`` reads the loop afresh, so without the flag it changes whatever is there by then."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402
from diaktoros.cli import as_seen  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402
import test_gate_shims as tgs  # noqa: E402

ON = ("set", "--loop", "widgets", "--adjudicator-profile", "arbiter")
ROOT = pathlib.Path(__file__).resolve().parent.parent
# A second process at the host's install lock, the one `uninstall` holds for its whole run.
OTHER = """
import pathlib, sys
sys.path.insert(0, {root!r})
from diaktoros.config import install_marker
install_marker._dir = lambda: pathlib.Path({loops!r})
install_marker.TRIES = 1
try:
    with install_marker.removing("widgets"):
        print("held", flush=True)
        {then}
except install_marker.Busy:
    print("busy", flush=True)
"""


def other(then: str) -> subprocess.Popen:
    code = OTHER.format(root=str(ROOT), loops=str(config.config_dir()), then=then)
    return subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class IfConfig(tgs.Base):
    def setUp(self):
        super().setUp()
        self.install("acme/widgets")
        self.file = config.config_dir() / "widgets.json"
        self.shown = self.file.read_bytes()
        self.digest = as_seen.digest(self.shown)

    def unchanged(self, since: bytes) -> None:
        self.assertEqual(self.file.read_bytes(), since)
        self.assertNotIn("widgets-breach", self.loop_routes())

    def test_the_loop_that_was_shown_gets_its_adjudicator(self):
        rc, out = self.run_cli([*ON, "--if-config", self.digest])
        self.assertEqual(rc, 0, out)
        self.assertIn("adjudication on: profile arbiter, route widgets-breach written", out)
        self.assertEqual(config.load_id("widgets")["adjudicator"]["profile"], "arbiter")
        self.assertIn("widgets-breach", self.loop_routes())
        rc, out = self.run_cli([*ON, "--if-config", self.digest.upper() + " "])   # as typed by hand
        self.assertEqual(rc, 2, out)                # the file is the changed one now

    def test_a_loop_changed_since_it_was_shown_is_refused_and_left(self):
        rc, out = self.run_cli(["set", "--loop", "widgets", "--cap", "7"])
        self.assertEqual(rc, 0, out)
        changed = self.file.read_bytes()
        self.assertNotEqual(changed, self.shown)
        rc, out = self.run_cli([*ON, "--if-config", self.digest])
        self.assertEqual(rc, 2, out)
        self.assertIn("refused: the loop is not as it was when this change was confirmed", out)
        self.assertIn("nothing written", out)
        self.unchanged(changed)
        # Without the flag the same command goes through: the flag is what binds it.
        self.assertEqual(self.run_cli(list(ON))[0], 0)

    def test_a_change_that_lands_after_the_first_look_is_caught_under_the_write_lock(self):
        # The file is as shown when `set` loads it and checks it, and is changed before the
        # write: the comparison that counts is the one made where the write is.
        other = json.loads(self.shown)
        other["cap"] = (other.get("cap") or 3) + 4
        late = json.dumps(other).encode()
        real = cli_common._verify_routes
        seen = []

        def then_changed(loop, roles):
            real(loop, roles)
            if not seen:                            # after `_check` passed, before `_commit`
                seen.append(self.file.read_bytes())
                self.file.write_bytes(late)
        with patch.object(cli_common, "_verify_routes", side_effect=then_changed):
            rc, out = self.run_cli([*ON, "--if-config", self.digest])
        self.assertEqual(seen, [self.shown], "the early check passed on the file as shown")
        self.assertEqual(rc, 2, out)
        self.assertIn("refused: [widgets] was changed by something else while this was being made", out)
        self.assertIn("nothing written", out)
        self.unchanged(late)

    def test_it_binds_turning_adjudication_on_and_nothing_else(self):
        cap = str(config.load_id("widgets")["cap"])
        for argv, said in (
                (("set", "--loop", "widgets", "--cap", "7"), "goes with --adjudicator-profile"),
                (("set", "--loop", "widgets", "--adjudicator", "off"), "goes with --adjudicator-profile"),
                ((*ON, "--cap", "7"), "and --cap was given beside it"),
                # Review F4: a flag that would change nothing is still a flag given.
                ((*ON, "--cap", cap), "and --cap was given beside it"),
                ((*ON, "--adjudicator-route", "widgets-breach"), "and --adjudicator-route was given beside it"),
                ((*ON, "--observer-profile", "default", "--observer-route", "widgets-watch"),
                 "and --observer-profile, --observer-route were given beside it")):
            with self.subTest(argv[3:]):
                rc, out = self.run_cli([*argv, "--if-config", self.digest])
                self.assertEqual(rc, 2, out)
                self.assertIn(f"refused: {as_seen.FLAG} ", out)
                self.assertIn(said, out)
                self.assertIn("nothing written", out)
                self.unchanged(self.shown)

    def test_an_empty_or_malformed_digest_is_not_the_flag_left_out(self):
        # Review F3: a caller's empty variable turned the binding and the alone-rule off.
        for value in ("", "  ", "abc", self.digest[:-1], self.digest + "0", "z" * 64):
            for extra in ((), ("--cap", "7")):
                with self.subTest(value=value, extra=extra):
                    rc, out = self.run_cli([*ON, *extra, "--if-config", value])
                    self.assertEqual(rc, 2, out)
                    self.assertIn(f"refused: {as_seen.FLAG} takes the SHA-256", out)
                    self.unchanged(self.shown)
        # Left out altogether, `set` is as it always was, other settings and all.
        rc, out = self.run_cli([*ON, "--cap", "7"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load_id("widgets")["cap"], 7)

    def test_the_host_wide_notice_is_not_touched_by_a_refused_bound_set(self):
        # Review F2: the host-notice flags were applied before the binding was looked at.
        from diaktoros import host_notice
        rc, out = self.run_cli(["set", "--host-notice-route", "host-warning", "--host-notice-profile", "default"])
        self.assertEqual(rc, 0, out)
        before = host_notice.read()
        self.assertTrue(before)
        for name, digest in (("a stale digest", "0" * 64), ("the matching digest", self.digest)):
            with self.subTest(name):
                rc, out = self.run_cli([*ON, "--if-config", digest, "--host-notice-off"])
                self.assertEqual(rc, 2, out)
                self.assertIn("--host-notice-off was given beside it", out)
                self.assertNotIn("removed", out)
                self.assertEqual(host_notice.read(), before)
                self.unchanged(self.shown)

    def test_the_change_is_built_from_the_file_that_was_shown(self):
        # Review F1: `set` loaded the loop while the file was another (A), the shown file (B) was
        # put back before the bytes were compared, both comparisons saw B, and A's settings were
        # written over B's. The loop is now parsed from the bytes that are compared, so a read
        # that sees another file has nothing to hand the change.
        from diaktoros.cli import set_command
        shown_cap = json.loads(self.shown)["cap"]
        other = json.loads(self.shown)
        other["cap"] = shown_cap + 4
        another = json.dumps(other).encode()

        def sees_another(real):
            def read(*args, **kwargs):
                self.file.write_bytes(another)          # A is there for this read only
                try:
                    return real(*args, **kwargs)
                finally:
                    self.file.write_bytes(self.shown)   # and B is back straight after
            return read
        for name, target, attr in (("the loader", config, "load_id"), ("set's own load", set_command, "_load_loop")):
            with self.subTest(name), patch.object(target, attr, side_effect=sees_another(getattr(target, attr))):
                rc, out = self.run_cli([*ON, "--if-config", self.digest])
                self.assertEqual(rc, 0, out)
                after = json.loads(self.file.read_bytes())
                self.assertEqual(after["cap"], shown_cap, "another file's setting was written over the shown one")
                self.assertEqual(after["adjudicator"]["profile"], "arbiter")
                self.assertEqual({**after, "adjudicator": {}, "seats": None},
                                 {**json.loads(self.shown), "adjudicator": {}, "seats": None})
            self.run_cli(["set", "--loop", "widgets", "--adjudicator", "off"])
            self.file.write_bytes(self.shown)
        # Changed and still changed: the named file is not the one there.
        self.file.write_bytes(another)
        rc, out = self.run_cli([*ON, "--if-config", self.digest])
        self.assertEqual(rc, 2, out)
        self.assertIn("the loop is not as it was when this change was confirmed", out)
        self.assertEqual(self.file.read_bytes(), another)

    def test_a_loop_uninstalled_while_its_route_is_written_gets_no_adjudicator(self):
        # Review F6: `uninstall` deletes the config under neither lock. It could land after the
        # write and before the route was in, and `set` then said "adjudication on" for a loop
        # that was gone, leaving its route behind.
        from diaktoros.cli import lifecycle
        loop = config.load_id("widgets")
        real, removed = cli_common._install_routes, []

        def then_uninstalled(updated, roles=None, **more):
            real(updated, roles=roles, **more)
            self.assertIsNone(lifecycle._uninstall_config(loop, None, False, removed, []))
        for bound in ((), ("--if-config", self.digest)):
            with self.subTest(bound=bool(bound)):
                self.file.write_bytes(self.shown)
                removed.clear()
                with patch.object(cli_common, "_install_routes", side_effect=then_uninstalled):
                    rc, out = self.run_cli([*ON, *bound])
                self.assertEqual(removed, ["config"], "the real uninstall step ran inside the change")
                self.assertEqual(rc, 2, out)
                self.assertIn("adjudication NOT turned on: [widgets] was removed by something else "
                              "while its route was being written. The route was taken back", out)
                self.assertNotIn("adjudication on:", out)
                self.assertFalse(self.file.exists(), "the uninstall was undone")
                self.assertNotIn("widgets-breach", self.loop_routes())

    def test_a_config_changed_by_a_writer_that_takes_no_lock_is_left_as_that_writer_made_it(self):
        real = cli_common._install_routes
        other = json.dumps({**json.loads(self.shown), "cap": json.loads(self.shown)["cap"] + 4}).encode()

        def then_changed(updated, roles=None, **more):
            real(updated, roles=roles, **more)
            self.file.write_bytes(other)
        with patch.object(cli_common, "_install_routes", side_effect=then_changed):
            rc, out = self.run_cli([*ON, "--if-config", self.digest])
        self.assertEqual(rc, 2, out)
        self.assertIn("was changed by something else while its route was being written", out)
        self.unchanged(other)

    def test_a_failed_route_write_puts_the_shown_file_back(self):
        from diaktoros import routes
        with patch.object(routes, "new_route", side_effect=OSError("disk full")):
            rc, out = self.run_cli([*ON, "--if-config", self.digest])
        self.assertEqual(rc, 2, out)
        self.assertIn("adjudication install FAILED", out)
        self.assertIn("config and route restored", out)
        self.unchanged(self.shown)
        self.assertEqual(self.run_cli([*ON, "--if-config", self.digest])[0], 0)


class Unbound(tgs.Base):
    """Turning adjudication on with no ``--if-config`` holds the config lock too (review F5).
    It is the lock every config write takes, held from the read of what a rollback restores to
    the end of that rollback: without it another writer lands in between and the rollback puts
    the older file back over its change."""

    def test_a_failed_route_write_does_not_roll_back_over_another_writers_change(self):
        import threading
        self.install("acme/widgets")
        file = config.config_dir() / "widgets.json"
        before = json.loads(file.read_bytes())
        theirs = {**config.load_id("widgets"), "cap": before["cap"] + 4}
        landed_during, writer = [], threading.Thread(target=lambda: cli_common._write_config(theirs))

        def fails_after_another_writer_tries(loop, roles):
            writer.start()                       # a second `hermes dk` process, as far as the lock goes
            writer.join(1.0)
            landed_during.append(not writer.is_alive())
            raise OSError("disk full")
        with patch.object(cli_common, "_install_routes", side_effect=fails_after_another_writer_tries):
            rc, out = self.run_cli(list(ON))        # no --if-config
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertEqual(rc, 2, out)
        self.assertIn("adjudication install FAILED", out)
        self.assertIn("config and route restored", out)
        self.assertEqual(landed_during, [False], "the other write landed inside the change")
        after = json.loads(file.read_bytes())
        self.assertEqual(after["cap"], before["cap"] + 4, "the rollback put the older file back over it")
        self.assertFalse((after.get("adjudicator") or {}).get("route"))
        self.assertNotIn("widgets-breach", self.loop_routes())

    def test_it_still_turns_on_and_off_as_it_did(self):
        self.on_then_off()

    def on_then_off(self):
        self.install("acme/widgets")
        rc, out = self.run_cli(list(ON))
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load_id("widgets")["adjudicator"]["profile"], "arbiter")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator", "off"])
        self.assertEqual(rc, 0, out)


class HostLock(tgs.Base):
    """Review F6, #3407: ``uninstall`` holds the host's install lock for its whole run and
    neither of the others, so that is the lock a change to a loop has to hold too."""

    def setUp(self):
        super().setUp()
        self.install("acme/widgets")
        self.file = config.config_dir() / "widgets.json"
        self.digest = as_seen.digest(self.file.read_bytes())

    def held_elsewhere(self) -> None:
        process = other("sys.stdin.readline()")      # until this test lets it go
        self.addCleanup(process.communicate, "\n")
        self.assertEqual(process.stdout.readline(), "held\n")

    def test_while_an_uninstall_runs_no_adjudication_change_begins(self):
        self.refused_while_held((ON, (*ON, "--if-config", self.digest)), on=False)

    def test_while_an_uninstall_runs_adjudication_is_not_turned_off(self):
        rc, out = self.run_cli(list(ON))
        self.assertEqual(rc, 0, out)
        self.refused_while_held(((*ON[:3], "--adjudicator", "off"),), on=True)

    def refused_while_held(self, changes, on: bool) -> None:
        before = self.file.read_bytes()
        self.held_elsewhere()
        for argv in changes:
            with self.subTest(argv=argv[3:]), patch.object(install_marker, "TRIES", 1):
                rc, out = self.run_cli(list(argv))
                self.assertEqual(rc, 2, out)
                self.assertIn("refused: an `init`, `uninstall` or `backup` is running on this "
                              "host right now", out)
                self.assertIn("nothing written", out)
                self.assertNotIn("adjudication o", out)
                self.assertEqual(self.file.read_bytes(), before)
                self.assertEqual("widgets-breach" in self.loop_routes(), on)

    def test_while_adjudication_is_changed_no_uninstall_begins(self):
        real, said = cli_common._install_routes, []

        def then_an_uninstall_tries(updated, roles=None, **more):
            real(updated, roles=roles, **more)
            said.append(other("pass").communicate(timeout=30)[0])
        real_write, said_off = cli_common._write_config, []

        def off_then_tries(*args, **kwargs):
            said_off.append(other("pass").communicate(timeout=30)[0])
            return real_write(*args, **kwargs)
        for bound in ((), ("--if-config", self.digest)):
            with self.subTest(bound=bool(bound)):
                said.clear()
                with patch.object(cli_common, "_install_routes",
                                  side_effect=then_an_uninstall_tries):
                    rc, out = self.run_cli([*ON, *bound])
                self.assertEqual(said, ["busy\n"], "an uninstall began inside the change")
                self.assertEqual(rc, 0, out)
                self.assertIn("adjudication on: profile arbiter", out)
                self.assertEqual(other("pass").communicate(timeout=30)[0], "held\n")  # let go
                said_off.clear()
                with patch.object(cli_common, "_write_config", side_effect=off_then_tries):
                    rc, out = self.run_cli([*ON[:3], "--adjudicator", "off"])
                self.assertEqual(rc, 0, out)
                self.assertEqual(said_off, ["busy\n"], "an uninstall began inside turning off")
                self.digest = as_seen.digest(self.file.read_bytes())

    def test_a_set_refused_for_a_busy_lock_has_not_touched_the_host_notice(self):
        # Review F7: the host-notice flags were applied before the lock was asked for, so a
        # refusal that said "nothing written" had already removed the host's destination.
        from diaktoros import host_notice
        rc, out = self.run_cli(["set", "--host-notice-route", "host-warning",
                                "--host-notice-profile", "default"])
        self.assertEqual(rc, 0, out)
        before, file = host_notice.read(), self.file.read_bytes()
        self.assertTrue(before)
        self.held_elsewhere()
        changes = ((*ON, "--host-notice-off"), (*ON[:3], "--adjudicator", "off", "--host-notice-off"),
                   (*ON[:3], "--adjudicator-route", "other-breach", "--host-notice-off"))
        for argv in changes:
            with self.subTest(argv=argv[3:]), patch.object(install_marker, "TRIES", 1):
                rc, out = self.run_cli(list(argv))
                self.assertEqual(rc, 2, out)
                self.assertIn("is running on this host right now", out)
                self.assertNotIn("removed", out)
                self.assertEqual(host_notice.read(), before)
                self.assertEqual(self.file.read_bytes(), file)

    def test_a_lock_path_that_cannot_be_used_is_a_refusal_not_a_crash(self):
        lock = config.config_dir() / install_marker.LOCK
        lock.unlink(missing_ok=True)
        lock.mkdir()
        self.addCleanup(lock.rmdir)
        before = self.file.read_bytes()
        rc, out = self.run_cli(list(ON))
        self.assertEqual(rc, 2, out)
        self.assertIn("install.lock cannot be opened as a lock", out)
        self.assertIn("Remove it, then run this again; nothing written", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(self.file.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
