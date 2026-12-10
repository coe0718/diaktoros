"""Which heads the sweep delivers for a loop that hears only from the sweep (#2991).

A loop on ``ingress: sweep`` has no repo hooks and no address GitHub has to reach, so nothing
tells it about a pull request except the watchdog, which lists the open ones on every run. For a
head with no verdict the watchdog already knows how to deliver a review request to the reviewer
gate itself (``review_kick.kick``, #532). What this module decides is when, for such a loop.

The rule is what a webhook loop would have reviewed, and no more. The gate's review triggers are
``opened``, ``ready_for_review``, ``reopened`` and ``review_requested`` (``gate.REVIEW_ACTIONS``);
a push (``synchronize``) is not one. So a head is delivered when:

    the reviewer is a pending requested reviewer on the pull request
        ``review_requested``. Also the only way a pull request older than the loop is reviewed,
        so a loop armed on a busy repository reviews nothing nobody asked for.
    or the pull request was opened after the loop was armed, and none of its heads has been
    delivered yet
        ``opened``, once: later heads are a push, and wait for a request as they would with
        webhooks. Request-only was not enough: GitHub does not let a pull request's author be
        a requested reviewer, so someone with one account on their own pull requests could
        never be reviewed.
    or the reviewer is an App and the head is newer than arming
        an App never shows as requested (#1163); unchanged from a webhook loop's sweep.

There is no wait: the fifteen minutes a webhook loop's sweep gives GitHub's own event to arrive
(``KICK_AFTER_MIN``) would only be delay, since none is coming. What happens after delivery is
the gate's, unchanged: its author rules, the ledger's dedup, the cap, holds. The dedup is by
the ledger, not by a webhook delivery, so a head delivered here and also announced by a leftover
hook is reviewed once.

"Armed" is when the operator armed it: ``arm``, ``init`` and a ``set`` onto this mode each
record the moment in the loop's state (``mark_armed``). It is not the first sweep. A pull
request opened after ``arm`` and before the watchdog next ran would otherwise count as old
for good, and its author, who cannot request themselves, would never be reviewed. Only a
loop with no such record (a config edited by hand) falls back to the first sweep that listed
the repository (``watch["armed_since"]``).

The first armed sweep delivers too (``watchdog._sweep_loop_locked``): a webhook loop's first
sweep only records what is there, which here would be a whole interval of nothing.

Paused means nothing wakes a seat: not the sweep, not a hook the loop still has from before
it moved onto this mode, not a re-drive of a delivery taken before the pause
(``app_ingress.redrive_held``, read by ``gate.context``). The operator's own
``hermes dk review`` still acts.
"""
from __future__ import annotations

import json
import time

from . import config, review_kick, util, watch_mode
from .util import iso_epoch

ARMED = "sweep-armed.json"        # in the loop's state: {"at": <epoch seconds>}


def mark_armed(loop: dict, now: float | None = None) -> None:
    """Record that the loop was armed now: the boundary ``opened_since`` measures from."""
    from . import state as state_mod      # here: state imports much more than this module needs
    target = state_mod.state_for(loop).dir / ARMED
    target.parent.mkdir(parents=True, exist_ok=True)
    util.atomic_write(target, json.dumps({"at": time.time() if now is None else now}) + "\n")


def rearmed(loop: dict, flag_before) -> None:
    """``arm`` armed the loop, whose pause flag read ``flag_before``. A loop that was armed
    already, with its arming on record, keeps that boundary: a second ``arm`` must not make a
    pull request opened since the first one old. Out of a pause, or with no record, it is now."""
    from . import state as state_mod
    if flag_before is not False or _recorded(state_mod.state_for(loop).dir) is None:
        mark_armed(loop)


def _recorded(state_dir):
    """The recorded arming time, or None (no record, or not a time that has been)."""
    try:
        at = json.loads((state_dir / ARMED).read_text()).get("at")
    except (OSError, ValueError, AttributeError):
        return None
    return at if watch_mode.valid_clock(at, watch_mode.now()) is not None else None


def armed_at(sweep):
    """The arming boundary for this sweep: the recorded one, else the first sweep's clock."""
    recorded = _recorded(sweep.st.dir)
    return recorded if recorded is not None else sweep.watch.get("armed_since")


def switched(before: dict, after: dict) -> list[str]:
    """A loop moved onto the sweep by ``set``: its arming boundary is now (what was open before
    was the hooks' to announce), and what ``set`` says about what stands and what it needs."""
    if not config.sweep_ingress(after) or config.sweep_ingress(before):
        return []
    mark_armed(after)
    lid = after["id"]
    return [f"  note: [{lid}] now hears from the watchdog's sweep. Repo hooks it had stay until "
            "you delete them: a head a hook and the sweep both deliver is reviewed once, and a "
            "paused loop acts on neither.",
            f"  next: it hears nothing without the watchdog job; `hermes dk doctor --loop {lid}` "
            "checks it is scheduled"]


def opened_since(pr: dict, armed_since) -> bool:
    """Whether ``pr`` was opened after the loop was armed. Unknown on either side is no."""
    armed = watch_mode.valid_clock(armed_since, watch_mode.now())
    opened = iso_epoch(str(pr.get("created_at") or ""))     # None when unreadable: not opened since
    return armed is not None and opened is not None and opened > armed


def asked(sweep, pr: dict, number: int, fresh: bool, head_postdates_arming: bool,
          due_after_wait: bool) -> tuple[bool, bool]:
    """``(due, requested)`` for ``watchdog._reviewer_kind``, which delivers when both hold.

    A webhook loop: due once its wait is over, and requested as GitHub or an App shows it. A
    loop on the sweep: due by ``due`` below, with no wait, and that already says who asked."""
    loop = sweep.loop
    if config.sweep_ingress(loop):
        return due(loop, pr, number, fresh, head_postdates_arming, sweep), True
    return due_after_wait, review_kick.already_requested(loop, pr) or config.reviewer_is_app(loop)


def due(loop: dict, pr: dict, number: int, fresh: bool, head_postdates_arming: bool,
        sweep) -> bool:
    """Whether the sweep delivers this head's review to the gate now. ``fresh``: a delivery is
    owed and no hold stands in its way (``watchdog._reviewer_kind``). ``sweep`` is the
    watchdog's own record of this run: its state and watch (``armed_at``), and ``sweep.kicks``,
    the pull requests a head of has been delivered, which is what makes ``opened`` fire once."""
    if not fresh:
        return False
    return (review_kick.already_requested(loop, pr)
            # Delivered already, and the gate decided nothing (it was paused in between,
            # ``app_ingress.redrive_held``): still owed, whichever rule first asked for it.
            or review_kick.owed(loop, number, str((pr.get("head") or {}).get("sha") or ""))
            or (opened_since(pr, armed_at(sweep)) and str(number) not in sweep.kicks)
            or (config.reviewer_is_app(loop) and head_postdates_arming))
