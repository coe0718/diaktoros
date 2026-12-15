#!/usr/bin/env python3
"""Issue #3046: ``init`` and ``set`` advertise ``--observer-events`` from ``observer.EVENTS``.

The help used to carry two hand-kept copies of the event list, so a new or renamed event could
leave one command advertising stale choices. Both now join the one ordered tuple. This test reads
the help the way an operator sees it: ``hermes dk init --help`` and ``hermes dk set --help`` as
argparse renders them (``format_help``) from the real ``hermes dk`` parser (the one
``docs/commands.md`` is generated from), at several terminal widths. argparse wraps the list,
which has no spaces, in the middle of names (``opened,hando`` / ``ff``), so the rendered lines are
unwrapped before the list is compared, in order and to its last event (#3055 review 1, F2).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import commands_doc  # noqa: E402
from diaktoros import observer  # noqa: E402

PREFIX = "comma-separated transitions to send, from "
WIDTHS = ("60", "80", "200")


def entry_lines(help_text: str) -> list[str]:
    """The rendered lines of the ``--observer-events`` entry in a ``--help`` (stripped)."""
    lines = help_text.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if line.lstrip().startswith("--observer-events "))
    entry = [lines[start].strip()]
    for line in lines[start + 1:]:
        if not line.strip() or line.lstrip().startswith("-"):
            break
        entry.append(line.strip())
    return entry


def rendered(verb: str, width: str) -> list[str]:
    """``hermes dk <verb> --help``'s ``--observer-events`` lines at this terminal width."""
    with mock.patch.dict(os.environ, {"COLUMNS": width}):
        parser = commands_doc.verbs(commands_doc.parser())[verb]
        return entry_lines(parser.format_help())


def advertised(width: str) -> dict[str, tuple[list[str], str]]:
    """Each command's rendered list and default note, the wrapping undone.

    The help text before the list wraps at spaces, so its lines are joined with one; the list
    has no spaces, so the lines it was broken across are joined with none."""
    found = {}
    for verb in ("init", "set"):
        text = "".join(rendered(verb, width))
        # argparse breaks only at whitespace inside the prose; the list breaks anywhere. Undo the
        # prose wrap by matching the prefix with any spacing, then drop every space after it.
        prose = re.match(r"--observer-events\s*OBSERVER_EVENTS\s*"
                         + r"\s*".join(map(re.escape, PREFIX.split())) + r"\s*", text)
        assert prose, (verb, width, text)
        rest = text[prose.end():]
        note = re.search(r"\((default:\s*all|blank\s*=\s*all)\)$", rest)
        assert note, (verb, width, text)
        names = rest[:note.start()].replace(" ", "")
        found[verb] = (names.split(","), " ".join(note.group(1).split()))
    return found


class ObserverEventsHelp(unittest.TestCase):
    def test_both_commands_list_the_ordered_vocabulary(self):
        for width in WIDTHS:
            with self.subTest(width=width):
                found = advertised(width)
                self.assertEqual(found["init"], (list(observer.EVENTS), "default: all"))
                self.assertEqual(found["set"], (list(observer.EVENTS), "blank = all"))
                self.assertEqual(found["init"][0][-3:], ["shadow", "config_refused", "config_loaded"])
                self.assertEqual(found["set"][0][-3:], ["shadow", "config_refused", "config_loaded"])

    def test_the_render_really_splits_names(self):
        """The unwrapping is exercised: at 80 columns argparse breaks names across lines, so
        reading the lines as they are would not find every event."""
        for verb in ("init", "set"):
            with self.subTest(verb=verb):
                words = {w for line in rendered(verb, "80") for w in re.split(r"[,\s()]+", line)}
                self.assertTrue(set(observer.EVENTS) - words, "no event name was split")

    def test_a_new_event_reaches_both_help_texts(self):
        with mock.patch.object(observer, "EVENTS", (*observer.EVENTS, "brand_new")):
            found = advertised("80")
        for verb in ("init", "set"):
            with self.subTest(verb=verb):
                self.assertEqual(found[verb][0][-1], "brand_new")


if __name__ == "__main__":
    unittest.main()
