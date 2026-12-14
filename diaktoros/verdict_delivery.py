"""A change request the sweep handed the fixer's gate, and whether the gate has decided it
(#2966; the reviewer's half is ``review_kick.owe``, #2832).

On a loop the sweep is the only ears of, the sweep delivers the verdict's event to the fixer's
gate itself (``watch_sweep_ingress.deliver_verdict``). The gateway taking the event is not the
gate deciding it: the gate may run later, crash, run out of its budget, or drop the event
because the loop was paused when it ran. So the sweep records the delivery as owed before it
sends it, the event carries the record's token, and the gate removes the record when it has
decided, whatever it decided. Until then the sweep delivers again, and queues no fix turn of
its own for that verdict: those enqueues skip the gate's decisions (review of #3084).

One file per pull request, as ``review_kick`` keeps its own: one record's damage is not
another's.
"""
from __future__ import annotations

import json
import time

OWED = "verdict-owed"                    # under the loop's state directory
FIELD = "diaktoros_verdict_delivery"     # in the event: this delivery's token


def _path(loop: dict, number: object):
    from . import state as state_mod      # here: state imports much more than this module needs
    return state_mod.state_for(loop).dir / OWED / f"{int(number)}.json"


def _entry(entry) -> bool:
    """Whether a record is one ``owe`` wrote: ``[review id, head, token, owed since, waiting]``,
    the last being whether the gate's last answer was that a fix is already out."""
    return (isinstance(entry, list) and len(entry) == 5 and isinstance(entry[2], str)
            and bool(entry[2]) and isinstance(entry[3], (int, float))
            and not isinstance(entry[3], bool) and isinstance(entry[4], bool))


_GATE = {"settled": False, "waiting": False}     # this process, a gate, on the event it has


def begin() -> None:
    """A gate starts on an event: nothing is settled yet. Also what a gate calls when the
    decision it reached did not take effect (a ruling whose breach parked nothing)."""
    _GATE.update(settled=False, waiting=False)


def settle() -> None:
    """The gate has established that the verdict is the live one at the head, so what it does
    from here is its decision on it (a fix turn, a ruling, a hand-back, a hold). Before this
    point a silence may be the gate not knowing: receipts it could not read, a state it could
    not verify. That is not a decision, and the delivery stays owed (review of #3084, F6)."""
    _GATE["settled"] = True


def wait() -> None:
    """The gate found a fix already out at this head and looked no further. Not a decision:
    it has not checked this verdict for a ruling, so it must see it again once that fix has
    ended (F10). Not a failure either: the record says the gate is waiting, so the sweep does
    not report a gate that is not deciding (F9)."""
    _GATE["waiting"] = True


def settled() -> bool:
    return _GATE["settled"]


def owe(loop: dict, number: object, review_id: object, head: str) -> str:
    """Record, before the delivery, that the fixer's gate owes this verdict at this head a
    decision; returns the token the event carries. Raises when it cannot be written, and a
    delivery with no record is not made.

    A verdict delivered again at the same head keeps its token (review of #3084, round 3 F5):
    the sweep redelivers while it is owed, and a gate that decides an earlier delivery of it
    after the next one went out has decided this verdict. A new token each time would leave
    that decision unable to clear the record, and a gate one sweep behind would never clear
    it. Another verdict, or another head, replaces the record with a token of its own, so an
    old verdict's late decision cannot clear a newer one."""
    from . import state as state_mod
    st, path = state_mod.state_for(loop), _path(loop, number)
    with st.locked():
        entry = st.kv_get(path, None)
        if _entry(entry) and entry[:2] == [review_id, head]:
            return entry[2]
        token = f"{time.time_ns():x}"
        st.kv_set_strict(path, [review_id, head, token, time.time(), False])
    return token


def waiting(loop: dict, number: object, review_id: object, head: str) -> bool:
    """Whether the gate's last answer to this verdict at this head was that a fix is already
    out: owed still, and nothing is wrong."""
    try:
        entry = json.loads(_path(loop, number).read_text())
    except Exception:
        return False
    return _entry(entry) and entry[:2] == [review_id, head] and entry[4]


def _wait_over(st, path, entry: list) -> None:
    """The fix this verdict waited for is over. Its time owed starts again here: the wait was
    not the gate failing, and what follows it is owed a decision as promptly as a first
    delivery is. Under the state lock."""
    st.kv_set_strict(path, [*entry[:3], time.time(), False])


def wait_over(loop: dict, number: object, review_id: object, head: str) -> None:
    """The sweep's word that the fix the gate said it was waiting for is no longer out (review
    of #3084, F12). The gate's answer is no longer believed, whether or not a gate ever runs
    again to say so. Raises when it cannot be written."""
    from . import state as state_mod
    st, path = state_mod.state_for(loop), _path(loop, number)
    with st.locked():
        entry = st.kv_get(path, None)
        if _entry(entry) and entry[:2] == [review_id, head] and entry[4]:
            _wait_over(st, path, entry)


def owed_minutes(loop: dict, number: object, review_id: object, head: str,
                 now: float | None = None) -> float | None:
    """How long this verdict at this head has been owed a decision, from its first delivery;
    None when it is not owed, or its record cannot say."""
    try:
        entry = json.loads(_path(loop, number).read_text())
    except Exception:
        return None
    if not (_entry(entry) and entry[:2] == [review_id, head]):
        return None
    return max(0.0, ((time.time() if now is None else now) - entry[3]) / 60)


def owed(loop: dict, number: object, review_id: object, head: str) -> bool:
    """Whether a delivery of this verdict at this head is still owed a decision. A record that
    cannot be read or is malformed is: it is delivered again, and that ``owe`` replaces it."""
    try:
        entry = json.loads(_path(loop, number).read_text())
    except FileNotFoundError:
        return False
    except Exception:
        return True
    return not _entry(entry) or entry[:2] == [review_id, head]


def reads_failed() -> bool:
    """Whether the gate running now has made a GitHub read that failed, as its runner will
    judge it at the end (``gate.failures.run``, "incomplete"): a failure, not a fact such as a
    404. Such an event is recorded as failed whatever the gate printed, so it is not decided."""
    from . import gh
    from .gate import failures
    return any(not failures._FACT_ERRORS.match(error[2]) for error in gh.failed_calls())


def answered(loop: dict, number: object, token: object) -> None:
    """The fixer's gate ended cleanly on the delivery ``token``. Decided (``settle``, with no
    failed read): the record goes, and it is owed no longer. Otherwise it stays owed, and says
    whether the gate is waiting on a fix that is out (``wait``) or simply did not decide. A
    later delivery's record is left to its own event. Best effort: a write that fails leaves
    the verdict to be delivered again, which the gate answers again."""
    concluded(loop, number, token,
              decided=_GATE["settled"] and not reads_failed(), now_waiting=_GATE["waiting"])


def concluded(loop: dict, number: object, token: object, *, decided: bool = True,
              now_waiting: bool = False) -> None:
    """``answered``, with the gate's answer given (a test's gate stand-in calls this)."""
    from . import state as state_mod
    from .util import log
    try:
        st, path = state_mod.state_for(loop), _path(loop, number)
        with st.locked():
            entry = st.kv_get(path, None)
            if not (_entry(entry) and entry[2] == token):
                return
            if decided:
                path.unlink()
            elif now_waiting and not entry[4]:
                st.kv_set_strict(path, [*entry[:4], True])
            elif entry[4] and not now_waiting:
                _wait_over(st, path, entry)
    except Exception as exc:
        log(f"#{number}: its verdict's delivery not recorded as decided: "
            f"{type(exc).__name__}: {exc}")
