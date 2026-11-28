"""What recovers an issue fix's superseding holder the redelivery rule would not re-arm (#2742).

A run of an issue fix that finds another run of the same issue already at the base's tip is
cancelled before launch (``ClaimAndLaunch._issue_fix_superseded``). When that holder cannot be
re-armed in its place, the cancelled run's error names the operator's step. The step has to be
one the CLI accepts and one that acts on that holder, never a promise the command cannot keep:

- nothing written: ``retry`` pinned to the holder with ``--run``, since ``retry``'s own selection
  takes the issue's newest offerable head, which can be another run's;
- a branch and PR fix recorded as pushed, opened or uncertain (``continue_run.RESUMABLE``):
  ``continue --dry-run``, which compares the records with GitHub and names the one safe next
  step; ``continue`` takes only that step and never pushes;
- any other write evidence (a fixer push with no fix record, a comment, a reconciled run):
  nothing re-arms it and ``continue`` has no stage to finish, so it is reconciled by hand from
  ``continue --dry-run``'s facts.
"""
from __future__ import annotations

from .. import run_supervisor


def step(con, loop_id: str, holder) -> str:
    """The operator's step for ``holder``, read in the caller's transaction on ``con``."""
    from .. import continue_run
    rid = holder['id']
    if run_supervisor.write_evidence(con, rid) is None:
        return (f"`hermes dk retry --loop {loop_id} --pr {holder['pr']} --seat issue_fixer "
                f"--run {rid}` re-arms it")
    fix = con.execute("SELECT kind, state FROM issue_fixes WHERE run_id=?", (rid,)).fetchone()
    inspect = f"`hermes dk continue --loop {loop_id} --run {rid} --dry-run`"
    if fix is not None and fix['kind'] == 'pr' and fix['state'] in continue_run.RESUMABLE:
        return (f"its fix is recorded {fix['state']}: {inspect} compares that with GitHub and "
                "names the one safe next step, which `continue` alone takes (never a push)")
    return (f"it may have written and has no stage `continue` finishes: reconcile it by hand "
            f"from {inspect}'s facts; nothing re-arms it")
