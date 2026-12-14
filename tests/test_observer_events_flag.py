"""#3055 review 1, F1: ``init --observer-events`` and ``set --observer-events`` refuse an unknown
event by name, with nothing written, through the same check the settings form's
``observer_events`` uses (``settings_form.observer_events``).

Before, both flags passed the raw value into the loop's ``observer.events``, where the loader
keeps it as given: ``--observer-events bogus`` left a feed that silently filtered out every real
event. Valid single and multi-event values, blank (every event) and ``all`` still work, and the
stored strings for a valid value are what they were.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config, observer  # noqa: E402
import test_gate_shims as tgs  # noqa: E402


class InitObserverEventsFlag(tgs.Base):
    def init(self, events):
        return self.run_cli(self.init_argv("acme/widgets", "--observer-profile", "arbiter",
                                           "--observer-events", events))

    def test_an_unknown_event_is_refused_with_nothing_written(self):
        rc, out = self.init("verdict,bogus")
        self.assertEqual(rc, 2, out)
        self.assertIn("init: --observer-events: unknown event(s) bogus", out)
        self.assertEqual(config.all_loops(), [])
        self.assertEqual(self.loop_routes(), {})

    def test_an_unknown_event_is_refused_without_a_feed(self):
        """#3055 review 2, F1: the flag is checked even when init enables no feed."""
        rc, out = self.run_cli(self.init_argv("acme/widgets", "--observer-events", "bogus"))
        self.assertEqual(rc, 2, out)
        self.assertIn("init: --observer-events: unknown event(s) bogus", out)
        self.assertEqual(config.all_loops(), [])

    def test_a_value_naming_no_event_still_means_every_event(self):
        """#3055 review 2, F3: blank-like values (spaces, only separators) are accepted, as
        before this PR, and leave no list: the feed sends every event."""
        for n, value in enumerate((" ", ",,,", " , ")):
            with self.subTest(value=value):
                rc, out = self.run_cli(self.init_argv(f"acme/feed{n}", "--observer-profile",
                                                      "arbiter", "--observer-events", value))
                self.assertEqual(rc, 0, out)
                loop = config.load_id(f"feed{n}")
                self.assertNotIn("events", loop["observer"])
                self.assertTrue(observer.subscribes(loop, "shadow"))

    def test_valid_values_are_stored_normalized(self):
        rc, out = self.init("verdict, closed")
        self.assertEqual(rc, 0, out)
        feed = config.load_id("widgets")["observer"]
        self.assertEqual(feed["events"], ["closed", "verdict"])
        self.assertTrue(observer.subscribes(config.load_id("widgets"), "verdict"))

    def test_all_sends_every_event(self):
        rc, out = self.init("all")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("events", config.load_id("widgets")["observer"])

    def test_every_spelling_the_check_reads_as_all_stores_no_list(self):
        """#3059: the check accepts 'all,' and the like as 'all'; init used to store the raw
        string, which the loader made ['all'], and the feed then matched no event."""
        for n, value in enumerate(("all,", "ALL, ,", "all all")):
            with self.subTest(value=value):
                rc, out = self.run_cli(self.init_argv(f"acme/all{n}", "--observer-profile",
                                                      "arbiter", "--observer-events", value))
                self.assertEqual(rc, 0, out)
                loop = config.load_id(f"all{n}")
                self.assertNotIn("events", loop["observer"])
                self.assertTrue(observer.subscribes(loop, "shadow"))


class SetObserverEventsFlag(tgs.Base):
    def setUp(self):
        super().setUp()
        self.install("acme/widgets", "--observer-profile", "arbiter")

    def set(self, events):
        return self.run_cli(["set", "--loop", "widgets", "--observer-events", events])

    def test_an_unknown_event_is_refused_with_nothing_written(self):
        self.assertEqual(self.set("verdict")[0], 0)
        before = config.load_id("widgets")["observer"]
        rc, out = self.set("bogus")
        self.assertEqual(rc, 2, out)
        self.assertIn("set: --observer-events: unknown event(s) bogus", out)
        self.assertEqual(config.load_id("widgets")["observer"], before)

    def test_single_and_multi_values_are_stored(self):
        for value, stored in (("verdict", ["verdict"]),
                              ("Shadow, approved shadow", ["approved", "shadow"])):
            with self.subTest(value=value):
                rc, out = self.set(value)
                self.assertEqual(rc, 0, out)
                self.assertEqual(config.load_id("widgets")["observer"]["events"], stored)

    def test_blank_and_all_reset_to_every_event(self):
        # " " and ",,," name no event: the reset they were before this PR (#3055 review 2, F3).
        # 'all,' and 'ALL, ,' are 'all' to the check, so they reset too (#3059).
        for value in ("", "all", " ", ",,,", "all,", "ALL, ,"):
            with self.subTest(value=value):
                self.assertEqual(self.set("verdict")[0], 0)
                rc, out = self.set(value)
                self.assertEqual(rc, 0, out)
                self.assertNotIn("events", config.load_id("widgets")["observer"])
                self.assertTrue(observer.subscribes(config.load_id("widgets"), "shadow"))


if __name__ == "__main__":
    unittest.main()
