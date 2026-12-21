"""The fetcher's cache writer (#3287): a write error reaches a fetch that is waiting to hand
over a chunk at once, as a cache error, not when the deadline runs out as a timeout.

``fetch._Writer`` is driven directly, with ``os.write`` held until the chunk queue is full and
then failing, so the fetch is blocked in the hand-off when the writer dies.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from diaktoros.deps import fetch  # noqa: E402


class WriterErrors(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_a_write_error_during_a_full_queue_hand_off_is_reported_at_once(self):
        gate, handed = threading.Event(), []

        def failing_write(fd, data):
            gate.wait(10)       # held until the fetch is blocked handing over a chunk
            raise OSError(28, "No space left on device")

        deadline = time.monotonic() + 8
        with mock.patch.object(fetch.os, "write", side_effect=failing_write):
            writer = fetch._Writer(self.dir, "pkg.tgz")
            writer.opened(deadline)

            def hand_over():
                start = time.monotonic()
                try:
                    while True:
                        writer.write(b"x" * 1024, deadline)
                        handed.append(time.monotonic() - start)
                except fetch.FetchRefused as refused:
                    handed.append(refused)

            fetch_side = threading.Thread(target=hand_over, daemon=True)
            fetch_side.start()
            for _ in range(100):    # one chunk in the writer's hands, the queue's 16 waiting
                if len(handed) >= 17 and writer._chunks.full():
                    break
                time.sleep(0.02)
            self.assertTrue(writer._chunks.full(), "the queue fills while the writer is held")
            failed_at = time.monotonic()
            gate.set()
            fetch_side.join(5)
        self.assertFalse(fetch_side.is_alive(), "the blocked hand-off is woken")
        self.assertLess(time.monotonic() - failed_at, 2.0, "well before the 8 s deadline")
        refused = handed[-1]
        self.assertIsInstance(refused, fetch.FetchRefused)
        self.assertEqual(str(refused), "the file could not be written to the cache")
        self.assertTrue(writer.settled.wait(5))
        self.assertEqual(os.listdir(self.dir), [], "the part file is removed")


if __name__ == "__main__":
    unittest.main()
