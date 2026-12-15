"""`--if-config SHA256`: a verb changes the loop that was looked at, or none (#2966; review of
#3111, F1).

`hermes dk start` shows a person a loop, asks, and may wait as long as they take to answer.
`setup --add-fixer` and `fixer-push` then read the loop afresh. With the flag each refuses
unless the config file is, byte for byte, the one it was given the SHA-256 of.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import hashlib
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_setup as base  # noqa: E402
import test_setup_add_fixer as added  # noqa: E402
from diaktoros import config  # noqa: E402
from diaktoros.cli import as_seen  # noqa: E402

t = base.t
REFUSED = "its config file has changed since (--if-config)"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class IfConfig(added.AddFixer):
    def edit(self, **changes) -> bytes:
        """As `set` or another install would leave it: the same loop id, another file."""
        base.LOOP_FILE.write_text(json.dumps({**self.raw(), **changes}, indent=2))
        return base.LOOP_FILE.read_bytes()

    def push(self, *extra) -> tuple[int, str]:
        parser = t.parser_for(None)
        return t.run_cli(parser.parse_args(["fixer-push", "--loop", base.LOOP_ID, "--enable",
                                            "--acknowledge-pr-race", *extra]))

    def test_the_fixer_is_added_to_the_loop_whose_file_it_was_given(self):
        rc, out = self.add("--if-config", sha(self.before).upper())     # however it is written
        self.assertEqual(rc, 0, out)
        self.assertTrue(config.has_fixer(config.load_id(base.LOOP_ID)))

    def test_a_loop_changed_since_is_refused_and_left_as_it_is(self):
        now = self.edit(review_only=["someone-else"])
        rc, out = self.add("--if-config", sha(self.before))
        self.assertEqual(rc, 2, out)
        self.assertIn(f"setup --add-fixer refused: the loop is not as it was when this change "
                      f"was confirmed: {REFUSED}", out)
        self.assertIn("nothing written", out)
        self.assertEqual(base.LOOP_FILE.read_bytes(), now)
        self.assertFalse(config.has_fixer(config.load_id(base.LOOP_ID)))
        self.assertEqual(self.ran, [], out)

    def test_a_loop_that_is_gone_is_refused_too(self):
        base.LOOP_FILE.unlink()
        rc, out = self.add("--if-config", sha(self.before))
        self.assertEqual(rc, 2, out)
        self.assertFalse(base.LOOP_FILE.exists())

    def test_installing_a_loop_has_nothing_to_compare_and_refuses_the_flag(self):
        rc, out = self.setup_cli(*self.flags("--no-fixer", "--ingress", "sweep",
                                             "--if-config", sha(self.before)))
        self.assertEqual(rc, 2, out)
        self.assertIn("--if-config goes with --add-fixer", out)
        self.assertEqual(base.LOOP_FILE.read_bytes(), self.before)

    def test_pushes_are_turned_on_for_the_loop_whose_file_it_was_given(self):
        self.add()
        rc, out = self.push("--if-config", sha(base.LOOP_FILE.read_bytes()))
        self.assertEqual(rc, 0, out)
        self.assertTrue(config.unattended_fixer_push_enabled(config.load_id(base.LOOP_ID)))

    def test_pushes_are_not_turned_on_for_a_loop_changed_since(self):
        self.add()
        seen = base.LOOP_FILE.read_bytes()
        now = self.edit(review_only=["someone-else"])
        rc, out = self.push("--if-config", sha(seen))
        self.assertEqual(rc, 2, out)
        self.assertIn(f"refused: the loop is not as it was when this change was confirmed: "
                      f"{REFUSED}", out)
        self.assertEqual(base.LOOP_FILE.read_bytes(), now)
        self.assertFalse(config.unattended_fixer_push_enabled(config.load_id(base.LOOP_ID)))
        rc, out = self.push()                       # without the flag: as it always was
        self.assertEqual(rc, 0, out)

    def test_what_is_compared(self):
        self.assertEqual(as_seen.read("no-such-loop"), b"")
        self.assertEqual(as_seen.read(base.LOOP_ID), self.before)
        self.assertEqual(as_seen.digest(b""), sha(b""))


for _name in dir(added.AddFixer):                          # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(IfConfig):
        setattr(IfConfig, _name, None)

if __name__ == "__main__":
    unittest.main()
