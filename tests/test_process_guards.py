"""``selftest.github_read_only`` and ``selftest.worker_tempdir`` change the process, so two
callers inside at once must not undo each other (#2895).

Before: each call saved what it found and put it back on leaving. With two overlapping, the first
to leave took the guard off under the second, and the second then restored the first's guard for
good. The overlaps here are made with events, not sleeps, so each step happens in a known order.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import gh, selftest  # noqa: E402


def writes_refused() -> bool:
    try:
        gh.fetch({}, "/repos/o/r/issues/1/comments", "POST", {"body": "x"}, "who")
    except selftest.WriteBlocked:
        return True
    return False


class Caller:
    """One caller of a guard on its own thread, stepped from the test: enter, then leave."""

    def __init__(self, guard, fail=False):
        self.inside, self.leave, self.raised = threading.Event(), threading.Event(), None
        self.thread = threading.Thread(target=self.run, args=(guard, fail), daemon=True)

    def run(self, guard, fail):
        try:
            with guard():
                self.inside.set()
                self.leave.wait(10)
                if fail:
                    raise RuntimeError("the turn died")
        except RuntimeError as exc:
            self.raised = exc

    def enter(self):
        self.thread.start()
        assert self.inside.wait(10)
        return self

    def exit(self):
        self.leave.set()
        self.thread.join(10)
        assert not self.thread.is_alive()


class GitHubReadOnly(unittest.TestCase):
    def setUp(self):
        self.calls = []
        patch = mock.patch.object(gh, "fetch", side_effect=lambda *a, **k: self.calls.append(a))
        self.original = patch.start()
        self.addCleanup(patch.stop)

    def overlap(self, first_out, second_out, **kw):
        a = Caller(selftest.github_read_only, **kw).enter()
        b = Caller(selftest.github_read_only).enter()
        self.assertTrue(writes_refused())
        first, second = (a, b) if first_out == "a" else (b, a)
        first.exit()
        self.assertTrue(writes_refused(), "one caller is still inside: the guard is still on")
        self.assertIsNot(gh.fetch, self.original)
        second.exit()
        self.assertIs(gh.fetch, self.original, "the last one out puts the original back")
        self.assertFalse(writes_refused())
        self.assertEqual(len(self.calls), 1, "only the write made after both left got through")
        return a, b

    def test_the_guard_holds_until_the_last_of_two_overlapping_callers_leaves(self):
        self.overlap("a", "b")

    def test_and_in_the_other_order(self):
        self.overlap("b", "a")

    def test_a_caller_that_dies_inside_neither_drops_the_guard_nor_leaves_it_on(self):
        a, _b = self.overlap("a", "b", fail=True)
        self.assertIsInstance(a.raised, RuntimeError)
        with self.assertRaises(RuntimeError), selftest.github_read_only():
            self.assertTrue(writes_refused())
            raise RuntimeError("alone, and dying")
        self.assertIs(gh.fetch, self.original)

    def test_one_caller_inside_another_on_the_same_thread(self):
        with selftest.github_read_only():
            with selftest.github_read_only():
                self.assertTrue(writes_refused())
            self.assertTrue(writes_refused())
        self.assertIs(gh.fetch, self.original)

    def test_reads_still_go_through_while_it_is_on(self):
        with selftest.github_read_only():
            gh.fetch({}, "/repos/o/r/pulls/1", "GET", None, "who")
            gh.fetch({}, "/graphql", "POST", {"query": "query { viewer { login } }"}, "who")
        self.assertEqual(len(self.calls), 2)


class WorkerTempdir(unittest.TestCase):
    def setUp(self):
        self.deep = "/some/long/path/the/shell/set"
        patch = mock.patch.object(tempfile, "tempdir", self.deep)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_short_directory_holds_until_the_last_of_two_overlapping_callers_leaves(self):
        for first_out in ("a", "b"):
            a = Caller(selftest.worker_tempdir, fail=first_out == "b").enter()
            b = Caller(selftest.worker_tempdir).enter()
            short = tempfile.tempdir
            self.assertIn(short, ("/tmp", "/var/tmp", "/usr/tmp"))
            first, second = (a, b) if first_out == "a" else (b, a)
            first.exit()
            self.assertEqual(tempfile.tempdir, short, "one caller is still inside")
            second.exit()
            self.assertEqual(tempfile.tempdir, self.deep, "the last one out puts it back")


if __name__ == "__main__":
    unittest.main()
