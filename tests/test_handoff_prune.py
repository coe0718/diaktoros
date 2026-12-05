"""A PR holding both a set-aside handoff entry and a newer one, and a move whose write fails
(Vex F2-F4 on #2881, #2664): no acknowledged head is lost or hidden."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
from diaktoros import config, gh, handoff_prune, review_kick, state as state_mod  # noqa: E402

A, B = "a" * 40, "b" * 40


class BothEntries(fg.Base):
    def setUp(self):
        super().setUp()
        app = mock.patch.object(config, "reviewer_is_app", return_value=True)
        app.start()
        self.addCleanup(app.stop)
        path = self.st.dir / review_kick.HANDOFFS
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"1": {A: 1.0}}))

    def prune(self, state, open_numbers=()):
        with mock.patch.object(gh, "pr", return_value={"number": 1, "state": state}):
            return review_kick.prune(self.loop, self.st, list(open_numbers))

    def delivered(self, head):
        return review_kick.app_handoff_delivered(self.loop, 1, head)

    def record(self, name=review_kick.HANDOFFS):
        return state_mod.read_record(self.st, name)

    def failing(self, name):
        """``_save_strict`` raising for the file ``name`` only, as a full disk would."""
        save = self.st._save_strict

        def save_strict(path, data):
            if Path(path).name == name:
                raise OSError("simulated disk failure")
            return save(path, data)
        return mock.patch.object(self.st, "_save_strict", side_effect=save_strict)

    def test_a_new_handoff_beside_a_set_aside_one_hides_neither_head(self):
        """F2: #1 set aside with head a, then a handoff for head b before any sweep."""
        self.assertEqual(self.prune("closed"), ["1"])
        review_kick._record_handoff(self.loop, 1, B, 2.0)
        self.assertTrue(self.delivered(A))
        self.assertTrue(self.delivered(B))

    def test_a_closed_read_joins_both_and_a_reopen_restores_both(self):
        """F3: the newer entry read closed joins the set-aside one; reopened, both come back."""
        self.assertEqual(self.prune("closed"), ["1"])
        review_kick._record_handoff(self.loop, 1, B, 2.0)
        self.assertEqual(self.prune("closed"), ["1"])
        self.assertEqual(review_kick._acknowledged_heads(self.record(handoff_prune.CLOSED)["1"]),
                         [A, B])
        self.assertEqual(self.prune("open", [1]), [])
        self.assertEqual(review_kick._acknowledged_heads(self.record()["1"]), [A, B])
        self.assertEqual(self.record(handoff_prune.CLOSED), {})
        self.assertTrue(self.delivered(A))

    def test_a_set_aside_write_that_fails_keeps_the_entry(self):
        """F4: the set-aside file cannot be written, so the record keeps #1's entry."""
        with self.failing(handoff_prune.CLOSED):
            self.assertEqual(self.prune("closed"), [])
        self.assertEqual(review_kick._acknowledged_heads(self.record()["1"]), [A])
        self.assertTrue(self.delivered(A))

    def test_a_restore_that_fails_keeps_the_set_aside_entry(self):
        """F4, the other way: the record cannot be written, so #1 stays set aside."""
        self.assertEqual(self.prune("closed"), ["1"])
        with self.failing(review_kick.HANDOFFS):
            self.prune("open", [1])
        self.assertEqual(set(self.record(handoff_prune.CLOSED)), {"1"})
        self.assertTrue(self.delivered(A))
        self.prune("open", [1])
        self.assertEqual(review_kick._acknowledged_heads(self.record()["1"]), [A])

    def test_an_unreadable_set_aside_file_is_never_written_over(self):
        """F5: #1 set aside, #2 confirmed closed while the set-aside file cannot be read: #2
        stays in the record rather than replacing #1's only copy."""
        self.assertEqual(self.prune("closed"), ["1"])
        review_kick._record_handoff(self.loop, 2, B, 2.0)
        read_text = Path.read_text

        def unreadable(path, *args, **kwargs):
            if path.name == handoff_prune.CLOSED:
                raise OSError("simulated read failure")
            return read_text(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=unreadable), \
                mock.patch.object(gh, "pr", return_value={"number": 2, "state": "closed"}):
            self.assertEqual(review_kick.prune(self.loop, self.st, [1]), [])
        self.assertEqual(review_kick._acknowledged_heads(self.record()["2"]), [B])
        self.assertTrue(self.delivered(A))

    def test_no_move_lands_between_explains_two_reads(self):
        """F6: explain reads both files under the state lock. A sweep that restores #1 and a
        later one that sets it aside again, both started between explain's two reads, wait for
        it: they never run between the reads, and the handoff is found."""
        import threading
        self.assertEqual(self.prune("closed"), ["1"])
        set_aside, sweeps = handoff_prune.set_aside, []

        def sweep_twice():
            for state, listed in (("open", [1]), ("closed", [])):
                with mock.patch.object(gh, "pr", return_value={"number": 1, "state": state}):
                    sweeps.append(handoff_prune.prune(self.loop, self.st, listed))

        def between_the_reads(loop):
            worker.start()
            worker.join(0.5)
            self.assertTrue(worker.is_alive(), "a sweep ran between explain's reads")
            return set_aside(loop)
        worker = threading.Thread(target=sweep_twice)
        with mock.patch.object(handoff_prune, "set_aside", side_effect=between_the_reads):
            self.assertTrue(self.delivered(A))
        worker.join(5)
        self.assertEqual(sweeps, [[], ["1"]])
        self.assertTrue(self.delivered(A))
