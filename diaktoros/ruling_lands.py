"""What the host does once a ruling is recorded, as it lands rather than at the next sweep (#2951).

The broker calls ``act`` right after the ruling is durable and delivered. For that one PR it:

* files the ruling's pending follow-ups (``ruling_issues.file_pending``);
* acts on an ACCEPT: the approval and the dismissal of the change request it overruled
  (``ruled_approval.sweep``), which waits for green required checks as in the sweep;
* refreshes the PR's merge check (#1163);
* queues the fixer turn a REJECT owes: an upheld shadow review's fix (#1004 part 3), or a ruled
  round (#2793).

Each of these re-reads what it needs live and records each write before sending it, under a
claim, so the watchdog sweep running the same step later (or at the same time) never writes
twice. The sweep stays the backstop: a step that fails or waits here is logged and left to it.
The two GitHub-writing steps follow the host's current configuration, as the ruling's comment
does (``broker.ipc._deliver_ruling``): a loop removed or re-pointed since the launch leaves them to
the sweep, which reads the configuration it runs under.
"""
from __future__ import annotations

from .util import lost


def act(loop: dict, number: int, head: str, verdict: str, kind, *, db=None,
        shadow_run=None) -> None:
    """Run the steps above for PR ``number`` at ``head``. Never raises: each step's failure is
    logged, and the next step still runs."""
    from . import util
    moved = []
    current = _current(loop)
    for name, step in (("filing the ruling's follow-ups", lambda: _follow_ups(current, number, db)),
                       ("acting on the ACCEPT", lambda: moved.extend(
                           _accept(current, number) if verdict == "ACCEPT" else []))):
        if current is None:
            break
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - the sweep does it instead
            util.log(f"#{number}: {name} as the ruling landed failed, left to the sweep: "
                     f"{type(exc).__name__}: {exc}")
    if number not in moved:          # ``ruled_approval.sweep`` refreshed it for a PR that moved
        try:
            from . import merge_check
            merge_check.refresh_quietly(loop, number)
        except Exception:  # noqa: BLE001, S110 - refresh_quietly is best effort by design
            pass
    if verdict != "REJECT":
        return
    try:            # the sweep queues the same turn (same key) if this does not
        if shadow_run:
            from . import gate
            gate.shadows.queue_shadow_fix(loop, number, head, db=db)
        elif kind == "unfinished":
            from . import ruled_round
            ruled_round.queue(loop, number, head, db=db)
    except Exception as exc:  # noqa: BLE001
        lost("the turn a ruling asks for was not queued here (the sweep queues it)", exc, loop)


def _current(launch: dict) -> dict | None:
    """The host's current configuration of the launch's loop, or None when it is gone, re-pointed
    or cannot be read."""
    from . import config
    try:
        loop = config.by_repo(launch["repo"])
    except Exception:  # noqa: BLE001
        return None
    if (loop is None or loop.get("id") != launch.get("id")
            or loop.get("state_dir") != launch.get("state_dir")):
        return None
    return loop


def _follow_ups(loop: dict, number: int, db) -> None:
    from . import ruling_issues, util
    for issue in ruling_issues.file_pending(loop, db=db, log=util.log, number=number):
        util.log(f"#{number}: adjudicator-found issue #{issue} filed as the ruling landed")


def _accept(loop: dict, number: int) -> list[int]:
    """``ruled_approval.sweep`` for this one PR, read live; [] when it cannot be read."""
    from . import config, gh, ruled_approval, state as state_mod, util
    if not config.adjudicator_approves(loop):
        return []                                     # off: no GitHub read at all
    pr = gh.pr(loop, number)
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return []
    return ruled_approval.sweep(loop, state_mod.state_for(loop), [pr], util.log)
