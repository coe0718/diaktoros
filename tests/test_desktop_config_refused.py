#!/usr/bin/env python3
"""#3085: Desktop's ``/loops`` says when the host refuses a loop whose own file loads.

A stray sibling file that won't load and names the loop's repository, or a second loop file for
it, makes every gate for that repository decline. ``desktop_api.loops`` marks each such loop with
a bounded ``refused`` text, by the rule the gates use (``config_refused.scan``), and never lets
that check fail the list. Real loop files in the harness's disposable config directory.
"""
from __future__ import annotations
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import json
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from diaktoros import config, config_refused, desktop_api  # noqa: E402

KEYS = {"id", "repo", "unreadable", "reason", "refused"}


class LoopsRefused(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t.HOST = t.start_sink()
        t.DATA["host"] = t.HOST
        cls._env = dict(os.environ)
        os.environ.update(t.env())

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        t.reset(prs={"7": t.pr(7)})
        t.STATE_DIR.mkdir(parents=True, exist_ok=True)

    def widgets(self) -> dict:
        return json.loads((t.LOOPS_DIR / "widgets.json").read_text())

    def stray(self) -> None:
        """A ruleset backup saved into the config directory, as on 2026-12-14: it names the
        loop's repository and carries a key the loader refuses."""
        cfg = {**self.widgets(), "id": "ruleset", "rules": [{"name": "main"}],
               "state_dir": str(t.TMP / "ruleset-state")}
        (t.LOOPS_DIR / "ruleset.json").write_text(json.dumps(cfg))

    def duplicate(self) -> None:
        cfg = {**self.widgets(), "id": "widgets2", "state_dir": str(t.TMP / "widgets2-state")}
        (t.LOOPS_DIR / "widgets2.json").write_text(json.dumps(cfg))

    def by_id(self) -> dict:
        listed = desktop_api.loops()
        for entry in listed:
            self.assertEqual(set(entry), KEYS, entry)          # every entry, the same keys
        return {entry["id"]: entry for entry in listed}

    def test_a_healthy_loop_is_not_refused(self):
        self.assertEqual(self.by_id()["widgets"]["refused"], "")

    def test_a_stray_sibling_refuses_the_loop_that_loads(self):
        self.stray()
        loops = self.by_id()
        widgets, ruleset = loops["widgets"], loops["ruleset"]
        self.assertFalse(widgets["unreadable"])
        self.assertIn("ruleset.json", widgets["refused"])
        self.assertIn("rules", widgets["refused"])            # the loader's reason
        self.assertIn("Fix: move the stray file to ~/.hermes/backups, or run hermes dk doctor "
                      "--loop widgets", widgets["refused"])
        self.assertNotIn("`", widgets["refused"])
        self.assertNotIn("\n", widgets["refused"])
        self.assertLessEqual(len(widgets["refused"]), desktop_api.REFUSED_MAX)
        # The stray itself is the unreadable entry, with no refusal of its own.
        self.assertTrue(ruleset["unreadable"])
        self.assertEqual(ruleset["refused"], "")

    def test_the_record_adds_since_when_and_the_dropped_events(self):
        self.stray()
        config_refused.record_gate(t.REPO, t.pr_payload(7), "refused", "gate_reviewer")
        config_refused.record_gate(t.REPO, t.pr_payload(7), "refused", "gate_reviewer")
        refused = self.by_id()["widgets"]["refused"]
        self.assertIn("(since ", refused)
        self.assertIn("2 event(s) dropped", refused)
        self.assertIn("no notice sent yet", refused)

    def test_duplicate_loop_files_refuse_both(self):
        self.duplicate()
        loops = self.by_id()
        for loop_id in ("widgets", "widgets2"):
            refused = loops[loop_id]["refused"]
            self.assertIn("widgets.json, widgets2.json", refused)
            self.assertIn("duplicate loop configs", refused)
            self.assertIn("move one of them to ~/.hermes/backups, or run hermes dk doctor "
                          f"--loop {loop_id}", refused)

    def test_a_long_reason_is_bounded(self):
        self.stray()
        long = {**config_refused._cause(["ruleset.json"], "x " * 5000), "files": ["a" * 900]}
        with mock.patch.object(config_refused, "scan", return_value=({t.REPO: long}, [])):
            refused = self.by_id()["widgets"]["refused"]
        self.assertEqual(len(refused), desktop_api.REFUSED_MAX)

    def test_a_scan_error_leaves_the_list_and_says_nothing(self):
        self.stray()
        with mock.patch.object(config_refused, "scan", side_effect=OSError("disk gone")):
            loops = self.by_id()
        self.assertEqual(sorted(loops), ["ruleset", "widgets"])
        self.assertEqual(loops["widgets"]["refused"], "")

    def test_an_unreadable_record_drops_only_the_since_when(self):
        self.stray()
        record = config_refused.path()
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("{ not json")
        refused = self.by_id()["widgets"]["refused"]
        self.assertIn("ruleset.json", refused)
        self.assertNotIn("(since ", refused)
        self.assertEqual(record.read_text(), "{ not json")      # read only, never replaced

    def test_a_record_with_damaged_fields_drops_only_the_since_when(self):
        # Review of #3127, F1: valid JSON, wrong values. /loops, status and explain all still
        # name the live cause; only the record's details go.
        self.stray()
        record = config_refused.path()
        record.parent.mkdir(parents=True, exist_ok=True)
        damaged = {"repos": {t.REPO: {"first_at": "never", "dropped": "bad"}},
                   "last_good": {}}
        record.write_text(json.dumps(damaged))
        entries = self.by_id()
        self.assertIn("ruleset.json", entries["widgets"]["refused"])
        self.assertNotIn("(since ", entries["widgets"]["refused"])
        loop = config.load_id("widgets")
        self.assertTrue(any("ruleset.json" in line for line in config_refused.status_lines(loop)))
        self.assertTrue(any("ruleset.json" in line
                            for line in config_refused.explain_lines(loop, 7)))
        self.assertEqual(json.loads(record.read_text()), damaged)       # read only


if __name__ == "__main__":
    unittest.main()
