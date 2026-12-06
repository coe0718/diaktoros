"""A behind loop PR the host will not bring up to date, for a reason only a person can act on
(#2621).

``update_behind`` (``base_merge``) and ``review_only_update`` (``watch_conflicts``) merge the base
into a PR that fell behind. A merge that brings workflow changes cannot be pushed: a push without
the ``workflow`` scope may not carry them (``safe_push.WORKFLOWS``). The host declined such a merge
correctly but said so only in its log, so ``explain`` read "nothing holds it" and no notice went
out. Both paths already keep the decline, per (head, base tip): ``base_merge.TRIED`` and the
review-only conflict cache. This module reads those records, so a decline recorded before it
existed is read too, and nothing is fetched or written for it. ``explain`` and ``ready`` (and so
the merge check) name the reason and the step, and each sweep that meets a declined pair sends
the ``held`` notice, which the observer sends once per head and base tip (its identity).

A decline is a fact about one (head, base tip) pair, so a reader names it only at the pair it
read itself, the PR's head and base sha: a new head (a maintainer's update, or any push) or a new
base tip (a workflow change reverted, say) is not declined until the host tries it, and a reader
with no base sha claims nothing (review F6 on #2905).
"""
from __future__ import annotations

from .safe_push import WORKFLOWS
from .util import log

OUTCOME_MAX = 400       # the notice's outcome is kept to this many characters


def next_step(loop: dict, number) -> str:
    """What a person does about it: GitHub's update, as a maintainer."""
    return ("update the branch on GitHub as a maintainer, whose push may carry workflow changes "
            f"(`gh api -X PUT repos/{loop['repo']}/pulls/{number}/update-branch`)")


def said(loop: dict, why) -> str:
    """The decline, whole, when ``why`` is one as an update path kept it; else ''.
    ``base_merge`` keeps a reason cut (``WHY_MAX``), so a long base name's decline is kept cut
    and recognized cut (review F5 on #2905)."""
    from .base_merge import WHY_MAX
    whole = f"{loop['base']} {WORKFLOWS}"
    return whole if isinstance(why, str) and why in (whole, whole[:WHY_MAX]) else ""


def _entry(st, number) -> dict:
    """The review-only cache's entry for this PR, or {}."""
    try:
        data = st.kv_get(st.review_only_conflicts, {})
    except Exception:
        return {}
    entry = data.get(str(number)) if isinstance(data, dict) else None
    return entry if isinstance(entry, dict) else {}


def workflow_only(facts) -> bool:
    """A dry merge that was clean but brought workflow changes: a conflict, with or without
    workflow changes, is the conflict notice's (review F8 on #2905)."""
    return (isinstance(facts, dict) and bool(facts.get("workflows")) and facts.get("clean") is True
            and not facts.get("conflicted"))


def _review_only(loop: dict, entry: dict, head: str, tip: str) -> str:
    """The review-only cache's decline at exactly (``head``, ``tip``): a clean dry merge that
    brought workflow changes, with the host's update on (``watch_conflicts._review_only_next``)."""
    facts = entry.get("facts")
    if (workflow_only(facts) and entry.get("head") == head
            and entry.get("base") == tip and entry.get("update") is True):
        return f"{loop['base']} {WORKFLOWS}"
    return ""


def reason(loop: dict, st, number, head: str, tip: str) -> str:
    """Why the host will not bring ``head`` up to date with base tip ``tip``, when only a person
    can; else ''."""
    from .base_merge import TRIED
    if not head or not tip:
        return ""
    try:
        tried = st.kv_get(st.dir / TRIED, {})
    except Exception:
        tried = {}
    why = tried.get(f"{number}:{head}:{tip}") if isinstance(tried, dict) else None
    return said(loop, why) or _review_only(loop, _entry(st, number), head, tip)


def tip_of(pr) -> str:
    """The base sha a PR read carries, or ''."""
    base = pr.get("base") if isinstance(pr, dict) else None
    sha = base.get("sha") if isinstance(base, dict) else ""
    return sha if isinstance(sha, str) else ""


def line(loop: dict, st, number, head: str, tip: str) -> str:
    """``explain``'s words for it, with the step, or ''."""
    why = reason(loop, st, number, head, tip)
    return (f"behind {loop['base']}, and the host cannot bring it up to date: {why}; next: "
            f"{next_step(loop, number)}") if why else ""


def short(loop: dict, st, number, head: str, tip: str) -> str:
    """``ready``'s words for it, or '': short enough that a commit status (140 characters, its
    middle cut, ``merge_check.description``) still shows the cause and who acts, however long the
    base's name: so it names none."""
    return ("the base changed workflow files the host can't push: a maintainer updates it on "
            "GitHub") if reason(loop, st, number, head, tip) else ""   # no base name: F3, round 6


def outcome(loop: dict) -> str:
    """The notice's outcome, within ``OUTCOME_MAX``: a long base name is cut, never the cause
    (review F7 on #2905)."""
    cause = f" {WORKFLOWS}, so the host did not bring the PR up to date"
    base = loop["base"]
    room = OUTCOME_MAX - len(cause)
    return (base if len(base) <= room else base[:room - 1] + "…") + cause


def notify(loop: dict, st, number: int, head: str, tip: str, why: str) -> None:
    """Say a declined update once per head and base tip, when only a person can act on it. The
    observer keeps the once (its identity), so every sweep that meets the pair may call this."""
    whole = said(loop, why)
    if not whole or not tip:
        return
    from . import observer
    try:
        observer.notify(loop, st, "held", number, head, identity=f"behind:{head}:{tip}",
                        outcome=outcome(loop), next_turn=f"you: {next_step(loop, number)}")
    except Exception as exc:                      # a notice is best effort, never the gate
        log(f"#{number} @ {head[:7]} declined-update notice not sent: {exc}")


def waiting(loop: dict, st, number: int, head: str, read_tip) -> None:
    """While a turn holds the push (``base_merge.in_flight``), say a decline the review-only cache
    already holds at this head: the cause is known, and nothing is pushed. ``read_tip`` reads the
    base tip, only when the cache holds a decline at this head (review F1 on #2905)."""
    entry = _entry(st, number)
    if entry.get("head") != head or not isinstance(entry.get("base"), str):
        return
    tip = read_tip()
    whole = tip and _review_only(loop, entry, head, tip)
    if whole:
        notify(loop, st, number, head, tip, whole)
