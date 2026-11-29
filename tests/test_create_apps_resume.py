"""#2762: `create-apps --loop` resuming a reader App weighs the webhook state it was made with
against the one the loop needs now, and never prints contradicting steps.

Each test runs the real ``hermes dk create-apps`` with the real ``app_manifest.create``: the
session file already holds the Apps, so the run resumes them all and opens no browser, and its
whole printed output (the resume lines, then ``next:``) is what is checked.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_app_cli as app_cli  # noqa: E402
import test_token_file_settings as tfs  # noqa: E402
from diaktoros import app_manifest as am  # noqa: E402
from diaktoros import config  # noqa: E402

SETTINGS = "https://github.com/settings/apps/widgets-dk-reader"
SET = "hermes dk set --loop widgets --ingress app-webhook"
ARM = "hermes dk app-webhook --loop widgets --set"


class ResumedReaderSteps(app_cli.Base):
    def setUp(self):
        super().setUp()
        rc, out = self.run_cli(self.app_argv(reviewer=tfs.REV,
                                             tokens=[(tfs.READER, self.pats["read"]),
                                                     (tfs.REV, self.pats["rev"]),
                                                     (tfs.FIX, self.pats["fix"])]))
        self.assertEqual(rc, 0, out)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.apps_dir = pathlib.Path(tmp.name) / "apps"

    def on_app_ingress(self):
        data = json.loads(self.loop_file().read_text())
        data["apps"] = {**(data.get("apps") or {}),
                        "acme-reader[bot]": {"app_id": 5, "key_file": str(self.key("read"))}}
        data.update(ingress="app-webhook", ingress_app="acme-reader[bot]")
        self.loop_file().write_text(json.dumps(data))

    def resume(self, made_active, *argv, prefix="widgets-dk"):
        """Run create-apps over a session that already made this run's reader and reviewer, the
        reader with ``made_active`` (None: a session from before #1623, with no state)."""
        apps = {role: {"slug": f"{prefix}-{role}", "id": n, "login": f"{prefix}-{role}[bot]",
                       "key_file": f"/k/{role}.pem", "made_at": 1}
                for n, role in enumerate(("reader", "reviewer"), 1)}
        if made_active is not None:
            apps["reader"]["hook_active"] = made_active
        host = config.webhook_host("https://gateway.example", required=True)
        am.save_session(self.apps_dir, {"runs": {am.run_key("acme", False, prefix, host): {
            "apps": apps, "owner": "acme", "org": False, "prefix": prefix, "host": host}}})
        rc, out = self.run_cli(["create-apps", "--owner", "acme", "--roles", "reader,reviewer",
                                "--key-dir", str(self.apps_dir), *argv])
        self.assertEqual(rc, 0, out)
        self.assertIn("reader: widgets-dk-reader (made earlier", out)
        self.assertNotIn("opening http", out)
        return [line.strip() for line in out.splitlines()]

    def only_index(self, lines, match):
        """The index of the one printed line ``match`` accepts (a failure, not an error, else)."""
        found = [i for i, line in enumerate(lines) if match(line)]
        self.assertEqual(len(found), 1, lines)
        return found[0]

    def assert_choice_then_switch(self, lines, state, keep):
        choice = self.only_index(lines, lambda line: "Either keep repo hooks" in line)
        switch = self.only_index(lines, lambda line: line.startswith(SET))
        self.assertEqual(lines[switch + 1], ARM, lines)
        self.assertEqual(switch, choice + 1, lines)
        line = lines[choice]
        self.assertIn(f"the reader's webhook {state}, but this loop's events come through repo "
                      "hooks", line)
        self.assertIn(f"set the webhook inactive in {SETTINGS} and skip the next two steps", line)
        # The switch follows the App ingress choice, never the advice to set it inactive.
        self.assertTrue(line.endswith(f"Or move this loop to App ingress: {keep} and run the next "
                                      "two steps"), line)
        self.assertLess(line.index("inactive"), line.index("Or move"))
        self.assertTrue(lines[switch + 2].startswith("hermes dk protect"), lines)

    def test_a_reader_made_active_on_a_loop_now_on_repo_hooks(self):
        lines = self.resume(True, "--loop", "widgets")
        self.assertTrue(any("was made with its webhook active, and a rerun does not change it: "
                            f"set it inactive in {SETTINGS}" in line for line in lines), lines)
        self.assert_choice_then_switch(lines, "was made active", "leave it Active")

    def test_an_unrecorded_reader_on_a_repo_hooks_loop(self):
        lines = self.resume(None, "--loop", "widgets")
        self.assertTrue(any("was made before its webhook state was recorded" in line
                            for line in lines), lines)
        self.assert_choice_then_switch(lines, "may be active (this App's record does not say)",
                                       "set it Active there")
        self.assertFalse(any(line.startswith("check that the reader's webhook") for line in lines))

    def test_a_reader_made_inactive_on_a_repo_hooks_loop(self):
        lines = self.resume(False, "--loop", "widgets")
        self.assertFalse(any("a rerun does not change it" in line for line in lines), lines)
        self.assertIn("the reader's webhook was made inactive (this loop's events come through "
                      f"repo hooks); to move to App ingress later, first set it Active in "
                      f"{SETTINGS}", lines)
        self.assertFalse(any(SET in line or ARM in line for line in lines), lines)

    def test_a_reader_made_inactive_on_a_loop_now_on_app_ingress(self):
        self.on_app_ingress()
        lines = self.resume(False, "--loop", "widgets")
        self.assertTrue(any("was made with its webhook inactive, and a rerun does not change it: "
                            f"set it Active in {SETTINGS}" in line for line in lines), lines)
        self.assertIn("the reader's webhook was made inactive, but this loop is on App ingress: "
                      f"it delivers nothing until you set it Active in {SETTINGS}; move this "
                      "loop's ingress to this App only after that", lines)
        self.assertFalse(any("come through repo hooks" in line for line in lines), lines)
        self.assertFalse(any(SET in line or ARM in line for line in lines), lines)

    def test_a_reader_made_active_on_an_app_ingress_loop(self):
        self.on_app_ingress()
        lines = self.resume(True, "--loop", "widgets")
        self.assertFalse(any("inactive" in line or "Either" in line for line in lines), lines)
        switch = self.only_index(lines, lambda line: line.startswith(SET))
        self.assertEqual(lines[switch + 1], ARM, lines)

    def test_without_a_loop_the_app_ingress_setup_waits_for_an_active_webhook(self):
        argv = ("--prefix", "widgets-dk", "--host", "https://gateway.example")
        for made_active, first in ((False, True), (None, True), (True, False)):
            with self.subTest(made_active=made_active):
                lines = self.resume(made_active, *argv)
                setup = lines[self.only_index(lines, lambda s: s.startswith("hermes dk setup"))]
                self.assertEqual(f"after making sure the reader's webhook is Active in {SETTINGS}"
                                 in setup, first, setup)
                self.assertFalse(any(line.startswith("hermes dk set ") for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
