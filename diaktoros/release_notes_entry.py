"""One pull request as an entry in a draft of release notes (#3154): its kind and area, what
it reverts or backports, from explicit marks only.

A kind is a label, a ``BREAKING CHANGE:`` line in the description or ``!:`` in the title. An area is
the title's prefix before its first colon. A revert or a backport names what it is of by
``#N`` or ``owner/name#N``, and only this repository's number is this repository's pull
request. Nothing is inferred from wording beyond those marks.
"""
from __future__ import annotations

import re

KINDS = ("breaking", "feature", "fix", "docs", "internal", "other")
# With no kind label, a title's prefix decides (the second cut of #3154): the author typed it,
# and without this nearly half of a real range was "other". A label always wins.
_TITLE_KIND = {"docs": "docs", "doc": "docs", "documentation": "docs", "fix": "fix",
               "feat": "feature", "feature": "feature", "test": "internal", "tests": "internal",
               "ci": "internal", "lint": "internal", "ruff": "internal", "refactor": "internal",
               "chore": "internal"}
_LABEL_KIND = {"breaking": "breaking", "breaking-change": "breaking", "enhancement": "feature",
               "feature": "feature", "bug": "fix", "documentation": "docs", "docs": "docs"}
_NAMED = (re.compile(r"Merge pull request #(\d+) "), re.compile(r"\(#(\d+)\)\s*\Z"))
# In a description a mark is a line that begins with it, as GitHub writes a revert's and a
# commit footer is written. The same words inside a sentence, a list item, a quote or code are
# a description talking about marks: the PR that added this command was listed as breaking and
# as a revert, for explaining them.
# Nor is a line inside a fenced code block or an HTML comment, though it may begin in the first
# column: an example, or a template's hint (#3186 review F1). ``_said`` removes both.
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_BREAKING = re.compile(r"(?m)^BREAKING[ -]CHANGE:")
_REVERTS = re.compile(r"(?m)^Reverts (?:([\w.-]+/[\w.-]+))?#(\d+)\b")
_BACKPORT_OF = re.compile(r"(?m)^[Bb]ackport(?:s| of)? (?:([\w.-]+/[\w.-]+))?#(\d+)\b")
_AREA = re.compile(r"([A-Za-z][\w ./-]{0,30}?)(!?):\s")


def _said(body: str) -> str:
    """A description without what it only shows: fenced code blocks and HTML comments.

    Read in source order, one state at a time, so that neither is mistaken inside the other
    (#3186 review F3): a fence-looking line inside a comment opens nothing, and `<!--` inside
    a fence is code. A fence is ``` or ~~~ at the start of a line (up to three spaces in),
    closed by a line of the same character at least as long, or by the end. A comment runs
    from `<!--` to `-->`, or to the end; `<!--` inside a line's `code span` is text.

    What follows a comment on its own line did not begin that line, and must not come to
    (F2): it is kept behind a space, where no mark is read."""
    kept, fence, comment = [], None, False
    for line in body.splitlines():
        if fence is not None:
            closing = _FENCE.match(line)
            if (closing and len(closing.group(1)) >= len(fence)
                    and not line.strip().strip(fence[0])):      # only the fence's character
                fence = None
            continue
        if not comment:
            opened = _FENCE.match(line)
            if opened:
                fence = opened.group(1)
                continue
        text, at, shifted = [], 0, comment
        while at < len(line):
            if comment:
                end = line.find("-->", at)
                if end < 0:
                    break
                comment, at = False, end + 3
                continue
            start = _opens_comment(line, at)
            if start < 0:
                text.append(line[at:])
                break
            text.append(line[at:start])
            shifted = shifted or not "".join(text).strip()
            comment, at = True, start + 2            # `<!-->` and `<!--->` are whole comments
        kept.append((" " if shifted else "") + "".join(text))
    return "\n".join(kept)


def _opens_comment(line: str, at: int) -> int:
    """Where the next `<!--` outside a code span starts, from ``at``; -1 when there is none.
    A code span is counted from ``at``: a comment before it ended any that was open."""
    code = False
    for index in range(at, len(line)):
        if line[index] == "`":
            code = not code
        elif not code and line.startswith("<!--", index):
            return index
    return -1


def named(subject: str) -> int | None:
    for pattern in _NAMED:
        match = pattern.search(subject)
        if match:
            return int(match.group(1))
    return None


def _ref(repo: str, match) -> tuple[str | None, int | None]:
    """A ``#N`` or ``owner/name#N`` reference as text, and its number when it is this
    repository's: another repository's #N is not this one's #N (#3179 review F2)."""
    if match is None:
        return None, None
    other, number = match.group(1), int(match.group(2))
    if other and other.lower() != repo.lower():
        return f"{other}#{number}", None
    return f"#{number}", number


def entry(repo: str, pr: dict, sha: str, redact=str) -> dict:
    raw, body = str(pr.get("title") or ""), _said(str(pr.get("body") or ""))
    title = redact(raw)
    named = [str(lb.get("name") or "") for lb in pr.get("labels") or [] if isinstance(lb, dict)]
    labels = sorted(name.lower() for name in named)       # to read marks from: never returned
    # Marks are read from what GitHub has: redaction can remove one (a `!:` after a secret).
    # The area is shown only when redaction left the prefix as it was: a prefix with a secret
    # in it names no area, and it is never lower-cased before the redactor has seen it.
    mark, shown = _AREA.match(raw), _AREA.match(title)
    area = shown.group(1) if shown and mark and shown.group(1) == mark.group(1) else ""
    kinds = [_LABEL_KIND[lb] for lb in labels if lb in _LABEL_KIND]
    if _BREAKING.search(body) or (mark and mark.group(2)):
        kinds.append("breaking")
    titled = None if kinds else ("internal" if raw.startswith("Split ") else
                                 _TITLE_KIND.get(mark.group(1).strip().lower()) if mark else None)
    reverts_ref, reverts = _ref(repo, _REVERTS.search(body))
    backport = "backport" in labels or bool(re.search(r"\bbackport\b", raw, re.I))
    user = pr.get("user") or {}
    return {"number": int(pr["number"]), "title": title, "sha": sha,
            "url": f"https://github.com/{repo}/pull/{int(pr['number'])}",
            "author": str(user.get("login") or ""), "bot": user.get("type") == "Bot",
            # As GitHub spells them, for ``collect``'s redaction: a changed case would hide a
            # secret from the redactor (#3179 review F3, round 2).
            "labels": sorted(named), "kind": min(kinds, key=KINDS.index) if kinds else titled or "other",
            "kind_by_title": bool(titled),
            "area": area.strip().lower().removeprefix("hermes dk "),
            "reverts": reverts, "reverts_ref": reverts_ref,
            # For ``pair_reverts`` alone, which removes it: the title as GitHub has it. Two
            # titles that differ only in a secret are one title once redacted (review F5).
            "raw_title": raw,
            "backport": backport,
            "backport_of": _ref(repo, _BACKPORT_OF.search(body))[0] if backport else None,
            "reverted_by": None, "restored": [], "cancels": False}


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
