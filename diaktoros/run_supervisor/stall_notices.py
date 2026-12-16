"""One more notice for a run still uncertain a day after its first (#1927).

An uncertain run keeps a slot of its seat until an operator reconciles it, and its notice goes
out once, when it ends. On 2026-12-15 a row four days old still held a reviewer slot and nothing
said so again. So a run that is still uncertain ``STALL_AFTER_S`` after its notice was delivered
gets one more, whether or not its seat is full, naming the slot it holds and how to settle it.
Once per run (``operator_notices.stalled``): claimed before it is sent, so a crash mid-send never
sends it twice; a failed delivery is put back and tried on the next pass.
"""
from __future__ import annotations

import time

from .. import seat_holds

STALL_AFTER_S = 24 * 3600


def notify(sup, deliver, now: float | None = None) -> int:
    """Send the stall notice of each run that is owed one; how many went out."""
    now = time.time() if now is None else now
    with sup._connect() as con:
        rows = con.execute(
            "SELECT r.id,r.repo,r.pr,r.head,r.seat,r.error,r.updated FROM operator_notices n "
            "JOIN runs r ON r.id=n.run_id WHERE n.state='delivered' AND n.stalled IS NULL "
            "AND r.state='uncertain' AND n.delivered<=? AND COALESCE(r.updated,0)<=? "
            "ORDER BY r.updated,r.id LIMIT 20",
            (now - STALL_AFTER_S, now - STALL_AFTER_S)).fetchall()
    count = 0
    for row in rows:
        with sup._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            claimed = con.execute(
                "UPDATE operator_notices SET stalled=? WHERE run_id=? AND stalled IS NULL "
                "AND EXISTS (SELECT 1 FROM runs WHERE id=? AND state='uncertain')",
                (-now, row['id'], row['id'])).rowcount
            con.execute('COMMIT')
        if not claimed:
            continue
        try:
            deliver(message(sup, row, now))
        except Exception:
            with sup._connect() as con:
                con.execute("UPDATE operator_notices SET stalled=NULL WHERE run_id=? "
                            "AND stalled=?", (row['id'], -now))
            raise
        with sup._connect() as con:
            con.execute("UPDATE operator_notices SET stalled=? WHERE run_id=? AND stalled=?",
                        (now, row['id'], -now))
        count += 1
    return count


def message(sup, row, now: float) -> str:
    """The stall notice: how long, what it holds, and the command that settles it."""
    kind = "issues" if row['seat'] in ('triage', 'issue_fixer') else "pull"
    since = seat_holds.age(now - float(row['updated'] or now))
    return (f"⏳ Diaktoros worker still uncertain after {since}: "
            f"https://github.com/{row['repo']}/{kind}/{row['pr']} seat={row['seat']} "
            f"head={row['head']} run={row['id']}. Reason: {row['error'] or 'unrecorded'}."
            f"{sup._holds_note(row, row['error'])} Check the turn's writes on its PR, then settle it: "
            f"`python -m diaktoros.run_supervisor reconcile DB {row['id']} --reason REASON "
            "--acknowledge-no-live-worker`.")
