"""``hermes dk fix``: an operator's issue-fix commands (#2794, #2565).

``--issue N --from-pr M`` restarts issue N's fix from closed PR M's last head, after M's ruled
round failed (``fix_restart``). ``--issue A --with B [--with C]`` fixes several related issues in
one turn and one PR (``fix_batch``). Operator-only: they run on the host, never from GitHub.
"""
from __future__ import annotations


def cmd_fix(args) -> int:
    """Queue the restarted or batched fix, or say why not. Exit 0 when queued (or already
    queued), 1 when refused, 2 when the loop can't be chosen or the queue failed."""
    from .operations import _one_loop
    batch, from_pr = list(getattr(args, "with_", None) or []), getattr(args, "from_pr", None)
    if bool(batch) == (from_pr is not None):
        print("give exactly one of --from-pr and --with")
        return 1
    loop = _one_loop(args)
    if loop is None:
        return 2
    return _batch(loop, args.issue, batch) if batch else _restart(loop, args.issue, from_pr)


def _follow(loop: dict) -> str:
    """How to follow a queued issue fix (#3006). ``status`` lists the run's ledger row while it is
    queued (pending), uncapped. One that stalls (waiting) or fails is an attention row, listed only
    while it is among the ten newest, with a ``… N more`` line naming a longer listing under them
    (#3048, #3071). ``explain`` takes a pull request, and the issue's number is not one."""
    return (f"`hermes dk status --loop {loop['id']}` lists it while it is queued, and if it stalls "
            "or fails, while it is among the ten newest runs needing attention (the `… more` "
            "line under them names a longer listing)")


def _restart(loop: dict, issue: int, pr: int) -> int:
    from .. import fix_restart, gate
    if issue <= 0 or pr <= 0:
        print("--issue and --from-pr take a positive number")
        return 1
    try:
        head, outcome = fix_restart.enqueue(loop, issue, pr)
    except fix_restart.Refused as exc:
        print(f"#{issue}: not restarted from #{pr}: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - the queue's own failure, said as it is
        print(f"#{issue}: the restarted fix could not be queued: {type(exc).__name__}: {exc}")
        return 2
    if outcome in gate.SCHEDULED_OUTCOMES:
        print(f"#{issue}: fix queued from #{pr}'s head {head[:7]}, with its REJECT "
              f"rulings ({_follow(loop)})")
    else:
        print(f"#{issue}: a fix from #{pr}'s head {head[:7]} is already queued "
              f"or ran: {outcome}")
    return 0


def _batch(loop: dict, issue: int, batch: list[int]) -> int:
    from .. import fix_batch, gate
    names = ", ".join(f"#{n}" for n in batch)
    try:
        base, outcome = fix_batch.enqueue(loop, issue, batch)
    except fix_batch.Refused as exc:
        print(f"#{issue} with {names}: not queued: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - the queue's own failure, said as it is
        print(f"#{issue} with {names}: the batch could not be queued: {type(exc).__name__}: {exc}")
        return 2
    if outcome in gate.SCHEDULED_OUTCOMES:
        print(f"#{issue} with {names}: one fix queued from {loop['base']} at {base[:7]}, for "
              f"one PR that fixes all of them ({_follow(loop)})")
    else:
        print(f"#{issue} with {names}: this batch is already queued or ran: {outcome}")
    return 0


def add_fix(sub) -> None:  # noqa: ANN001
    """The ``fix`` subcommand's parser, registered by ``cli.register_cli``."""
    fix = sub.add_parser("fix", help="Restart an issue's fix from a closed PR whose ruled round "
                                     "failed (#2794), or fix related issues in one PR (#2565)")
    fix.add_argument("--loop", help="loop id (default: the only configured loop)")
    fix.add_argument("--issue", type=int, required=True,
                     help="the issue to fix (a batch's primary: its number names the branch)")
    fix.add_argument("--from-pr", type=int, dest="from_pr",
                     help="the closed PR to start from: its last head, with its REJECT rulings "
                          "as the must-do list")
    fix.add_argument("--with", type=int, action="append", dest="with_", metavar="ISSUE",
                     help="another issue the same PR fixes (repeat; at most 3 issues in all)")
    fix.set_defaults(func=cmd_fix)
