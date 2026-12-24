"""The wizard's "finish" step against a real loop file (#3378): which loop it offers itself
for, and its read-back after a real ``hermes dk set``. What it says and asks is
tests/test_start_finish.py."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402
from diaktoros.cli import as_seen, start_finish  # noqa: E402
import test_gate_shims as tgs  # noqa: E402


class Loop(tgs.Base):
    def setUp(self):
        super().setUp()
        self.install("acme/widgets")
        self.file = config.config_dir() / "widgets.json"
        self.shown = self.file.read_bytes()

    def turn_on(self, profile="arbiter", *more):
        return self.run_cli(["set", "--loop", "widgets", "--adjudicator-profile", profile,
                             "--if-config", as_seen.digest(self.shown), *more])

    def test_the_loop_it_finishes_has_a_fixer_and_no_adjudicator(self):
        loop, seen = start_finish.unfinished("acme/widgets")
        self.assertEqual((loop["id"], seen), ("widgets", self.shown))
        self.assertEqual(start_finish.unfinished("ACME/Widgets")[0]["id"], "widgets")
        self.assertIsNone(start_finish.unfinished("acme/other"))
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        self.assertIsNone(start_finish.unfinished("acme/widgets"), "it has its adjudicator")

    def test_a_loop_with_no_fixer_two_loops_or_an_unreadable_one_is_not_offered(self):
        from unittest import mock
        self.assertIsNotNone(start_finish.unfinished("acme/widgets"))
        with mock.patch.object(config, "has_fixer", return_value=False):       # it only reviews
            self.assertIsNone(start_finish.unfinished("acme/widgets"))
        with mock.patch.object(config, "loop_ids_for_repo", return_value=["widgets", "second"]):
            self.assertIsNone(start_finish.unfinished("acme/widgets"), "two loops for one repository")
        with mock.patch.object(config, "loop_ids_for_repo", return_value=[]):
            self.assertIsNone(start_finish.unfinished("acme/widgets"))
        real = config.load_id

        def written_meanwhile(loop_id):                 # the file changes while it is read
            loop = real(loop_id)
            self.file.write_bytes(self.shown + b" ")
            return loop
        with mock.patch.object(config, "load_id", side_effect=written_meanwhile):
            self.assertIsNone(start_finish.unfinished("acme/widgets"))
        self.file.write_text("{not json")
        self.assertIsNone(start_finish.unfinished("acme/widgets"))

    def test_the_read_back_passes_what_a_real_set_wrote_and_nothing_else(self):
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        self.assertEqual(start_finish._in_place("widgets", self.shown, "arbiter"), "")
        self.assertIn("its adjudicator runs as profile arbiter, not judge",
                      start_finish._in_place("widgets", self.shown, "judge"))

    def test_the_read_back_names_each_way_the_loop_is_not_as_asked(self):
        self.assertIn("its adjudicator runs as profile none, not arbiter",
                      start_finish._in_place("widgets", self.shown, "arbiter"))
        self.assertIn("its adjudicator has no route to be woken by",
                      start_finish._in_place("widgets", self.shown, "arbiter"))
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        on = self.file.read_bytes()
        changed = json.loads(on)
        changed["cap"] = changed["cap"] + 2
        self.file.write_text(json.dumps(changed))
        self.assertEqual(start_finish._in_place("widgets", self.shown, "arbiter"),
                         "something other than its adjudicator has changed since this step showed it to you")
        posted = json.loads(on)
        posted["seats"]["adjudicator"] = {**(posted["seats"].get("adjudicator") or {}), "login": "judge-bot"}
        self.file.write_text(json.dumps(posted))
        self.assertIn("its rulings are posted on GitHub as an account this step did not name",
                      start_finish._in_place("widgets", self.shown, "arbiter"))
        self.file.write_text("{not json")
        self.assertIn("it cannot be read", start_finish._in_place("widgets", self.shown, "arbiter"))
        self.file.unlink()
        self.assertIn("it cannot be read", start_finish._in_place("widgets", self.shown, "arbiter"))


if __name__ == "__main__":
    unittest.main()
