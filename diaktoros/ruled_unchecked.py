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
"""
from __future__ import annotations

import time

from . import broker, config
from .run_supervisor import CI_WAIT_MAX_S

WAIT_MAX_S = CI_WAIT_MAX_S
FILE = "ruled-unchecked.json"
KEEP = 200     # entries kept: a closed PR's wait is never cleared by a later sweep
_WHAT = {"approve": "approval", "dismiss": "dismissal"}


def _store(loop: dict):
    from .state import LoopState
    st = LoopState(loop)
    return st, st.dir / FILE


def _waits(st, path) -> dict:
    data = st.kv_get(path, {})
    return data if isinstance(data, dict) else {}


def adjudicator_or_wait(loop: dict, *, number: int, head: str, branch: str, run: str, step: str,
              log) -> str | None:
    """``broker.authorize_adjudicator`` for ``step`` of acting on ruling ``run`` at ``head``: the
    login, once the check passes; None while a check it could not make waits (logged, and
    remembered for ``waiting_lines``); ``BrokerDenied`` for a refusal, and for that wait past
    ``WAIT_MAX_S``, naming the reason and how long it lasted."""
    try:
        login = broker.authorize_adjudicator(loop, repo=loop["repo"], number=number, head=head,
                                             branch=branch)
    except broker.BrokerUnchecked as exc:
        since = _note(loop, number, {"head": head, "ruling": run, "step": step}, str(exc))
        if time.time() - since < WAIT_MAX_S:
            log(f"#{number} @ {head[:7]}: the {_WHAT[step]} on the ACCEPT waits: {exc}")
            return None
        _clear(loop, number)
        raise broker.BrokerDenied(
            f"the broker's check could not be made for {WAIT_MAX_S // 60} minutes "
            f"or more: {exc}") from exc
    except broker.BrokerDenied:
        _clear(loop, number)
        raise
    _clear(loop, number)
    return login


def _note(loop: dict, number: int, key: dict, why: str) -> float:
    """Record one more failure of the check for ``key``; when this run of failures began. Only
    this PR's own entry starts afresh after a gap: another PR's, however old, keeps its cause
    (#2769 F5), and only the ``KEEP`` most recently tried are kept."""
    st, path = _store(loop)
    now = time.time()
    with st.locked():
        data = {pr: entry for pr, entry in _waits(st, path).items() if isinstance(entry, dict)}
        entry = data.get(str(number))
        same = (isinstance(entry, dict) and _recent(entry, now)
                and all(entry.get(k) == v for k, v in key.items()))
        since = float(entry["since"]) if same and _number(entry.get("since")) else now
        data[str(number)] = {**key, "since": since, "last": now, "why": why[:200]}
        newest = sorted(data, key=lambda pr: data[pr]["last"] if _number(data[pr].get("last")) else 0)
        st.kv_set(path, {pr: data[pr] for pr in newest[-KEEP:]})
    return since


def _clear(loop: dict, number: int) -> None:
    """The check passed or was refused for this PR: no wait of its stands."""
    st, path = _store(loop)
    if str(number) not in _waits(st, path):
        return
    with st.locked():
        data = _waits(st, path)
        if data.pop(str(number), None) is not None:
            st.kv_set(path, data)


def waiting_lines(loop: dict, number: int, head: str, ruling: str | None,
                  record: dict | None = None) -> list[str]:
    """Why a step of acting on ``ruling`` at ``head`` still waits on a broker check it could not
    make, for the merge check: one line, or none. ``record`` is that ruling's row of acting on it
    (``views.ruled_approvals``): a wait counts only for a step still ``pending`` there, with
    ``adjudicator_approves`` on, so a step since denied, posted or switched off shows none
    (#2769 F2). A wait whose sweeps stopped stays shown, with when it was last tried (F1's note):
    the hour's bound only counts while sweeps run, and the cause must not vanish with them."""
    st, path = _store(loop)
    entry = _waits(st, path).get(str(number))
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
