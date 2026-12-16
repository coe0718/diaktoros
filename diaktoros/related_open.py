"""Open issues a filing may repeat, from one repository search (#487, decided 2026-12-14: links only).

Before the host files an issue for a seat (the reviewer's own, a shadow review's, an
adjudicator's), it runs one GitHub issue search over the repository's open issues, on the
finding's title words and the file it cites first, and adds the best few matches to the filing
as a line of links. A person decides whether one is the same finding: nothing is closed,
labelled or commented, and nothing is held back. ``filing_match`` (#2809) still decides what is
a duplicate of an issue filed from the same PR; this only points further afield.

The link is a courtesy, like ``filing_match.related``: a search that fails, times out or finds
nothing adds no line and never stops the filing. It is a read as the reader. GitHub's search
has its own rate limit (30 a minute), which ``gh_calls`` keeps apart from the core one.
"""
from __future__ import annotations

import re
import sys
import urllib.parse

from . import filing_match, gh

TOP = 3            # matches named in the line
TERMS = 6          # GitHub search takes at most five AND/OR/NOT operators: six terms OR'd
MIN_WORD = 4       # shorter title words are too common to rank on
# Words in nearly every finding title: they rank everything alike.
STOP = frozenset("""
    about after again also before being between both cannot could does doesn during each every
    from have into just more most must never only other over same should since some still such
    than that their them then there these they this those through under until were what when
    where which while will with without would your
""".split())


def terms(title: str, body) -> list[str]:
    """The search terms: the first cited file's name (quoted), then the title's distinctive words
    in order, at most ``TERMS`` in all."""
    found: list[str] = []
    cited = filing_match.cited(body)
    if cited is not None:
        found.append('"' + cited[0].rsplit("/", 1)[-1] + '"')
    for word in re.findall(r"[a-z0-9_]+", str(title or "").casefold()):
        if len(word) >= MIN_WORD and word not in STOP and word not in found and not word.isdigit():
            found.append(word)
    return found[:TERMS]


def search_path(repo: str, title: str, body) -> str | None:
    """The one search call's path, or None when the finding gives nothing to search on."""
    words = terms(title, body)
    if not words:
        return None
    query = f"repo:{repo} is:issue is:open " + " OR ".join(words)
    return "/search/issues?" + urllib.parse.urlencode({"q": query, "per_page": TOP + 3})


def line(loop: dict, repo: str, title: str, body, named: str = "") -> str:
    """The host's line naming up to ``TOP`` open issues the search ranked best, skipping any
    ``named`` already names (the #2809 line): ``''`` when there are none, there is no reader, the
    repository is not the loop's own (never searched), or the search failed. Never raises."""
    path = search_path(repo, title, body)
    login = str(loop.get("read_token") or "")
    if path is None or not login or repo != loop.get("repo"):
        return ""
    try:
        data, error = gh.fetch(loop, path, login=login)
    except (Exception, gh.GateBudgetExceeded) as exc:  # noqa: BLE001 - a courtesy: say, never raise
        data, error = None, f"{type(exc).__name__}: {exc}"
    if error or not isinstance(data, dict):
        print(f"diaktoros: related-issue search skipped: {gh.one_line(error or 'no answer')}",
              file=sys.stderr)
        return ""
    skip = {int(n) for n in re.findall(r"#(\d+)", named or "")}
    found = []
    for item in data.get("items") or []:
        number = item.get("number") if isinstance(item, dict) else None
        if (type(number) is int and number > 0 and number not in skip and number not in found
                and "pull_request" not in item and item.get("state", "open") == "open"):
            found.append(number)
    if not found:
        return ""
    links = ", ".join(f"#{n}" for n in found[:TOP])
    return (f"Open issues that may be related: {links} (the host's search of this repository's "
            "open issues by this finding's title and first cited file; a person decides).")


def with_line(loop: dict, repo: str, title: str, body, related: str = "") -> str:
    """``related`` (``filing_match.related``'s line, or ``''``) with the search's line after it."""
    found = line(loop, repo, title, body, named=related)
    return "\n\n".join(part for part in (related, found) if part)
