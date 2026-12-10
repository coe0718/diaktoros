"""#2751: how long acting on an ACCEPT waits for a broker check it could not make.

``ruled_approval`` writes nothing and tries again next sweep when ``broker.authorize_adjudicator``
raises ``BrokerUnchecked`` (#1704): a GitHub read the identity or live-PR check depends on failed
(a principal, the live PR, an App's token mint, #2750). A failure that passes clears by a later
sweep. One that lasts (a revoked or expired token, an App key GitHub refuses) would hold the step
``pending`` for good, and ``base_merge`` with it, with no cause shown anywhere.

So the wait is remembered, one entry per PR in the loop's state dir (``FILE``): the head, ruling
and step that waits, when its failures began, the last one's time and reason. The merge check
names that reason while the step is still pending (``waiting_lines``, read by ``ready.acting``, whose
lines ``assess_kinds`` puts before the verdict, so a commit status's one line shows it). Once the same step has
failed for ``WAIT_MAX_S``, the bound the moved-head wait already has (``CI_WAIT_MAX_S``), it is
refused instead: ``denied`` with the reason, so the merge check shows it and a person fixes the
credential (or a new ACCEPT acts afresh). A check that passes, or a gap of over ``WAIT_MAX_S``
between two failures, starts the count again, so one failure after a quiet spell never refuses.
A wait that cannot be recorded, or one a passed check cannot clear, is refused at once with that
cause (#2769 F7): a wait nothing remembers is never bounded, and a kept start would refuse the
next failure too soon. That covers a wait file that is there but unreadable (F8), read as empty it
would hide its starts from the clear and lose other PRs' entries, and a lock not taken (F9).
"""
from __future__ import annotations

import json
import os
import time

from . import broker, config
from .run_supervisor import CI_WAIT_MAX_S

WAIT_MAX_S = CI_WAIT_MAX_S
FILE = "ruled-unchecked.json"
KEEP_S = 7 * 24 * 3600     # an entry last tried longer ago (a closed PR's, say) is dropped
_WHAT = {"approve": "approval", "dismiss": "dismissal"}


def _store(loop: dict):
    from .state import LoopState
    st = LoopState(loop)
    return st, st.dir / FILE


def _waits(path) -> dict:
    """For the merge check's line: an unreadable file shows no wait (the next sweep refuses)."""
    try:
        return _read_waits(path)
    except (OSError, ValueError):
        return {}


def _read_waits(path) -> dict:
    """The waits, strictly (F8): none only when the file is missing; an unreadable or malformed
    file raises, never reads as empty, so no start is hidden and no other PR's entry is lost."""
    try:                      # only a missing file: lexists is False on EACCES or EIO too (F8)
        text = path.read_text()
    except FileNotFoundError:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict) or not all(
            isinstance(entry, dict) and _number(entry.get("last")) for entry in data.values()):
        raise ValueError(f"{FILE} is malformed")
    return data


def adjudicator_or_wait(loop: dict, *, number: int, head: str, branch: str, run: str, step: str,
              log) -> str | None:
    """``broker.authorize_adjudicator`` for ``step`` of acting on ruling ``run`` at ``head``, on a
    fixer's or a review-only author's PR (#2952, as the ruling comment, #2755): the login, once the check passes; None while a check it could not make waits (logged, and
    remembered for ``waiting_lines``); ``BrokerDenied`` for a refusal, and for that wait past
    ``WAIT_MAX_S``, naming the reason and how long it lasted."""
    try:
        login = broker.authorize_adjudicator(loop, repo=loop["repo"], number=number, head=head,
                                             branch=branch, review_only=True)  # #2952
    except broker.BrokerUnchecked as exc:
        since = _note(loop, number, {"head": head, "ruling": run, "step": step}, str(exc))
        if time.time() - since < WAIT_MAX_S:
            log(f"#{number} @ {head[:7]}: the {_WHAT[step]} on the ACCEPT waits: {exc}")
            return None
        _clear(loop, number, log)
        raise broker.BrokerDenied(
            f"the broker's check could not be made for {WAIT_MAX_S // 60} minutes "
            f"or more: {exc}") from exc
    except broker.BrokerDenied:
        _clear(loop, number, log)
        raise
    try:
        _clear(loop, number)
    except Exception as exc:  # noqa: BLE001 - a kept start would refuse the next failure too soon
        raise broker.BrokerDenied(f"the broker's check passed, but its earlier wait could not be "
                                  f"cleared ({type(exc).__name__}: {exc})"[:200]) from exc
    return login


def _note(loop: dict, number: int, key: dict, why: str) -> float:
    """Record one more failure of the check for ``key``; when this run of failures began. Only
    this PR's own entry starts afresh after a gap: another PR's keeps its cause (#2769 F5) until
    it was last tried ``KEEP_S`` ago, so no number of waiting PRs evicts a live wait (F6)."""
    now = time.time()
    try:                      # the lock, the read and the write: any failure leaves no record
        st, path = _store(loop)
        with st.locked():
            data = {pr: entry for pr, entry in _read_waits(path).items()
                    if now - float(entry["last"]) <= KEEP_S}
            entry = data.get(str(number))
            same = (isinstance(entry, dict) and _recent(entry, now)
                    and all(entry.get(k) == v for k, v in key.items()))
            since = float(entry["since"]) if same and _number(entry.get("since")) else now
            data[str(number)] = {**key, "since": since, "last": now, "why": why[:200]}
            st.kv_set_strict(path, data)
    except Exception as exc:  # noqa: BLE001 - an unrecorded wait would be pending for good
        raise broker.BrokerDenied(f"the wait could not be recorded ({type(exc).__name__}: "
                                  f"{exc}), so it has no bound: {why}"[:200]) from exc
    return since


def _clear(loop: dict, number: int, log=None) -> None:
    """The check passed or was refused for this PR: no wait of its stands. A failed write raises,
    or with ``log`` (the step is refused anyway, and a refused step's wait is never shown) is
    logged."""
    try:                      # an unreadable file may hold this PR's start (F8), a lock not
        st, path = _store(loop)                                 # taken leaves it (F9)
        try:
            os.lstat(path)
        except FileNotFoundError:
            return
        with st.locked():
            data = _read_waits(path)
            if data.pop(str(number), None) is not None:
                st.kv_set_strict(path, data)
    except Exception as exc:  # noqa: BLE001
        if log is None:
            raise
        log(f"#{number}: the wait on the broker's check could not be cleared: {exc}")


def waiting_lines(loop: dict, number: int, head: str, ruling: str | None,
                  record: dict | None = None) -> list[str]:
    """Why a step of acting on ``ruling`` at ``head`` still waits on a broker check it could not
    make, for the merge check: one line, or none. ``record`` is that ruling's row of acting on it
    (``views.ruled_approvals``): a wait counts only for a step still ``pending`` there, with
    ``adjudicator_approves`` on, so a step since denied, posted or switched off shows none
    (#2769 F2). A wait whose sweeps stopped stays shown, with when it was last tried (F1's note):
    the hour's bound only counts while sweeps run, and the cause must not vanish with them."""
    path = _store(loop)[1]
    entry = _waits(path).get(str(number))
    if (not isinstance(entry, dict) or (entry.get("head"), entry.get("ruling")) != (head, ruling)
            or entry.get("step") not in _WHAT or not config.adjudicator_approves(loop)
            or ((record or {}).get(entry["step"]) or "pending") != "pending"
            or not _number(entry.get("since")) or not _number(entry.get("last"))):
        return []
    now = time.time()
    minutes, ago = (max(0, int((now - float(entry[k])) // 60)) for k in ("since", "last"))
    late = (f"; last tried {ago} minutes ago, and the hour counts only while sweeps run"
            if not _recent(entry, now) else "")
    # The reason ends the line: a commit status keeps a long line's start and end (#2313).
    return [f"the {_WHAT[entry['step']]} on the adjudicator's ACCEPT has waited {minutes} of the "
            f"{WAIT_MAX_S // 60} minutes after which it is refused, for a person{late}; check the "
            "adjudicator's, reader's and seats' credentials: the broker's check could not be made: "
            f"{str(entry.get('why') or 'no reason recorded')[:160]}"]


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _recent(entry: dict, now: float) -> bool:
    """Whether ``entry``'s last failure is within the bound: an older one starts afresh."""
    return _number(entry.get("last")) and now - float(entry["last"]) <= WAIT_MAX_S
