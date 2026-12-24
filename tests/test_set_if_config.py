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
        self.assertIn("refused: the loop is not as it was when this change was confirmed", out)
        self.unchanged(late)

    def test_it_binds_turning_adjudication_on_and_nothing_else(self):
        for argv, said in (
                (("set", "--loop", "widgets", "--cap", "7"), "goes with --adjudicator-profile"),
                (("set", "--loop", "widgets", "--adjudicator", "off"), "goes with --adjudicator-profile"),
                ((*ON, "--cap", "7"), "binds turning adjudication on, alone"),
                ((*ON, "--observer-profile", "default", "--observer-route", "widgets-watch"),
                 "binds turning adjudication on, alone")):
            with self.subTest(argv[3:]):
                rc, out = self.run_cli([*argv, "--if-config", self.digest])
                self.assertEqual(rc, 2, out)
                self.assertIn(f"refused: {as_seen.FLAG} {said}", out)
                self.assertIn("nothing written", out)
                self.unchanged(self.shown)

    def test_a_failed_route_write_puts_the_shown_file_back(self):
        from diaktoros import routes
        with patch.object(routes, "new_route", side_effect=OSError("disk full")):
            rc, out = self.run_cli([*ON, "--if-config", self.digest])
        self.assertEqual(rc, 2, out)
        self.assertIn("adjudication install FAILED", out)
        self.assertIn("config and route restored", out)
        self.unchanged(self.shown)
        self.assertEqual(self.run_cli([*ON, "--if-config", self.digest])[0], 0)


if __name__ == "__main__":
    unittest.main()
