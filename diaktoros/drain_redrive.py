"""Settling the mark a confirmed drain leaves after an unsettled answer (#1417; #2948-#2950).

The gate answered a drain's claim, but its delivery did not complete (``drain_ack.settle``), so
the watchdog re-drives that delivery, claim and all, and the drain marks the claim's entry an
unverified POST (``drain.ROUTE_UNCERTAIN``). Its record in ``drain-acks.json`` becomes
``{redrive: {seat, key, marker, give_back}, at}`` (``await_redrive``): ``marker`` is the entry the
drain wrote and ``give_back`` the entry as it was before the claim.

Whichever comes second, the re-drive's settled answer or the drain's registration, sees the
other under the loop's state lock (``drain_ack.publish``), and the answer is kept on the record
as ``settled`` before anything touches the queue (#2948). ``retire`` then puts ``give_back`` back
on a decline, or drops the mark when a turn is scheduled all the same (``accepted``), only while
the entry is still ``marker``, and removes the record last. A retirement that fails keeps the
settled record, and the watchdog's sweep retries it (``retry``, #2949). Waiting records are never
trimmed with the disposable answers (``drain_ack.trimmed``, #2950): one leaves when it is retired,
or when its mark has left the queue (reconciled by hand, or replaced by a newer request), since
no re-drive can settle a mark that is gone. A queue or record file that cannot be read is never
taken for an empty one: nothing is dropped until it reads (#2953 review, F1).
"""
from __future__ import annotations

import time

from . import drain_ack
from .util import log


def await_redrive(st, claim: str, *, seat: str, key: str, marker: dict,
                  give_back: dict) -> None:
    """Register the mark the drain wrote for ``claim``. A re-drive that already settled (it ran
    between the drain's read and this call) left its answer in the record: it is kept as
    ``settled`` and applied now. Raises when it cannot write (the mark then stays for manual
    reconciliation)."""
    waiting = {"redrive": {"seat": seat, "key": key, "marker": marker, "give_back": give_back},
               "at": time.time()}
    with st.locked():
        data = drain_ack._records(st)
        decision = settled_decision(data.get(claim))
        data[claim] = {**waiting, "settled": decision} if decision else waiting
        drain_ack.save(st, data)
    if decision:
        retire_soon(st, claim)


def settled_decision(record: object) -> str | None:
    """What a gate's settled answer means for a mark: ``accepted`` for a start or a turn
    scheduled all the same, the decline's decision otherwise; None when it is not settled."""
    if not isinstance(record, dict) or "redrive" in record:
        return None
    if record.get("started") is True:
        return "accepted"
    if record.get("started") is False:
        return str(record.get("decision") or "declined")
    return None


def retire(st, claim: str) -> None:
    """Apply a settled re-drive's answer to the mark, then remove the record. The queue write is
    a compare-and-swap against the mark, so repeating it after a failure is safe."""
    with st.locked():
        record = drain_ack._records(st).get(claim)
    waiting = record.get("redrive") if isinstance(record, dict) else None
    if not (isinstance(waiting, dict) and record.get("settled")):
        return
    seat, key, marker = waiting["seat"], waiting["key"], waiting["marker"]
    if record["settled"] == "accepted":
        done = st.queue_pop_if(seat, key, marker)
        what = "found a turn scheduled — the unverified POST is settled"
    else:
        done = st.queue_swap_if(seat, key, marker, waiting["give_back"])
        what = "was declined — back in the queue, no longer an unverified POST"
    if done:
        log(f"{key}: the re-driven delivery {what}")
    elif _entry(st, seat, key) == marker:     # the queue read failed, not the compare (F1)
        raise OSError(f"{key}: the queue could not be read; the mark stays until it can")
    _forget(st, claim, record)


def _entry(st, seat: str, key: str):
    """``seat``'s queue entry at ``key``, read strictly: raises when the queue cannot be read, so
    an unreadable queue is never taken for a mark that has gone (#2953 review, F1)."""
    items = drain_ack.strict_read(st, st.pending.name).get(seat)
    return items.get(key) if isinstance(items, dict) else None


def retire_soon(st, claim: str) -> None:
    """``retire``, never raising: what it could not do waits, settled, for the sweep."""
    try:
        retire(st, claim)
    except Exception as err:  # noqa: BLE001 - the settled record stays for ``retry``
        log(f"drain mark for claim {claim[:8]} not settled yet ({type(err).__name__}: {err}); "
            "the watchdog's sweep retries it")


def retry(st, seat: str) -> None:
    """The sweep's pass over ``seat``'s waiting records: a settled one is retired again, and one
    whose mark has left the queue is dropped. Never raises."""
    try:
        records = drain_ack._records(st)
    except Exception as err:  # noqa: BLE001 - the next sweep reads them again
        log(f"drain marks not read: {type(err).__name__}: {err}")
        return
    for claim, record in records.items():
        waiting = record.get("redrive") if isinstance(record, dict) else None
        if not isinstance(waiting, dict) or waiting.get("seat") != seat:
            continue
        if record.get("settled"):
            retire_soon(st, claim)
            continue
        try:
            if _entry(st, seat, waiting.get("key")) != waiting.get("marker"):
                _forget(st, claim, record)
        except Exception as err:  # noqa: BLE001 - an unreadable queue drops nothing
            log(f"drain mark record kept: {type(err).__name__}: {err}")


def _forget(st, claim: str, record: dict) -> None:
    """Remove ``claim``'s record, only while it is still ``record``."""
    with st.locked():
        data = drain_ack._records(st)
        if data.get(claim) == record:
            data.pop(claim)
            drain_ack.save(st, data)
