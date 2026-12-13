"""A maintainer's grant of one outside contributor's PR to the reviewer (#2607).

The reviewer serves the PRs of ``fixers`` and ``review_only`` authors. A maintainer can also ask
for one review of someone else's PR: a request for the reviewer seat on GitHub (the gate's
``check_requester`` already takes it from ``config.maintainers``), or ``hermes dk review --pr N``
on the host. That records a grant for that PR alone, in ``review-grants.json``: who granted it,
when, at which head, and the author it covers. It never adds the author to ``review_only``, so
their next PR is not served.

A granted PR is served like a review-only author's (``review_only``): reviewed, never handed to
the fixer, under ``review_only_cap``. A push after the grant is reviewed up to the cap; at the
cap, a maintainer's ``--another-round`` (or re-request, with ``review_only_rerequest_grants``)
grants one more verdict, as for any review-only PR. The host never pushes to a granted PR
(Jeremy, 2026-12-11).

Nobody else grants: not the PR's own author (even a maintainer), not a stranger (the gate
silences a stranger's request before it gets here), and nothing for a PR the loop serves already.
A fork PR is granted too (#2607 part 3). Its head is staged by its exact SHA through the loop's
own repository (``trusted_fetch._live_head``), and its review goes through the broker
(``broker._live_pr``) and the review receipt (``review_receipt.generation_for``). Each of these
accepts a head in another repository only for a granted PR (``fork_granted``). Nothing pushes to
a fork's head: ``safe_push`` and the broker's push path still refuse it. The PR's code runs only
in the seat's sandbox, with no network and a read-only export; the grant is the maintainer's
decision to let it run there.
"""
from __future__ import annotations

import time

from . import config

FILE = "review-grants.json"


def _all(st) -> dict:
    data = st.kv_get(st.dir / FILE, {})
    return data if isinstance(data, dict) else {}


def entry(st, number) -> dict:
    """The grant recorded for PR ``number``, or {}."""
    found = _all(st).get(str(number))
    return found if isinstance(found, dict) else {}


def granted(st, number, author: str) -> bool:
    """Whether a maintainer granted a review of PR ``number`` by ``author`` (lowercased)."""
    return bool(author) and entry(st, number).get("author") == author


def reviewed(loop: dict, st, number, author: str) -> bool:
    """Whether the reviewer serves PR ``number`` by ``author``: a fixer's, a review-only author's
    (``config.reviewed_authors``), or a granted one."""
    return author in config.reviewed_authors(loop) or granted(st, number, author)


def review_only(loop: dict, st, number, author: str) -> bool:
    """Whether PR ``number`` by ``author`` is served as review-only: reviewed, never the fixer's,
    under ``review_only_cap``. A review-only author's, or a granted one. A fixer's PR is the
    fixer's, granted or not: the grant is read only for an author the config doesn't serve."""
    if author in config.reviewed_authors(loop):
        return author in config.review_only(loop)
    return granted(st, number, author)


def review_only_at(loop: dict, number, author: str) -> bool:
    """``review_only``, opening the loop's state only for an author the config doesn't serve:
    for a caller that has no state at hand (a fixer's PR never needs one)."""
    if author in config.reviewed_authors(loop) or not author:
        return author in config.review_only(loop)
    if not loop.get("state_dir"):        # no state, no grants (every configured loop has one)
        return False
    from . import state as state_mod
    return granted(state_mod.state_for(loop), number, author)


def granted_only(loop: dict, st, number, author: str) -> bool:
    """Whether PR ``number`` is served by a grant alone: its author isn't a fixer or a
    review-only author, and a maintainer granted it. The grants are read only then."""
    return author not in config.reviewed_authors(loop) and granted(st, number, author)


NO_PUSH = ("a granted PR: the host never pushes to it; a behind or conflicting head waits for "
           "its author")


def served_pr(loop: dict, st, pr) -> tuple[int, str, str] | None:
    """``config.loop_pr``, or a granted PR's ``(number, head, author)`` on the same terms (not
    a draft, on the loop's base, with a number and a head): the PRs the sweeps judge (#2607
    part 2). The grants are read only for a PR the config doesn't serve."""
    listed = config.loop_pr(loop, pr)
    if listed is not None or not isinstance(pr, dict) or pr.get("draft"):
        return listed
    author = str((pr.get("user") or {}).get("login") or "").lower()
    number, head = pr.get("number"), (pr.get("head") or {}).get("sha") or ""
    if ((pr.get("base") or {}).get("ref") != loop["base"] or not number or not head
            or not granted(st, number, author)):
        return None
    return number, head, author


def fork(loop: dict, pr: dict) -> bool:
    """Whether ``pr``'s head is in another repository than the loop's."""
    head_repo = str((((pr.get("head") or {}).get("repo") or {}).get("full_name")) or "")
    return head_repo.lower() != str(loop["repo"]).lower()


def fork_granted(loop: dict, pr: dict) -> bool:
    """Whether ``pr`` is a fork's PR that is served by a grant alone (``granted_only``): the
    one kind of PR whose head may be in another repository (#2607 part 3). Its author's grant
    is read from the loop's state, and only for a fork PR. A head with no named repository (a
    fork deleted after its grant) is none: there is no head to review (#3058)."""
    head_repo = (pr.get("head") or {}).get("repo") if isinstance(pr, dict) else None
    if (not isinstance(head_repo, dict) or not str(head_repo.get("full_name") or "").strip()
            or not fork(loop, pr) or not loop.get("state_dir")):
        return False
    from . import state as state_mod
    author = str((pr.get("user") or {}).get("login") or "").lower()
    return granted_only(loop, state_mod.state_for(loop), pr.get("number"), author)


def refusal(loop: dict, pr: dict, by: str) -> str:
    """Why ``by`` can't grant a review of ``pr``, or ``""`` when a grant would be new."""
    author = str((pr.get("user") or {}).get("login") or "").lower()
    if not author:
        return "its author is unknown"
    if author in config.reviewed_authors(loop):
        return f"{author} is already a fixer or a review-only author: nothing to grant"
    if by.lower() == author:
        return f"{author} is its author: an author can't grant a review of their own PR"
    if not isinstance((pr.get("head") or {}).get("repo"), dict):
        return "its head repository is gone (a deleted fork): there is no head to review"
    return ""


def grant(loop: dict, st, pr: dict, by: str) -> bool:
    """Record ``by``'s grant of a review of ``pr`` at its head. True when recorded now; False
    when ``refusal`` names a reason, or this PR's author is granted already. Raises when the
    grant can't be written: nothing is reviewed on a grant that isn't on record."""
    if refusal(loop, pr, by):
        return False
    number = pr.get("number")
    author = str((pr.get("user") or {}).get("login") or "").lower()
    with st.locked():
        data = _all(st)
        if granted(st, number, author):
            return False
        data[str(number)] = {"author": author, "by": by,
                             "head": str((pr.get("head") or {}).get("sha") or ""),
                             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        st.kv_set_strict(st.dir / FILE, data)
    return True


def by_whom(loop: dict, st, number, author: str) -> str:
    """``ready``'s and the ready-set notice's words for a PR served by a grant alone (#2607:
    they say it is under a maintainer's grant, and whose), or ``""`` for any other PR."""
    if not granted_only(loop, st, number, author):
        return ""
    return f"under a review grant from {entry(st, number).get('by') or 'a maintainer'} (#2607)"


def line(st, number) -> str:
    """``explain``'s words for the grant of PR ``number``, or ``""``."""
    found = entry(st, number)
    if not found.get("author"):
        return ""
    return (f"{found.get('by') or 'a maintainer'} granted a review of {found['author']}'s PR at "
            f"{str(found.get('head') or '')[:7]} ({found.get('at') or 'time unknown'}): served "
            "as review-only, never the fixer's; " + NO_PUSH)
