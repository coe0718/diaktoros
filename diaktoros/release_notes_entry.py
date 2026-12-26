"""One pull request as an entry in a draft of release notes (#3154): its kind and area, what
it reverts or backports, from marks the author or a maintainer wrote.

A kind is a label or, for a breaking change, ``!:`` closing the title's prefix
(``feat!: x``). With no kind label, a title prefix from a short fixed list (``_TITLE_KIND``),
or a title beginning ``Split ``, decides, and ``kind_by_title`` says so. An area is the
title's prefix before its first colon. A backport is a ``backport`` label or the word in the
title. A revert or a backport names what it is of by ``#N`` or ``owner/name#N``, and only this
repository's number is this repository's pull request. Nothing is inferred from wording
beyond those marks and that list.
"""
from __future__ import annotations

import re
import unicodedata

from .release_notes_bare import bare_lines

KINDS = ("breaking", "feature", "fix", "docs", "internal", "other")
# The label a maintainer puts on a pull request to list it first in the notes (#3154, third
# cut). Nothing else selects a highlight: not its size, its kind or its title.
HIGHLIGHT_LABEL = "release-highlight"
# With no kind label, a title's prefix decides (the second cut of #3154): the author typed it,
# and without this nearly half of a real range was "other". A label always wins.
_TITLE_KIND = {"docs": "docs", "doc": "docs", "documentation": "docs", "fix": "fix",
               "feat": "feature", "feature": "feature", "test": "internal", "tests": "internal",
               "ci": "internal", "lint": "internal", "ruff": "internal", "refactor": "internal",
               "chore": "internal"}
_LABEL_KIND = {"breaking": "breaking", "breaking-change": "breaking", "enhancement": "feature",
               "feature": "feature", "bug": "fix", "documentation": "docs", "docs": "docs",
               "internal": "internal"}
# Which kind a pull request with several kind labels is. `internal` is put on by a person to
# say "not for the notes' readers", so it beats the labels that came with the issue: an
# `enhancement` to the test suite or CI is not a feature (#3154, third cut). Only a breaking
# change beats it: that one a reader must see.
_PICK = ("breaking", "internal", "feature", "fix", "docs")
_NAMED = (re.compile(r"Merge pull request #(\d+) "), re.compile(r"\(#(\d+)\)\s*\Z"))
# A description is Markdown. Reading a mark out of one means telling prose from code spans,
# fenced blocks and comments, and three review rounds each found another construct that fooled
# a hand-written reader (#3186): the PR that added this command was itself listed as breaking
# and as a revert, for explaining the marks. So a description is read in one place only, where
# nothing needs parsing: its first line of text (``_first_line``), when that line is the whole
# reference, as GitHub's own Revert button writes it ("Reverts owner/name#123"). Anything
# else in a description is prose: a later line of that same shape is only a hint in the gaps,
# never a pairing (#3190). A breaking change is marked by a label or by `!:` in the title, never by the body.
_FIRST_REVERTS = re.compile(r"Reverts (?:([\w.-]+/[\w.-]+))?#(\d+)\.?\s*\Z")
_FIRST_BACKPORT = re.compile(r"[Bb]ackport(?:s| of) (?:([\w.-]+/[\w.-]+))?#(\d+)\.?\s*\Z")
# The one other line read (#3438): what a highlighted PR's card on the website says. A misread
# costs a card's text, which a person reads before it is live, so it is read where a revert hint
# is: ``bare_lines``, which leaves a line out rather than take one from an example.
NOTE_MAX = 280
_NOTE = re.compile(r"(\*\*)?release note:(?(1)\*\*)[ \t]*(\S.*)", re.I)
_LIST_ITEM = re.compile(r"[ \t]*(?:[-+*]|\d{1,9}[.)])(?:[ \t]|\Z)")
_MARK = re.compile(r"release notes?[*_` ]{0,4}:", re.I)
_AREA = re.compile(r"([A-Za-z][\w ./-]{0,30}?)(!?):\s")


# At most three spaces before a comment: four, or a tab, make the line indented code, which is
# text that quotes a comment and not a comment (#3186 review F8).
_LINE_END = re.compile(r"\r\n|\r|\n")
_COMMENT_OPENS = re.compile(r" {0,3}<!--")
_COMMENT_LINE = re.compile(r" {0,3}(?:<!--(?:(?!-->).)*-->[ \t]*)+\Z")


def _first_line(body: str) -> str:
    """A description's first line of text, as written: no stripping, so an indented or quoted
    line is not the bare reference.

    Before it, blank lines are passed over, and so are HTML comments that fill whole lines:
    a repository's pull request template opens with one, and the revert under it is real
    (#3186 review F3). That needs no Markdown reading, because nothing can precede the very
    top: a comment there is not inside a fence or a code span, and one indented as code is
    not passed over, so it ends the search as the text it is. A comment that shares its last
    line with text ends the search with nothing, since that text did not begin its line."""
    comment = False
    for line in _LINE_END.split(body):  # not splitlines(): a form feed does not end a line
        if comment:
            end = line.find("-->")
            if end < 0:
                continue
            if line[end + 3:].strip(" \t"):
                return ""
            comment = False
        elif not line.strip(" \t") or _COMMENT_LINE.match(line):
            continue
        elif _COMMENT_OPENS.match(line) and "-->" not in line:
            comment = True
        else:
            return line
    return ""


def _number(digits: str) -> int | None:
    """A reference's number, or None when its value has over nine digits: that names no pull
    request, and ``int()`` refuses over 4,300 digits, which aborted a whole draft (#3270 review
    F1). Leading zeroes are not digits of the value: ``#0001`` is #1, as it always was, in any
    script ``\d`` matches, as ``int()`` read them (F2)."""
    value = "".join(str(unicodedata.decimal(digit)) for digit in digits).lstrip("0") or "0"
    return int(value) if len(value) <= 9 else None


def named(subject: str) -> int | None:
    for pattern in _NAMED:
        match = pattern.search(subject)
        if match:
            return _number(match.group(1))
    return None


def _ref(repo: str, match) -> tuple[str | None, int | None]:
    """A ``#N`` or ``owner/name#N`` reference as text, and its number when it is this
    repository's: another repository's #N is not this one's #N (#3179 review F2)."""
    number = None if match is None else _number(match.group(2))
    if number is None:                                  # no reference, or one too long: prose
        return None, None
    other = match.group(1)
    if other and other.lower() != repo.lower():
        return f"{other}#{number}", None
    return f"#{number}", number


def entry(repo: str, pr: dict, sha: str, redact=str) -> dict:
    raw, first = str(pr.get("title") or ""), _first_line(str(pr.get("body") or ""))
    title = redact(raw)
    named = [str(lb.get("name") or "") for lb in pr.get("labels") or [] if isinstance(lb, dict)]
    labels = sorted(name.lower() for name in named)       # to read marks from: never returned
    # Marks are read from what GitHub has: redaction can remove one (a `!:` after a secret).
    # The area is shown only when redaction left the prefix as it was: a prefix with a secret
    # in it names no area, and it is never lower-cased before the redactor has seen it.
    mark, shown = _AREA.match(raw), _AREA.match(title)
    area = shown.group(1) if shown and mark and shown.group(1) == mark.group(1) else ""
    kinds = [_LABEL_KIND[lb] for lb in labels if lb in _LABEL_KIND]
    if mark and mark.group(2):
        kinds.append("breaking")
    titled = None if kinds else ("internal" if raw.startswith("Split ") else
                                 _TITLE_KIND.get(mark.group(1).strip().lower()) if mark else None)
    reverts_ref, reverts = _ref(repo, _FIRST_REVERTS.match(first))
    # A line further down that is exactly ``Reverts #N`` is never read as a revert (#3186): it
    # only lets ``pair_reverts`` say that this PR may undo #N, for an editor to check (#3190).
    # A line inside a fence, a comment or a code span is an example, not a hint (#3274).
    hints = {_ref(repo, _FIRST_REVERTS.match(line))[1]
             for line in bare_lines(str(pr.get("body") or ""))} - {None}
    backport = "backport" in labels or bool(re.search(r"\bbackport\b", raw, re.I))
    user = pr.get("user") or {}
    note, note_state = _note(str(pr.get("body") or ""), redact)
    return {"number": int(pr["number"]), "title": title, "sha": sha,
            "url": f"https://github.com/{repo}/pull/{int(pr['number'])}",
            "author": str(user.get("login") or ""), "bot": user.get("type") == "Bot",
            # As GitHub spells them, for ``collect``'s redaction: a changed case would hide a
            # secret from the redactor (#3179 review F3, round 2).
            "labels": sorted(named), "kind": min(kinds, key=_PICK.index) if kinds else titled or "other",
            "kind_by_title": bool(titled), "highlight": HIGHLIGHT_LABEL in labels,
            "area": area.strip().lower().removeprefix("hermes dk "),
            "reverts": reverts, "reverts_ref": reverts_ref,
            # For ``pair_reverts`` alone, which removes it: the title as GitHub has it. Two
            # titles that differ only in a secret are one title once redacted (review F5).
            "raw_title": raw, "reverts_hint": sorted(hints),
            "note": note, "note_state": note_state, "backport": backport,
            "backport_of": _ref(repo, _FIRST_BACKPORT.match(first))[0] if backport else None,
            "reverted_by": None, "restored": [], "cancels": False}


def _seems_noted(line: str) -> bool:
    """Whether a line looks like a ``Release note:`` somewhere it is not read: only marks stand
    before it, whatever they are (a list's ``-``, ``1.`` or ``[x]``, a quote, a tag), never a word."""
    before, mark, after = _MARK.sub("\0", re.sub(r"<[^<>]*>", " ", line), count=1).partition("\0")
    return bool(mark and re.search(r"\w", after)) and not re.search(r"[^\W\d_]{2}", before)


def _note(body: str, redact) -> tuple[str | None, str]:
    """A description's first ``Release note:`` line as plain text, and what is to be said of it:
    ``cut`` when it was over ``NOTE_MAX``, ``wrapped`` when it seems to go on below, ``unread``
    when the only one there is may be quoted. Redacted before it is cut: the front half of a
    secret is not one the redactor knows."""
    bare = bare_lines(body)
    at, listed = None, False
    for n, line in enumerate(bare):
        # A line under a list item with no blank line between is the item's, indented or not
        # (#3470). After a blank line only an indented one can be, and ``_NOTE`` takes none.
        listed = bool(_LIST_ITEM.match(line)) or (listed and bool(line.strip(" \t")))
        if not listed and _NOTE.match(line):
            at = n
            break
    if at is None:
        return None, "unread" if any(map(_seems_noted, _LINE_END.split(body))) else ""
    text = " ".join(redact(_NOTE.match(bare[at]).group(2)).split())
    if len(text) > NOTE_MAX:
        return text[:NOTE_MAX - 1].rsplit(" ", 1)[0].rstrip(" ,;:.") + "\u2026", "cut"
    goes_on = text[-1] not in ".!?" and "".join(bare[at + 1:at + 2]).strip()
    return text, "wrapped" if goes_on else ""


def pair_reverts(entries: list, gaps: list) -> None:
    """A revert and the PR it reverts, when both are in the range: neither is a change.

    Unless the revert was reverted in turn. A PR stands when no revert of it stands, so in
    #1, #2 `Reverts #1`, #3 `Reverts #2` the change #1 stands again (#3179 review F6). Each
    entry gets ``reverted_by`` (a revert of it that stands), ``restored`` (reverts of it that
    do not, when it stands) and ``cancels`` (it is a revert of a PR in the range, so not a
    change of its own).

    A revert that names no number is matched by title: `Revert "X"` and the one PR titled X,
    by the titles as GitHub has them, never the redacted ones. Several PRs titled X is no
    match: the revert stays a change and the gap says so. The unredacted titles end here."""
    by_number = {e["number"]: e for e in entries}
    titled: dict = {}
    for entry in entries:
        titled.setdefault(entry["raw_title"], []).append(entry)
    for entry in entries:
        raw = entry["raw_title"]
        if entry["reverts_ref"] is None and raw.startswith('Revert "') and raw.endswith('"'):
            alike = titled.get(raw[len('Revert "'):-1], [])
            if len(alike) == 1:
                entry["reverts"], entry["reverts_ref"] = alike[0]["number"], f"#{alike[0]['number']}"
            elif alike:
                gaps.append(f"#{entry['number']} reverts by title, and {len(alike)} pull requests "
                            "in the range have that title: it is not paired with either")
    for entry in entries:
        del entry["raw_title"]
        # Never a pairing: a hint, for a PR whose reference was not read (#3190).
        hints = entry.pop("reverts_hint")
        for number in hints if entry["reverts_ref"] is None else ():
            if number in by_number and number != entry["number"]:
                gaps.append(f"#{entry['number']} may revert #{number} (a `Reverts #{number}` "
                            "line below its first line was not read): check before publishing")
    reverters: dict = {}
    for entry in sorted(entries, key=lambda e: e["number"]):
        target = by_number.get(entry["reverts"]) if entry["reverts"] else None
        if target is not None and target is not entry:
            reverters.setdefault(target["number"], []).append(entry)
            entry["cancels"] = True
    stood: dict = {}

    def stands(entry: dict, asking: tuple = ()) -> bool:
        number = entry["number"]
        if number in asking:                     # PRs that each revert the other: no answer
            gaps.append(f"#{number} is in a ring of reverts: which of them stand could not "
                        "be told")
            return True
        if number not in stood:
            stood[number] = not any(stands(revert, (*asking, number))
                                    for revert in reverters.get(number, []))
        return stood[number]
    for entry in entries:
        mine = reverters.get(entry["number"], [])
        live = [revert["number"] for revert in mine if stands(revert)]
        entry["reverted_by"] = live[0] if live else None
        entry["restored"] = [] if live else [revert["number"] for revert in mine]
