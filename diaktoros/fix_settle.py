"""A maintainer's reply settles before the fix turn it woke starts (#2248).

A maintainer often comments "Fixed on main … Closing." and closes the issue seconds later. The
comment wakes the fixer (``fix_reply``, and an ask's resume in ``fix_hold.sweep_asks``); started
at once, the turn ran while the close landed, spent the model's tokens, and ended denied with a
notice to the operator for a close the maintainer made on purpose.

So a reply-woken turn is queued ``reply_settle_seconds`` ahead (``fix_hold.queue_fix`` with
``settle``; the ledger row waits on ``run_supervisor.SETTLE_HOLD``). When it falls due, the
worker's pre-launch read (``issue_inputs.issue_fix_issue``) ends a closed issue's turn as
``cancelled`` before any model runs (#723). A turn that ends because its issue closed, there or
at the broker's write, is logged here, never sent to the observer: the close is not news.
Other denials still notify. A turn queued any other way (a fix label, a held hand-off released)
starts at once, as before.

A close that lands while the turn runs stops it (``stop_closed``): the triage gate's ``closed``
delivery and the watchdog's ``fix_hold.sweep`` ask its worker to stop it, so spend stops at the
close, and the run ends ``cancelled`` with that cause, logged, not noticed
(``run_supervisor.issue_stop``). Only issue-fix turns: a PR's review or fix turn is never stopped.
"""
from __future__ import annotations

import os

from . import config
from .run_supervisor import issue_inputs
from .util import log


def seconds(loop: dict) -> int:
    """The loop's ``reply_settle_seconds`` (0 = off). ``normalize`` checked it; a value that is
    not a whole number of seconds >= 0 (a loop dict never normalized) reads as the default."""
    value = loop.get("reply_settle_seconds", config.DEFAULTS["reply_settle_seconds"])
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return config.DEFAULTS["reply_settle_seconds"]
    return value


def closed(error: object) -> bool:
    """Whether ``error`` (a run's or a denied write's recorded reason) is the issue's close."""
    return error == issue_inputs.ISSUE_CLOSED


def quiet_denial(number: int, outcome: str) -> bool:
    """For the broker's issue-fix notice: True (and one log line) when ``outcome`` is a write
    denied because the issue closed, which the observer is not told; else False."""
    if outcome != f"denied: {issue_inputs.ISSUE_CLOSED}":
        return False
    log(f"issue #{number}: fix turn's write denied, the issue was closed meanwhile; no notice")
    return True


def dropped_before_launch(row, error: object) -> None:
    """One log line for an issue-fix run the pre-launch read ended because its issue closed
    (``cancelled``, no model run, no notice). Any other run or reason logs nothing here."""
    if row is not None and row["seat"] == "issue_fixer" and closed(error):
        log(f"issue #{row['pr']}: fix turn ended before launch, the issue was closed; no model "
            "ran and no notice was sent")


def stop_closed(loop: dict, number: int | None = None) -> list[int]:
    """Ask the workers of the loop's launching or running issue-fix turns whose issue reads
    closed live to stop them (``issue_stop.request``), with one log line each; ``number``: that
    issue's alone (the triage gate's ``closed`` delivery, only the cue, #679). One read per issue
    with such a turn and none otherwise; an unreadable issue is left to the next sweep. Returns
    the issues whose turns were asked to stop."""
    from . import fix_hold, run_supervisor
    from .run_supervisor import issue_stop
    db = run_supervisor.production_ledger()
    if not os.path.exists(db):                  # no ledger yet: no turn runs
        return []
    sup = run_supervisor.Supervisor(db, create=False)
    stopped = []
    for issue in issue_stop.running(sup, loop["repo"]):
        if (number is not None and issue != number) or fix_hold.issue_closed(loop, issue) is not True:
            continue
        if issue_stop.request(sup, loop["repo"], issue):
            log(f"issue #{issue}: fix turn asked to stop, the issue was closed while it ran; it "
                "ends quietly unless it may have written (then uncertain, noticed: #2989)")
            stopped.append(issue)
    return stopped
