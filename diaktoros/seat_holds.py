"""Which uncertain turns hold a full seat, for ``explain``, ``status`` and the notice (#1927).

A run in ``claimed``, ``launching``, ``running`` or ``uncertain`` counts against its seat's
capacity in its repo (``Supervisor._blocked``). The first three end on their own; an uncertain
one keeps its slot until an operator reconciles it, except a reviewer run whose review post is
unknown, which holds only its PR while the watchdog reads it back (``review_posts``). On 2026-12-15 two uncertain reviewer runs
held both reviewer slots for about 3.7 hours: eight reviews waited, and ``explain`` of the first
said ``blocked: nothing``. These read-only helpers name such runs and the command that settles
each, wherever a waiting turn is shown.
"""
from __future__ import annotations

import shlex
import sqlite3
import time

from . import config, run_supervisor

OCCUPYING = ('claimed', 'launching', 'running', 'uncertain')
SETTLE = ('python -m diaktoros.run_supervisor reconcile {db} {run} --reason REASON '
          '--acknowledge-no-live-worker')


def settle_command(db, run: str) -> str:
    """``SETTLE`` for ``run`` in ledger ``db``, each quoted for a shell: printed for the operator
    to paste, so a path with a space or a shell character must survive as one argument (#1053
    review round 4, F5)."""
    return SETTLE.format(db=shlex.quote(str(db)), run=shlex.quote(str(run)))


def occupants(db, repo: str, seat: str) -> list[dict] | None:
    """The runs holding ``seat``'s slots in ``repo``, oldest first; None when unreadable."""
    from .run_supervisor import review_posts, views
    try:
        con = views.read_only_connect(db)
        if con is None:
            return []
        try:
            rows = con.execute("SELECT id, pr, head, state, updated FROM runs WHERE repo=? AND "
                               "seat=? AND state IN (" + ",".join("?" * len(OCCUPYING)) + ") "
                               "AND NOT " + review_posts.SEAT_FREE + " ORDER BY updated, id", (repo, seat, *OCCUPYING)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return [dict(r) for r in rows]


def full_seat(loop: dict, db, seat: str, now: float | None = None) -> str | None:
    """Why ``seat`` starts no turn in this loop's repo, when uncertain runs are among those that
    fill it: each named with its age and the command that settles it. None otherwise, and when
    the ledger can't be read (the caller says nothing it does not know)."""
    if seat == run_supervisor.SHADOW:
        return None                  # a shadow never queues behind the PR's turns (#218)
    rows = occupants(db, loop['repo'], seat)
    cap = config.seat_concurrency(loop, seat)
    uncertain = [r for r in rows or [] if r['state'] == 'uncertain']
    if rows is None or len(rows) < cap or not uncertain:
        return None
    now = time.time() if now is None else now
    held = '; '.join(f"#{r['pr']} @ {str(r['head'])[:7]} run {r['id']} (uncertain "
                     f"{age(now - float(r['updated'] or now))})" for r in uncertain)
    k = len(uncertain)
    return (f"the {seat} seat is full ({len(rows)} of {cap} slot{'s' if cap != 1 else ''} in "
            f"use); {k} {'is' if k == 1 else 'are'} held by uncertain {_turns(k)}, freed only "
            f"when settled: {held}. Check each turn's writes on its PR, then settle it: "
            + settle_command(db, 'RUN_ID'))


def holds_note(loop: dict, seat: str, error: str | None = None) -> str:
    """The uncertain notice's line on what the run keeps (#1927): its seat's slot, or for a
    reviewer run whose review post is unknown (``error``), only its PR."""
    from .run_supervisor import review_posts
    if review_posts.frees_seat(error):
        return (" It holds only this PR at this head, not a reviewer slot. The watchdog reads "
                "the PR's reviews back on each sweep: when the review shows up the run is "
                "confirmed, and once every read has answered without it for "
                f"{review_posts.SETTLE_AFTER_S // 60} minutes the next event at this head "
                "starts a fresh review.")
    cap = config.seat_concurrency(loop, seat) if loop else None
    slot = f"one of the {cap} {seat} slots" if cap and cap > 1 else f"the {seat} slot"
    return (f" Until it is settled, this run holds {slot} in this repo, so other PRs' "
            f"{seat} turns can wait behind it.")


def _turns(n: int) -> str:
    return "turn" if n == 1 else "turns"


def age(seconds: float) -> str:
    """How long, roughly: minutes, hours up to two days, then days."""
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 2 * 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"
