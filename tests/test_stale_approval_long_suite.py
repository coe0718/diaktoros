"""#2677: every ``test_stale_approval.Stale`` test with the clock an hour past that module's
import, the state a long suite run reaches.

Kept in its own file so it applies unchanged to a head whose fixtures still date themselves from
an import-time ``NOW``: there the sweep (which reads the shifted clock) sees an approval placed
"60 s ago" as an hour old, and four tests fail on their assertions. With the fixtures' clock read
per test in ``Stale.setUp``, fixtures and sweep share one clock and every test passes.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import time
import unittest
from unittest import mock

# Imported as a module, not ``from ... import Stale``: a ``Stale`` name here would make the
# loader run the unshifted class a second time from this file.
import test_stale_approval as base  # noqa: E402


class StaleLateInALongSuite(base.Stale):
    """``Stale`` with ``time.time`` an hour ahead of the real clock from ``setUp`` on, for both
    the fixtures and the sweep, as after an hour of suite run since the import."""

    def setUp(self):
        real = time.time
        clock = mock.patch.object(time, "time", side_effect=lambda: real() + 3600)
        clock.start()
        self.addCleanup(clock.stop)
        super().setUp()


if __name__ == "__main__":
    unittest.main()
