"""Release notes as the website's data: ``--format site`` (#3438).

The launch page's "New in" section is rendered from ``docs/site/release.json``. This drafts that
file from the facts every other format has, for a person to edit in the release pull request: the
headline is theirs, and so is the order of the highlights, which the page keeps. The file holds
every highlight; how few of them the page shows is the page's rule, but for ``cards``.

The page reads ``version``, ``headline``, ``cards``, ``counts`` and each highlight's ``number``,
``url``, ``title`` and ``note``. The rest is for the person reading the draft.
"""
from __future__ import annotations

import re
from collections import Counter

from .release_notes_entry import KINDS, NOTE_MAX
from .release_notes_text import split

CARDS = 4
_VERSION = re.compile(r"v\d+\.\d+\.\d+\Z")


def site(data: dict, cards: int = CARDS) -> dict:
    changes, _undone = split(data)
    kinds = Counter(entry["kind"] for entry in changes)
    picked = sorted((e for e in changes if e["highlight"]), key=lambda e: e["number"])
    to, repo = data["to"], f"https://github.com/{data['repo']}"
    # A branch or a commit is not a version, whatever it is named (#3450), and the next one is not
    # guessed: null, to fill in.
    version = to["ref"] if to["tag"] and _VERSION.match(to["ref"]) else None
    release = to["release"] or {}
    out = {"version": version, "headline": "", "since": data["since"]["tag"],
           "released": (str(release.get("published_at") or "")[:10] or None
                        if release.get("kind") == "published" else None),
           "url": f"{repo}/releases/tag/{version}" if version else None,
           "notes_url": (f"{repo}/releases/tag/{version}" if version else
                         f"{repo}/compare/{data['since']['tag']}...{to['sha'] or to['ref']}"),
           "cards": cards, "counts": {kind: kinds[kind] for kind in KINDS if kinds[kind]},
           "highlights": [{"number": e["number"], "url": e["url"], "title": e["title"],
                           "note": e["note"], "by": {"login": e["author"], "who": e["who"],
                                                     "why": e["why"]}} for e in picked]}
    return {**out, "gaps": data["gaps"] + [gap for e in picked if (gap := _note_gap(e))]}


def _note_gap(entry: dict) -> str:
    """Why a highlight's note is not what its description seems to say, or ""."""
    if entry["note_state"] == "cut":
        return (f"#{entry['number']}'s `Release note:` line is over {NOTE_MAX} characters and was "
                "cut: shorten it")
    if entry["note_state"] == "wrapped":
        return (f"#{entry['number']}'s `Release note:` may go on below its first line, which is "
                "all that is read: put it on one line")
    if entry["note_state"] == "unread":
        return (f"#{entry['number']} has a `Release note:` line that was not read: it does not begin "
                "its line (a list, a quote, an indent), or comes after something that may open a code block, a comment or HTML. "
                "Move it up in the description, or write the note in the file")
    return ""
