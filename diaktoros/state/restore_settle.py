"""A restored ledger's runs that were in flight when the backup was taken (#1053).

A backup holds new work off while it copies (``backup_pause.copying``), but a turn already
running cannot be paused: its ledger row can say ``launching`` or ``running`` in an archive
whose state files are a moment older or newer. After a restore nothing from that moment is
running, and the row's lease and PID are no proof of it either (a PID may be reused). So
``restore`` settles the staged ledger before it is swapped in: a launched run becomes
``uncertain`` (it may have written to GitHub; it is checked there, never replayed, the same
outcome ``WorkerSupervisor.recover`` gives a lost worker). A claimed one is too (#1053 review
round 2, F2): the claim's admission ends at its commit, so its worker may have launched it, and
written, after the copy began; put back to ``pending`` it could run a second time.

Each uncertain run holds its seat, and ``restore`` names it with the command that settles it
(``command``), then ends with ACTION NEEDED. A reviewer run with a claimed review receipt is
also marked as a lost reviewer post is, ``review_posts.RESTORED``, so the watchdog's readback
(``review_settle``, #1927) may settle it first, but only once it can prove the run's worker gone,
which a restored row may never show: the command stays its way out, and unlike a lost post it
keeps its reviewer slot (#1053 review round 3, F6). The command works on a restored row with no
launch intent (a claim snapshotted before its launch): ``restored`` lets ``reconcile`` take the
operator's word for it there (F5), as it does for a run with no PID.

``queued_but_finished`` is the one cross-file mismatch ``restore`` lists: a restored queue entry
at a head the ledger already finished a run for. A broader cross-check is #3173.
"""
from __future__ import annotations

import pathlib
import sqlite3
import sys
import time

from .ledger import LOCK_WAIT_S

IN_FLIGHT = "in flight when the backup was taken: restored as uncertain (#1053)"
IN_FLIGHT_STATES = ("claimed", "launching", "running")
# The native acknowledgement ``reconcile`` requires on macOS (``run_supervisor.recovery``).
NATIVE_ACK = " --acknowledge-native-descendants-stopped"
CORE = {"id", "state", "owner", "lease", "error", "created", "updated"}
PUSH_IN_FLIGHT = "post-write push quarantine: in flight with push intent when the backup was taken"


def settle(ledger: pathlib.Path) -> list[dict]:
    """Settle the in-flight runs of the ledger file at ``ledger`` (a staged copy, never the live
    one) and return those marked uncertain, oldest first, each ``{"id", "seat", "repo", "pr",
    "readback"}``: ``readback`` when the watchdog reads it back on its own. A file without the
    run ledger's ``runs`` table (``CORE``'s columns) is left as it is."""
    from ..run_supervisor.review_posts import RESTORED
    now = time.time()
    con = sqlite3.connect(ledger, timeout=LOCK_WAIT_S)
    try:
        with con:
            columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
            if not CORE <= columns:    # no runs table, or not the run ledger's
                return []
            runs = [{"id": i, "seat": seat, "repo": repo, "pr": pr, "readback": False}
                    for i, seat, repo, pr in con.execute(
                        "SELECT id, seat, repo, pr FROM runs WHERE state IN (?,?,?) "
                        "ORDER BY created,id", IN_FLIGHT_STATES)]
            # An archive from before ``push_intent`` existed has no column for it.
            pushed = "push_intent IS NOT NULL" if "push_intent" in columns else "0"
            con.execute(f"UPDATE runs SET state='uncertain', error=CASE WHEN {pushed} THEN ? "
                        "ELSE ? END, lease=NULL, updated=? WHERE state IN (?,?,?)",
                        (PUSH_IN_FLIGHT, IN_FLIGHT, now, *IN_FLIGHT_STATES))
            read_back = set(_review_posts(con))
            con.executemany("UPDATE runs SET error=? WHERE id=?",
                            [(RESTORED, run["id"]) for run in runs
                             if run["id"] in read_back])
        return [{**run, "readback": run["id"] in read_back} for run in runs]
    finally:
        con.close()


def _review_posts(con) -> list[str]:
    """The reviewer runs just settled whose review receipt is claimed with its attempt's mark:
    the ones ``review_posts.held`` reads back. None in an archive without receipts."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                       "name='review_receipts'").fetchone():
        return []
    return [row[0] for row in con.execute(
        "SELECT r.id FROM runs r JOIN review_receipts x ON x.run_id=r.id WHERE r.seat='reviewer' "
        "AND r.state='uncertain' AND r.error IN (?, ?) AND x.state='claimed' "
        "AND x.generation=r.generation AND x.attempt IS NOT NULL", (IN_FLIGHT, PUSH_IN_FLIGHT))]


def queued_but_finished(ledger: pathlib.Path, loops: list[dict]) -> list[str]:
    """One line per restored queue entry at a head the ledger already finished a run for, in
    the same repo, PR and seat: the archive's queue and ledger are a moment apart. Reported, not
    removed: whether to run it again is the operator's call."""
    from .. import state as state_mod
    from .ledger import read_only
    try:
        con = read_only(ledger)
    except sqlite3.Error:
        return []
    lines = []
    try:
        for loop in loops:
            try:
                queues = state_mod.state_for(loop).queue_all()
            except Exception:  # noqa: BLE001, S112 - an unreadable queue is the doctor's
                continue
            for seat, entries in sorted(queues.items()):
                for key, entry in sorted(entries.items()):
                    pr, head = key.rpartition("#")[2], entry.get("head") if isinstance(
                        entry, dict) else None
                    if not (pr.isdigit() and isinstance(head, str) and head):
                        continue
                    done = con.execute(
                        "SELECT id FROM runs WHERE repo=? AND pr=? AND seat=? AND head=? AND "
                        "state='succeeded' ORDER BY updated DESC LIMIT 1",
                        (loop["repo"], int(pr), seat, head)).fetchone()
                    if done:
                        lines.append(f"restore: mismatch — {loop.get('id', '?')}'s {seat} queue "
                                     f"holds #{pr} @ {head[:7]}, which run {done[0]} already "
                                     "finished; check it before the queue starts it again")
    except sqlite3.Error:
        pass                           # no ledger, or not one: nothing to compare
    finally:
        con.close()
    return lines


def restored(error) -> bool:
    """Whether a run's ``error`` is the mark ``settle`` gave it: an uncertain row a restore
    caught in flight, whose worker, if any, ran from the archive's moment."""
    from ..run_supervisor.review_posts import RESTORED
    return error in (IN_FLIGHT, PUSH_IN_FLIGHT, RESTORED)


def command(db, run: str) -> str:
    """The exact command that settles restored run ``run``, with the native acknowledgement
    ``reconcile`` requires on macOS (#1053 review round 3, F5)."""
    from .. import seat_holds
    return seat_holds.SETTLE.format(db=db, run=run) + (NATIVE_ACK if sys.platform == "darwin"
                                                       else "")


def settled_lines(settled: list[dict], lines: list[str]) -> list[dict]:
    """Append a line per settled run to ``lines``, each with its command; return them all: every
    one holds its seat until settled (#1053 review round 2, F5)."""
    from .. import config
    db = config.host_path("ledger")
    native = ("; on macOS, also stop its native processes (or reboot), which the command "
              "attests" if sys.platform == "darwin" else "")
    for run in settled:
        where = f"{run['repo']}#{run['pr']} ({run['seat']})"
        tried = (" The watchdog tries to read its review back on GitHub, but only once it can "
                 "prove the run's worker gone, which a restored run may never show."
                 if run["readback"] else "")
        lines.append(f"restore: run {run['id']} for {where} was in flight when the backup was "
                     f"taken: now uncertain and holding its seat.{tried} Check what it wrote on "
                     f"GitHub{native}, then: " + command(db, run["id"]))
    return list(settled)


def held_warning(held: list[dict]) -> list[str]:
    """``restore``'s last line while any settled run holds its seat (``settled_lines``), so a
    restored host that runs nothing more in a seat says so loudly; none otherwise."""
    if not held:
        return []
    seats = sorted({f"{run['repo']} {run['seat']}" for run in held})
    return [f"restore: ACTION NEEDED — {len(held)} uncertain run(s) hold their seats "
            f"({', '.join(seats)}): nothing more runs in those seats until each is settled "
            "with the command printed above for it"]
