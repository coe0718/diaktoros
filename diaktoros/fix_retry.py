"""A fix turn's one retry after it ran out of steps (#2789).

A fix turn that reached the step-cap nudge (#554) and ended without a write (no push, no answers,
no dispute; at most a note, ``fixer_notes``) leaves its change request standing with nobody to
move it: no review is owed, and ``fix_rescue`` never re-runs a turn that ran (#2773). Except on
a sweep loop (``config.sweep_ingress``), where it queues none and the ``failed`` notice names
``hermes dk unstick`` instead (#3106), the sweep
queues one more fix turn at that head under its own turn key, pinned to the change request the
first one answered (``runs.verdict_id``, written at its launch), while that is still the latest
effective verdict there and the fixer's daily turn cap has room. The claim and the launch check
the pin again (``current``). That turn is shown the note the first one left. One re-run per fix
turn: none after #144's re-run of the same row (``runs.reran``), and the attempt of a retry or of
that re-run whose model answered is its last, never re-run by the worker (``settle``). A retry that also ends writeless,
a writeless turn that was never nudged, already re-run or killed by the turn budget, is the
operator's, and its ``failed`` notice names ``hermes dk unstick`` (``failed_tail``).
"""
from __future__ import annotations

import sqlite3

from . import fix_rescue, gate, run_supervisor
from .run_supervisor import views

# The retry's turn key: this prefix and the GitHub review id of the change request it answers.
# Any row at a head under the prefix is that head's one retry.
RETRY_KEY = 'nudged:'
# How a turn the wall-clock budget killed ends (``turns._budget_kill_error``): out of time, not
# steps, and the same budget would run out again, so it is never retried by itself.
BUDGET_KILL = 'TimeoutExpired — killed at the'
# The retry's prompt, before "This round" (``turns._nudged``). Like the fixer's nudge
# (``inference_proxy.FIXER_NUDGE``) it never asks for a partial push: that spends a verdict.
RETRY_NUDGE = ("**The previous fix turn at this head ran out of steps before it pushed anything, "
               "and its work was discarded with its sandbox.** This is its one retry. Push once the "
               "fixes are done and tested, answering each finding you did not finish "
               "as not fixed. If you run short of steps with nothing ready, do not push unfinished "
               "work: leave a note (see your instructions).\n\n")


def is_retry(key: object) -> bool:
    """Whether a fixer row's turn key is a retry's."""
    return str(key or '').startswith(RETRY_KEY)


def prompt_nudge(row) -> str:
    """``RETRY_NUDGE`` for a fixer row that is a retry, else '' (``turns._nudged``)."""
    row = dict(row)
    return RETRY_NUDGE if row.get('seat') == 'fixer' and is_retry(row.get('turn_key')) else ''


def current(row, latest: dict) -> bool:
    """Whether a verdict's fixer ``row`` still answers ``latest``, the latest effective verdict at
    its head (its claim and its launch): a change request, and for a retry the one it was pinned
    to. A row of the gate's key answers any change request."""
    from . import gh
    key = row['turn_key']
    return (gh.review_state(latest) == 'CHANGES_REQUESTED'
            and (not is_retry(key) or str(key)[len(RETRY_KEY):] == str(latest.get('id'))))


def rerun_unpublished(row) -> bool:
    """Whether a turn that exited without calling the broker gets #144's one re-run: not when
    an attempt of this row already did, nor for a fix turn's retry, which is itself that turn's
    one re-run (#2789)."""
    return not (run_supervisor.unpublished_before(row) or is_retry(row['turn_key']))


def writeless(con, run: sqlite3.Row) -> bool:
    """Whether the fixer run ``run`` ended failed having written nothing: no write record,
    however it ended (a refused or missing write, a non-zero exit, the budget). Not one that
    ended only because its head moved: ``fix_rescue`` queues that one. ``con`` reads by name."""
    return (run['state'] == 'failed' and not fix_rescue.moved(run['state'], run['error'])
            and run_supervisor.write_records(con, run['id']) is None)


def ran_out(run: sqlite3.Row) -> bool:
    """Whether the run reached the step-cap nudge and was not then killed by its budget."""
    count = run['nudged']
    return (isinstance(count, int) and count > 0
            and BUDGET_KILL not in str(run['error'] or ''))


def retryable(run: sqlite3.Row) -> bool:
    """Whether the gate's fix turn ``run`` ran out of steps having had no re-run: not after
    #144's re-run of its row (``reran``), which was its one."""
    return ran_out(run) and not run['reran']


def settle(turn) -> None:
    """The attempt of a verdict's fix turn that has had its one re-run (a retry, or the gate's
    row from #144's re-run on: ``reran``, until an operator's retry) ends there once its model
    answered (the proxy relayed a reply, ``answered``, usage reported or not): no backed-off
    retry after a non-zero exit, no wait for a held account (the hold stands for other turns),
    so its ``failed`` notice names ``unstick`` at once. One that never reached the model
    (staging, prefetch, a provider that never answered) keeps them."""
    row = turn.row
    if row is None or row['seat'] != 'fixer':
        return
    key = row['turn_key']
    reran = not key and bool(dict(row).get('reran'))
    if (is_retry(key) or reran) and int(turn.observed.get('answered') or 0) > 0:
        turn.retry, turn.paced_until = False, None


def owed(loop: dict, db, number: int, head: str, latest: dict) -> str | None:
    """The id of the fix turn at ``head`` owed its one retry, else ''; None when the ledger cannot
    be read (a later sweep decides). ``latest`` is the change request standing at ``head``: the
    gate's own turn there answered exactly it (``verdict_id``), ran out of steps and ended
    writeless with no re-run yet (``retryable``); no fixer turn is out at this head and no retry
    was ever queued here."""
    review = latest.get('id')
    if type(review) is not int:
        return ''
    try:
        con = views.read_only_connect(db)
        if con is None:
            return None
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute("SELECT id, state, error, COALESCE(turn_key, '') AS turn_key, "
                               "nudged, verdict_id, reran FROM runs WHERE repo=? AND pr=? AND head=? "
                               "AND seat='fixer'", (loop['repo'], number, head)).fetchall()
            if any(is_retry(r['turn_key']) or r['state'] in run_supervisor.NOT_ENDED
                   for r in rows):
                return ''
            first = next((r for r in rows if not r['turn_key']), None)
            if (first is None or first['verdict_id'] != review or not retryable(first)
                    or not writeless(con, first)):
                return ''
            return first['id']
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return None


def cap_room(loop: dict) -> bool:
    """Whether the fixer's daily turn cap has room for one more turn today (no cap: always)."""
    from . import config, pacing
    cap = config.seat_daily_turns(loop, 'fixer')
    return cap is None or pacing.turns_today(loop['id'], 'fixer') < cap


def queue(loop: dict, number: int, head: str, latest: dict) -> str:
    """Queue the retry at ``head``, pinned to the change request ``latest``: the ledger's outcome
    (``gate.SCHEDULED_OUTCOMES`` when it scheduled one). Raises as ``enqueue_isolated`` does."""
    return gate.enqueue_isolated(loop, 'fixer', number, head,
                                 turn_key=f"{RETRY_KEY}{latest['id']}")


def failed_tail(con, run_id: str, loop: dict) -> str:
    """What the ``failed`` notice of a writeless fix turn adds (#2789): the retry the sweep owes
    it, or the ``unstick`` that re-arms it. '' for any other run: only a verdict's fix turn (the
    gate's key, or a retry) answers a change request. A loop on the sweep (``ingress: sweep``)
    queues no such retry (``watchdog._retried_fix``, #2966), so its notice names ``unstick``
    only (#3106)."""
    from . import config
    run = con.execute("SELECT id, pr, seat, state, error, COALESCE(turn_key, '') AS turn_key, "
                      "nudged, reran FROM runs WHERE id=?", (run_id,)).fetchone()
    if (run is None or run['seat'] != 'fixer' or (run['turn_key'] and not is_retry(run['turn_key']))
            or not writeless(con, run)):
        return ''
    unstick = f"`hermes dk unstick --loop {loop['id']} --pr {run['pr']}`"
    if not run['turn_key'] and retryable(run) and config.sweep_ingress(loop):
        return (" — it ran out of steps and pushed nothing. On this loop the sweep queues no "
                f"retry of it; if the change request still stands, {unstick} re-arms the fix "
                "turn")
    if not run['turn_key'] and retryable(run):
        return (" — it ran out of steps and pushed nothing. While the change request stands and "
                "the fixer's daily cap has room, the sweep queues one retry at this head, which "
                f"sees any note this turn left; if none runs, or it ends the same way, {unstick} "
                "re-arms the fix turn")
    return (" — it pushed nothing; if the change request still stands, nobody else will move "
            f"it: {unstick} re-arms the fix turn")
