#!/usr/bin/env python3
"""One ``report`` reads a PR's outcome from GitHub once, however many sections need it (#3157).

The issue fixes (``fix_outcomes``) and the shadow-found count (``shadow_found``) each read the
PRs they need, each under its own ``FIX_READS_MAX``. A fix PR for an issue a shadow review
found is in both, so it was read twice, and the two reads could disagree. ``report`` now gives
both one reader that asks GitHub once per PR. Each section's counts, unknowns, cap and
``partial`` are what they were: every case here is compared with the two sections called on
their own with the plain reader.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from collections import Counter
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_stats as ts  # noqa: E402
from diaktoros import fix_hold, stats, stats_shadow  # noqa: E402

REPO, NOW, DAY = ts.REPO, ts.NOW, ts.DAY
LOOP = {"repo": REPO, "id": "w"}
SINCE = NOW - 7 * DAY


class SharedReads(ts.Ledger):
    for _name in [n for n in dir(ts.Ledger) if n.startswith("test")]:      # not its base's
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        # 601 fixes two shadow-found issues (in both sections, twice in each); 650 fixes an
        # issue no shadow found (fixes only); 603's fix was proposed before the window, for a
        # shadow issue filed in it (shadow-found only).
        self.shadow_issue(10, "m-a", 501, "posted", NOW - 5000)
        self.shadow_issue(11, "m-a", 502, "posted", NOW - 4900)
        self.shadow_issue(12, "m-b", 503, "posted", NOW - 4800)
        self.proposal(700, "pr", 650, NOW - 1200)
        self.proposal(501, "pr", 601, NOW - 1000)
        self.proposal(502, "pr", 601, NOW - 900)
        self.proposal(503, "pr", 603, NOW - 30 * DAY)
        self.states = {601: "merged", 650: "open", 603: "closed"}
        self.asked = Counter()

    def reader(self, number):
        self.asked[number] += 1
        state = self.states.get(number)
        if isinstance(state, Exception):
            raise state
        return state

    def report(self) -> tuple:
        """The two sections out of one ``report``, and what it asked GitHub."""
        self.asked.clear()
        data = stats.report(LOOP, self.db, SINCE, NOW, breaches={}, pr_state=self.reader,
                            tracked={})
        return data["fixes"], data["shadow_found"], dict(self.asked)

    def apart(self) -> tuple:
        """The same two sections each called on its own, as before #3157, and what they asked."""
        self.asked.clear()
        return (stats.fix_outcomes(self.db, REPO, SINCE, NOW, self.reader),
                stats_shadow.shadow_found(self.db, REPO, SINCE, NOW, self.reader),
                dict(self.asked))

    def same_sections(self) -> dict:
        """``report``'s sections are the ones the plain reader gives; what ``report`` asked."""
        fixes, found, asked = self.report()
        base_fixes, base_found, _ = self.apart()
        self.assertEqual((fixes, found), (base_fixes, base_found))
        return asked

    def test_a_pr_in_both_sections_is_asked_once_and_one_in_one_section_once(self):
        self.assertEqual(self.apart()[2], {601: 2, 650: 1, 603: 1})        # before: 601 twice
        self.assertEqual(self.same_sections(), {601: 1, 650: 1, 603: 1})
        fixes, found, _ = self.report()
        self.assertEqual((fixes["outcomes"]["merged"], fixes["outcomes"]["open"]), (2, 1))
        self.assertEqual((found["filed"], found["fixed"], found["partial"]), (3, 2, False))

    def test_a_read_that_fails_or_finds_nothing_is_unknown_in_both_and_asked_once(self):
        for missing in (OSError("GitHub down"), None):
            with self.subTest(missing=missing):
                self.states[601] = missing
                self.assertEqual(self.same_sections()[601], 1)
                fixes, found, _ = self.report()
                self.assertEqual(fixes["outcomes"]["unknown"], 2)
                self.assertEqual((found["fixed"], found["partial"]), (0, True))

    def test_each_section_keeps_its_own_cap_and_a_pr_one_skipped_is_read_for_the_other(self):
        with mock.patch.object(stats, "FIX_READS_MAX", 1):
            # The fixes read 650 and skip 601 at their cap; shadow-found reads 601 (and skips
            # 603 at its own). 601 skipped there is not "read as unknown" here.
            self.assertEqual(self.same_sections(), {650: 1, 601: 1})
            fixes, found, _ = self.report()
        self.assertEqual((fixes["outcomes"]["open"], fixes["outcomes"]["unknown"],
                          fixes["partial"]), (1, 2, True))
        self.assertEqual((found["fixed"], found["partial"]), (2, True))
        with mock.patch.object(stats, "FIX_READS_MAX", 0):                # both at the cap
            self.assertEqual(self.same_sections(), {})
            fixes, found, _ = self.report()
        self.assertEqual((fixes["partial"], found["partial"], found["fixed"]), (True, True, 0))

    def test_nothing_is_kept_from_one_report_to_the_next(self):
        self.states[601] = "open"
        first = self.report()
        self.states[601] = "merged"
        second = self.report()
        self.assertEqual((first[1]["fixed"], second[1]["fixed"]), (0, 2))
        self.assertEqual((first[0]["outcomes"]["merged"], second[0]["outcomes"]["merged"]), (0, 2))
        self.assertEqual(second[2], {601: 1, 650: 1, 603: 1})

    def test_the_readers_own_github_read_is_shared_too(self):
        with mock.patch.object(fix_hold, "pr_state", side_effect=lambda _loop, n: self.reader(n)):
            data = stats.report(LOOP, self.db, SINCE, NOW, breaches={}, tracked={})
        self.assertEqual(dict(self.asked), {601: 1, 650: 1, 603: 1})
        self.assertEqual(data["shadow_found"]["fixed"], 2)


if __name__ == "__main__":
    unittest.main()
