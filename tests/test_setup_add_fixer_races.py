"""`setup --add-fixer` between its checks and its write, and when the write fails (#2966,
slice 2; review of #3096).

The change is built, checked and shown, then a person is asked. What was checked can stop
being true while they read: a route can be claimed, the loop can be changed. Both are checked
again where nothing can come between the check and the write, and a loop or a route that
changed is left as it is. tests/test_setup_add_fixer.py has the command itself.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import fcntl
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_setup_add_fixer as adds  # noqa: E402
from diaktoros import config, routes  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.cli import setup_add_fixer  # noqa: E402


class ChangedMeanwhile(adds.AddFixer):
    """Review of #3096, F1 and F2: between the checks and the write there is a question."""

    def at_the_question(self, change) -> tuple[int, str]:
        """``setup --add-fixer`` with ``change()`` made while it waits for the yes."""
        def agree(*args, **kwargs):
            change()
            return True
        with mock.patch.object(setup_add_fixer, "_agree", agree):
            return self.add()

    def test_a_route_somebody_claimed_meanwhile_is_theirs(self):
        theirs = {**routes.route(f"{adds.base.LOOP_ID}-review"), "prompt": "someone else's",
                  "script": "their_gate.py"}
        rc, out = self.at_the_question(lambda: routes.restore_entries({adds.ROUTE: theirs}))
        self.assertEqual(rc, 2, out)
        self.assertIn("(it was free when the change was shown); nothing written", out)
        self.assertEqual((routes.route(adds.ROUTE), adds.base.LOOP_FILE.read_bytes(), self.ran),
                         (theirs, self.before, []))

    def test_a_loop_somebody_changed_meanwhile_is_not_written_over(self):
        def change():
            adds.base.LOOP_FILE.write_text(json.dumps(
                {**json.loads(self.before), "review_only": ["new-author"]}))
        rc, out = self.at_the_question(change)
        self.assertEqual(rc, 2, out)
        self.assertIn("was changed by something else while this was being confirmed", out)
        self.assertEqual(self.raw()["review_only"], ["new-author"])
        self.assertFalse(self.raw().get("fixers"))
        self.assertIsNone(routes.route(adds.ROUTE))
        self.assertEqual(self.ran, [])
        rc, out = self.add()                                 # run again: on the loop as it is
        self.assertEqual((rc, self.raw()["review_only"], self.raw()["fixers"]),
                         (0, ["new-author"], [adds.t.FIXER]), out)


    def test_a_loop_written_while_it_was_being_read_is_not_taken_for_what_was_read(self):
        real = config.load_id

        def load(loop_id):
            loop = real(loop_id)
            adds.base.LOOP_FILE.write_text(json.dumps(
                {**json.loads(self.before), "review_only": ["new-author"]}))
            return loop
        with mock.patch.object(setup_add_fixer.config, "load_id", load):
            rc, out = self.add()
        self.assertEqual(rc, 2, out)
        self.assertIn("is being changed by something else. Run it again; nothing written", out)
        self.assertEqual((self.raw()["review_only"], self.ran), (["new-author"], []))


class TakenBack(adds.AddFixer):
    def test_no_config_write_can_land_between_the_write_and_a_rollback(self):
        """Round 2, F4: the config lock is held to the end of the change. A write that waited
        for it would otherwise be put back to the old file with the rest when the route fails."""
        held = []

        def routes_fail(*args, **kwargs):
            lock = config.config_dir() / ".fixer-push-policy.lock"
            with lock.open("a+b") as other:                  # another writer's own open file
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                    fcntl.flock(other, fcntl.LOCK_UN)
                except BlockingIOError:
                    held.append(True)
            raise OSError("disk full")
        with mock.patch.object(cli_common, "_install_routes", routes_fail):
            rc, out = self.add()
        self.assertEqual((rc, held), (2, [True]), out)
        self.unchanged(out)
        with config.push_policy_lock():                      # and it is let go afterwards
            pass

    def test_a_gate_shim_that_cannot_be_written_is_said_and_stops_before_the_checks(self):
        with mock.patch.object(cli_common, "_install_shims", return_value=False):
            rc, out = self.add()
        self.assertEqual((rc, self.ran), (1, []), out)
        self.assertTrue(config.has_fixer(config.load_id(adds.base.LOOP_ID)))   # kept: run it again

    def test_a_route_that_cannot_be_written_puts_the_config_back(self):
        with mock.patch.object(cli_common, "_install_routes", side_effect=OSError("disk full")):
            rc, out = self.add()
        self.assertEqual(rc, 2, out)
        self.assertIn("adding the fixer seat FAILED: disk full; config and route restored", out)
        self.unchanged(out)
        self.assertFalse(config.has_fixer(config.load_id(adds.base.LOOP_ID)))


for _class in (ChangedMeanwhile, TakenBack):
    for _name in dir(adds.AddFixer):                       # the fixtures' own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class                                                 # not collected a second time

if __name__ == "__main__":
    unittest.main()
