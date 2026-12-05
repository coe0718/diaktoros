"""The watchdog's prune of the review handoff record (#1946): a closed PR's entry is set aside.

``review_kick`` records each head of a PR whose review delivery the reviewer's gateway
acknowledged (``review-handoffs.json``), and ``explain`` reads it as the pending request for an
App reviewer (#1213). Each sweep passes the open PRs it listed. A PR missing from that listing is
only a candidate: the listing is older than the prune (Vex F1 on #2654). At most
``PRUNE_CONFIRMS_PER_SWEEP`` candidates are read per sweep, in PR-number order from where the last
sweep stopped (#2663), and one a fresh read says is closed is set aside right after its own read
(#2664), under the state lock and only if its entry is unchanged since the candidates were taken.

Set aside, not deleted (#2664): the entry moves to ``review-handoffs-closed.json``. A PR reopened
after its read is open again, so its entry comes back: ``app_handoff_delivered`` still answers
from the set-aside copy, and the next sweep restores it once the PR is listed open or a read says
it is open. A set-aside entry a later read confirms closed a second time is forgotten. A failed
or malformed read confirms nothing either way.
"""
from __future__ import annotations

import json

from . import config, review_kick

PRUNE_CONFIRMS_PER_SWEEP = 20
PRUNE_CURSOR = "review-handoffs-prune.json"   # {"after": the last PR number a prune read}
CLOSED = "review-handoffs-closed.json"        # {"<pr>": the entry, set aside as closed once}


def set_aside(loop: dict) -> dict:
    """The entries set aside as closed once (``CLOSED``); ``{}`` when unreadable."""
    try:
        record = json.loads((config.state_dir(loop) / CLOSED).read_text())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _pr_key(key: object) -> int | None:
    """The PR number a handoff record key names, or None for a key that names none (#2663)."""
    try:
        return int(key)
    except (TypeError, ValueError):
        return None


def _candidates(st, keys, keep: set[str]) -> list[str]:
    """Up to ``PRUNE_CONFIRMS_PER_SWEEP`` keys missing from the listing, to read this sweep
    (#2663). A key that names no PR costs no read and is skipped. The rest are taken in PR-number
    order starting after the last one the previous prune read (``PRUNE_CURSOR``) and wrapping
    round, so entries whose reads keep failing cannot starve the ones after them: every candidate
    is read within ``ceil(candidates / PRUNE_CONFIRMS_PER_SWEEP)`` sweeps. The cursor is best
    effort: a missing or unreadable one starts from the lowest number."""
    numbered = sorted({(n, k) for k in keys if k not in keep
                       for n in [_pr_key(k)] if n is not None})
    cursor = st.kv_get(st.dir / PRUNE_CURSOR, {})
    after = cursor.get("after") if isinstance(cursor, dict) else None
    if not isinstance(after, int) or isinstance(after, bool):
        after = None
    if after is not None:
        numbered = [nk for nk in numbered if nk[0] > after] + \
                   [nk for nk in numbered if nk[0] <= after]
    taken = numbered[:PRUNE_CONFIRMS_PER_SWEEP]
    if taken:
        st.kv_set(st.dir / PRUNE_CURSOR, {"after": taken[-1][0]})
    return [k for _, k in taken]


def _live_state(loop: dict, key: str) -> str | None:
    """What a fresh read of PR ``key`` says: ``"closed"`` (merged or not; #1946, Vex F1 on #2654)
    or ``"open"``. A failed or malformed read, or another PR's answer, is None: unknown confirms
    nothing. A key that names no PR (``_pr_key``) is never read."""
    from . import gh
    wanted = _pr_key(key)
    if wanted is None:
        return None
    live = gh.pr(loop, wanted)
    if not isinstance(live, dict) or live.get("number") != wanted:
        return None
    return live.get("state") if live.get("state") in ("closed", "open") else None


def prune(loop: dict, st, open_numbers) -> list[str]:
    """Set aside the handoff entry of every PR confirmed closed, as ``conflict_person.prune``
    does with the open PR numbers the watchdog's sweep already listed; returns those set aside.
    Entries set aside earlier come back when their PR is listed or read open, and go for good
    on a second closed read."""
    from . import state as state_mod
    keep = {str(n) for n in open_numbers}
    for key in keep & set(state_mod.read_record(st, CLOSED)):
        _restore(st, key)
    current = state_mod.read_record(st, review_kick.HANDOFFS)
    aside = state_mod.read_record(st, CLOSED)
    dropped = []
    for key in _candidates(st, set(current) | set(aside), keep):
        live = _live_state(loop, key)
        if live == "open" and key in aside:
            _restore(st, key)
        elif live == "closed" and key in current:
            if _move_unchanged(st, key, current[key]):
                dropped.append(key)
        elif live == "closed":
            _move_unchanged(st, key, aside[key], forget=True)
    return dropped


def _move_unchanged(st, key: str, seen, forget: bool = False) -> bool:
    """Under the state lock, move entry ``key`` from the record to ``CLOSED`` if it still holds
    ``seen`` (#2664): a handoff written since the candidates were taken keeps it. With
    ``forget``, a set-aside entry still holding ``seen`` goes for good. Whether it moved."""
    path, aside_path = st.dir / review_kick.HANDOFFS, st.dir / CLOSED
    with st.locked():
        record, aside = st.kv_get(path, {}), st.kv_get(aside_path, {})
        record = record if isinstance(record, dict) else {}
        aside = aside if isinstance(aside, dict) else {}
        source = aside if forget else record
        if key not in source or source[key] != seen or (forget and key in record):
            return False
        if not forget:
            st.kv_set(aside_path, {**aside, key: seen})
            st.kv_set(path, {k: v for k, v in record.items() if k != key})
        else:
            st.kv_set(aside_path, {k: v for k, v in aside.items() if k != key})
    return True


def _restore(st, key: str) -> None:
    """Under the state lock, put a set-aside entry back in the record (#2664), merged with any
    handoff written for the PR since, newest ``HANDOFF_HEADS_KEPT`` heads kept."""
    path, aside_path = st.dir / review_kick.HANDOFFS, st.dir / CLOSED
    with st.locked():
        record, aside = st.kv_get(path, {}), st.kv_get(aside_path, {})
        if not isinstance(record, dict) or not isinstance(aside, dict) or key not in aside:
            return
        heads = {**review_kick._requested_at(aside[key]),
                 **review_kick._requested_at(record.get(key))}
        kept = sorted(heads.items(), key=lambda item: item[1])[-review_kick.HANDOFF_HEADS_KEPT:]
        st.kv_set(path, {**record, key: dict(kept)})
        st.kv_set(aside_path, {k: v for k, v in aside.items() if k != key})
