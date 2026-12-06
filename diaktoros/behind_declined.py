"""A behind loop PR the host will not bring up to date, for a reason only a person can act on
(#2621).

``update_behind`` (``base_merge``) and ``review_only_update`` (``watch_conflicts``) merge the base
into a PR that fell behind. A merge that brings workflow changes cannot be pushed: a push without
the ``workflow`` scope may not carry them (``safe_push.WORKFLOWS``). The host declined such a merge
correctly but said so only in its log, so ``explain`` read "nothing holds it" and no notice went
out. Each path now records the decline here, per head, and sends one ``held`` notice per head and
base tip; ``explain`` and ``ready`` (and so the merge check) read the record and name the reason
and the step. Nothing is fetched to read it.

A new head (a maintainer's update, or any push) has no record, so the reason clears with it. A
later tip of the base still carries the same workflow change, so a record made at an older tip
still holds for its head.
"""
from __future__ import annotations

from .safe_push import WORKFLOWS
from .util import log

FILE = "behind-declined.json"
KEEP = 200


def next_step(loop: dict, number) -> str:
    """What a person does about it: GitHub's update, as a maintainer."""
    return ("update the branch on GitHub as a maintainer, whose push may carry workflow changes "
            f"(`gh api -X PUT repos/{loop['repo']}/pulls/{number}/update-branch`)")


def reason(st, number, head: str) -> str:
    """Why the host will not bring this head up to date, when only a person can; else ''."""
    try:
        data = st.kv_get(st.dir / FILE, {})
    except Exception:
        return ""
    entry = data.get(f"{number}:{head}") if isinstance(data, dict) and head else None
    why = entry.get("why") if isinstance(entry, dict) else None
    return why if isinstance(why, str) and WORKFLOWS in why else ""


def line(loop: dict, st, number, head: str) -> str:
    """``explain``'s and ``ready``'s words for it, or ''."""
    why = reason(st, number, head)
    return (f"behind {loop['base']}, and the host cannot bring it up to date: {why}; next: "
            f"{next_step(loop, number)}") if why else ""


def remember(loop: dict, st, number: int, head: str, tip: str, why: str) -> None:
    """Record a declined update and say so once, when only a person can act on it. Best
    effort: a lost record or notice leaves the PR as it was before #2621."""
    if WORKFLOWS not in str(why or ""):
        return
    try:
        data = st.kv_get(st.dir / FILE, {})
        data = data if isinstance(data, dict) else {}
        data[f"{number}:{head}"] = {"why": str(why)[:200], "tip": tip}
        st.kv_set(st.dir / FILE, dict(list(data.items())[-KEEP:]))
    except Exception as exc:
        log(f"#{number} @ {head[:7]} declined update not recorded: {type(exc).__name__}: {exc}")
    from . import observer
    try:
        observer.notify(loop, st, "held", number, head, identity=f"behind:{head}:{tip}",
                        outcome=(f"not brought up to date with {loop['base']}: {why}")[:400],
                        next_turn=f"you: {next_step(loop, number)}")
    except Exception as exc:                      # a notice is best effort, never the gate
        log(f"#{number} @ {head[:7]} declined-update notice not sent: {exc}")
