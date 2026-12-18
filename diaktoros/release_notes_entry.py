"""One pull request as an entry in a draft of release notes (#3154): its kind and area, what
it reverts or backports, from explicit marks only.

A kind is a label, ``BREAKING CHANGE`` in the description or ``!:`` in the title. An area is
the title's prefix before its first colon. A revert or a backport names what it is of by
``#N`` or ``owner/name#N``, and only this repository's number is this repository's pull
request. Nothing is inferred from wording beyond those marks.
"""
from __future__ import annotations

import re

KINDS = ("breaking", "feature", "fix", "docs", "other")
_LABEL_KIND = {"breaking": "breaking", "breaking-change": "breaking", "enhancement": "feature",
               "feature": "feature", "bug": "fix", "documentation": "docs", "docs": "docs"}
_NAMED = (re.compile(r"Merge pull request #(\d+) "), re.compile(r"\(#(\d+)\)\s*\Z"))
_REVERTS = re.compile(r"\bReverts (?:([\w.-]+/[\w.-]+))?#(\d+)")
_BACKPORT_OF = re.compile(r"\b[Bb]ackport(?:s| of)? (?:([\w.-]+/[\w.-]+))?#(\d+)")
_AREA = re.compile(r"([A-Za-z][\w ./-]{0,30}?)(!?):\s")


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
    title, body = redact(str(pr.get("title") or "")), str(pr.get("body") or "")
    named = [str(lb.get("name") or "") for lb in pr.get("labels") or [] if isinstance(lb, dict)]
    labels = sorted(name.lower() for name in named)       # to read marks from: never returned
    area = _AREA.match(title)                 # from the redacted title: lower-casing a secret
    kinds = [_LABEL_KIND[lb] for lb in labels if lb in _LABEL_KIND]      # would hide it
    if "BREAKING CHANGE" in body or (area and area.group(2)):
        kinds.append("breaking")
    reverts_ref, reverts = _ref(repo, _REVERTS.search(body))
    backport = "backport" in labels or bool(re.search(r"\bbackport\b", title, re.I))
    user = pr.get("user") or {}
    return {"number": int(pr["number"]), "title": title, "sha": sha,
            "url": f"https://github.com/{repo}/pull/{int(pr['number'])}",
            "author": str(user.get("login") or ""), "bot": user.get("type") == "Bot",
            # As GitHub spells them, for ``collect``'s redaction: a changed case would hide a
            # secret from the redactor (#3179 review F3, round 2).
            "labels": sorted(named), "kind": min(kinds, key=KINDS.index) if kinds else "other",
            "area": area.group(1).strip().lower() if area else "",
            "reverts": reverts, "reverts_ref": reverts_ref,
            "revert_titled": reverts_ref is None and title.startswith('Revert "'),
            "backport": backport,
            "backport_of": _ref(repo, _BACKPORT_OF.search(body))[0] if backport else None,
            "reverted_by": None}


def pair_reverts(entries: list) -> None:
    """A revert and the PR it reverts, when both are in the range: neither is a change."""
    by_number = {e["number"]: e for e in entries}
    by_title = {e["title"]: e for e in entries}
    for entry in entries:
        if entry.pop("revert_titled"):       # titled a revert, naming no number: by its title
            target = by_title.get(entry["title"][len('Revert "'):-1])
            if target is not None:
                entry["reverts"], entry["reverts_ref"] = target["number"], f"#{target['number']}"
        target = by_number.get(entry["reverts"]) if entry["reverts"] else None
        if target is not None and target is not entry:
            target["reverted_by"] = entry["number"]
