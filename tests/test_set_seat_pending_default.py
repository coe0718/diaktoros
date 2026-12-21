"""``set``: a seat's concurrency is weighed against the loop default the same ``set`` writes.

A seat value is left out only when the seat runs at it both before and after this ``set``; any
other value is pinned, so a limit named beside a moving default is kept when the default moves
again. Weighing it against the old default alone drops a value equal to that default while the
default moves, and the seat silently follows the new one.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import cli, config  # noqa: E402
from diaktoros.cli import set_parser  # noqa: E402


def _loop(concurrency: int = 1, clone: str = "/some/where", **extra) -> dict:
    raw = {"id": "widgets", "repo": "acme/widgets", "cap": 3, "concurrency": concurrency,
           "fixers": ["fixer"], "reviewers": ["reviewer"], "read_token": "reader",
           "clone": clone, "base": "main",
           "seats": {"reviewer": {"profile": "rev", "route": "r"},
                     "fixer": {"profile": "fix", "route": "f"}}}
    raw.update(extra)
    return raw


class SetSeatAgainstPendingDefault(unittest.TestCase):
    def setUp(self):
        # A home of its own: a loop file left in the shared test home is a loop to later tests.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = pathlib.Path(temp.name)
        self.dir = home / "review-loops.d"
        self.dir.mkdir()
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(home),
                                           "DIAKTOROS_CONFIG_DIR": str(self.dir)})
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(config.config_dir(), self.dir)

    def run_set(self, raw: dict, *flags: str) -> tuple[int, str, dict]:
        (self.dir / "widgets.json").write_text(json.dumps(raw))
        parser = argparse.ArgumentParser()
        set_parser.add_set(parser.add_subparsers())
        args = parser.parse_args(["set", "--loop", "widgets", *flags])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.cmd_set(args)
        return rc, out.getvalue(), config.load_id("widgets")

    def seats(self, loop: dict) -> tuple[int, int]:
        return config.seat_concurrency(loop, "reviewer"), config.seat_concurrency(loop, "fixer")

    def test_a_seat_equal_to_the_old_default_is_pinned_when_the_default_rises(self):
        for flag in ("--reviewer-concurrency", "--fixer-concurrency"):
            with self.subTest(flag=flag):
                rc, out, loop = self.run_set(_loop(1), "--concurrency", "2", flag, "1")
                self.assertEqual(rc, 0, out)
                want = (1, 2) if flag.startswith("--reviewer") else (2, 1)
                self.assertEqual(self.seats(loop), want)
                self.assertIn(f"parallel now: reviewer {want[0]} · fixer {want[1]}", out)

    def test_both_seats_in_one_set_and_the_summary_matches_what_is_stored(self):
        rc, out, loop = self.run_set(_loop(1), "--concurrency", "3", "--reviewer-concurrency",
                                     "1", "--fixer-concurrency", "2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.seats(loop), (1, 2))
        self.assertEqual(loop["concurrency"], 3)
        self.assertIn("reviewer concurrency: 1 → 1  (this seat only)", out)
        self.assertIn("fixer concurrency: 1 → 2  (this seat only)", out)
        self.assertIn("parallel now: reviewer 1 · fixer 2", out)

    def test_lowering_the_default_keeps_a_seat_at_the_old_one(self):
        rc, out, loop = self.run_set(_loop(2), "--concurrency", "1", "--reviewer-concurrency", "2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.seats(loop), (2, 1))

    def test_a_seat_named_at_the_new_default_keeps_it_when_the_default_moves_later(self):
        for flag, want in (("--reviewer-concurrency", (2, 3)), ("--fixer-concurrency", (3, 2))):
            with self.subTest(flag=flag):
                rc, out, loop = self.run_set(_loop(1), "--concurrency", "2", flag, "2")
                self.assertEqual((rc, self.seats(loop)), (0, (2, 2)), out)
                rc, out, loop = self.run_set(loop, "--concurrency", "3")
                self.assertEqual(self.seats(loop), want, out)

    def test_a_seat_named_at_the_value_it_runs_and_keeps_is_no_change(self):
        rc, out, loop = self.run_set(_loop(2), "--reviewer-concurrency", "2")
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing to change", out)
        self.assertNotIn("concurrency", loop["seats"]["reviewer"])

    def test_an_untouched_pin_and_an_omitted_seat(self):
        raw = _loop(1)
        raw["seats"]["fixer"]["concurrency"] = 3
        rc, out, loop = self.run_set(raw, "--concurrency", "2", "--reviewer-concurrency", "1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.seats(loop), (1, 3))
        rc, out, loop = self.run_set(raw, "--concurrency", "2")
        self.assertEqual(self.seats(loop), (2, 3), out)
        rc, out, loop = self.run_set(raw, "--concurrency", "2", "--fixer-concurrency", "3")
        self.assertEqual(self.seats(loop), (2, 3), out)

    def test_a_review_only_loop(self):
        raw = _loop(1, fixers=[], review_only=["someone"])
        del raw["seats"]["fixer"]
        rc, out, loop = self.run_set(raw, "--concurrency", "2", "--reviewer-concurrency", "1")
        self.assertEqual(rc, 0, out)
        self.assertEqual((loop["concurrency"], config.seat_concurrency(loop, "reviewer")), (2, 1))
        rc, out, _ = self.run_set(raw, "--concurrency", "2", "--fixer-concurrency", "1")
        self.assertEqual(rc, 2, out)
        self.assertIn("has no fixer seat", out)

    def test_capacity_checks_and_bad_values_are_still_refused(self):
        rc, out, loop = self.run_set(_loop(1, clone=""), "--concurrency", "1",
                                     "--reviewer-concurrency", "2")
        self.assertEqual(rc, 2, out)
        self.assertIn("seats.reviewer.concurrency > 1 requires 'clone'", out)
        self.assertEqual(self.seats(loop), (1, 1))
        rc, out, _ = self.run_set(_loop(1), "--concurrency", "2", "--reviewer-concurrency", "0")
        self.assertEqual(rc, 2, out)


if __name__ == "__main__":
    unittest.main()
