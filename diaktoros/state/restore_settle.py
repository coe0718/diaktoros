"""A restored ledger's runs that were in flight when the backup was taken (#1053).

A backup holds new work off while it copies (``backup_pause.copying``), but a turn already
running cannot be paused: its ledger row can say ``launching`` or ``running`` in an archive
whose state files are a moment older or newer. After a restore nothing from that moment is
running, and the row's lease and PID are no proof of it either (a PID may be reused). So
``restore`` settles the staged ledger before it is swapped in: a launched run becomes
``uncertain`` (it may have written to GitHub; it is checked there, never replayed, the same
outcome ``WorkerSupervisor.recover`` gives a lost worker), and a claimed one that never launched
goes back to ``pending``. ``restore`` names each run it marked uncertain.
"""
from __future__ import annotations

import pathlib
import sqlite3
import time

from .ledger import LOCK_WAIT_S

IN_FLIGHT = "in flight when the backup was taken: restored as uncertain (#1053)"
CORE = {"id", "state", "owner", "lease", "error", "created", "updated"}
PUSH_IN_FLIGHT = "post-write push quarantine: in flight with push intent when the backup was taken"


def settle(ledger: pathlib.Path) -> list[str]:
    """Settle the in-flight runs of the ledger file at ``ledger`` (a staged copy, never the live
    one) and return the ids marked uncertain, oldest first. A file without the run ledger's
    ``runs`` table (``CORE``'s columns) is left as it is."""
    now = time.time()
    con = sqlite3.connect(ledger, timeout=LOCK_WAIT_S)
    try:
        with con:
            columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
            if not CORE <= columns:    # no runs table, or not the run ledger's
                return []
            ids = [row[0] for row in con.execute(
                "SELECT id FROM runs WHERE state IN ('launching','running') ORDER BY created,id")]
            # An archive from before ``push_intent`` existed has no column for it.
            pushed = "push_intent IS NOT NULL" if "push_intent" in columns else "0"
            con.execute(f"UPDATE runs SET state='uncertain', error=CASE WHEN {pushed} THEN ? "
                        "ELSE ? END, lease=NULL, updated=? WHERE state IN ('launching','running')",
                        (PUSH_IN_FLIGHT, IN_FLIGHT, now))
            con.execute("UPDATE runs SET state='pending', owner=NULL, lease=NULL, updated=? "
                        "WHERE state='claimed'", (now,))
        return ids
    finally:
        con.close()
