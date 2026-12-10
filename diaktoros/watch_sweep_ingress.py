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

"Armed" is the first sweep that listed the repository while the loop was armed
(``watch["armed_since"]``), which is when the watchdog first knew what was already there.
"""
from __future__ import annotations

from . import config, review_kick, watch_mode
from .util import iso_epoch


def switched(before: dict, after: dict) -> list[str]:
    """What ``set`` says when a loop is moved onto the sweep: what still stands, what it needs."""
    if not config.sweep_ingress(after) or config.sweep_ingress(before):
        return []
    lid = after["id"]
    return [f"  note: [{lid}] now hears from the watchdog's sweep. Repo hooks it had stay until "
            "you delete them, and do no harm: a head a hook and the sweep both deliver is "
            "reviewed once.",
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
    watchdog's own record of this run: ``sweep.watch["armed_since"]``, and ``sweep.kicks``, the
    pull requests a head of has been delivered, which is what makes ``opened`` fire once."""
    if not fresh:
        return False
    return (review_kick.already_requested(loop, pr)
            or (opened_since(pr, sweep.watch.get("armed_since")) and str(number) not in sweep.kicks)
            or (config.reviewer_is_app(loop) and head_postdates_arming))
