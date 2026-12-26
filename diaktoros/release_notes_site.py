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

from .gh import status_of
from .release_notes import _release
from .release_notes_entry import KINDS, NOTE_MAX
from .release_notes_text import split

CARDS = 4
_VERSION = re.compile(r"v\d+\.\d+\.\d+\Z")


def _version(repo: str, to: dict, get, gaps: list) -> str | None:
    """The target's name when it is a version whose tag is at the very commit the notes end at.
    A branch may have a version's name, with or without a tag of that name somewhere else
    (#3450), so the commits are compared; else null, since the next version is not guessed. Asked
    here and only for a name like a version: no other format reads or says anything for it."""
    ref = to["ref"]
    if not _VERSION.match(ref):
        return None
    found, error = get(f"/repos/{repo}/commits/tags/{ref}")      # an annotated tag's commit too
    tagged = str(found.get("sha") or "") if isinstance(found, dict) else ""
    if tagged and tagged == to["sha"]:
        return ref
    if tagged:
        gaps.append(f"the notes do not end at the tag {ref}" + (
            f" but at {to['sha'][:7]}: is {ref} a branch too?" if to["sha"] else
            ", as far as could be read.") + " The version is left out")
    elif status_of(error) not in (404, 422):                     # 422: no such tag
        gaps.append(f"whether {ref} is a tag could not be read" + (f" ({error})" if error else ""))
    return None


def site(data: dict, get, cards: int = CARDS) -> dict:
    """The file's data. ``get(path)`` is one GitHub GET, its error already redacted."""
    changes, _undone = split(data)
    kinds = Counter(entry["kind"] for entry in changes)
    picked = sorted((e for e in changes if e["highlight"]), key=lambda e: e["number"])
    to, repo = data["to"], f"https://github.com/{data['repo']}"
    gaps = list(data["gaps"])
    version = _version(data["repo"], to, get, gaps)
    # A default branch may be the version (#3476): its release was not read, as no `--to` named it.
    release = to["release"] or (_release(data["repo"], version, get, gaps) if version else None) or {}
    out = {"version": version, "headline": "", "since": data["since"]["tag"],
           "released": (str(release.get("published_at") or "")[:10] or None
                        if version and release.get("kind") == "published" else None),
           "url": f"{repo}/releases/tag/{version}" if version else None,
           "notes_url": (f"{repo}/releases/tag/{version}" if version else
                         f"{repo}/compare/{data['since']['tag']}...{to['sha'] or to['ref']}"),
           "cards": cards, "counts": {kind: kinds[kind] for kind in KINDS if kinds[kind]},
           "highlights": [{"number": e["number"], "url": e["url"], "title": e["title"],
                           "note": e["note"], "by": {"login": e["author"], "who": e["who"],
                                                     "why": e["why"]}} for e in picked]}
    return {**out, "gaps": gaps + [gap for e in picked if (gap := _note_gap(e))]}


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
                "its line, is in a list or a quote, or comes after something that may open a code block, a comment or HTML. "
                "Move it up in the description, or write the note in the file")
    return ""
