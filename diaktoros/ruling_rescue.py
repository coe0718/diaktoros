"""A ruling a verdict is owed at once, asked for by whichever sees the verdict first (#3398, #3399).

``scripts/gate_fixer.py`` decides on GitHub's review event. When GitHub never delivers it, or a
base merge moves the head before a ruling, the watchdog's sweep finds the verdict itself, and its
own next step is a fix turn (``fix_rescue``), or nothing on a review-only author's PR. Both are
wrong for a verdict that is owed a ruling, so the sweep and ``unstick`` ask here first
(review of #3401, F1). ``owed`` is the rule and ``park`` the step, the gate's own.
"""
from __future__ import annotations

from . import (config, escalate_pending, findings, gate, repeat_findings, unchecked, util,
               watch_health, watch_mode)
from .util import log


def park(loop: dict, st, number: int, head: str, rounds: int, by: str, why: str,
         parked=None) -> str:
    """Park ``head`` for a ruling of the kind ``by`` at its verdict ``rounds``: ``gate.breach``'s
    outcome. A ruling an operator asked for in the meantime (#1246) is this one. ``parked()``
    runs once the head is parked."""
    import secrets
    outcome = gate.breach(loop, st, number, head, rounds, f"escalated: {why}",
                          escalated={"by": by, "at": util.now_iso(), "reason": why,
                                     "operation_id": secrets.token_hex(16)})
    if outcome in gate.BREACH_PARKED:
        escalate_pending.take(st, number)
        if parked is not None:
            parked()
    return outcome


def owed(loop: dict, st, number: int, head: str, review: dict) -> tuple | None:
    """``park``'s last arguments, ``(by, why, parked)``, when the change request ``review`` goes to
    a ruling instead of to a fix or back to its author, else None."""
    ids = unchecked.only(st.findings_get(number), review.get("body"), review.get("id"))
    if ids:
        return gate.UNCHECKED_ESCALATION, unchecked.reason(ids), None
    at = str(review.get("commit_id") or head)          # its own head: a base merge is no fix
    due = repeat_findings.due(loop, findings.including(st.findings_get(number), review, at), at)
    return (gate.REPEAT_ESCALATION, repeat_findings.reason(due),
            lambda: repeat_findings.mark(st, number, at, due, review)) if due else None


def ruled(loop: dict, number: int, review: dict) -> dict | None:
    """The ruling that came after ``review`` (``views.ruling_row``), at whatever head, else None: a
    base merge carries the verdict to a new head, and it is not asked for again there."""
    from .run_supervisor import views
    row = views.ruling_row(config.host_path("ledger"), loop["repo"], number)
    at = util.iso_epoch(review.get("submitted_at"))
    return row if row is not None and at is not None and row["created"] >= at else None


def settled(loop: dict, number: int, review: dict) -> dict | None:
    """The ruling on ``review`` that leaves the decision to a person, so no fix or author is owed a
    turn, on a head a base merge carried it to either; else None. Not one that says the work is
    unfinished (``ruled_round.ruling``): that is the fixer's, or the author's, to do. Read only
    for a verdict ``owed`` sends to a ruling."""
    from . import ruled_round
    from .run_supervisor import RetryableError
    row = ruled(loop, number, review)
    try:
        return None if row and ruled_round.ruling(loop, number, row["head"]) else row
    except RetryableError:
        return row


def answers(loop: dict, st, number: int, head: str, review: dict) -> bool:
    """Whether a ruling answers the change request ``review``, not a fix or a push: one is owed, or
    was given and left it to a person (``settled``). At any verdict count, marker or none."""
    return owed(loop, st, number, head, review) is not None and (
        not ruled(loop, number, review) or settled(loop, number, review) is not None)


def swept(sweep, number: int, head: str, rounds: int, review: dict, wait_min: float) -> str | None:
    """The sweep's look at a change request at ``head`` that nothing is parked for. None when it
    is owed no ruling, or one says the work is unfinished, and the sweep goes on. Else it starts no
    fix turn: "" when a ruling is asked for now or left it to a person, or GitHub's own event has
    ``wait_min`` minutes yet to arrive, and otherwise the stall to raise. On a sweep loop the gate
    asks, never the sweep. The verdict cap changes none of it: the ruling has its own reason
    (review of #3401, F5)."""
    from . import watch_sweep_ingress
    loop, found = sweep.loop, owed(sweep.loop, sweep.st, number, head, review)
    if found is None:
        return None
    if ruled(loop, number, review):
        return "" if settled(loop, number, review) else None
    seen = sweep.current_heads[str(number)].get("first_seen_at")
    seen = seen if seen is not None else watch_mode.valid_clock(sweep.watch.get("armed_since"),
                                                                sweep.now)
    age = util.age_min(review.get("submitted_at"))
    young = not watch_mode.TEST and (
        age is not None and age <= wait_min or seen is None or (sweep.now - seen) / 60 < wait_min)
    if (young or watch_health.live_turn(loop, number, head, "fixer")
            or watch_sweep_ingress.back_to_the_gate(sweep, number, head)):
        return ""
    try:
        outcome = watch_sweep_ingress.while_armed(
            sweep, lambda: park(loop, sweep.st, number, head, rounds, *found))
    except Exception as exc:
        log(f"#{number} @ {head[:7]}: ruling not asked for: {type(exc).__name__}: {exc}")
        return f"changes requested at head {head[:7]} waits for a ruling the sweep could not ask for"
    log(f"#{number} @ {head[:7]}: {found[1]} — no event reached the fixer's gate, so the sweep "
        f"asked for the ruling: {outcome}")
    return ""
