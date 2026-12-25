"""The ledger's read-only views (#1349, split from the core): the queue and run listings
(``pending_view``, ``runs_view``, ``read_only_view``, ``view_view``), the single reads the gates
and the watchdog make (``turn_state``, ``ruling_at``, ``dispute_at``), the open-PR listing that
tells history from work, and the operator's wording of a run (``describe_run``,
``hold_explanation``, ``next_step``). Every reader connects through ``read_only_connect``, so
none migrates or creates a WAL. The core's names are reached through the package
(``run_supervisor.X``), so a test patching ``run_supervisor.X`` still reaches this code; callers
use ``views.<name>``.
"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
import sqlite3
import time

from .. import config, run_supervisor, token_refused
from ..state import ledger
from . import claims
from ..util import epoch


def pending_view(db: str | Path, repo: str) -> list[dict] | None:
    """The loop's pending runs in claim order, read-only, each with ``why``. None: unreadable."""
    try:
        con = read_only_connect(db)
        if con is None:
            return None
        try:
            now = time.time()
            # A pending shadow (#218) is no part of the PR's queue.
            rows = con.execute("SELECT * FROM runs WHERE state='pending' AND repo=? AND "
                               + run_supervisor.NOT_SHADOW, (repo,)).fetchall()
            return [{**dict(r), 'why': claims.claim_why(r, now)} for r in claims.claim_order(rows, now)]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def dispute_at(db: str | Path, repo: str, pr: int, head: str) -> float | None:
    """When the fixer's latest dispute (#401) at this head was recorded, if its answers comment
    was posted (or may have been: ``uncertain``); None otherwise or when the ledger can't be read.
    Read-only: the watchdog's sweep (#894) decides from it, the dispute's own notice is apart."""
    row = _one(db, "SELECT MAX(created) FROM disputes WHERE repo=? AND pr=? AND head=? "
               "AND comment IN ('posted','uncertain')", (repo, pr, head))
    return float(row[0]) if row and row[0] is not None else None


def disputed(db: str | Path, repo: str, pr: int, head: str, verdict: dict | None) -> float | None:
    """When the fixer answered ``verdict`` with a dispute (#401): its dispute at this head, newer
    than the verdict; None otherwise. The sweep (#894) and ``explain`` both decide from this."""
    at = dispute_at(db, repo, pr, head)
    return at if at is not None and at > epoch((verdict or {}).get("submitted_at")) else None


def dispute_choices(loop_id: str, pr: int) -> str:
    """The operator's moves on a dispute no adjudicator rules on."""
    return (f"dismiss the review and `hermes dk review --loop {loop_id} --pr {pr}`, `hermes dk "
            f"escalate --loop {loop_id} --pr {pr}`, or merge on its evidence")


# How many rows ``runs_view`` lists without a ``head``; ``attention_view`` counts past it.
RUNS_CAP = 100


def runs_view(con, repo: str | None = None, pr: int | None = None, head: str | None = None,
              listing: dict | None = None, closed: bool = False) -> list[dict]:
    """With ``listing`` (a ``fresh_listing``), rows ``closed_history`` calls history are left
    out before the cap; with ``closed`` too, only those rows are listed, uncapped. The newest ``RUNS_CAP`` failed, waiting, uncertain, push-policy-cancelled and
    operator-cancelled runs, oldest first, plus every uncertain one past the cap (#1364: it holds
    its seat until reconciled); or with ``head`` all of that head's, uncapped: no other turn, at
    that head or another, pushes a current head's turn out of its reader's list (#2613 review,
    F10). Which rows count is ``attention_where``'s rule (a superseded failed or cancelled run is
    left out); ``attention_view`` is the uncapped list the cap cuts.
    Each row carries ``write``: why it may have written (never re-armed), or None — then ``retry``
    re-arms it (a push-policy-cancelled fixer run under the policy in force at that moment)."""
    where, args = attention_where(repo, pr, head)
    if listing is not None:
        # Closed-PR rows leave before the cap, so they never push an open PR's row out (#1364).
        where, args = f"{where} AND {'' if closed else 'NOT '}{CLOSED_SQL}", args + closed_args(listing)
    # The turn budget (#49) and the dependency prefetch line (#51) are read when the ledger has
    # them; a read-only view never migrates.
    columns = {c[1] for c in con.execute('PRAGMA table_info(runs)')}
    budget = 'r.budget' if 'budget' in columns else 'NULL AS budget'
    deps = 'r.deps' if 'deps' in columns else 'NULL AS deps'
    if head is None and not closed:
        # The newest under the cap, and every uncertain row whatever its age (#1364).
        where, args = (f"{where} AND (r.state='uncertain' OR r.id IN (SELECT r.id FROM runs r "
                       f"WHERE {where} ORDER BY r.created DESC,r.id DESC LIMIT {RUNS_CAP}))",
                       args + args)
    rows = [dict(row) for row in con.execute(
        "SELECT r.id,r.repo,r.pr,r.head,r.seat,r.turn_key,r.state,r.pid,r.error,r.created,"
        f"r.detail,r.retries,r.retry_at,r.outcome,{budget},{deps},n.state AS notice FROM runs r "
        "LEFT JOIN operator_notices n ON n.run_id=r.id WHERE " + where +
        " ORDER BY r.created,r.id", args)]
    for row in rows:
        row['write'] = run_supervisor.write_evidence(con, row['id'])
    return rows


def attention_where(repo: str | None = None, pr: int | None = None,
                    head: str | None = None) -> tuple[str, list]:
    """The one rule for which ledger rows need a person, shared by ``runs_view`` and
    ``attention_view``: an SQL condition on ``runs r`` and its arguments."""
    # A fixer run the push policy held (cancelled at claim, or held before its turn) is dead
    # for its head until an operator acts, so it is listed too (review on #97); a superseded
    # cancellation (head moved, PR closed) is not: a fixer's new head gets its own turn, and the
    # watchdog delivers a review whose head moved under it to the new head (``moved_review``).
    marks = ','.join('?' * len(run_supervisor.POLICY_CANCELLATIONS))
    held = [run_supervisor.FIXER_NOT_ADMITTED.split(":")[0] + "%", run_supervisor.FIXER_PUSH_REVOKED.split(":")[0] + "%",
            run_supervisor.ISSUE_FIX_OFF + ":%"]
    # An operator's cancel (#1148), and a stop for the shadow its turn owes (#2634), are listed
    # with the `retry` that re-arms them.
    where, args = ("(r.state IN ('failed','uncertain','waiting') OR "
                   f"(r.state='cancelled' AND r.error IN ({marks})) OR "
                   "(r.state='cancelled' AND (r.error LIKE ? OR r.error LIKE ?)) OR "
                   f"(r.state='failed' AND (r.error LIKE ? OR r.error LIKE ? OR r.error LIKE ?)))"), \
        list(run_supervisor.POLICY_CANCELLATIONS) + [run_supervisor.OPERATOR_CANCEL + "%",
                                                     run_supervisor.intake.SHADOW_OWED + "%"] + held
    # A shadow run (#218) is never one to act on: status, explain and the Desktop's stuck list
    # leave it out, and `explain` shows shadow reviews on their own line.
    where += " AND r.seat != 'shadow'"
    where += superseded_where(head is None)
    if repo is not None:
        where += ' AND r.repo=?'
        args.append(repo)
    if pr is not None:
        where += ' AND r.pr=?'
        args.append(pr)
    if head is not None:
        where += ' AND r.head=?'
        args.append(head)
    return where, args


def superseded_where(across_heads: bool) -> str:
    """``attention_where``'s supersession rule (#1364), as an SQL condition on ``runs r``.

    A failed or cancelled run is superseded once a newer run (created later) of the same repo,
    PR (or issue) and seat exists: that run is the one that moves it now. An uncertain run is
    never dropped, it holds its seat until reconciled; a waiting one is still due to start.

    A newer run at the same head always supersedes. With ``across_heads`` (a listing that is
    not scoped to one head), a newer run at another head does too, unless the old run's head is
    still the seat's current head in the ledger: the head of its most recently updated row,
    the same ``newest`` rule ``retry_action`` targets. A head that came back after a force-push
    re-arms its old row, which bumps ``updated``, so that row stays listed and ``retry`` can
    act on it. A head-scoped reader (``explain``'s current head) asks for one head it already
    knows is current, so only same-head runs supersede there (#2613 review, F10)."""
    newer = ("s.repo=r.repo AND s.pr=r.pr AND s.seat=r.seat AND "
             "(s.created>r.created OR (s.created=r.created AND s.id>r.id))")
    if not across_heads:
        return (" AND NOT (r.state IN ('failed','cancelled') AND EXISTS (SELECT 1 FROM runs s "
                f"WHERE {newer} AND s.head=r.head))")
    current = ("(SELECT c.head FROM runs c WHERE c.repo=r.repo AND c.pr=r.pr AND c.seat=r.seat "
               "ORDER BY c.updated DESC, c.id DESC LIMIT 1)")
    return (" AND NOT (r.state IN ('failed','cancelled') AND EXISTS (SELECT 1 FROM runs s "
            f"WHERE {newer} AND (s.head=r.head OR r.head IS NOT {current})))")


def attention_view(con, repo: str | None = None) -> list[dict]:
    """Every row ``runs_view`` lists, uncapped, as ``{id, repo, pr, seat, state, error}``,
    oldest first: the total the capped list is a part of (#1364)."""
    where, args = attention_where(repo)
    return [dict(row) for row in con.execute(
        "SELECT r.id,r.repo,r.pr,r.seat,r.state,r.error,r.created FROM runs r WHERE " + where +
        " ORDER BY r.created,r.id", args)]


# ``attention_counts``'s kinds, in the order the selftest line names them.
ATTENTION_KINDS = ('uncertain', 'failed', 'waiting', 'held by policy', 'cancelled')


def attention_counts(rows: list[dict]) -> dict[str, int]:
    """How many of ``rows`` are of each ``ATTENTION_KINDS`` kind, zero kinds left out. A run the
    push or issue-fix policy held (cancelled, or failed before launch: #2723) is ``held by policy``;
    any other listed cancelled run (an operator's cancel, a stop for an owed shadow) is ``cancelled``."""
    counts: dict[str, int] = {}
    for row in rows:
        kind = row['state']
        if kind in ('cancelled', 'failed') and run_supervisor.policy_cancelled(row.get('error')):
            kind = 'held by policy'
        counts[kind] = counts.get(kind, 0) + 1
    return {kind: counts[kind] for kind in ATTENTION_KINDS if kind in counts}


# The watchdog sweeps every 15 minutes; a listing older than that is not trusted alone to say a
# PR is closed (`retry` confirms with one PR read, #723).
WATCH_INTERVAL_S = 900


def open_listing(loop: dict) -> dict | None:
    """The watchdog's last COMPLETE open-PR listing for the loop: ``{'at', 'numbers', 'issues'}``,
    or None when no sweep has recorded one. ``issues`` is its check of the listed issue runs'
    issues (``{'at', 'closed': set}``, ``open_issues``, #2709), or None. Read from the
    loop's watch state, never GitHub."""
    try:
        from .. import state as state_mod
        watch = state_mod.state_for(loop).watch()
    except Exception:
        return None
    listing = _numbers(watch.get('open_prs'))
    if listing is not None:
        listing['issues'] = _issue_record(watch.get('open_issues'))
    return listing


def valid_time(value) -> bool:
    """Whether ``value`` is a recorded time: a finite number, not a bool."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _numbers(raw) -> dict | None:
    """A recorded listing, ``{'at': float, 'numbers': set}``, or None when it is malformed."""
    if (not isinstance(raw, dict) or isinstance(raw.get('at'), bool)
            or not isinstance(raw.get('at'), (int, float))
            or not isinstance(raw.get('numbers'), list)):
        return None
    return {'at': float(raw['at']),
            'numbers': {n for n in raw['numbers'] if isinstance(n, int) and not isinstance(n, bool)}}


def _issue_record(raw) -> dict | None:
    """The recorded issue check, ``{'at': float, 'closed': set}``, or None when any of it is
    malformed, its cursor too: a damaged record is unknown, never proof that an issue closed
    (review of #3307, F3)."""
    if (not isinstance(raw, dict) or not valid_time(raw.get('at'))
            or not isinstance(raw.get('closed'), list)
            or not all(type(n) is int and n > 0 for n in raw['closed'])
            or not all(type(raw.get(k)) is int and raw[k] >= 0 for k in ('next', 'until'))):
        return None
    return {'at': float(raw['at']), 'closed': set(raw['closed'])}


def fresh_listing(listing: dict | None, now: float | None = None) -> dict | None:
    """``listing`` when it is recent enough to say alone that a PR is closed (no older than
    ``WATCH_INTERVAL_S``, the bound ``retry_action.pr_open`` trusts it to), else None. A sweep
    that stopped running leaves a listing that says nothing about PRs opened or reopened since,
    so a stale one is unknown openness, never evidence that a PR is closed (#1364 review, F3)."""
    now = time.time() if now is None else now
    if listing is None or now - listing['at'] > WATCH_INTERVAL_S:
        return None
    issues = listing.get('issues')
    if issues is not None and now - issues['at'] > WATCH_INTERVAL_S:
        return {**listing, 'issues': None}       # stale issues: unknown, never closed (#2709)
    return listing


def closed_history(row: dict, listing: dict | None) -> bool:
    """Whether a listed run is history: its PR is absent from a fresh complete open listing
    (``fresh_listing``; the caller passes one). Failed, waiting and cancelled runs are judged
    (#1364): a closed or merged PR has nothing left for them to move. An uncertain run never
    is: it holds its seat until reconciled. Issue seats are keyed by issue number, so they are
    judged by the watchdog's check of their issues instead (#2709): only an issue its last
    sweep read closed, for a run no newer than that sweep, is closed; any other is unknown. No
    listing: False."""
    if listing is None or row.get('state') == 'uncertain' or row.get('created') is None:
        return False
    if row.get('seat') in run_supervisor.ISSUE_SEATS:
        issues = listing.get('issues')
        return (issues is not None and row.get('pr') is not None    # as SQL's NULL
                and row['pr'] in issues['closed'] and float(row['created']) <= issues['at'])
    # A run created after the listing was read is unknown, not closed: the PR (or issue) may
    # have been opened or reopened since that sweep (#1364 review, F3).
    return (row.get('pr') is not None and row['pr'] not in listing['numbers']   # as SQL's NULL
            and float(row['created']) <= listing['at'])


# ``closed_history`` as SQL on ``runs r``, for ``runs_view`` to apply before its cap; its
# arguments are ``closed_args(listing)``. The two must say the same thing.
CLOSED_SQL = ("(r.state!='uncertain' AND ("
              "(r.seat NOT IN (SELECT value FROM json_each(?)) AND "
              "r.pr NOT IN (SELECT value FROM json_each(?)) AND r.created<=?) OR "
              "(r.seat IN (SELECT value FROM json_each(?)) AND "
              "r.pr IN (SELECT value FROM json_each(?)) AND r.created<=?)))")


def closed_args(listing: dict) -> list:
    """``CLOSED_SQL``'s arguments for a fresh ``listing``. With no issue check, an issue seat's
    row is never closed: no issue was read closed."""
    seats = json.dumps(list(run_supervisor.ISSUE_SEATS))
    issues = listing.get('issues')
    return [seats, json.dumps(sorted(listing['numbers'])), listing['at'], seats,
            json.dumps(sorted(issues['closed']) if issues else []),
            issues['at'] if issues else 0.0]


def open_runs(con, loop: dict, pr: int | None = None) -> list[dict]:
    """``runs_view`` of ``loop``'s repo with closed-PR rows left out, before the cap when the
    watchdog's listing is fresh (``fresh_listing``): the Desktop's stuck list."""
    listing = fresh_listing(open_listing(loop))
    return split_history(runs_view(con, loop['repo'], pr, listing=listing), loop)[0]


def split_history(rows: list[dict], loop: dict) -> tuple[list[dict], list[dict], bool]:
    """(rows still to act on, rows on closed PRs, whether openness is unknown) for ``runs_view``
    rows: the one closed-PR rule ``status``, ``explain``, selftest's ``ledger:attention`` and the
    Desktop's stuck list apply. Openness is unknown when no sweep recorded a listing or the last
    one is stale (``fresh_listing``); then nothing is split off. Nothing is written: ``report``
    and ``stats`` still count the rows in their states."""
    listing = fresh_listing(open_listing(loop))
    history = [row for row in rows if closed_history(row, listing)]
    return [row for row in rows if row not in history], history, listing is None


def strict_ledger_present(path: Path) -> bool:
    """Whether a regular file is at ``path`` (True), or nothing is (False); anything else raises
    ``OSError`` (#3329 review F6).

    Only ``FileNotFoundError`` from ``os.lstat`` means absent. ``Path.is_file``, ``exists`` and
    ``os.path.lexists`` swallow every ``OSError`` (on Python 3.14 a ``PermissionError`` from an
    unsearchable parent too) and answer False, which would read an unreadable ledger as none.
    Here a permission or other lookup failure propagates, and a path that exists but is not a
    regular file -- a directory, a dangling symlink, a symlink to a non-file -- raises."""
    import stat
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    try:
        mode = os.stat(path).st_mode               # follows a symlink to its target
    except FileNotFoundError:
        raise OSError(f"the run ledger {path} is a dangling symlink") from None
    if not stat.S_ISREG(mode):
        raise OSError(f"the run ledger {path} exists but is not a readable file")
    return True


def read_only_connect(db: str | Path, *, strict: bool = False):
    """A connection that writes nothing — no migration, no WAL creation — or None when the ledger
    is absent. With no live WAL, ``immutable`` keeps even a read-only connection from creating
    -wal/-shm files; with one, those files already exist.

    The report readers go through here, ``runs_view``'s callers included; every read-only open
    is ``ledger.read_only``, so the policy has one home.

    By default anything that is not a regular file (a directory, a dangling symlink) answers
    None, as absent. A reader whose "no ledger" answer releases or evicts something passes
    ``strict``: then only a path where nothing exists is absent, and one that exists but is not
    a regular file raises ``OSError`` (#3329 review F1), and so does any lookup failure that is
    not "no such file" -- a parent directory that cannot be searched included (F6):
    ``strict_ledger_present``."""
    path = Path(db)
    if strict:
        if not strict_ledger_present(path):
            return None
    elif not path.is_file():
        return None
    try:
        con = ledger.read_only(path, immutable=not Path(f'{path}-wal').exists())
    except sqlite3.OperationalError:
        if strict:
            if strict_ledger_present(path):
                raise
        elif path.exists():
            raise
        return None                       # removed since the check: absent, as above
    con.row_factory = sqlite3.Row
    return con


def read_only_view(db: str | Path, repo: str, pr: int | None = None, head: str | None = None,
                   listing: dict | None = None, closed: bool = False) -> list[dict] | None:
    """``runs_view`` without writing anything — no schema migration, no WAL creation — for
    ``status``/``explain``. None when the ledger is absent or unreadable."""
    try:
        con = read_only_connect(db)
        if con is None:
            return None
        try:
            return runs_view(con, repo, pr, head, listing, closed)
        finally:
            con.close()
    except sqlite3.Error:
        return None


def rearm_note(db: str | Path, repo: str, pr: int, head: str, seat: str, loop_id: str) -> str:
    """The re-arm command for this head's newest ``seat`` turn when it failed on a claim-time
    read with no write (#2608: such a turn, ended by a spent rate limit, waits for no one), as
    ``next_step`` gives it; "" for any other turn, or an unreadable ledger. Newest: a head can
    hold several turns of a seat, one per turn key (a reconsidered review, #1334)."""
    # Read here, not through ``runs_view``, which lists only actionable runs: the newest turn
    # in any state (a re-armed one is pending), and its write evidence.
    try:
        con = read_only_connect(db)
        if con is None:
            return ''
        try:
            found = con.execute("SELECT id, repo, pr, head, seat, state, error FROM runs WHERE "
                                "repo=? AND pr=? AND head=? AND seat=? ORDER BY created DESC "
                                "LIMIT 1", (repo, pr, head, seat)).fetchone()
            row = dict(found) if found is not None else None
            if row is not None:
                row['write'] = run_supervisor.write_evidence(con, row['id'])
        finally:
            con.close()
    except sqlite3.Error:
        return ''
    if (row is None or row['state'] != 'failed' or row.get('write') is not None
            or run_supervisor.CLAIM_READ_FAILED not in str(row['error'] or '')):
        return ''
    return next_step(row, loop_id)


def turn_state(db: str | Path, repo: str, pr: int, head: str, seat: str) -> str | None:
    """The newest ledger state of ``seat``'s turn on this PR head, read-only (#98).

    None when the ledger is absent, unreadable or holds no such turn. The watchdog uses it to
    tell a ruling still in flight from a breach marker nobody is working on.
    """
    row = _one(db, NEWEST_TURN, (repo, pr, head, seat))
    return row[0] if row else None


def moved_on(db: str | Path, repo: str, pr: int, head: str, seat: str, since: float) -> bool:
    """Whether ``seat``'s newest turn at this PR head (the row ``turn_state`` reports) was cancelled
    because the head moved before it started (``run_supervisor.REVIEW_HEAD_MOVED``) at or after
    ``since`` (the listing's read): proof a listing read before it is stale (#2626). One older than
    the listing says nothing, since the head can return to that SHA. False with no such turn, or a
    ledger absent or unreadable."""
    row = _one(db, "SELECT state, turn_key, error, updated FROM runs WHERE repo=? AND pr=? AND "
               "head=? AND seat=? ORDER BY updated DESC, created DESC LIMIT 1", (repo, pr, head, seat))
    return (bool(row) and row[0] == "cancelled" and row[2] == run_supervisor.REVIEW_HEAD_MOVED
            and float(row[3] or 0) >= since)


# ``(state, turn_key, error)`` of a seat's newest row at a PR head by ``updated``.
NEWEST_TURN = ("SELECT state, turn_key, error FROM runs WHERE repo=? AND pr=? AND head=? AND "
               "seat=? ORDER BY updated DESC, created DESC LIMIT 1")


def red_ci_hold(db: str | Path, repo: str, pr: int, head: str) -> str:
    """The held line of this head's newest reviewer turn when failed required checks hold it
    (``run_supervisor.waiting_hold`` is ``ci_failed``: a review-only PR, or a fixer's whose CI
    fixes are done, #1110), else "": no such turn, another hold, or an unreadable ledger.
    ``explain`` and ``ready`` both ask it here, so they name the hold ``status`` shows (#1123).
    The newest row is ``turn_state``'s."""
    held = red_ci_held_row(db, repo, pr, head)
    return held['error'] if held else ''


def red_ci_held_row(db: str | Path, repo: str, pr: int, head: str) -> dict | None:
    """``{"error": held line, "created": queued epoch}`` of the turn ``red_ci_hold`` names, or
    None. ``explain`` needs ``created`` too: past ``run_supervisor.CI_WAIT_MAX_S``
    (``turns.ci_wait_expired``) only a red hold remains, so a cancelled, missing or running
    check that follows it no longer holds the review (#1123 review F3)."""
    row = _one(db, NEWEST_TURN.replace("state, turn_key, error", "state, error, created"),
               (repo, pr, head, 'reviewer'))
    if row and row[0] == 'waiting' and run_supervisor.waiting_hold(row[1]) == 'ci_failed':
        return {'error': str(row[1]), 'created': float(row[2] or 0)}
    return None


def newest_turn(con, repo: str, pr: int, head: str, seat: str):
    """``(state, turn_key, error)`` of ``seat``'s newest row at this PR head by ``updated``, or None:
    the row ``turn_state`` reports. ``explain`` reads its key too, to name which of several turns at
    one head it shows (a shadow-fix, CI-fix or conflict row beside the verdict turn, #1615)."""
    return con.execute(NEWEST_TURN, (repo, pr, head, seat)).fetchone()


def _one(db: str | Path, sql: str, args: tuple):
    """The first row of one read-only query, or None: no row, or a ledger absent or unreadable."""
    try:
        con = read_only_connect(db)
        if con is None:
            return None
        try:
            return con.execute(sql, args).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None


def moved_review(db: str | Path, repo: str, pr: int, head: str) -> str | None:
    """The head of this PR's newest reviewer turn when that turn was cancelled because the PR's
    head moved before it started (``run_supervisor.REVIEW_HEAD_MOVED``), and it is not ``head``:
    a review was asked for and never ran. None otherwise, or when the ledger cannot be read. A
    turn at ``head`` itself is newer and answers instead (#2468). Newest by creation: a waiting
    turn is retired after a newer one was queued or ran, so its update time can be the latest."""
    row = _one(db, "SELECT head, state, error FROM runs WHERE repo=? AND pr=? AND seat='reviewer' "
               "ORDER BY created DESC, updated DESC LIMIT 1", (repo, pr))
    if row and row[0] != head and row[1] == "cancelled" and row[2] == run_supervisor.REVIEW_HEAD_MOVED:
        return row[0]
    return None


# A turn's own words in the merge check (#753): one clause, bounded under GitHub's 140-character
# status description with the reason it follows (``merge_check.description`` cuts the middle).
TURN_NOTE_MAX = 90
RESUMES = " — resumes "     # how a held line with a reset time ends (``pacing.hold_line``)


def _held_clause(held: str) -> str:
    """A held line's words within ``TURN_NOTE_MAX``, its "— resumes …" end kept whole (#2325): a
    long reason ("provider unavailable (…)") is cut, never when the turn resumes."""
    from .. import gh
    reason, sep, resumes = held.rpartition(RESUMES)
    end = f"{sep}{resumes}"
    if not sep or len(end) > TURN_NOTE_MAX // 2:
        return gh.one_line(held, TURN_NOTE_MAX)
    return gh.one_line(reason, TURN_NOTE_MAX - len(end)) + end


def turn_note(db: str | Path, repo: str, pr: int, head: str, seat: str, held=lambda: None) -> str:
    """The newest ``seat`` turn at this PR head as one clause for the merge check and ``ready``
    (#753): queued (or held by a maintainer: ``held()`` gives the ``pr_hold`` hold, read only for
    a queued turn), running, held (its host-written ``held:`` line, which says when a pacing hold
    resumes), waiting to retry (and why), failed, cancelled or uncertain. "" when there is none,
    it succeeded, or the ledger can't be read: the note never changes what the check decides.

    Newest by ``created``: the attempt that is current. ``turn_state`` orders by ``updated``
    because it asks what last happened at the head; here an older row retired after a newer one
    was queued would speak for the wrong turn (#2314)."""
    from .. import gh, pacing, pr_hold, provider_refusal
    try:
        con = read_only_connect(db)
        if con is None:
            return ''
        try:
            row = con.execute("SELECT state, error, retries, retry_at FROM runs WHERE repo=? AND "
                              "pr=? AND head=? AND seat=? ORDER BY created DESC LIMIT 1",
                              (repo, pr, head, seat)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return ''
    if row is None:
        return ''
    state, error, retries, retry_at = row
    error = ' '.join(str(error or '').split())      # one line; bounded where it is said
    turn = f"{seat} turn"
    if state == 'pending':
        try:
            hold = held()
        except Exception:       # an unreadable hold says nothing; the claim still waits on it
            hold = None
        return f"{turn} {pr_hold.short(hold)}, until released" if hold else f"{turn} queued"
    if state in ('claimed', 'launching', 'running'):
        return f"{turn} running"
    if state == 'waiting' and error.startswith('held: '):
        # The held line names its seat too ("held: reviewer usage window …"): said once.
        return f"{turn} held: {_held_clause(error.removeprefix('held: ').removeprefix(f'{seat} '))}"
    error = gh.one_line(error, TURN_NOTE_MAX)
    if state == 'waiting':
        at = f", next check {pacing.when(retry_at)}" if type(retry_at) in (int, float) else ''
        if run_supervisor.LIMIT_WAIT in error:      # #2608: not an attempt (#2613 review, F8)
            return f"{turn} waiting for GitHub's rate limit to reset (no attempt spent{at})"
        # A refused turn gets ``provider_refusal.attempts``, as its notice says (#3095).
        return (f"{turn} waiting to retry (attempt {(retries or 0) + 1} of "
                f"{provider_refusal.attempts(error)}{at})" + (f": {error}" if error else ''))
    if state in ('failed', 'cancelled'):
        return f"{turn} {state}: {error or 'no reason recorded'}"
    if state == 'uncertain':
        return f"{turn} outcome uncertain: a person checks it"
    return ''


def ruling_at(db: str | Path, repo: str, pr: int, head: str,
              turn_key: str | None = None) -> str | None:
    """The newest recorded ruling's verdict on this PR head, read-only, or None. With
    ``turn_key``, only the ruling of that turn (one round of a re-armed marker, #1111).

    A ruling ends adjudication: the marker stays ``adjudicating`` at its head (the decision is a
    person's now), so the watchdog and ``explain`` read this to tell "ruled, waiting for you" from
    a ruling that never came.
    """
    try:
        con = read_only_connect(db)
        if con is None:
            return None
        try:
            row = con.execute("SELECT verdict FROM rulings WHERE repo=? AND pr=? AND head=? "
                              + ("AND turn_key=? " if turn_key is not None else "")
                              + "ORDER BY created DESC LIMIT 1",
                              (repo, pr, head, *(() if turn_key is None else (turn_key,)))
                              ).fetchone()
            return str(row[0]) if row else None
        finally:
            con.close()
    except sqlite3.Error:
        return None


def ruling_comment_id(db: str | Path, repo: str, pr: int, head: str,
                      created: float | None = None) -> int | None:
    """The id of the PR comment posted for a ruling at this head (#2889): the ruling recorded at
    ``created``, or the newest there. None when that ruling's comment was not posted, or the
    ledger is absent or unreadable."""
    row = ruling_comment(db, repo, pr, head, created)
    return row["comment_id"] if row and row["comment"] == 'posted' and type(
        row["comment_id"]) is int else None


def ruling_comment(db: str | Path, repo: str, pr: int, head: str,
                   created: float | None = None) -> dict | None:
    """``{created, comment, comment_id, comment_error}`` of the ruling ``ruling_comment_id``
    reads, its PR comment's state as the ledger stores it (#2868); None when there is none or the
    ledger is absent or unreadable."""
    keys = ("created", "comment", "comment_id", "comment_error")
    row = _one(db, f"SELECT {', '.join(keys)} FROM rulings WHERE repo=? AND pr=? AND head=? "
               + ("AND created=? " if created is not None else "") + "ORDER BY created DESC LIMIT 1",
               (repo, pr, head, *(() if created is None else (created,))))
    return dict(zip(keys, row, strict=True)) if row else None


def ruling_row(db: str | Path, repo: str, pr: int) -> dict | None:
    """The newest ruling on this PR, at whatever head, read-only, as ``{verdict, created,
    comment, comment_id, head, run_id}``, or None. #905 acts on it only when its head is the PR's
    current one: a later ruling on another head voids an older one, even if the branch returns."""
    keys = ("verdict", "created", "comment", "comment_id", "head", "run_id")
    row = _one(db, f"SELECT {', '.join(keys)} FROM rulings WHERE repo=? AND pr=? "
               "ORDER BY created DESC LIMIT 1", (repo, pr))
    return dict(zip(keys, row, strict=True)) if row else None


def ruling_saw(db: str | Path, run_id: str) -> frozenset[int] | None:
    """The ids of the reviewer reviews ruling ``run_id``'s prompt showed (#2402), read-only, or
    None when not recorded or unreadable: then the ruling saw nothing it can be shown to have."""
    try:
        con = read_only_connect(db)
        if con is None:
            return None
        try:
            row = con.execute("SELECT saw_reviews FROM runs WHERE id=?", (run_id,)).fetchone()
        finally:
            con.close()
        ids = json.loads(row[0]) if row and isinstance(row[0], str) else None
    except (sqlite3.Error, ValueError):
        return None
    return frozenset(i for i in ids if type(i) is int) if isinstance(ids, list) else None


def ruled_approvals(db: str | Path, repo: str, pr: int, head: str) -> tuple[list[dict], str]:
    """``(rows, error)``: how the adjudicator acted on each ACCEPT at this head (#905), one row
    per ruling, oldest first, read-only. No rows and no error: it has not acted. An error is never
    "not acted": ``strict``, so a ledger under a parent that cannot be searched (which Python 3.14's
    ``Path.is_file`` reads as absent) or a path that is not a regular file is an error (#3344)."""
    try:
        con = read_only_connect(db, strict=True)
        if con is None:
            return [], ""
        try:
            cur = con.execute("SELECT * FROM ruled_approvals WHERE repo=? AND pr=? AND head=? "
                              "ORDER BY created, rowid", (repo, pr, head))
            keys = [c[0] for c in cur.description]
            return [dict(zip(keys, row, strict=True)) for row in cur.fetchall()], ""
        finally:
            con.close()
    except sqlite3.Error as exc:
        if "no such table" in str(exc):
            return [], ""                  # a ledger from before #905: nothing acted on
        return [], f"{type(exc).__name__}: {exc}"
    except OSError as exc:
        return [], f"{type(exc).__name__}: {exc}"

# The ledger columns ``_recorded_runs`` may read, each with the condition that says a run
# recorded it (#2044). Both are SQL text, so they come only from this fixed table: a caller
# names a column and can never pass an identifier or condition of its own.
RECORDED_COLUMNS = {
    'deps': "deps IS NOT NULL",
    'partial_view': "partial_view IS NOT NULL AND partial_view != ''",
}


def _recorded_runs(db: str | Path, repo: str, pr: int | None, limit: int,
                   column: str) -> list[dict] | None:
    """The newest runs (at most ``limit``, clamped to 1–20) of ``repo``, and of ``pr`` when
    given, that recorded ``column``, as ``id,repo,pr,head,seat,state,<column>,updated`` rows.

    The shared read of ``dependency_view`` and ``view_view``: read-only; None when the ledger is
    absent or unreadable, [] when the ledger predates ``column`` or no row matches. ``column``
    must be a key of ``RECORDED_COLUMNS`` (ValueError otherwise): the column name and its
    condition are interpolated into the query, so neither may come from a caller (#2044).
    """
    if column not in RECORDED_COLUMNS:
        raise ValueError(f"not a recorded ledger column: {column!r}")
    recorded = RECORDED_COLUMNS[column]
    try:
        con = read_only_connect(db)
        if con is None:
            return None
        try:
            if column not in {c[1] for c in con.execute('PRAGMA table_info(runs)')}:
                return []
            where, args = "repo=? AND " + recorded, [repo]
            if pr is not None:
                where += " AND pr=?"
                args.append(pr)
            return [dict(row) for row in con.execute(
                f"SELECT id,repo,pr,head,seat,state,{column},updated FROM runs WHERE " + where
                + " ORDER BY updated DESC, id LIMIT ?", (*args, max(1, min(limit, 20))))]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def dependency_view(db: str | Path, repo: str, pr: int | None = None,
                    limit: int = 5) -> list[dict] | None:
    """The newest runs that recorded a dependency prefetch, for ``status``/``explain`` (#51).

    Read-only; None when the ledger is absent or unreadable, [] when nothing was recorded.
    """
    return _recorded_runs(db, repo, pr, limit, 'deps')


# The reason a turn killed at its budget records (#49); ``next_step`` keys on it.
BUDGET_KILL = 'turn budget (sandbox stopped'


def describe_run(row: dict, loop_id: str = 'LOOP') -> str:
    """One operator line: state, reason and the next step for a ``runs_view`` row."""
    text = (f"{row['seat']} #{row['pr']} @ {str(row['head'])[:7]} {row['state']}"
            + (f" ({row['turn_key']})" if row.get('turn_key') else '')
            + f" — {row['error'] or 'no reason recorded'}")
    return f"{text}; {next_step(row, loop_id)}; {hold_explanation(row)['text']}"


# The structured hold reasons a waiting ledger row can carry (#674), keyed by
# ``run_supervisor.waiting_hold``: what it waits for and how it resumes. A time-based hold
# (provider window, daily cap) resumes at its recorded time, which ``next_eligible_start``
# names; an event-based one (CI) names the event in ``waiting_for``. Most CI waits are also
# time-bound: past ``run_supervisor.CI_WAIT_MAX_S`` that wait ends whether or not the event came
# (``after_event_or_timeout``). The bound is the current wait's, not the hold's: failed checks
# can still hold the review then (a red head's hold has no limit), so the copy says so. A fixer's
# red head is held by those failed checks from the start, so its hold is ``after_event`` and
# only its turn order (the fixer first) is bounded (review of #2398, F3). Either way the host
# only rechecks it then: a start still depends on host eligibility, and ``next_step`` stays the
# one piece of advice.
HOLD_REASONS = {
    'ci': ('ci_wait', 'ci_checks_or_new_head', 'after_event_or_timeout'),
    'ci_fixer_first': ('ci_fixer_first_wait', 'failed_checks_pass_or_new_head', 'after_event'),
    'ci_failed': ('ci_failed_wait', 'failed_checks_pass_or_new_head', 'after_event'),
    'provider_window': ('provider_window', 'provider_window_reset', 'after_recorded_time'),
    'daily_cap': ('daily_cap', 'daily_cap_reset', 'after_recorded_time'),
    'token_refused': ('token_refused', 'token_accepted', 'after_event'),
}
# ``hold_explanation.text``'s fixed copy, per reason code and per ``waiting_for``. The Desktop
# validator (``validHoldExplanation`` in desktop/plugin.js) rebuilds the text from the same
# tables, so a structured field and its words cannot disagree.
HOLD_COPY = {
    'external_write_guard': 'Recorded run has external write evidence or an uncertain outcome.',
    'run_waiting': 'Recorded run is waiting; the policy-specific reason is not structured yet.',
    'ci_wait': ('Recorded run is held for CI at its recorded head; this wait ends at the CI wait '
                'limit at the latest, but failed required checks can still hold it after that, '
                'with no time limit; a new head queues a fresh run instead.'),
    'ci_fixer_first_wait': ('Recorded run is held for failed required checks at its recorded head '
                            'while the fixer takes them first; the fixer goes first for at most '
                            'the CI wait limit; the failed checks still hold it after that, with '
                            'no time limit; a new head queues a fresh run instead.'),
    'ci_failed_wait': ('Recorded run is held for failed required checks at its recorded head, '
                       'with no time limit; a new head queues a fresh run instead.'),
    'provider_window': ('Recorded run is held: its provider account is closed (a usage window or '
                        'an unavailable provider).'),
    'daily_cap': "Recorded run is held: its seat's daily turn cap or token budget is reached.",
    'token_refused': ("Recorded run is held: GitHub refused a login's token; it runs once that "
                      'token is accepted again.'),
    'run_failed': 'Recorded run failed.',
    'run_cancelled': 'Recorded run was cancelled.',
    'unknown': 'The ledger does not establish a supported hold explanation.',
}
WAITING_FOR_COPY = {
    'host_recheck': 'host recheck', 'operator_inspection': 'operator inspection',
    'unknown': 'unknown', 'ci_checks_or_new_head': 'CI checks to settle or a new head',
    'failed_checks_pass_or_new_head': 'the failed checks to pass or a new head',
    'provider_window_reset': 'the provider account to reopen',
    'daily_cap_reset': 'the daily cap to reset',
    'token_accepted': 'GitHub to accept the token',
}


def hold_explanation(row: dict) -> dict:
    """Safe explanation of a runs_view artifact (#674, ledger slice).

    State and write evidence are host facts, and write evidence always wins: an uncertain or
    possibly-written row is ``external_write_guard``, never resumed or replayed. A waiting row
    whose recorded line is one of the host's own hold lines (``run_supervisor.waiting_hold``:
    CI, a closed provider account, a daily cap) gets that structured reason; any other error
    prose is NOT a reason-code API and stays ``run_waiting`` with the cause unknown. A recorded
    retry_at is an earliest recheck, never proof that the next turn will start. This formatter
    neither grants retry eligibility nor reads or changes state.
    """
    raw_state = row.get('state')
    state = raw_state if isinstance(raw_state, str) else ''
    uncertain = state == 'uncertain' or row.get('write') is not None
    code = {'waiting': 'run_waiting', 'failed': 'run_failed',
            'cancelled': 'run_cancelled'}.get(state, 'unknown')
    if 'write' not in row:
        code = 'unknown'
    waiting = 'host_recheck' if code == 'run_waiting' else 'unknown'
    automatic = 'unknown'
    if code == 'run_waiting' and not uncertain:
        held = HOLD_REASONS.get(run_supervisor.waiting_hold(row.get('error')))
        if held is not None:
            code, waiting, automatic = held
    if uncertain:
        code, waiting, automatic = 'external_write_guard', 'operator_inspection', 'never'
    text = HOLD_COPY[code]
    due = row.get('retry_at')
    # Bound to datetime's public epoch range as well as JSON's finite numeric domain.
    due = (due if waiting not in ('unknown', 'operator_inspection') and type(due) in (int, float)
           and 0 <= due <= 253402300799 else None)
    head = row.get('head')
    head = head if isinstance(head, str) and re.fullmatch(r'[0-9a-f]{40}', head) else None
    run_id = row.get('id')
    run_id = (run_id if isinstance(run_id, str)
              and re.fullmatch(r'[0-9a-f]{32}', run_id) else None)
    due_text = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(due)) if due is not None else 'unknown'
    text += (f" Ledger only (partial). Waiting for: {WAITING_FOR_COPY[waiting]}. "
             f"Recorded earliest recheck: {due_text}.")
    return {'schema': 1, 'reason_code': code, 'run_id': run_id, 'head': head,
            'evidence_source': 'run_ledger', 'completeness': 'partial',
            'waiting_for': waiting, 'automatic_resume': automatic,
            'next_eligible_start': due, 'operator_action': 'inspect', 'text': text}


def _held_step(row: dict, loop_id: str) -> str:
    """A pacing hold's next step (#619): when its recorded recheck falls, by the clock as well
    as in seconds, and how to run it sooner. An account hold (a usage window or an unavailable
    provider) is reopened by ``retry --clear-hold``; a daily cap by raising it, then ``retry``."""
    from .. import pacing
    error = str(row.get('error') or '')
    due_at = row.get('retry_at')
    due = max(0, int((due_at or 0) - time.time()))
    at = f"at {pacing.when(due_at)} (in {due}s)" if due_at else f"in {due}s"
    step = (f"no retry spent — recorded earliest recheck {at} on the next event or armed "
            "watchdog sweep; a start still depends on host eligibility")
    if login := token_refused.held_login(error):
        return f"{step}; replace {login}'s token if it expired or was revoked"
    if run_supervisor.account_hold(error):
        return (f"{step}; to run it sooner once the account is usable again: `hermes dk retry "
                f"--loop {loop_id} --seat {row['seat']} --clear-hold`")
    flag = run_supervisor.hold_remedy(row['seat'], error)
    if flag:
        return (f"{step}; to run it sooner, raise the cap ({flag}), then `hermes dk retry "
                f"--loop {loop_id} --pr {row['pr']} --seat {row['seat']}`")
    return step


def _limit_step(due: int, bound: bool = False) -> str:
    """A claim read waiting for GitHub's rate limit to reset (#2608): no attempt is spent. At
    the wait's bound, the read comes before the reset (#2613 review, F7)."""
    when = ("at the limit wait's bound, before GitHub's rate limit resets" if bound
            else "after GitHub's rate limit resets")
    return (f"read again in {due}s, {when} (no attempt spent; a lingering worker starts it "
            "when it falls due within its wait, otherwise the next event or armed watchdog "
            "sweep does; a start still depends on host eligibility)")


def _retry_step(row: dict, due: int) -> str:
    """``next_step`` of a run waiting to retry: its attempt of the attempts it gets, a refused
    turn's own limit included (``provider_refusal.attempts``, #3095)."""
    from .. import provider_refusal
    return (f"attempt {(row['retries'] or 0) + 1} of {provider_refusal.attempts(row.get('error'))}"
            f" due in {due}s (recorded earliest recheck on the next event or armed watchdog "
            "sweep; a start still depends on host eligibility)")


def next_step(row: dict, loop_id: str = 'LOOP') -> str:
    """What moves a failed, waiting, uncertain or push-policy-cancelled ``runs_view`` row on
    (#53)."""
    # Presentation must not recommend a reset/re-admission over durable write evidence.
    # The admission policy is unchanged; Supervisor.retry remains authoritative.
    if row.get('write') is not None and row['state'] in ('waiting', 'cancelled'):
        return f"may have written ({row['write']}) — never replayed; inspect external state"
    if row['state'] == 'uncertain' and row.get('write') is None:
        return 'outcome uncertain — never replayed; inspect external state'
    if row['state'] == 'waiting' and str(row.get('error') or '').startswith('held: '):
        return _held_step(row, loop_id)
    if row['state'] == 'waiting':
        due = max(0, int((row['retry_at'] or 0) - time.time()))
        if run_supervisor.LIMIT_WAIT in str(row.get('error') or ''):
            return _limit_step(due, run_supervisor.LIMIT_BOUND in str(row.get('error') or ''))
        return _retry_step(row, due)
    if row['state'] == 'cancelled' and run_supervisor.operator_cancelled(row['error']) and row.get('write') is None:
        # Not a failure (#1148): nothing re-arms it but this, pinned to this row's run (#2786).
        return (f"cancelled by an operator, no external write — a new head queues a fresh run; "
                f"to re-arm this one: hermes dk retry --loop {loop_id} --pr {row['pr']} "
                f"--seat {row['seat']}" + (f" --run {row['id']}" if row.get('id') else ""))
    if row.get('write') is None and ((row['state'] == 'cancelled' and run_supervisor.policy_cancelled(row['error']))
                                 or run_supervisor.policy_hold(row['error'])):
        # The retry names the row's own seat: `retry --seat fixer` filters an issue_fixer row out.
        if row['seat'] == 'issue_fixer':
            return (f"no external write — issue fixes are off or no longer allowed: they need "
                    f"triage on, a fix label (`hermes dk triage --loop {loop_id} --fix-label "
                    f"LABEL --maintainer LOGIN`) and unattended fixer pushes "
                    f"(`{config.fixer_push_enable_command(loop_id)}`); once they "
                    f"are on, re-admit it: `hermes dk retry --loop {loop_id} --pr "
                    f"{row['pr']} --seat issue_fixer` (a redelivered event never does)")
        return (f"no external write — if unattended fixer pushes are off, turn them on "
                f"(`{config.fixer_push_enable_command(loop_id)}`), then re-admit it: `hermes dk retry --loop "
                f"{loop_id} --pr {row['pr']} --seat {row['seat']}` (an operator retry admits it "
                f"under the policy then in force; a redelivered event never does)")
    if row.get('write') is None:
        rearm = (f"re-arm: hermes dk retry --loop {loop_id} "
                 f"--pr {row['pr']} --seat {row['seat']}")
        if row['state'] == 'failed' and BUDGET_KILL in (row['error'] or ''):
            # The same budget would run out again (#49): raise it first; the re-arm takes it.
            flag = {'reviewer': '--reviewer-turn-budget', 'fixer': '--fixer-turn-budget',
                    'issue_fixer': '--fixer-turn-budget'}.get(row['seat'], '--turn-budget')
            return (f"no external write — raise the turn budget (now "
                    f"{int(row.get('budget') or 0) or '?'}s): hermes dk set --loop "
                    f"{loop_id} {flag} N, then {rearm}")
        return f"no external write — {rearm}"
    if row['state'] == 'failed':
        return f"may have written ({row['write']}) — never replayed; a new head gets a fresh turn"
    return (f"may have written ({row['write']}) — inspect the PR, then "
            f"python -m diaktoros.run_supervisor reconcile DB {row['id']} --reason "
            "REASON --acknowledge-no-live-worker")


def view_view(db: str | Path, repo: str, pr: int | None = None,
              limit: int = 5) -> list[dict] | None:
    """The newest runs whose seat could not see the whole change (#93, #110), for ``explain``.

    Read-only; None when the ledger is absent or unreadable, [] when every recorded view was whole.
    """
    return _recorded_runs(db, repo, pr, limit, 'partial_view')


def describe_view(row: dict) -> str:
    """One ``explain`` line for a turn whose seat could not see the whole change."""
    what = ("the broker refuses its approval, so this head can only get REQUEST_CHANGES: "
            "review it by hand (or split the PR) — the loop cannot approve it"
            if row['seat'] == 'reviewer' else "the seat worked from a partial view")
    return (f"{row['seat']} #{row['pr']} @ {str(row['head'])[:7]} {row['state']} — could not see "
            f"the whole change: {row['partial_view']}; {what}")


def describe_dependencies(row: dict) -> str:
    deps = str(row['deps'] or '')
    if deps.startswith('fetching —') and row['state'] not in ('launching', 'running'):
        # A row from before the outcome was always recorded (#361): the prefetch ended with the
        # turn, so never show a finished run as still fetching.
        deps = 'prefetch outcome not recorded (' + deps.split(',', 1)[0] + ')'
    return f"{row['seat']} #{row['pr']} @ {str(row['head'])[:7]} {row['state']} — {deps}"
