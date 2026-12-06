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

A new head (a maintainer's update, or any push) has no record, so the reason clears with it.
"""
from __future__ import annotations

from .safe_push import WORKFLOWS
from .util import log


def next_step(loop: dict, number) -> str:
    """What a person does about it: GitHub's update, as a maintainer."""
    return ("update the branch on GitHub as a maintainer, whose push may carry workflow changes "
            f"(`gh api -X PUT repos/{loop['repo']}/pulls/{number}/update-branch`)")


def _review_only(loop: dict, st, number, head: str) -> str:
    """The review-only cache's decline at ``head``: a dry merge that brought workflow changes,
    with the host's update on (``watch_conflicts._review_only_next``)."""
    try:
        data = st.kv_get(st.review_only_conflicts, {})
    except Exception:
        return ""
    entry = data.get(str(number)) if isinstance(data, dict) else None
    facts = entry.get("facts") if isinstance(entry, dict) else None
    if (isinstance(facts, dict) and facts.get("workflows") and entry.get("head") == head
            and entry.get("update") is True):
        return f"{loop['base']} {WORKFLOWS}"
    return ""


def reason(loop: dict, st, number, head: str) -> str:
    """Why the host will not bring this head up to date, when only a person can; else ''."""
    from .base_merge import TRIED
    if not head:
        return ""
    try:
        tried = st.kv_get(st.dir / TRIED, {})
    except Exception:
        tried = {}
    prefix = f"{number}:{head}:"
    for key, why in reversed(list(tried.items()) if isinstance(tried, dict) else []):
        if str(key).startswith(prefix) and isinstance(why, str) and WORKFLOWS in why:
            return why
    return _review_only(loop, st, number, head)


def line(loop: dict, st, number, head: str) -> str:
    """``explain``'s words for it, with the step, or ''."""
    why = reason(loop, st, number, head)
    return (f"behind {loop['base']}, and the host cannot bring it up to date: {why}; next: "
            f"{next_step(loop, number)}") if why else ""


def short(loop: dict, st, number, head: str) -> str:
    """``ready``'s words for it, or '': short enough that a commit status (140 characters, its
    middle cut, ``merge_check.description``) still shows the cause and who acts."""
    return (f"{loop['base']} changed workflow files the host can't push: a maintainer updates it "
            "on GitHub") if reason(loop, st, number, head) else ""


def notify(loop: dict, st, number: int, head: str, tip: str, why: str) -> None:
    """Say a declined update once per head and base tip, when only a person can act on it. The
    observer keeps the once (its identity), so every sweep that meets the pair may call this."""
    if WORKFLOWS not in str(why or "") or not tip:
        return
    from . import observer
    try:
        observer.notify(loop, st, "held", number, head, identity=f"behind:{head}:{tip}",
                        outcome=(f"not brought up to date with {loop['base']}: {why}")[:400],
                        next_turn=f"you: {next_step(loop, number)}")
    except Exception as exc:                      # a notice is best effort, never the gate
        log(f"#{number} @ {head[:7]} declined-update notice not sent: {exc}")
