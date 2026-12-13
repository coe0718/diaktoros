#!/usr/bin/env python3
"""Issue #3046: ``init`` and ``set`` advertise ``--observer-events`` from ``observer.EVENTS``.

The help used to carry two hand-kept copies of the event list, so a new or renamed event could
leave one command advertising stale choices. Both now join the one ordered tuple; this test reads
the help from the real ``hermes dk`` parser (the one ``docs/commands.md`` is generated from) and
checks the list, in order and to its last event, and that a changed vocabulary reaches both.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import commands_doc  # noqa: E402
from diaktoros import observer  # noqa: E402

LISTED = re.compile(r"comma-separated transitions to send, from (\S+) \((default: all|blank = all)\)$")


def advertised() -> dict[str, tuple[list[str], str]]:
    """Each command's ``--observer-events`` list and its default note, wrapping normalized."""
    verbs = commands_doc.verbs(commands_doc.parser())
    found = {}
    for verb in ("init", "set"):
        action = next(a for a in verbs[verb]._actions if "--observer-events" in a.option_strings)
        match = LISTED.match(" ".join(action.help.split()))
        assert match, (verb, action.help)
        found[verb] = (match.group(1).split(","), match.group(2))
    return found


class ObserverEventsHelp(unittest.TestCase):
    def test_both_commands_list_the_ordered_vocabulary(self):
        found = advertised()
        self.assertEqual(found["init"], (list(observer.EVENTS), "default: all"))
        self.assertEqual(found["set"], (list(observer.EVENTS), "blank = all"))
        self.assertEqual(found["init"][0][-3:], ["granted", "retargeted", "shadow"])

    def test_a_new_event_reaches_both_help_texts(self):
        with mock.patch.object(observer, "EVENTS", (*observer.EVENTS, "brand_new")):
            found = advertised()
        for verb in ("init", "set"):
            with self.subTest(verb=verb):
                self.assertEqual(found[verb][0][-1], "brand_new")


if __name__ == "__main__":
    unittest.main()
