"""``hermes dk fix``: an operator's issue-fix commands (#2794).

``--issue N --from-pr M`` restarts issue N's fix from closed PR M's last head, after M's ruled
round failed (``fix_restart``). Operator-only: it runs on the host, never from GitHub.
"""
from __future__ import annotations


def cmd_fix(args) -> int:
    """Queue the restarted fix, or say why not. Exit 0 when queued (or already queued), 1 when
    refused, 2 when the loop can't be chosen or the queue failed."""
    from .. import fix_restart, gate
    from .operations import _one_loop
    loop = _one_loop(args)
    if loop is None:
        return 2
    if args.issue <= 0 or args.from_pr <= 0:
        print("--issue and --from-pr take a positive number")
        return 1
    try:
        head, outcome = fix_restart.enqueue(loop, args.issue, args.from_pr)
    except fix_restart.Refused as exc:
        print(f"#{args.issue}: not restarted from #{args.from_pr}: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - the queue's own failure, said as it is
        print(f"#{args.issue}: the restarted fix could not be queued: {type(exc).__name__}: {exc}")
        return 2
    if outcome in gate.SCHEDULED_OUTCOMES:
        print(f"#{args.issue}: fix queued from #{args.from_pr}'s head {head[:7]}, with its REJECT "
              f"rulings (`hermes dk explain --loop {loop['id']} --pr {args.issue}` follows it)")
    else:
        print(f"#{args.issue}: a fix from #{args.from_pr}'s head {head[:7]} is already queued "
              f"or ran: {outcome}")
    return 0


def add_fix(sub) -> None:  # noqa: ANN001
    """The ``fix`` subcommand's parser, registered by ``cli.register_cli``."""
    fix = sub.add_parser("fix", help="Restart an issue's fix from a closed PR whose ruled round "
                                     "failed (#2794)")
    fix.add_argument("--loop", help="loop id (default: the only configured loop)")
    fix.add_argument("--issue", type=int, required=True, help="the issue to fix again")
    fix.add_argument("--from-pr", type=int, required=True, dest="from_pr",
                     help="the closed PR to start from: its last head, with its REJECT rulings "
                          "as the must-do list")
    fix.set_defaults(func=cmd_fix)
