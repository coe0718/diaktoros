#!/usr/bin/env python3
"""``cli.shield``: Ctrl-C held off for a rollback, and never left ignored after it (#2920)."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import signal
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros.cli import init_interrupt, shield  # noqa: E402


class Shield(unittest.TestCase):
    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))

    def test_ctrl_c_in_the_block_is_dropped_and_the_handler_is_back_after_it(self):
        raised = []
        signal.signal(signal.SIGINT, lambda *_: raised.append("after"))
        mine = signal.getsignal(signal.SIGINT)
        with shield.shielded():
            self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
            os.kill(os.getpid(), signal.SIGINT)
        self.assertEqual(raised, [], "the one sent during the block is not delivered later")
        self.assertIs(signal.getsignal(signal.SIGINT), mine)
        os.kill(os.getpid(), signal.SIGINT)
        self.assertEqual(raised, ["after"])

    def test_the_handler_is_put_back_when_the_block_raises(self):
        mine = signal.getsignal(signal.SIGINT)
        with self.assertRaises(RuntimeError), shield.shielded():
            raise RuntimeError
        self.assertIs(signal.getsignal(signal.SIGINT), mine)

    def test_a_handler_not_set_from_python_becomes_the_default_never_ignored(self):
        real = signal.signal
        with patch.object(signal, "signal", side_effect=lambda number, handler: (
                real(number, handler), None)[1]):
            with shield.shielded():
                pass
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_DFL)

    def test_off_the_main_thread_nothing_is_changed_and_the_block_still_runs(self):
        mine, ran = signal.getsignal(signal.SIGINT), []

        def work():
            with shield.shielded():
                ran.append(signal.getsignal(signal.SIGINT))
        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        self.assertEqual(ran, [mine])


class IntentRecord(unittest.TestCase):
    """What an interrupted init puts back for the plugin's own record of its routes."""

    def setUp(self):
        import tempfile
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = pathlib.Path(temp.name) / "route-intent.json"
        patcher = patch.object(init_interrupt.route_intent, "path", return_value=self.file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_none_before_is_removed_and_one_before_is_put_back_byte_for_byte(self):
        self.assertIsNone(init_interrupt.intent_record({}))
        self.file.write_bytes(b"written by the install")
        init_interrupt._restore_intent({}, None, ["r"])
        self.assertFalse(self.file.exists())
        self.file.write_bytes(b'{"routes": {"old": 1}}')
        before = init_interrupt.intent_record({})
        self.file.write_bytes(b"written by the install")
        init_interrupt._restore_intent({}, before, ["r"])
        self.assertEqual(self.file.read_bytes(), b'{"routes": {"old": 1}}')

    def test_one_that_could_not_be_read_is_never_removed_or_replaced(self):
        self.file.mkdir()                     # there, and not readable as a file
        before = init_interrupt.intent_record({})
        self.assertIs(before, init_interrupt.UNREAD)
        with patch.object(init_interrupt.route_intent, "forget") as forget:
            init_interrupt._restore_intent({"id": "x"}, before, ["r1", "r2"])
        forget.assert_called_once_with({"id": "x"}, ["r1", "r2"])
        self.assertTrue(self.file.is_dir())


if __name__ == "__main__":
    unittest.main()
