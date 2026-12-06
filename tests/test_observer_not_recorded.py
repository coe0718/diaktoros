"""``observer.notify(strict=True)``: a failure before the notice is recorded is told apart from a
deliberate no-send (#2902). Only the first has nothing for the observer's sweep to retry."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import unittest
from unittest.mock import patch

from diaktoros import observer, routes

import _ledger_guard  # noqa: E402
from test_observer_resend import Fixture  # noqa: E402

setUpModule, tearDownModule = _ledger_guard.module_home()
HEAD = "a" * 40


def failing_once(real):
    """``observer._lock`` that raises on its first use only, as a transient lock failure does."""
    calls = []

    @contextlib.contextmanager
    def lock(path):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("observer ledger lock busy")
        with real(path):
            yield
    return lock


class NotRecorded(Fixture):
    def notify(self, strict=None, event="ruling", **kw):
        """``strict`` None: left out, as every caller but the ruling feed leaves it."""
        return observer.notify(self.loop, self.state, event, 7, HEAD, identity="breach:3",
                               outcome="REJECT · 3/3 verdicts",
                               **({} if strict is None else {"strict": strict}), **kw)

    def test_a_failure_before_the_record_raises_only_when_asked(self):
        for strict in (True, None, False):
            with self.subTest(strict=strict), \
                    patch.object(observer, "_lock", failing_once(observer._lock)):
                if strict:
                    with self.assertRaises(observer.NotRecorded):
                        self.notify(strict)
                else:
                    self.assertIs(self.notify(strict), False)    # every other caller, as before
                self.assertEqual(self.entries(), {})            # nothing for the sweep to retry

    def test_every_deliberate_no_send_and_a_recorded_failure_stay_false(self):
        # Recorded, then the POST failed (no trusted target): the sweep retries this entry.
        self.assertIs(self.notify(True), False)
        [entry] = self.entries().values()
        self.assertEqual((entry["status"], entry["retryable"]), ("failed", True))
        self.fix_route()
        with patch.object(routes, "fire", return_value=True) as fire:
            self.assertIs(self.notify(True), False)                 # already recorded
            cases = (("no destination", lambda: self.loop.pop("observer")),
                     ("muted", lambda: self.loop["observer"].update(mute=True)),
                     ("filtered out", lambda: self.loop["observer"].update(events=["closed"])),
                     ("batched for a digest",
                      lambda: self.loop["observer"].update(digest_min=30)))
            for name, change in cases:
                with self.subTest(name):
                    saved = dict(self.loop["observer"])
                    change()
                    self.assertIs(self.notify(True, event="opened"), False)
                    self.loop["observer"] = saved
        fire.assert_not_called()

    def test_a_failure_after_the_record_is_the_sweeps_to_retry(self):
        with patch.object(observer, "_deliver", side_effect=RuntimeError("delivery broke")):
            self.assertIs(self.notify(True), False)
        [entry] = self.entries().values()
        self.assertEqual(entry["event"], "ruling")


if __name__ == "__main__":
    unittest.main()
