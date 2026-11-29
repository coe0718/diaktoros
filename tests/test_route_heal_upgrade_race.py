"""#2761: a heal that upgrades a record's prompt and then finds a profile conflict says so.

``route_intent.heal`` decides which records to hold from its first registry read, then upgrades
the others' prompts, then ``routes.heal_entries`` decides against the live bytes. A native writer
(Hermes's CLI or dashboard) takes no plugin lock, so it can rebind the live route to a third
profile in between: the record's prompt is already upgraded when the conflict is found. No lock
in the plugin can close that window, so the report must not say "nothing was touched".

Each test drives the real heal (and one the watchdog's armed sweep) with the native edit
injected at ``route_intent._set_prompt``: right before the real one runs, and right after it.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from diaktoros import prompts, route_intent, routes, watch_mode  # noqa: E402
from scripts import watchdog  # noqa: E402
from test_route_self_heal import Fixture  # noqa: E402

OLD_PROMPT = "the previous reviewer prompt"
UNCHANGED = "the live route, the recorded profile and the seat were not changed"
UPGRADED = "only the intent record's gate prompt was upgraded to this version's text"


class UpgradeThenConflict(Fixture):
    def setUp(self):
        super().setUp()
        self.install()
        # Row 1 at the heal's first read: the live route serves the config's profile ('rev'), the
        # record a stale one, so the record is not held and its old prompt is upgraded.
        entry = route_intent.load(self.loop)["widgets-review"]
        route_intent.record(self.loop, {"widgets-review": dict(
            entry, profile="old-profile", prompt=OLD_PROMPT)})

    def rebind_live(self):
        self.native(lambda d: d["widgets-review"].update(profile="other"))

    def race_heal(self, *, after: bool, run=None):
        """``run`` (the real heal by default) with the native rebind at ``_set_prompt``."""
        real, calls = route_intent._set_prompt, []

        def set_prompt(*args):
            calls.append(args[1])
            if not after:
                self.rebind_live()
            done = real(*args)
            if after:
                self.rebind_live()
            return done
        with mock.patch.object(route_intent, "_set_prompt", side_effect=set_prompt):
            lines = (run or route_intent.heal)(self.loop)
        self.assertEqual(calls, ["widgets-review"], lines)
        return lines

    def assert_upgraded_and_said_so(self, lines):
        recorded = route_intent.load(self.loop)["widgets-review"]
        self.assertEqual((recorded["prompt"], recorded["profile"]),
                         (prompts.REVIEWER, "old-profile"), lines)
        live = self.live()["widgets-review"]
        self.assertEqual(live["profile"], "other", lines)
        conflict = [line for line in lines if routes.PROFILE_CONFLICT in line]
        self.assertEqual(len(conflict), 1, lines)
        for words in ("widgets-review NOT restored", "'rev'", "'old-profile'", "'other'",
                      UNCHANGED, UPGRADED, "earlier in this sweep", "hermes dk doctor"):
            self.assertIn(words, conflict[0])
        self.assertFalse(any("nothing was touched" in line for line in lines), lines)
        self.assertFalse(any("restored 1 route" in line for line in lines), lines)

    def test_a_native_rebind_right_before_the_prompt_write(self):
        registry = []
        real_rebind = self.rebind_live

        def rebind_and_keep():
            real_rebind()
            registry.append(self.subs.read_bytes())
        self.rebind_live = rebind_and_keep
        lines = self.race_heal(after=False)
        self.assert_upgraded_and_said_so(lines)
        self.assertEqual(self.subs.read_bytes(), registry[0], "the heal wrote no route")

    def test_a_native_rebind_right_after_the_prompt_write(self):
        self.assert_upgraded_and_said_so(self.race_heal(after=True))

    def test_through_the_watchdogs_armed_sweep(self):
        st = mock.Mock()
        st.dir = pathlib.Path(self.tmp.name) / "state"
        st.watch.return_value = {}
        with mock.patch.object(watchdog.gate, "hooks_read", return_value=(True, "")), \
                mock.patch.object(watchdog.gh, "auth_probe",
                                  return_value=watchdog.gh.Response({"login": "rev"}, "", 200, {})), \
                mock.patch.object(watch_mode, "TEST", False), \
                mock.patch.object(watchdog.gh, "open_prs", return_value=None):
            lines = self.race_heal(after=False, run=lambda loop: watchdog.sweep_loop(loop, st))
        self.assert_upgraded_and_said_so(lines)

    def test_the_next_sweep_touches_nothing_and_says_so(self):
        # The record now holds three profiles at the first read too: held, so not upgraded again.
        self.race_heal(after=True)
        record = route_intent.path(self.loop).read_bytes()
        lines = route_intent.heal(self.loop)
        self.assertEqual(route_intent.path(self.loop).read_bytes(), record, lines)
        conflict = [line for line in lines if routes.PROFILE_CONFLICT in line]
        self.assertEqual(len(conflict), 1, lines)
        self.assertIn("so nothing was touched", conflict[0])
        self.assertNotIn(UPGRADED, conflict[0])

    def test_a_conflict_with_no_upgrade_still_says_nothing_was_touched(self):
        route_intent.record(self.loop, {"widgets-review": dict(
            route_intent.load(self.loop)["widgets-review"], prompt=prompts.REVIEWER)})
        lines = self.race_heal_without_upgrade()
        conflict = [line for line in lines if routes.PROFILE_CONFLICT in line]
        self.assertEqual(len(conflict), 1, lines)
        self.assertIn("the config does not name, so nothing was touched", conflict[0])
        self.assertNotIn(UPGRADED, conflict[0])

    def race_heal_without_upgrade(self):
        """A rebind that lands before the heal's first read: there is no upgrade to report."""
        self.rebind_live()
        with mock.patch.object(route_intent, "_set_prompt",
                               side_effect=AssertionError("no prompt to upgrade")):
            return route_intent.heal(self.loop)

    def test_a_foreign_entry_after_an_upgrade_names_the_upgrade(self):
        # The same order for a name something else now holds: the record's prompt is upgraded
        # (a foreign entry is not held), then the conflict is reported; the report says both.
        self.native(lambda d: d["widgets-review"].update(script="foreign.py"))
        lines = route_intent.heal(self.loop)
        self.assertEqual(route_intent.load(self.loop)["widgets-review"]["prompt"], prompts.REVIEWER)
        self.assertEqual(self.live()["widgets-review"]["script"], "foreign.py")
        [line] = [line for line in lines if "something else holds this name" in line]
        self.assertIn(f"the live entry was left as it is, and {UPGRADED}", line)
        self.assertIn("Pick another route name", line)


if __name__ == "__main__":
    unittest.main()
