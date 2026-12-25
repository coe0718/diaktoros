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
        self.file.write_text("{not json")
        self.assertIsNone(start_finish.unfinished("acme/widgets"))

    def test_the_loop_it_shows_is_parsed_from_the_bytes_it_binds_the_change_to(self):
        # Review F1: the bytes for --if-config and the loop that was shown were two reads with a
        # load between them. A file that was another only while it was loaded gave the wizard
        # another loop to describe, and the digest of the first to authorize.
        from unittest import mock
        other = json.loads(self.shown)
        other["seats"]["reviewer"]["profile"] = "different"
        real = config.load_id

        def sees_another(loop_id):
            self.file.write_bytes(json.dumps(other).encode())      # another file, for this read only
            try:
                return real(loop_id)
            finally:
                self.file.write_bytes(self.shown)
        with mock.patch.object(config, "load_id", side_effect=sees_another):
            loop, seen = start_finish.unfinished("acme/widgets")
        self.assertEqual(seen, self.shown)
        shown = config.normalize(json.loads(self.shown), self.file)
        self.assertEqual(config.seat_profile(loop, "reviewer"), config.seat_profile(shown, "reviewer"))
        self.assertNotEqual(config.seat_profile(loop, "reviewer"), "different")
        self.assertEqual(loop, shown)
        # And a file that is another when it is read is that other loop, bytes and all.
        self.file.write_bytes(json.dumps(other).encode())
        loop, seen = start_finish.unfinished("acme/widgets")
        self.assertEqual((config.seat_profile(loop, "reviewer"), seen), ("different", json.dumps(other).encode()))

    def test_the_read_back_passes_what_a_real_set_wrote_and_nothing_else(self):
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        self.assertEqual(start_finish._in_place("widgets", self.shown, "arbiter"), ("asked", ""))
        has, differs = start_finish._in_place("widgets", self.shown, "judge")
        self.assertEqual((has, differs), ("other", "its adjudicator runs as profile arbiter, not judge"))

    def test_the_read_back_names_each_way_the_loop_is_not_as_asked(self):
        has, differs = start_finish._in_place("widgets", self.shown, "arbiter")     # before any `set`
        self.assertEqual(has, "none")
        self.assertEqual(differs, "its adjudicator runs as profile none, not arbiter, "
                                  "its adjudicator has no route to be woken by")
        rc, out = self.turn_on()
        self.assertEqual(rc, 0, out)
        on = self.file.read_bytes()
        changed = json.loads(on)
        changed["cap"] = changed["cap"] + 2
        self.file.write_text(json.dumps(changed))
        self.assertEqual(start_finish._in_place("widgets", self.shown, "arbiter"), (
            "asked", "something other than its adjudicator has changed since this step showed it to you"))
        posted = json.loads(on)
        posted["seats"]["adjudicator"] = {**(posted["seats"].get("adjudicator") or {}), "login": "judge-bot"}
        self.file.write_text(json.dumps(posted))
        has, differs = start_finish._in_place("widgets", self.shown, "arbiter")
        self.assertEqual(has, "asked")
        self.assertIn("its rulings are posted on GitHub as an account this step did not name", differs)
        routeless = json.loads(on)
        routeless["adjudicator"].pop("route")
        self.file.write_text(json.dumps(routeless))
        self.assertEqual(start_finish._in_place("widgets", self.shown, "arbiter"),
                         ("other", "its adjudicator has no route to be woken by"))
        self.file.write_text("{not json")
        self.assertEqual(start_finish._in_place("widgets", self.shown, "arbiter")[0], "unknown")
        self.file.unlink()
        has, differs = start_finish._in_place("widgets", self.shown, "arbiter")
        self.assertEqual(has, "unknown")
        self.assertIn("it cannot be read", differs)

    def through_the_real_set(self, after_commit=None, shims=False):
        """The step with every question answered yes, on the real ``set``; ``after_commit``
        runs once ``set`` has written, where its shim install would be."""
        import argparse
        import contextlib
        import io
        from unittest import mock
        from diaktoros.cli import common as cli_common

        def install_shims(*_a, **_k):
            if after_commit:
                after_commit()
            return shims
        out = io.StringIO()
        with mock.patch.object(start_finish, "_yes", return_value=True), \
                mock.patch.object(start_finish, "_profile", return_value="arbiter"), \
                mock.patch.object(cli_common, "_install_shims", side_effect=install_shims), \
                contextlib.redirect_stdout(out):
            code = start_finish.offer(argparse.Namespace(), "acme/widgets", lambda text: text, True)
        return code, out.getvalue()

    def test_a_change_beside_a_committed_adjudicator_is_still_added_not_a_retry(self):
        # Review F2, second round, through the real `set`: the shim install fails, and the cap
        # is changed after the commit. The adjudicator is on; the step said it was not added.
        def cap_changes():
            now = json.loads(self.file.read_bytes())
            now["cap"] = now["cap"] + 2
            self.file.write_text(json.dumps(now))
        code, said = self.through_the_real_set(cap_changes)
        self.assertEqual(code, 1, said)
        self.assertIn("adjudication on: profile arbiter, route widgets-breach written", said)
        self.assertEqual(json.loads(self.file.read_bytes())["adjudicator"]["profile"], "arbiter")
        self.assertIn("The adjudicator was added: the loop on acme/widgets has it, as profile arbiter.", said)
        self.assertIn("The loop also differs from the one you were shown: something other than its "
                      "adjudicator has changed", said)
        self.assertIn("Do not run `set` again for this", said)
        self.assertNotIn("was not added", said)
        self.assertNotIn("Again: `hermes dk set", said)

    def test_a_loop_that_cannot_be_read_back_is_said_as_not_known(self):
        code, said = self.through_the_real_set(lambda: self.file.write_text("{not json"))
        self.assertEqual(code, 1, said)
        self.assertIn("the loop cannot be read back (it cannot be read (JSONDecodeError)), so whether "
                      "the adjudicator was added is not known.", said)
        self.assertIn("Look before running anything again: `hermes dk status --loop widgets`.", said)
        self.assertNotIn("was not added", said)
        self.assertNotIn("Again: `hermes dk set", said)

    def test_a_shim_that_fails_after_set_committed_is_said_as_added_and_not_finished(self):
        code, said = self.through_the_real_set()
        self.assertEqual(code, 1, said)
        self.assertIn("The adjudicator was added: the loop on acme/widgets has it, as profile arbiter.", said)
        self.assertIn("`set` did not finish (exit 1)", said)
        self.assertNotIn("also differs", said)
        self.assertNotIn("was not added", said)
        rc, again = self.run_cli(["set", "--loop", "widgets", "--adjudicator-profile", "arbiter"])
        self.assertEqual(rc, 0, again)
        self.assertIn("already on", again)      # why the retry is not offered

    def test_the_real_set_with_everything_working_ends_in_place(self):
        code, said = self.through_the_real_set(shims=True)
        self.assertEqual(code, 0, said)
        self.assertIn("The adjudicator is in place", said)
        self.assertEqual(config.load_id("widgets")["adjudicator"]["profile"], "arbiter")


if __name__ == "__main__":
    unittest.main()
