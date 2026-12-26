"""The wizard's remembered no (#3378): what is kept, and that the file is no authority."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import stat
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros.cli import start_declined  # noqa: E402

LOOP = {"id": "widgets", "repo": "Acme/Widgets", "tokens": {"rev-bot": "/keys/rev"}}


class Declined(unittest.TestCase):
    def setUp(self):
        self.file = start_declined.path()
        self.addCleanup(self.clear)
        self.clear()

    def clear(self):
        if self.file.is_symlink() or self.file.is_file():
            self.file.unlink()
        elif self.file.is_dir():
            self.file.rmdir()

    def test_a_no_is_kept_for_that_loop_and_part_and_nothing_else_is_written(self):
        self.assertFalse(start_declined.has(LOOP, "triage"))
        start_declined.said_no(LOOP, "triage")
        start_declined.said_no(LOOP, "triage")                      # twice is once
        self.assertTrue(start_declined.has(LOOP, "triage"))
        self.assertTrue(start_declined.has({**LOOP, "repo": "acme/widgets"}, "triage"))
        self.assertFalse(start_declined.has(LOOP, "adjudicator"))
        self.assertFalse(start_declined.has({**LOOP, "id": "second"}, "triage"))
        self.assertFalse(start_declined.has({**LOOP, "repo": "acme/other"}, "triage"))
        self.assertEqual(json.loads(self.file.read_text()),
                         {"version": 1, "declined": [["widgets", "acme/widgets", "triage"]]})
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertNotIn("/keys/rev", self.file.read_text())
        start_declined.asked(LOOP, "adjudicator")                   # not kept: nothing to drop
        self.assertTrue(start_declined.has(LOOP, "triage"))
        start_declined.asked(LOOP, "triage")
        self.assertFalse(start_declined.has(LOOP, "triage"))

    def test_a_file_that_is_not_what_it_writes_is_read_as_empty_so_the_question_is_asked(self):
        entry = ["widgets", "acme/widgets", "triage"]
        for text in ("", "{", "[]", json.dumps({"version": 2, "declined": [entry]}),
                     json.dumps({"version": 1, "declined": [entry], "more": 1}),
                     json.dumps({"version": 1, "declined": [entry, entry[:2]]}),
                     json.dumps({"version": 1, "declined": [entry, [*entry[:2], "no such part"]]}),
                     json.dumps({"version": 1, "declined": [entry, ["widgets", 7, "triage"]]}),
                     json.dumps({"version": 1, "declined": {"widgets": "triage"}}),
                     json.dumps({"version": 1, "declined": [entry] * (start_declined.MOST + 1)}),
                     json.dumps({"version": 1, "declined": [entry], "pad": "x" * start_declined.BYTES})):
            with self.subTest(text=text[:60]):
                self.file.parent.mkdir(parents=True, exist_ok=True)
                self.file.write_text(text)
                self.assertFalse(start_declined.has(LOOP, "triage"))

    def test_a_link_or_a_directory_in_its_place_is_never_read(self):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        elsewhere = self.file.with_name("elsewhere.json")
        elsewhere.write_text(json.dumps({"version": 1, "declined": [["widgets", "acme/widgets", "triage"]]}))
        self.addCleanup(elsewhere.unlink)
        os.symlink(elsewhere, self.file)
        self.assertFalse(start_declined.has(LOOP, "triage"))
        self.file.unlink()
        self.file.mkdir()
        self.assertFalse(start_declined.has(LOOP, "triage"))
        start_declined.said_no(LOOP, "triage")                      # cannot be kept: no error
        self.assertFalse(start_declined.has(LOOP, "triage"))

    def test_only_so_many_are_kept_and_the_oldest_go_first(self):
        for number in range(start_declined.MOST + 3):
            start_declined.said_no({**LOOP, "id": f"loop{number}"}, "triage")
        self.assertFalse(start_declined.has({**LOOP, "id": "loop0"}, "triage"))
        self.assertTrue(start_declined.has({**LOOP, "id": f"loop{start_declined.MOST + 2}"}, "triage"))
        self.assertEqual(len(json.loads(self.file.read_text())["declined"]), start_declined.MOST)

    def test_uninstall_drops_the_loops_noes_and_leaves_the_others(self):
        import test_gate_shims as tgs

        class Installed(tgs.Base):
            def runTest(self):
                self.install("acme/widgets")
                loop = {"id": "widgets", "repo": "acme/widgets"}
                start_declined.said_no(loop, "triage")
                start_declined.said_no(loop, "adjudicator")
                start_declined.said_no({**loop, "id": "second"}, "triage")
                rc, out = self.run_cli(["uninstall", "--loop", "widgets"])
                self.assertEqual(rc, 0, out)
                self.assertEqual(json.loads(start_declined.path().read_text())["declined"],
                                 [["second", "acme/widgets", "triage"]])
        result = Installed().run()
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)


if __name__ == "__main__":
    unittest.main()
