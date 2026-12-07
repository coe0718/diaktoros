"""A maintainer's comment on a loop PR re-arms the fix turn that ended at its head unpushed (#2025).

#680 asked that a maintainer's PR comment re-queue a turn "waiting on a fixer answer". The reading
decided on #2025 is this one alone: the head's newest verdict requests changes and the fix turn
there ended without pushing (failed, or cancelled by policy or an operator). The comment re-arms
that turn exactly as ``hermes dk unstick`` would (``unstick.decide`` is the one rule: a hold, a
spent cap, a ruling, a review-only author, fixer pushes off or a live turn each leave it alone),
through ``retry_action.perform`` pinned to that run, so ``retry``'s refusals stay the ones made.
The re-armed turn reads the comment as data with the PR's other maintainer comments (#666).

Every delivery path counts (the maintainer's decision after the REJECT on #2738): the watchdog
sweep reads the comments of each open PR whose fix turn ended at its head, so a loop with
``comment_webhook`` off, a lost delivery and a failed PR read all reach it; with the webhook on,
``fix_reply.on_comment`` hands a PR comment here at once. A delivery is a nudge, never the truth:
only the PR number is taken from it, and everything is read again as the sweep reads it.

Each comment acts at most once. ``CLAIMS`` records it under the loop's state lock before
anything is re-armed (an ``intent``), and as ``committed`` once the re-arm is in the ledger. A
record that exists but cannot be read stops every re-arm (``ClaimsUnreadable``), never read as
empty. An intent left by a failure or a crash is settled against the ledger: committed when the
pinned run changed after the intent, dropped (so the comment may act again) only when it did not.
"""
from __future__ import annotations

import json
import sqlite3
import time

from . import config, fix_reply, gate, gh, unstick
from .run_supervisor import REARMABLE, views
from .util import epoch, log, silence

CLAIMS = "pr-replies.json"   # {"<comment id>": {"pr", "run", "state": "intent"|"committed", "at"}}
WINDOW_DAYS = 14             # a fix turn that ended longer ago is no longer woken by a comment
LIMIT = 10                   # candidate PRs a sweep reads comments for
SETTLE_S = 300               # an intent this old is settled against the ledger by the sweep


class ClaimsUnreadable(Exception):
    """``CLAIMS`` exists but is not a readable record: no comment is acted on."""


def sweep(loop: dict, st, prs: list, lines: list[str]) -> None:
    """Settle old intents, then re-arm each open PR's ended fix turn a maintainer has commented
    on since. ``prs`` is the sweep's open PR listing (its heads and update times)."""
    try:
        settle(st)
        rows = candidates(loop, time.time() - WINDOW_DAYS * 86400)
    except ClaimsUnreadable as exc:
        lines.append(f"⚠️ {loop['id']}: maintainers' PR comments not acted on — {exc}")
        return
    except (sqlite3.Error, OSError) as exc:
        log(f"maintainers' PR comments not checked: {type(exc).__name__}: {exc}")
        return
    listed = {p.get("number"): p for p in prs if isinstance(p, dict)}
    for row in rows:
        pr = listed.get(row["pr"])
        # Closed, moved on, or nothing written on it since the turn ended: no comment to read.
        # An unreadable update time is unknown, never "nothing since" (#2304): its comments
        # are read.
        if (pr is None or gate.head_of(pr) != row["head"]
                or 0 < epoch(pr.get("updated_at")) <= row["updated"]):
            continue
        try:
            outcome = wake(loop, st, pr, row)
        except ClaimsUnreadable as exc:
            lines.append(f"⚠️ {loop['id']}: maintainers' PR comments not acted on — {exc}")
            return
        except Exception as exc:        # the next sweep reads it again
            log(f"#{row['pr']}: maintainer's PR comment not acted on: "
                f"{type(exc).__name__}: {exc}")
            continue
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
        rows = [row for row in candidates(loop, time.time() - WINDOW_DAYS * 86400, number)
                if row["head"] == gate.head_of(pr)]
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


def candidates(loop: dict, since: float, number: int | None = None) -> list:
    """Each PR's newest fix turn (the verdict's own, key ``""``) that ended re-armable since
    ``since``, newest first, at most ``LIMIT``; ``number``: that PR's alone. Raises on a ledger
    that is there but unreadable; none when there is no ledger."""
    con = views.read_only_connect(config.host_path("ledger"))
    if con is None:
        return []
    marks = ", ".join("?" * len(REARMABLE))
    try:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute(
            f"SELECT r.pr, r.head, r.id, r.state, r.updated FROM runs r WHERE r.repo=? "
            f"AND r.seat='fixer' AND COALESCE(r.turn_key, '')='' AND r.state IN ({marks}) "
            f"AND r.updated>=? AND (? IS NULL OR r.pr=?) AND NOT EXISTS (SELECT 1 FROM runs n "
            f"WHERE n.repo=r.repo AND n.pr=r.pr AND n.seat='fixer' "
            f"AND COALESCE(n.turn_key, '')='' AND n.updated>r.updated) "
            f"ORDER BY r.updated DESC LIMIT ?",
            (loop["repo"], *REARMABLE, since, number, number, LIMIT))]
    finally:
        con.close()


def wake(loop: dict, st, pr: dict, row: dict) -> str:
    """For one PR and its ended fix turn ``row``: ``rearmed``, ``waiting`` (no maintainer comment
    since the turn ended), ``unreadable``, ``claimed`` (that comment already acted), ``not owed``
    (``unstick`` would not re-arm it) or ``refused`` (``retry`` refused it)."""
    number = row["pr"]
    comments, error = gh.issue_comments_read(loop, number)
    if comments is None:
        log(f"#{number}: comments unreadable, PR comment check waits: {error}")
        return "unreadable"
    reply = fix_reply.newest_reply(loop, comments, row["updated"])
    if reply is None:
        return "waiting"
    if str(reply["id"]) in _claims(st):
        return "claimed"
    owed = unstick.decide(loop, number, pr)
    if owed.get("step") != unstick.REFIX:
        why = "; ".join(owed.get("lines") or []) or str(owed.get("step") or "")
        log(f"#{number}: maintainer comment {reply['id']}: no fix turn re-armed — {why}")
        return "not owed"
    return _rearm(loop, st, pr, owed, reply)


def _rearm(loop: dict, st, pr: dict, owed: dict, reply: dict) -> str:
    """Claim ``reply`` (an intent), re-arm ``owed``'s pinned run, and record how it ended."""
    from . import retry_action
    number, cid = pr["number"], str(reply["id"])
    if not _claim(st, cid, number, owed["run_id"]):
        return "claimed"
    try:
        result = retry_action.perform(loop, number, "fixer", confirm_head=owed["head"],
                                      read_pr=lambda: pr, run_id=owed["run_id"])
    except Exception:
        settle(st, only=cid)            # committed if the re-arm landed, else dropped
        raise
    if not result["rearmed"]:
        _drop(st, cid)                  # nothing re-armed: the comment is not spent
        why = result["message"] or "; ".join(str(e.get("reason") or "")
                                             for e in result["refused"]) or "nothing to re-arm"
        log(f"#{number}: maintainer comment {cid}: retry refused the fix turn — {why}")
        return "refused"
    _set(st, cid, "committed")
    login = str((reply.get("user") or {}).get("login") or "a maintainer")
    log(f"#{number} @ {owed['head'][:7]}: {login} commented; fix run {owed['run_id'][:12]} "
        "re-armed")
    return "rearmed"


def _claims(st) -> dict:
    """``CLAIMS``, ``{}`` when there is none; ``ClaimsUnreadable`` when it is there but is not a
    record (never read as empty, which would make every comment actionable again)."""
    path = st.dir / CLAIMS
    try:
        if not path.exists():
            return {}
        found = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ClaimsUnreadable(f"{CLAIMS} is unreadable ({type(exc).__name__})") from None
    if not isinstance(found, dict):
        raise ClaimsUnreadable(f"{CLAIMS} is not a record")
    return found


def _claim(st, cid: str, number: int, run_id: str) -> bool:
    """Record ``cid``'s intent unless it is already claimed; False when it was, or when the
    record could not be written (nothing is then re-armed)."""
    with st.locked():
        claims = _claims(st)
        if cid in claims:
            return False
        claims[cid] = {"pr": number, "run": run_id, "state": "intent", "at": time.time()}
        try:
            st.kv_set_strict(st.dir / CLAIMS, claims)
        except Exception as exc:
            log(f"state write failed ({CLAIMS}): {exc}")
            return False
    return True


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
    """Settle intents against the ledger (``only``: that one, now; else each older than
    ``SETTLE_S``): committed when the pinned run changed after the intent (a re-arm landed),
    dropped when it did not. One whose run cannot be read stays, for a later sweep."""
    now = time.time()
    pending = {cid: e for cid, e in _claims(st).items() if isinstance(e, dict)
               and e.get("state") == "intent"
               and (cid == only if only is not None else now - float(e.get("at") or 0) >= SETTLE_S)}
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
