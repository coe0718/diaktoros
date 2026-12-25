"""``set --adjudicator-profile ... --if-config SHA256`` (#3378): adjudication is turned on only
on the loop that was shown. The wizard's last step shows a loop, waits for a yes, and then runs
this; ``set`` reads the loop afresh, so without the flag it changes whatever is there by then."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402
from diaktoros.cli import as_seen  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
import test_gate_shims as tgs  # noqa: E402

ON = ("set", "--loop", "widgets", "--adjudicator-profile", "arbiter")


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
        self.install("acme/widgets")
        rc, out = self.run_cli(list(ON))
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load_id("widgets")["adjudicator"]["profile"], "arbiter")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--adjudicator", "off"])
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
