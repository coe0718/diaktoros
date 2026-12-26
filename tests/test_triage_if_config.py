"""``triage --enable ... --if-config SHA256`` (#3378): triage is turned on only on the loop that
was shown. The wizard's last step shows a loop, waits for a yes, and then runs this; ``triage``
reads the loop afresh, so without the flag it changes whatever is there by then."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402
from diaktoros.cli import as_seen  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
import test_gate_shims as tgs  # noqa: E402

ON = ("triage", "--loop", "widgets", "--enable", "--triage-profile", "arbiter", "--author",
      "Owner", "--labels", "bug,docs,P1")
ROUTE = "widgets-triage"
CHANGED = "the loop is not as it was when this change was confirmed"


class Fixture(tgs.Base):
    def setUp(self):
        super().setUp()
        self.install("acme/widgets")
        self.file = config.config_dir() / "widgets.json"
        self.shown = self.file.read_bytes()
        self.digest = as_seen.digest(self.shown)

    def bound(self, *extra, digest=None):
        return self.run_cli([*ON, *extra, "--if-config", self.digest if digest is None else digest])

    def unchanged(self, since: bytes) -> None:
        self.assertEqual(self.file.read_bytes(), since)
        self.assertNotIn(ROUTE, self.loop_routes())

    def another(self) -> bytes:
        other = json.loads(self.shown)
        other["cap"] = other["cap"] + 4
        return json.dumps(other).encode()


class IfConfig(Fixture):
    def test_the_loop_that_was_shown_gets_its_triage(self):
        rc, out = self.bound()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"route written: {ROUTE}", out)
        triage = config.load_id("widgets")["triage"]
        self.assertEqual((triage["profile"], triage["authors"], triage["labels"]),
                         ("arbiter", ["owner"], ["bug", "docs", "P1"]))
        self.assertIn(ROUTE, self.loop_routes())
        after = json.loads(self.file.read_bytes())
        self.assertEqual({**after, "triage": None, "seats": None},
                         {**json.loads(self.shown), "triage": None, "seats": None})
        rc, out = self.bound(digest=self.digest.upper() + " ")      # as typed by hand
        self.assertEqual(rc, 2, out)                # the file is the changed one now
        self.assertIn(CHANGED, out)

    def test_a_loop_changed_since_it_was_shown_is_refused_and_left(self):
        rc, out = self.run_cli(["set", "--loop", "widgets", "--cap", "7"])
        self.assertEqual(rc, 0, out)
        changed = self.file.read_bytes()
        self.assertNotEqual(changed, self.shown)
        rc, out = self.bound()
        self.assertEqual(rc, 2, out)
        self.assertIn(f"refused: {CHANGED}", out)
        self.assertIn("nothing written", out)
        self.unchanged(changed)
        self.assertEqual(self.run_cli(list(ON))[0], 0)      # the flag is what binds it

    def test_the_change_is_built_from_the_file_that_was_shown(self):
        # A loop loaded while the file was another, with the shown file put back before the
        # bytes are compared, must not have the other file's settings written over the shown.
        another, shown_cap = self.another(), json.loads(self.shown)["cap"]
        real = config.load_id

        def sees_another(*args, **kwargs):
            self.file.write_bytes(another)              # there for this read only
            try:
                return real(*args, **kwargs)
            finally:
                self.file.write_bytes(self.shown)       # and the shown one is back straight after
        with patch.object(config, "load_id", side_effect=sees_another):
            rc, out = self.bound()
        self.assertEqual(rc, 0, out)
        after = json.loads(self.file.read_bytes())
        self.assertEqual(after["cap"], shown_cap, "another file's setting was written over the shown one")
        self.assertEqual(after["triage"]["profile"], "arbiter")

    def test_nothing_else_writes_the_loop_between_the_comparison_and_the_write(self):
        theirs = {**config.load_id("widgets"), "cap": json.loads(self.shown)["cap"] + 4}
        writer = threading.Thread(target=lambda: cli_common._write_config(theirs))
        real, landed_during = cli_common._verify_routes, []

        def then_another_writer_tries(loop, roles):
            writer.start()                  # a second `hermes dk` process, as far as the lock goes
            writer.join(1.0)
            landed_during.append(not writer.is_alive())
            return real(loop, roles)
        with patch.object(cli_common, "_verify_routes", side_effect=then_another_writer_tries):
            rc, out = self.bound()
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertEqual(rc, 0, out)
        self.assertEqual(landed_during, [False], "another write landed between the check and the write")

    def test_a_failed_route_write_puts_the_shown_file_back(self):
        with patch.object(cli_common, "_install_routes", side_effect=OSError("disk full")):
            rc, out = self.bound()
        self.assertEqual(rc, 2, out)
        self.assertIn("triage install FAILED: disk full; config and route restored", out)
        self.unchanged(self.shown)
        self.assertEqual(self.bound()[0], 0)        # and it is still the loop that was shown


    def test_a_gate_shim_that_cannot_be_installed_takes_the_whole_change_back(self):
        # Review F1: the shim was installed after the change was committed, so a failure left
        # triage on with no gate, exit 1, and the same digest refused on the retry.
        from diaktoros import route_intent
        from diaktoros.gate import shims
        intent = route_intent.load(config.load_id("widgets"))
        with patch.object(shims, "install", side_effect=OSError("disk full")):
            rc, out = self.bound()
        self.assertEqual(rc, 2, out)
        self.assertIn("triage install FAILED: disk full; config and route restored", out)
        self.assertNotIn("route written", out)
        self.assertNotIn("triage ON", out)
        self.unchanged(self.shown)
        self.assertEqual(route_intent.load(config.load_id("widgets")), intent)
        rc, out = self.bound()                      # the same digest, once the disk has room
        self.assertEqual(rc, 0, out)
        self.assertIn(f"route written: {ROUTE}", out)
        self.assertIn(ROUTE, self.loop_routes())

class Refused(Fixture):
    def test_an_empty_or_malformed_digest_is_not_the_flag_left_out(self):
        for digest in ("", " ", "abc", self.digest[:-1], self.digest + "0", "g" * 64):
            with self.subTest(digest=digest):
                rc, out = self.bound(digest=digest)
                self.assertEqual(rc, 2, out)
                self.assertIn("--if-config takes the SHA-256 of the loop's config file", out)
                self.unchanged(self.shown)

    def test_it_binds_turning_triage_on_and_nothing_beside_it(self):
        for extra, said in ((("--dry-run",), "--dry-run was given beside it"),
                            (("--admin-token", "owner"), "--admin-token was given beside it"),
                            (("--admin-token", ""), "--admin-token was given beside it"),
                            (("--admin-token", "owner", "--admin-token="),
                             "--admin-token was given beside it")):
            with self.subTest(extra=extra):
                rc, out = self.bound(*extra)
                self.assertEqual(rc, 2, out)
                self.assertIn(said, out)
                self.unchanged(self.shown)
        for argv in (("triage", "--loop", "widgets", "--disable"),
                     ("triage", "--loop", "widgets"),
                     ("triage", "--loop", "widgets", "--labels", "bug")):
            with self.subTest(argv=argv[3:]):
                rc, out = self.run_cli([*argv, "--if-config", self.digest])
                self.assertEqual(rc, 2, out)
                self.assertIn("--if-config binds turning triage on: give --enable with it", out)
                self.unchanged(self.shown)

    def test_a_loop_that_is_not_there_is_refused_as_the_loader_says(self):
        rc, out = self.run_cli(["triage", "--loop", "nobody", "--enable", "--if-config", self.digest])
        self.assertEqual(rc, 2, out)
        self.assertIn("refused: no such loop:", out)
        self.assertIn("nothing written", out)


class Unbound(Fixture):
    """With no ``--if-config`` the config lock is held for the whole write and its rollback
    too: let go after the write, another writer landed before a route failure and the rollback
    put the older file back over its change."""

    def test_a_failed_route_write_does_not_roll_back_over_another_writers_change(self):
        before = json.loads(self.shown)
        theirs = {**config.load_id("widgets"), "cap": before["cap"] + 4}
        landed_during, writer = [], threading.Thread(target=lambda: cli_common._write_config(theirs))

        def fails_after_another_writer_tries(loop, roles):
            writer.start()
            writer.join(1.0)
            landed_during.append(not writer.is_alive())
            raise OSError("disk full")
        with patch.object(cli_common, "_install_routes", side_effect=fails_after_another_writer_tries):
            rc, out = self.run_cli(list(ON))
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertEqual(rc, 2, out)
        self.assertIn("config and route restored", out)
        self.assertEqual(landed_during, [False], "the other write landed inside the change")
        after = json.loads(self.file.read_bytes())
        self.assertEqual(after["cap"], before["cap"] + 4, "the rollback put the older file back over it")
        self.assertFalse((after.get("triage") or {}).get("route"))
        self.assertNotIn(ROUTE, self.loop_routes())

    def test_a_failed_gate_shim_is_still_said_with_its_repair_and_triage_stays_on(self):
        from diaktoros.gate import shims
        with patch.object(shims, "install", side_effect=OSError("disk full")):
            rc, out = self.run_cli(list(ON))
        self.assertEqual(rc, 1, out)
        self.assertIn("gate shim install FAILED: disk full", out)
        self.assertIn("fix it, then: hermes dk apply --loop widgets", out)
        self.assertIn(ROUTE, self.loop_routes())
        self.assertEqual(config.load_id("widgets")["triage"]["route"], ROUTE)

    def test_it_still_turns_on_changes_and_off_as_it_did(self):
        self.assertEqual(self.run_cli(list(ON))[0], 0)
        rc, out = self.run_cli(["triage", "--loop", "widgets", "--labels", "bug"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load_id("widgets")["triage"]["labels"], ["bug"])
        rc, out = self.run_cli(["triage", "--loop", "widgets", "--disable"])
        self.assertEqual(rc, 0, out)
        self.assertNotIn(ROUTE, self.loop_routes())


if __name__ == "__main__":
    unittest.main()
