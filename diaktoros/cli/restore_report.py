"""What ``restore`` says about the runs it settled (#1053; decision amended on #1053).

A run the backup caught in flight comes back ``uncertain`` (``state.restore_settle``). A reviewer
post is read back by the watchdog on its own; every other one holds its seat until an operator
runs the command printed for it, and until then nothing more runs in that seat. So the restore
names each with its command, and its last line says, loudly, that action is needed.
"""
from __future__ import annotations

from .. import config, seat_holds


def settled_lines(settled: list[dict], lines: list[str]) -> list[dict]:
    """Append a line per settled run to ``lines``; return the ones an operator must settle."""
    db = config.host_path("ledger")
    held = [run for run in settled if not run["readback"]]
    for run in settled:
        where = f"{run['repo']}#{run['pr']} ({run['seat']})"
        if run["readback"]:
            lines.append(f"restore: run {run['id']} for {where} was in flight when the backup was "
                         "taken: now uncertain; the watchdog reads its review back on GitHub "
                         "and settles it")
        else:
            lines.append(f"restore: run {run['id']} for {where} was in flight when the backup was "
                         "taken: now uncertain and holding its seat. Check what it wrote on "
                         "GitHub, then: " + seat_holds.SETTLE.format(db=db, run=run["id"]))
    return held


def held_warning(held: list[dict]) -> list[str]:
    """The restore's last line while any settled run holds its seat; none otherwise."""
    if not held:
        return []
    seats = sorted({f"{run['repo']} {run['seat']}" for run in held})
    return [f"restore: ACTION NEEDED — {len(held)} uncertain run(s) hold their seats "
            f"({', '.join(seats)}): nothing more runs in those seats until each is settled "
            "with the command printed above for it"]
