"""A fix turn's one retry after it ran out of steps (#2789).

A fix turn that reached the step-cap nudge (#554) and ended without a write (no push, no answers,
no dispute; at most a note, ``fixer_notes``) leaves its change request standing with nobody to
move it: no review is owed, and ``fix_rescue`` never re-runs a turn that ran (#2773). The sweep
queues one more fix turn at that head under its own turn key, while the change request the first
one answered is still the latest effective verdict there and the fixer's daily turn cap has room.
That turn is shown the note the first one left. Once per head: a retry that also ends writeless,
or a writeless turn that was never nudged, is the operator's, and its ``failed`` notice names
``hermes dk unstick`` (``failed_tail``).
"""
from __future__ import annotations

import sqlite3

from . import fix_rescue, gate, run_supervisor, util
from .run_supervisor import views

# The retry's turn key: this prefix and the id of the run it retries. Any row at a head under
# the prefix is that head's one retry.
RETRY_KEY = 'nudged:'
# What every exit without a scoped write says (``trusted_turn._require_published``), whatever
# the agent's exit status and whether it called the broker.
WRITELESS = 'without a confirmed scoped write'
# The retry's prompt, before "This round" (``turns._nudged``).
RETRY_NUDGE = ("**The previous fix turn at this head ran out of steps before it pushed anything, "
               "and its work was discarded with its sandbox.** This is its one retry. Push each "
               "fix as soon as it is done and tested rather than all at the end, and if you run "
               "short of steps, leave a note (see your instructions).\n\n")


def is_retry(key: object) -> bool:
    """Whether a fixer row's turn key is a retry's."""
    return str(key or '').startswith(RETRY_KEY)


def writeless(con, run: sqlite3.Row) -> bool:
    """Whether the fixer run ``run`` ended failed having written nothing: no write record, and
    the host's own error for an exit without a scoped write. ``con`` reads rows by name."""
    return (run['state'] == 'failed' and WRITELESS in str(run['error'] or '')
            and run_supervisor.write_records(con, run['id']) is None)


def _nudged(run: sqlite3.Row) -> bool:
    count = run['nudged']
    return isinstance(count, int) and count > 0


def owed(loop: dict, db, number: int, head: str, latest: dict) -> str | None:
    """The id of the fix turn at ``head`` that is owed its one retry, else ''; None when the
    ledger cannot be read (a later sweep decides). ``latest`` is the change request at ``head``
    the sweep found standing: the turn answered it when it was queued after it (the gate's own
    key), reached the nudge, and ended failed without a write; no fixer turn is out at this head
    and no retry was ever queued here."""
    at = util.iso_epoch(latest.get('submitted_at'))
    if at is None:
        return ''
    try:
        con = views.read_only_connect(db)
        if con is None:
            return None
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute("SELECT id, state, error, COALESCE(turn_key, '') AS turn_key, "
                               "nudged, created FROM runs WHERE repo=? AND pr=? AND head=? "
                               "AND seat='fixer'", (loop['repo'], number, head)).fetchall()
            if any(is_retry(r['turn_key']) or r['state'] in run_supervisor.NOT_ENDED
                   for r in rows):
                return ''
            first = next((r for r in rows if not r['turn_key']), None)
            if (first is None or first['created'] < at - fix_rescue.CLOCK_SLACK_S
                    or not _nudged(first) or not writeless(con, first)):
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


def queue(loop: dict, number: int, head: str, run_id: str) -> str:
    """Queue the retry of ``run_id`` at ``head``: the ledger's outcome
    (``gate.SCHEDULED_OUTCOMES`` when it scheduled one). Raises as ``enqueue_isolated`` does."""
    return gate.enqueue_isolated(loop, 'fixer', number, head, turn_key=f'{RETRY_KEY}{run_id}')


def failed_tail(con, run_id: str, loop_id: str) -> str:
    """What the ``failed`` notice of a writeless fix turn adds (#2789): the retry the sweep owes
    it, or the ``unstick`` that re-arms it. '' for any other run, or one read as nothing: only a
    verdict's fix turn (the gate's key, or a retry) answers a change request."""
    run = con.execute("SELECT id, pr, seat, state, error, COALESCE(turn_key, '') AS turn_key, "
                      "nudged FROM runs WHERE id=?", (run_id,)).fetchone()
    if (run is None or run['seat'] != 'fixer' or (run['turn_key'] and not is_retry(run['turn_key']))
            or not writeless(con, run)):
        return ''
    unstick = f"`hermes dk unstick --loop {loop_id} --pr {run['pr']}`"
    if not run['turn_key'] and _nudged(run):
        return (" — it ran out of steps and pushed nothing. While the change request stands and "
                "the fixer's daily cap has room, the sweep queues one retry at this head, which "
                f"sees any note this turn left; if none runs, or it ends the same way, {unstick} "
                "re-arms the fix turn")
    return (" — it pushed nothing; if the change request still stands, nobody else will move "
            f"it: {unstick} re-arms the fix turn")
