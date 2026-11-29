"""#2799 (the #2773 review's F6): the settings form's ``observer_events`` field, branch by branch.

``apply`` (``settings_form.apply_settings``) sets the feed's ``events`` from it, ``all`` removes
the list, an unknown name or a loop with no feed is refused; ``init`` takes the form's list for a
new feed when ``--observer-events`` is not given, and refuses a bad one before writing anything.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402
from diaktoros.cli import common as cli_common, install  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402

FEED = {"route": "feed", "profile": "p", "events": ["verdict"]}


def loop(observer=None) -> dict:
    """A raw loop, with ``observer`` as its feed when given."""
    raw = {"id": "widgets", "repo": "acme/widgets", "cap": 3, "fixers": ["fixer"],
           "reviewers": ["reviewer"], "read_token": "reader", "clone": "/some/where",
           "base": "main", "seats": {"reviewer": {"profile": "rev", "route": "r"},
                                     "fixer": {"profile": "fix", "route": "f"}}}
    return {**raw, "observer": dict(observer)} if observer is not None else raw


class Apply(unittest.TestCase):
    def apply(self, raw, value):
        return settings_form.apply_settings(raw, {"observer_events": value})

    def test_names_set_the_list_lowercased_deduplicated_and_sorted(self):
        got = self.apply(loop(FEED), "Shadow, approved shadow")["observer"]
        self.assertEqual(got["events"], ["approved", "shadow"])
        self.assertEqual((got["route"], got["profile"]), ("feed", "p"))

    def test_all_removes_the_list_so_every_event_is_sent(self):
        got = self.apply(loop(FEED), "all")["observer"]
        self.assertNotIn("events", got)
        self.assertEqual(got["route"], "feed")

    def test_an_unknown_name_is_refused_by_name(self):
        with self.assertRaises(config.ConfigError) as caught:
            self.apply(loop(FEED), "approved, shadwo")
        self.assertIn("unknown event(s) shadwo", str(caught.exception))

    def test_a_loop_with_no_feed_is_refused(self):
        for raw in (loop(), loop({"profile": "p"})):
            with self.subTest(observer=raw.get("observer")), \
                    self.assertRaises(config.ConfigError) as caught:
                self.apply(raw, "shadow")
            self.assertIn("needs the loop's observer feed", str(caught.exception))

    def test_a_blank_field_leaves_the_feed_as_it_is(self):
        self.assertEqual(self.apply(loop(FEED), "")["observer"], FEED)


class Init(unittest.TestCase):
    """``init``'s observer block (``_observer_args``) and its check (``_init_limits``)."""

    def args(self, events=""):
        return argparse.Namespace(observer_profile="p", observer_route="", observer_deliver="",
                                  observer_events=events, observer_digest_min=0)

    def form(self, value):
        return mock.patch.dict(cli_common._SETTINGS, {"observer_events": value})

    def test_the_forms_list_is_a_new_feeds_events(self):
        with self.form("shadow, approved"):
            self.assertEqual(install._observer_args(self.args(), "w")["events"],
                             ["approved", "shadow"])

    def test_the_flag_wins_over_the_form(self):
        with self.form("shadow"):
            self.assertEqual(install._observer_args(self.args(["verdict"]), "w")["events"],
                             ["verdict"])

    def test_all_or_a_blank_form_sets_no_list(self):
        for value in ("all", ""):
            with self.subTest(value=value), self.form(value):
                self.assertNotIn("events", install._observer_args(self.args(), "w"))

    def test_init_refuses_an_unknown_name_in_the_form_before_writing(self):
        with self.form("shadwo"):
            d = settings_form.settings_defaults(cli_common._SETTINGS)
            with self.assertRaises(config.ConfigError) as caught:
                install._init_limits(self.args(), d)
        self.assertIn("init: observer_events: unknown event(s) shadwo", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
