"""What a gate lost is in the loop's own log, not only on a stderr Hermes throws away
(#3131, #3159 review F1).

Hermes discards the stderr of a script that exits 0, and a gate that answers exits 0. So
``util.lost``'s line, written to stderr alone, was never seen on the one path this change was
for: the reviewer gate deciding a review while a handoff's record could not be cleared.

Here the real ``gate_reviewer.main`` decides the fixer's handoff with the handoff record
unreadable, its stderr goes nowhere, and the line is read back from the loop's real
``watchdog.log`` on disk. The gate's answer is the one it gives when nothing fails.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_bounce as tb  # noqa: E402
from diaktoros import bounce, state as state_mod  # noqa: E402

LINE = "lost: a handoff's record was not cleared: OSError"
SECRET = "text of the error that must not be logged"


class TheGate(tb.Home):
    def decide(self, *, broken: bool):
        """The fixer's own request at a ready head through the real gate, stderr discarded:
        what it printed, and whether it sent the review."""
        real = state_mod.LoopState.kv_get

        def kv_get(st, path, default):
            if broken and pathlib.Path(path).name == bounce.HANDOFFS:
                raise OSError(SECRET)
            return real(st, path, default)

        with mock.patch.object(state_mod.LoopState, "kv_get", kv_get), \
                contextlib.redirect_stderr(io.StringIO()):          # Hermes: exit 0, stderr gone
            out, review, queued, _release = tb.through_gate(
                self.loop, self.st, tb.payload("review_requested", "fixer"), "")
        return out, review.call_count, queued.call_count

    def log(self) -> str:
        return self.st.log.read_text() if self.st.log.exists() else ""

    def test_a_handoff_record_the_gate_could_not_clear_is_in_the_loops_log(self):
        whole = self.decide(broken=False)
        self.assertEqual(whole[1:], (1, 0))                          # the review is sent
        self.assertNotIn("lost:", self.log())
        self.assertEqual(self.decide(broken=True), whole)            # and is sent all the same
        said = [line for line in self.log().splitlines() if "lost:" in line]
        self.assertEqual(len(said), 1, said)
        self.assertTrue(said[0].endswith(LINE), said)
        self.assertNotIn(SECRET, self.log())


if __name__ == "__main__":
    unittest.main()
