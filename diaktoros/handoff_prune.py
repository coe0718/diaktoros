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

A PR can hold both a set-aside entry and a newer handoff until the next sweep: ``merged`` reads
the two as one, the move of a newer entry joins the set-aside one, and a move removes its source
only once its destination was written, and none is made while either file is unreadable (Vex
F2-F5 on #2881).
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


def merged(*entries) -> dict[str, float]:
    """One PR's heads across ``entries`` (its record entry, its set-aside one), as
    ``review_kick._requested_at`` reads each: the newest ``HANDOFF_HEADS_KEPT``, oldest first."""
    heads: dict[str, float] = {}
    for entry in entries:
        for head, at in review_kick._requested_at(entry).items():
            heads[head] = max(at, heads.get(head, at))
    kept = sorted(heads.items(), key=lambda item: item[1])[-review_kick.HANDOFF_HEADS_KEPT:]
    return dict(kept)


def _published(st, path, data) -> bool:
    """Write ``data`` to ``path``, or log and say no: a move keeps its source when its
    destination was not written (Vex F4 on #2881; ``kv_set`` swallows a failed write)."""
    try:
        st.kv_set_strict(path, data)
    except Exception as exc:
        from .util import log
        log(f"review handoff not moved: state write failed ({path.name}): {exc}")
        return False
    return True


def _records(st) -> tuple[dict, dict] | None:
    """The handoff record and the set-aside one, for a locked move; ``{}`` for a file that is
    absent. None when either exists but cannot be read as an object: writing it back from an
    empty one would lose every other PR's entry (Vex F5 on #2881)."""
    read = []
    for path in (st.dir / review_kick.HANDOFFS, st.dir / CLOSED):
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        read.append(data)
    return read[0], read[1]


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
    ``seen`` (#2664): a handoff written since the candidates were taken keeps it. It joins a
    set-aside entry the PR already has. With ``forget``, a set-aside entry still holding ``seen``
    goes for good. Whether it moved."""
    path, aside_path = st.dir / review_kick.HANDOFFS, st.dir / CLOSED
    with st.locked():
        records = _records(st)
        if records is None:
            return False
        record, aside = records
        source = aside if forget else record
        if key not in source or source[key] != seen or (forget and key in record):
            return False
        if not forget:
            if not _published(st, aside_path, {**aside, key: merged(aside.get(key), seen)}):
                return False
            st.kv_set(path, {k: v for k, v in record.items() if k != key})
        else:
            st.kv_set(aside_path, {k: v for k, v in aside.items() if k != key})
    return True


def _restore(st, key: str) -> None:
    """Under the state lock, put a set-aside entry back in the record (#2664), merged with any
    handoff written for the PR since, newest ``HANDOFF_HEADS_KEPT`` heads kept. It stays set
    aside when either file cannot be read or the record cannot be written."""
    path, aside_path = st.dir / review_kick.HANDOFFS, st.dir / CLOSED
    with st.locked():
        records = _records(st)
        if records is None or key not in records[1]:
            return
        record, aside = records
        if _published(st, path, {**record, key: merged(aside[key], record.get(key))}):
            st.kv_set(aside_path, {k: v for k, v in aside.items() if k != key})
