"""A maintainer's comment on a loop PR re-arms the fix turn that ended at its head unpushed (#2025).

#680 asked that a maintainer's PR comment re-queue a turn "waiting on a fixer answer". The reading
decided on #2025 is this one alone: the head's newest verdict requests changes and the fix turn
there ended without pushing (failed, or cancelled by policy or an operator). The comment re-arms
that turn exactly as ``hermes dk unstick`` would (``unstick.decide`` is the one rule: a hold, a
spent cap, a ruling, a review-only author, fixer pushes off or a live turn each leave it alone),
through ``retry_action.perform`` pinned to that run, so ``retry``'s refusals stay the ones made.
The re-armed turn reads the comment as data with the PR's other maintainer comments (#666).

Every delivery path counts (the maintainer's decision after the REJECT on #2738): the watchdog
sweep reads the comments of each open PR whose fix turn ended at its head, however long ago, so
a loop with ``comment_webhook`` off, a lost delivery and a failed PR read all reach it; with the
webhook on, ``fix_reply.on_comment`` hands a PR comment here at once. A delivery is a nudge,
never the truth: only the PR number is taken from it, and everything is read again as the sweep
reads it. The sweep's work is bounded by the open PRs, not by age: candidates come from its own
open-PR listing, a PR is read only when GitHub shows it updated since the turn ended and since
its last read (``READS``), and at most ``LIMIT`` a sweep, the least recently tried first, so a
PR whose reads keep failing never starves another (#2940 review F1, F2).

GitHub's times are whole seconds and the ledger's are not: a comment stamped in the second the
turn ended counts as after it (``_since``), so a comment that really came later is never lost;
the cost is at most one extra re-arm for a comment from that same second (review F3).

Each comment acts at most once. ``CLAIMS`` records it under the loop's state lock before
anything is re-armed (an ``intent``), and as ``committed`` once the re-arm is in the ledger. A
record that exists but cannot be read stops every re-arm (``ClaimsUnreadable``), never read as
empty. One attempt at a time holds ``LOCK`` from its claim to its record, and intents are settled
only under it, so an intent seen there was left by an attempt that is gone (an exception or a
crash; the lock dies with its process), never by one still running (review F4). It is settled
against the ledger: committed when the pinned run changed after the intent, dropped (so the
comment may act again) only when it did not.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import sqlite3
import time

from . import config, fix_reply, gate, gh, unstick, util
from .run_supervisor import REARMABLE, views
from .util import epoch, log, silence

CLAIMS = "pr-replies.json"   # {"<comment id>": {"pr", "run", "state": "intent"|"committed", "at"}}
READS = "pr-reply-reads.json"  # {"<run id>": {"tried": epoch, "seen": "<PR updated_at>"}}
LOCK = util.register_lock("pr-replies.lock")  # held by the one attempt claiming and re-arming (and by settling)
LIMIT = 10                   # comment reads a sweep makes, the least recently tried PRs first


class ClaimsUnreadable(Exception):
    """``CLAIMS`` exists but is not a readable record: no comment is acted on."""


def sweep(loop: dict, st, prs: list, lines: list[str]) -> None:
    """Settle old intents, then re-arm each open PR's ended fix turn a maintainer has commented
    on since. ``prs`` is the sweep's open PR listing (its heads and update times)."""
    listed = {p["number"]: p for p in prs
              if isinstance(p, dict) and type(p.get("number")) is int}
    try:
        with _attempt(st) as mine:
            if mine:                    # else an attempt is running; the next sweep settles
                settle(st)
        rows = candidates(loop, list(listed))
    except ClaimsUnreadable as exc:
        lines.append(f"⚠️ {loop['id']}: maintainers' PR comments not acted on — {exc}")
        return
    except (sqlite3.Error, OSError) as exc:
        log(f"maintainers' PR comments not checked: {type(exc).__name__}: {exc}")
        return
    reads = known = _reads(st)
    due = []
    for row in rows:
        pr = listed[row["pr"]]
        updated = epoch(pr.get("updated_at"))
        # Moved on, nothing written on it since the turn ended, or nothing since this turn's
        # last read: no comment to read. An unreadable update time is unknown, never "nothing
        # since" (#2304): its comments are read.
        if gate.head_of(pr) != row["head"] or 0 < updated < _since(row["updated"]):
            continue
        if updated > 0 and (reads.get(row["id"]) or {}).get("seen") == pr.get("updated_at"):
            continue
        due.append((row, pr))
    # The least recently tried first, so PRs whose reads keep failing never starve the rest.
    due.sort(key=lambda d: _tried(reads.get(d[0]["id"])))
    due = due[:LIMIT]
    now = time.time()
    reads = {row["id"]: reads[row["id"]] for row in rows if isinstance(reads.get(row["id"]), dict)}
    for row, _pr in due:
        reads[row["id"]] = {**reads.get(row["id"], {}), "tried": now}
    if reads != known:
        _save_reads(st, reads)
    for row, pr in due:
        started = time.time()
        try:
            outcome = wake(loop, st, pr, row)
        except ClaimsUnreadable as exc:
            lines.append(f"⚠️ {loop['id']}: maintainers' PR comments not acted on — {exc}")
            return
        except Exception as exc:        # the next sweep reads it again
            log(f"#{row['pr']}: maintainer's PR comment not acted on: "
                f"{type(exc).__name__}: {exc}")
            continue
        if outcome in ("waiting", "claimed") and 0 < epoch(pr.get("updated_at")) <= started - 2:
            # Read, and nothing new to act on: a comment from now on changes the PR's update
            # time (whole seconds: a read in the second it was updated is not trusted).
            reads[row["id"]] = {**reads[row["id"]], "seen": pr.get("updated_at")}
            _save_reads(st, reads)
        if outcome == "rearmed":
            lines.append(f"#{row['pr']} @ {row['head'][:7]}: a maintainer commented; the fix "
                         "turn that ended unpushed is re-armed")


def on_comment(loop: dict, number: int, login: str) -> None:
    """The webhook's path (``comment_webhook``) for a maintainer's comment on PR ``number``: the
    sweep's decision for that PR, read again now. Always ends in a silence."""
    from . import state as state_mod
    pr = gh.pr(loop, number)
    if not isinstance(pr, dict) or pr.get("number") != number:
        silence(f"#{number}: a comment on a PR that could not be read; the watchdog sweep "
                "reads it again")
    try:
        rows = [row for row in candidates(loop, [number]) if row["head"] == gate.head_of(pr)]
    except (sqlite3.Error, OSError) as exc:
        silence(f"#{number}: run ledger unreadable ({type(exc).__name__}); the sweep reads it")
    if not rows:
        silence(f"#{number}: a comment on a PR with no fix turn ended unpushed at its head; the "
                "seats read it in their next turn (#666)")
    try:
        outcome = wake(loop, state_mod.state_for(loop), pr, rows[0])
    except Exception as exc:                        # ClaimsUnreadable too: nothing acted on
        silence(f"#{number}: comment seen, nothing re-armed: {type(exc).__name__}: {exc}")
    if outcome != "rearmed":
        silence(f"#{number}: a comment on a PR; no fix turn re-armed ({outcome})")
    silence(f"#{number}: {login} commented; the fix turn at {gate.head_of(pr)[:7]} is re-armed",
            "accepted")


def candidates(loop: dict, numbers: list[int]) -> list:
    """For each of the PRs ``numbers`` (the open ones), the newest fix turn (the verdict's own,
    key ``""``) at each head, when that turn ended re-armable, however long ago. Per head: a
    superseded turn at an old head, cancelled after the current head's turn ended, never hides
    it (#2940 review F5); the callers keep the row at the PR's current head. Raises on a ledger that is there
    but unreadable; none when there is no ledger."""
    if not numbers:
        return []
    con = views.read_only_connect(config.host_path("ledger"))
    if con is None:
        return []
    marks = ", ".join("?" * len(REARMABLE))
    try:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute(
            f"SELECT r.pr, r.head, r.id, r.state, r.updated FROM runs r WHERE r.repo=? "
            f"AND r.seat='fixer' AND COALESCE(r.turn_key, '')='' AND r.state IN ({marks}) "
            f"AND r.pr IN (SELECT value FROM json_each(?)) AND NOT EXISTS (SELECT 1 FROM runs n "
            f"WHERE n.repo=r.repo AND n.pr=r.pr AND n.head=r.head AND n.seat='fixer' "
            f"AND COALESCE(n.turn_key, '')='' AND n.updated>r.updated) "
            f"ORDER BY r.updated DESC",
            (loop["repo"], *REARMABLE, json.dumps([int(n) for n in numbers])))]
    finally:
        con.close()


def wake(loop: dict, st, pr: dict, row: dict) -> str:
    """For one PR and its ended fix turn ``row``: ``rearmed``, ``waiting`` (no maintainer comment
    since the turn ended), ``unreadable``, ``claimed`` (that comment already acted), ``not owed``
    (``unstick`` would not re-arm it), ``refused`` (``retry`` refused it), ``busy`` (another
    attempt holds ``LOCK``, or an intent waits to be settled), ``taken`` (claimed meanwhile) or
    ``unwritten`` (the claim could not be recorded). Only ``waiting`` and ``claimed`` mark the
    PR's update as read; every other outcome is read again by the next sweep."""
    number = row["pr"]
    comments, error = gh.issue_comments_read(loop, number)
    if comments is None:
        log(f"#{number}: comments unreadable, PR comment check waits: {error}")
        return "unreadable"
    reply = fix_reply.newest_reply(loop, comments, _since(row["updated"]))
    if reply is None:
        return "waiting"
    claim = _claims(st).get(str(reply["id"]))
    if claim is not None:
        # Committed: that comment already acted. An intent: an attempt holds it, or left it to
        # be settled under ``LOCK``; either way it is not yet known to be spent.
        return "busy" if isinstance(claim, dict) and claim.get("state") == "intent" else "claimed"
    owed = unstick.decide(loop, number, pr)
    if owed.get("step") != unstick.REFIX:
        why = "; ".join(owed.get("lines") or []) or str(owed.get("step") or "")
        log(f"#{number}: maintainer comment {reply['id']}: no fix turn re-armed — {why}")
        return "not owed"
    return _rearm(loop, st, pr, owed, reply)


def _rearm(loop: dict, st, pr: dict, owed: dict, reply: dict) -> str:
    """Claim ``reply`` (an intent), re-arm ``owed``'s pinned run, and record how it ended, all
    under ``LOCK``: an intent an earlier attempt left is settled first, and no other attempt
    settles this one's while it runs."""
    from . import retry_action
    number, cid = pr["number"], str(reply["id"])
    with _attempt(st) as mine:
        if not mine:
            log(f"#{number}: maintainer comment {cid}: another attempt is re-arming; "
                "the next sweep reads it again")
            return "busy"
        settle(st)
        claimed = _claim(st, cid, number, owed["run_id"])
        if claimed != "claimed":
            return claimed              # "taken" (already claimed) or "unwritten"
        try:
            result = retry_action.perform(loop, number, "fixer", confirm_head=owed["head"],
                                          read_pr=lambda: pr, run_id=owed["run_id"])
        except Exception:
            settle(st, only=cid)        # committed if the re-arm landed, else dropped
            raise
        if not result["rearmed"]:
            _drop(st, cid)              # nothing re-armed: the comment is not spent
            why = result["message"] or "; ".join(str(e.get("reason") or "")
                                                 for e in result["refused"]) or "nothing to re-arm"
            log(f"#{number}: maintainer comment {cid}: retry refused the fix turn — {why}")
            return "refused"
        _set(st, cid, "committed")
    login = str((reply.get("user") or {}).get("login") or "a maintainer")
    log(f"#{number} @ {owed['head'][:7]}: {login} commented; fix run {owed['run_id'][:12]} "
        "re-armed")
    return "rearmed"


def _since(ended: float) -> float:
    """The time a comment must be newer than to count as after a turn that ended at ``ended``.
    GitHub stamps comments and updates in whole seconds: one stamped in the second the turn ended
    may have come after it, so it counts (review F3)."""
    return math.floor(ended) - 0.5


@contextlib.contextmanager
def _attempt(st):
    """``LOCK``, without waiting: yields True when this attempt holds it, False when another
    does. Closing the descriptor (or the process ending) releases it. Taken before the state
    lock, never inside it."""
    st.dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(st.dir / LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _reads(st) -> dict:
    """``READS``: when each candidate turn's PR was last tried and read. Only an economy: an
    unreadable one is empty (every candidate is due, still at most ``LIMIT`` a sweep)."""
    found = st.kv_get(st.dir / READS, {})
    return found if isinstance(found, dict) else {}


def _tried(entry) -> float:
    try:
        return float(entry.get("tried") or 0) if isinstance(entry, dict) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _save_reads(st, reads: dict) -> None:
    with st.locked():
        st.kv_set(st.dir / READS, reads)


def _claims(st) -> dict:
    """``CLAIMS``, ``{}`` when there is none; ``ClaimsUnreadable`` when it is there but is not a
    record (never read as empty, which would make every comment actionable again). A link whose
    target is gone is there: unreadable, never "none" (#2940 review F7)."""
    path = st.dir / CLAIMS
    try:
        if not os.path.lexists(path):
            return {}
        found = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ClaimsUnreadable(f"{CLAIMS} is unreadable ({type(exc).__name__})") from None
    if not isinstance(found, dict):
        raise ClaimsUnreadable(f"{CLAIMS} is not a record")
    return found


def _claim(st, cid: str, number: int, run_id: str) -> str:
    """Record ``cid``'s intent: ``claimed``; ``taken`` when it is already claimed; ``unwritten``
    when the record could not be written. Nothing is re-armed unless ``claimed``, and an
    unwritten claim is not a spent comment: the sweep reads it again (#2940 review F6)."""
    with st.locked():
        claims = _claims(st)
        if cid in claims:
            return "taken"
        claims[cid] = {"pr": number, "run": run_id, "state": "intent", "at": time.time()}
        try:
            st.kv_set_strict(st.dir / CLAIMS, claims)
        except Exception as exc:
            log(f"state write failed ({CLAIMS}): {exc}")
            return "unwritten"
    return "claimed"


def _set(st, cid: str, state: str) -> None:
    with st.locked():
        claims = _claims(st)
        if isinstance(claims.get(cid), dict):
            claims[cid] = {**claims[cid], "state": state}
            st.kv_set_strict(st.dir / CLAIMS, claims)


def _drop(st, cid: str) -> None:
    with st.locked():
        claims = _claims(st)
        if cid in claims:
            st.kv_set_strict(st.dir / CLAIMS, {k: v for k, v in claims.items() if k != cid})


def settle(st, only: str | None = None) -> None:
    """Settle intents against the ledger (``only``: that one; else every one). Called only under
    ``LOCK``, so each was left by an attempt that is no longer running. Committed when the pinned
    run changed after the intent (a re-arm landed), dropped when it did not. One whose run cannot
    be read stays, for a later sweep."""
    pending = {cid: e for cid, e in _claims(st).items() if isinstance(e, dict)
               and e.get("state") == "intent" and only in (None, cid)}
    for cid, entry in pending.items():
        changed = _run_changed_since(str(entry.get("run") or ""), float(entry.get("at") or 0))
        if changed is True:
            _set(st, cid, "committed")
        elif changed is False:
            _drop(st, cid)


def _run_changed_since(run_id: str, at: float) -> bool | None:
    """Whether the run was written after ``at`` (a re-arm sets its ``updated``); None when the
    ledger or the row cannot be read."""
    try:
        con = views.read_only_connect(config.host_path("ledger"))
        if con is None:
            return None
        try:
            row = con.execute("SELECT updated FROM runs WHERE id=?", (run_id,)).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return None
    return None if row is None else float(row[0]) > at
