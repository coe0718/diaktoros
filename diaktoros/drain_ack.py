"""The gate's acknowledgement of a confirmed drain's claim (#1417).

A confirmed drain (``one_shot_action.drain_confirmed``) claims each queue entry before its route
POST: the entry gets ``drain: {"at", "id"}``, where ``id`` is a fresh uuid (``drain._claim_and_wake``).
The POST carries that id in a host-set payload field (``FIELD``). Route POSTs are signed by the
host with the route's secret, and GitHub never sets this field, so no outside sender can.

The run ledger keys a turn by repo, PR, head, seat and turn key, not by delivery, so a ledger row
cannot say which POST queued it: an unrelated same-head run, or a replaced queue entry, looks the
same (the #1407 review, rounds 4 to 6). The acknowledgement is what ties a start to one claim.
``gate.block_pr_agent`` writes it only when its own enqueue created or re-armed the turn
(``enqueued`` or ``rearmed``, never a ``pending`` run another event armed) and it consumed the
queue entry it observed, the claimed one (``acknowledge``). A gate that answered the claim any
other way writes its reason instead (``decline``, written by ``settle`` once the gate has
finished): an early refusal, a hold, or a scheduled turn
that is not this claim's (#2937 review, F1 and F4). The drain reads and removes the record
(``take``): ``started`` only with an acknowledgement, the gate's reason with a decline, and an
unverified POST when the gate recorded nothing.

The record lives in ``<state_dir>/drain-acks.json`` as ``{claim: {started, run, outcome, seat,
key, head, at}}`` for a start, ``{claim: {started: false, reason, decision, at}}`` for a
decline, and ``{claim: {started: null, reads, reason, decision, at}}`` for an answer from a gate
whose delivery did not complete (a GitHub read failed, before or after the answer, or the gate
crashed, timed out or was stopped), which the watchdog may re-drive (unsettled). After the drain
marks such a claim's entry an unverified POST it writes ``{claim: {redrive: {seat, key, marker,
give_back}, at}}`` (``await_redrive``): the re-drive that settles puts ``give_back`` back on a
decline, or only drops the mark when a turn is scheduled anyway, while the entry is still
``marker`` (``_reconcile``). ``run`` is the run ledger's id for the turn, or None when the ledger could not be read.
The newest ``KEEP`` records are kept, so an acknowledgement no drain took (a drain that stopped
before it read its answer) does not grow the file without bound.
"""
from __future__ import annotations

import contextvars
import re
import sqlite3
import time
from pathlib import Path

from .util import log

# The host-set route payload field that carries a confirmed drain's claim id.
FIELD = "diaktoros_drain_claim"
FILE = "drain-acks.json"
KEEP = 200
_CLAIM = re.compile(r"[0-9a-f]{32}")
# The decline a gate has made and not yet written (``decline`` / ``settle``): one per gate
# process, or per gate call in the host (``one_shot_action._run_reviewer``).
_HELD: contextvars.ContextVar = contextvars.ContextVar("drain_decline", default=None)


def claim_of(payload: object) -> str:
    """The drain claim a route payload carries, or ``""``: only a 32-character lowercase hex
    uuid (``uuid.uuid4().hex``, as the drain writes it) is accepted."""
    claim = payload.get(FIELD) if isinstance(payload, dict) else None
    return claim if isinstance(claim, str) and _CLAIM.fullmatch(claim) else ""


def with_claim(payload: dict, claim: str) -> dict:
    """A copy of ``payload`` carrying ``claim`` in ``FIELD``."""
    return {**payload, FIELD: claim}


def acknowledge(loop: dict, st, claim: str, *, seat: str, key: str, number: int, head: str,
                turn_key: str, outcome: str) -> None:
    """Record that the gate scheduled the turn for ``claim`` (``outcome`` is the ledger's
    ``enqueued`` or ``rearmed``). The caller has checked that its own enqueue armed the turn and
    that it consumed the queue entry carrying this claim. Raises when it cannot write."""
    _write(st, claim, {"started": True,
                       "run": _run_id(loop["repo"], number, head, seat, turn_key),
                       "outcome": outcome, "seat": seat, "key": key, "head": head,
                       "at": time.time()}, replace=True)


def decline(st, claim: str, reason: str, decision: str = "declined") -> None:
    """Hold the gate's answer to ``claim`` when it started no run of its own: ``reason`` is what
    the gate said (``util.silence``). Nothing is written yet: ``settle`` writes it once the gate
    has done all its work (#2937 review, round 4, F6). The reviewer gate still reads GitHub
    after its silence (``refresh_declined``), and a read that fails there makes the delivery
    ``incomplete`` (``gate.failures.run``), which the watchdog re-drives, claim and all."""
    _HELD.set((st, claim, reason, decision))


def settle(failed: list[str]) -> None:
    """Write the answer ``decline`` held, now that the gate has finished: a decline
    (``started: False``) when nothing failed, otherwise unsettled (``started: None``, with
    ``failed``: the failed reads, or how the gate ended), since the gateway saved that delivery
    for the watchdog to re-drive and the same request may still start a run. Never replaces a
    record already written for the claim, so an acknowledgement stands. Raises when it cannot
    write; nothing held, nothing written."""
    held = _HELD.get()
    _HELD.set(None)
    if held is None:
        return
    st, claim, reason, decision = held
    if not failed and _reconcile(st, claim, decision):
        return
    record = {"started": None, "reads": list(failed)} if failed else {"started": False}
    _write(st, claim, {**record, "reason": reason, "decision": decision, "at": time.time()},
           replace=False)


def await_redrive(st, claim: str, *, seat: str, key: str, marker: dict,
                  give_back: dict) -> None:
    """The drain marked ``claim``'s entry an unverified POST (``marker``) after an unsettled
    answer (#2937 review, F7): the watchdog's re-drive of that delivery carries the claim, and a
    re-drive that ends in a settled decline puts ``give_back``, the entry as it was before the
    claim, back in the queue (``settle``). A re-drive that settled between the drain's read and
    this call (round 6, F7) left its answer here instead: that answer is applied now. Raises
    when it cannot write (the mark then stays for manual reconciliation)."""
    waiting = {"seat": seat, "key": key, "marker": marker, "give_back": give_back}
    with st.locked():
        done = _records(st).get(claim)
        if not (isinstance(done, dict) and done.get("started") in (True, False)):
            _write(st, claim, {"redrive": waiting, "at": time.time()}, replace=True)
            return
    _retire(st, claim, waiting, "accepted" if done.get("started") else done.get("decision"))


def _reconcile(st, claim: str, decision: str) -> bool:
    """A re-driven delivery's settled answer for a claim awaiting its re-drive (``_retire``).
    True when the claim was awaiting one."""
    with st.locked():
        waiting = _records(st).get(claim)
    waiting = waiting.get("redrive") if isinstance(waiting, dict) else None
    if not isinstance(waiting, dict):
        return False
    _retire(st, claim, waiting, decision)
    return True


def _retire(st, claim: str, waiting: dict, decision) -> None:
    """Settle a mark the drain left: on a decline the mark goes back to the pre-claim entry;
    when a turn is scheduled all the same (``accepted``: another request's, or one already
    pending) the mark is only dropped, since that turn is the work. Either only while it is still
    that mark (a run the re-drive started consumed it; a newer request replaced it). The queue
    goes first and the claim's record after (round 6, F8): a failure in between keeps the record,
    and ``gate_ended`` then leaves the delivery unresolved, so the watchdog re-drives it again."""
    seat, key, marker = waiting["seat"], waiting["key"], waiting["marker"]
    if decision == "accepted":
        if st.queue_pop_if(seat, key, marker):
            log(f"{key}: the re-driven delivery found a turn scheduled — the unverified POST "
                "is settled")
    elif st.queue_swap_if(seat, key, marker, waiting["give_back"]):
        log(f"{key}: the re-driven delivery was declined — back in the queue, no longer an "
            "unverified POST")
    with st.locked():
        data = _records(st)
        if data.pop(claim, None) is not None:
            st.kv_set_strict(st.dir / FILE, data)


def gate_ended(failure: dict) -> bool:
    """``settle`` for a webhook gate (``gate.failures.run``), once all its work is done: a decline
    only when the delivery completed (``failure`` empty); otherwise unsettled, with the failure
    the gate recorded (``kind`` ``incomplete``: any failed read, also one after the gate's
    silence; or a crash, timeout or stop), since the watchdog re-drives that delivery, claim
    and all. Never raises: the drain marks an unanswered claim an unverified POST. False when
    the answer could not be settled, so a completed re-drive stays owed (round 6, F8)."""
    kind = failure.get("kind")
    failed = ([] if not kind else [str(failure.get("error"))] if kind == "incomplete"
              else [f"the gate ended: {kind} ({failure.get('error_type')})"])
    try:
        settle(failed)
    except Exception as err:  # noqa: BLE001 - the gate's own answer is already decided
        log(f"drain claim answer not written: {type(err).__name__}: {err}")
        return False
    return True


def call_ended(finished: bool) -> None:
    """``gate_ended`` for a gate run as a call in the host (``one_shot_action._run_reviewer``,
    inside its ``gh.gate_scope``): unsettled after a failed read or when the gate did not
    finish (``finished`` false: it crashed, refused its input or ran out of budget)."""
    reads = incomplete_reads()
    gate_ended({"kind": "incomplete", "error": "; ".join(reads)} if reads else
               {} if finished else {"kind": "crash", "error_type": "an unfinished gate call"})


def discard() -> None:
    """Forget an answer ``decline`` held and nobody settled (a new gate call starts clean)."""
    _HELD.set(None)


def incomplete_reads() -> list[str]:
    """The GitHub reads this gate has failed so far that make its delivery ``incomplete``
    (``gate.failures.run``: any failed call but a 404, 410 or 422, which are facts)."""
    from . import gh
    from .gate.failures import _FACT_ERRORS
    return [f"{method} {path}: {error}"[:200] for method, path, error in gh.failed_calls()
            if not _FACT_ERRORS.match(error)]


def _write(st, claim: str, record: dict, *, replace: bool) -> None:
    with st.locked():
        data = _records(st)
        if not replace and claim in data:
            return
        data[claim] = record
        newest = sorted(data.items(), key=lambda item: _at(item[1]))[-KEEP:]
        st.kv_set_strict(st.dir / FILE, dict(newest))


def take(st, claim: str) -> dict | None:
    """The gate's record for ``claim`` (an acknowledgement or a decline), removed from the file;
    None when the gate wrote none.
    A record that cannot be removed is not returned, so it is never read twice."""
    if not claim:
        return None
    with st.locked():
        data = _records(st)
        record = data.pop(claim, None)
        if not isinstance(record, dict):
            return None
        try:
            st.kv_set_strict(st.dir / FILE, data)
        except Exception as exc:  # noqa: BLE001 - an unremoved record is not reported started
            log(f"drain acknowledgement for {record.get('key')} could not be removed: {exc}")
            return None
    return record


def _records(st) -> dict:
    data = st.kv_get(st.dir / FILE, {})
    return data if isinstance(data, dict) else {}


def _at(record: object) -> float:
    at = record.get("at") if isinstance(record, dict) else None
    return at if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0


def _run_id(repo: str, number: int, head: str, seat: str, turn_key: str) -> str | None:
    """The run ledger's id for this turn identity (the ledger's unique index), or None when the
    ledger is missing or cannot be read. Never creates the ledger."""
    from . import run_supervisor
    from .state import ledger
    path = Path(run_supervisor.production_ledger())
    if not path.exists():
        return None
    try:
        with ledger.connect(path, timeout=ledger.LOCK_WAIT_S) as con:
            row = con.execute("SELECT id FROM runs WHERE repo=? AND pr=? AND head=? AND seat=? "
                              "AND turn_key=?", (repo, number, head, seat, turn_key)).fetchone()
    except sqlite3.Error as exc:
        log(f"drain acknowledgement: the run ledger could not be read ({exc})")
        return None
    return row[0] if row else None
