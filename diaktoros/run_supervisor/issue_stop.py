"""An issue-fix turn stopped because its issue closed while it ran (#2248).

``fix_settle.stop_closed`` finds the running issue-fix rows of an issue that reads closed live and
asks their workers to stop them (``request``): ``cancel_requested`` as an operator's cancel sets
it, with ``issue_inputs.ISSUE_CLOSED`` as the row's error. The worker's heartbeat stops the turn,
and ``complete_uncertain`` keeps that cause (``kept``), so the run ends ``cancelled`` as one the
pre-launch read dropped does: no notice, and an event may re-arm it, unlike an operator's stop.

A stopped turn with a write-ahead record may have written, so it ends ``uncertain`` and is never
replayed (``after_write``), named for the close, not an operator. An issue-fix write the broker
denied because the issue closed (its pre-write read) wrote nothing, so it is not such a record
(``recorded``): the run ends ``cancelled`` with that cause, and a later event (the issue reopened)
re-arms it like any pre-write run, dropping the denial (``clear_denial``) so the next attempt
records its own write (review F1). Review and fix turns on PRs are never touched.
"""
from __future__ import annotations

import time

from .. import run_supervisor
from . import issue_inputs

# The issue-fix row states a close stops through the worker (``CANCEL_BY_WORKER``).
RUNNING = ('launching', 'running')


def kept(error: object) -> bool:
    """Whether a stopped run keeps its stored cause instead of the operator's: the shadow its
    turn owes (#2634, ``intake.shadow_owed_stop``) or its issue's close (#2248)."""
    return run_supervisor.intake.shadow_owed_stop(error) or error == issue_inputs.ISSUE_CLOSED


def after_write(con, run_id: str, current, wrote: str) -> tuple[str, str]:
    """``(state, error)`` for a run asked to stop that holds the write-ahead record ``wrote``
    (``complete_uncertain``; ``current`` is its row as it was, with ``error``, or None)."""
    if current is None or current['error'] != issue_inputs.ISSUE_CLOSED:
        return 'uncertain', (f"{run_supervisor.OPERATOR_CANCEL} after it may have written "
                             f"({wrote}) — never replayed; inspect and reconcile")
    return 'uncertain', (f"{issue_inputs.ISSUE_CLOSED}: the turn was stopped after it may have "
                         f"written ({wrote}) — never replayed; inspect and reconcile")


def ending(con, run_id: str, current, state: str, error, retry_at):
    """``complete_uncertain``'s last word, ``(state, error, retry_at)``: a turn whose one write
    the broker denied for the close wrote nothing, so however it exited (a clean exit, before or
    after a stop was asked: review F3) it ends ``cancelled`` with that cause, which an event after
    the issue reopens re-arms, never retried or ``succeeded``, unless an operator asked it to
    stop: then it ends as the operator's stop, which no event re-arms (review F4); and a stopped
    run keeps a ``kept`` cause (``current`` is its row as it was, or None)."""
    if (state in ('succeeded', 'waiting', 'failed') and run_supervisor.write_records(con, run_id)
            is None and con.execute(
                "SELECT 1 FROM issue_fixes WHERE run_id=? AND state='denied' AND error=?",
                (run_id, issue_inputs.ISSUE_CLOSED)).fetchone()):
        asked = con.execute("SELECT cancel_requested FROM runs WHERE id=?", (run_id,)).fetchone()
        operator = (asked is not None and asked['cancel_requested'] is not None
                    and (current is None or current['error'] != issue_inputs.ISSUE_CLOSED))
        return ('cancelled', run_supervisor.OPERATOR_STOPPED if operator
                else issue_inputs.ISSUE_CLOSED, None)
    if state == 'cancelled' and kept(current['error'] if current is not None else None):
        error = current['error']
    return state, error, retry_at


def recorded(con, run_id: str) -> bool:
    """Whether the run holds an issue-fix write-ahead record (``write_records``): any but one
    the broker denied because the issue closed, before any write."""
    return con.execute("SELECT 1 FROM issue_fixes WHERE run_id=? AND NOT (state='denied' AND "
                       "error IS ?)", (run_id, issue_inputs.ISSUE_CLOSED)).fetchone() is not None


def clear_denial(con, run_id: str) -> None:
    """Drop that close-denied record (and its proof) as the run is re-armed (``_rearm``), so its
    next attempt records its own write, as ``withdraw_issue_fix`` does for a refused push."""
    if con.execute("DELETE FROM issue_fixes WHERE run_id=? AND state='denied' AND error=?",
                   (run_id, issue_inputs.ISSUE_CLOSED)).rowcount:
        con.execute("DELETE FROM repro_proofs WHERE run_id=?", (run_id,))


def running(sup, repo: str) -> list[int]:
    """The issues of ``repo`` with an issue-fix turn launching or running and not yet asked to
    stop: the only ones whose issue the watchdog reads (one read each)."""
    with sup._connect() as con:
        rows = con.execute("SELECT DISTINCT pr FROM runs WHERE repo=? AND seat='issue_fixer' AND "
                           "state IN (?,?) AND cancel_requested IS NULL ORDER BY pr",
                           (repo, *RUNNING)).fetchall()
    return [row['pr'] for row in rows]


def request(sup, repo: str, number: int) -> int:
    """Ask the workers of issue ``number``'s launching or running issue-fix turns to stop them,
    the issue being closed: how many rows were asked. A row already asked (an operator's cancel)
    keeps its request and cause."""
    with sup._connect() as con:
        now = time.time()
        return con.execute("UPDATE runs SET cancel_requested=?, error=?, updated=? WHERE repo=? "
                           "AND pr=? AND seat='issue_fixer' AND state IN (?,?) AND "
                           "cancel_requested IS NULL",
                           (now, issue_inputs.ISSUE_CLOSED, now, repo, number, *RUNNING)).rowcount
