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
        # No watchdog here: a gate would start its own sweep (#3132, tests/test_config_refused.py).
        self.enterContext(mock.patch.object(config_refused, "_start_sweep"))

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

    def refused_for(self, files: list, reason: str) -> str:
        self.stray()
        cause = {**config_refused._cause(["ruleset.json"], reason), "files": files}
        with mock.patch.object(config_refused, "scan", return_value=({t.REPO: cause}, [])):
            return self.by_id()["widgets"]["refused"]

    def assertKeepsReasonAndFix(self, refused: str, reason: str) -> None:
        self.assertLessEqual(len(refused), desktop_api.REFUSED_MAX)
        self.assertIn(f" — {reason}", refused)
        self.assertTrue(refused.endswith("Fix: move the stray file to ~/.hermes/backups, or run "
                                         "hermes dk doctor --loop widgets"), refused)

    def test_a_long_reason_is_bounded(self):
        reason = " ".join(["x"] * 5000)[:config_refused.REASON_MAX]
        refused = self.refused_for(["a" * 900], "x " * 5000)
        self.assertKeepsReasonAndFix(refused, reason)
        self.assertTrue(refused.startswith("a" * (config_refused.NAME_MAX - 1) + "…"), refused)

    def test_many_long_file_names_give_way_to_the_reason_and_the_fix(self):
        # #3129: four refused siblings with 188-character names once pushed both off the end.
        files = [f"{n}{'b' * 180}.json" for n in "wxyz"]
        raw = "unknown key in the loop file " * 20
        reason = " ".join(raw.split())[:config_refused.REASON_MAX]   # as long as a reason gets
        refused = self.refused_for(files, raw)
        self.assertKeepsReasonAndFix(refused, reason)
        self.assertIn(" and 1 more — ", refused)              # how many were left out
        self.assertTrue(refused.startswith("w" + "b" * (config_refused.NAME_MAX - 2) + "…, x"))
        # A short reason leaves room for every name, each shortened.
        refused = self.refused_for(files, "unknown key rules")
        self.assertKeepsReasonAndFix(refused, "unknown key rules")
        self.assertEqual(refused.count("…"), 4, refused)

    def test_a_long_loop_id_keeps_its_whole_doctor_command(self):
        # Review of #3145: a 220-character loop id and a 300-character loader reason left no room
        # for the fix, and the cap cut the id out of `hermes dk doctor --loop`.
        lid, repo = "l" * 220, "acme/long-id"
        base = {**self.widgets(), "repo": repo}
        (t.LOOPS_DIR / f"{lid}.json").write_text(json.dumps(
            {**base, "id": lid, "state_dir": str(t.TMP / "long-state")}))
        (t.LOOPS_DIR / "stray.json").write_text(json.dumps(
            {**base, "id": "stray", "k" * 400: 1, "state_dir": str(t.TMP / "stray-state")}))
        config_refused.record_gate(repo, t.pr_payload(7), "refused", "gate_reviewer")
        refused = self.by_id()[lid]["refused"]
        self.assertLessEqual(len(refused), desktop_api.REFUSED_MAX)
        self.assertTrue(refused.endswith(f"hermes dk doctor --loop {lid}"), refused)
        self.assertIn("k" * 100, refused)                     # what the reason could keep
        self.assertTrue(refused.startswith("1 file — "), refused)

    def test_with_no_room_for_any_name_the_count_stands_in(self):
        files = [f"{n}.json" for n in range(3)]
        self.assertEqual(config_refused._files_within(files, 4), "3 files")
        self.assertEqual(config_refused._files_within(files[:1], 0), "1 file")
        self.assertEqual(config_refused._files_within(files, 20), "0.json and 2 more")

    def test_thousands_of_strays_take_linear_memory(self):
        # Review of #3145: every shorter list was built up front, so 6,000 names held 419 MiB.
        import tracemalloc
        files = [f"stray-{n:05}.json" for n in range(6000)]
        tracemalloc.start()
        try:
            text = config_refused._files_within(files, 100)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLessEqual(len(text), 100)
        self.assertTrue(text.endswith(" more"), text)
        self.assertLess(peak, 5 * 2 ** 20)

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
