"""``hermes dk redrive``: run a recorded gate failure's event again (#3371)."""
from __future__ import annotations


def cmd_redrive(args) -> int:
    """Run the stored event of one gate failure again; ``redrive_action.perform`` decides."""
    from .. import redrive_action
    code, line = redrive_action.perform(args.event)
    print(line)
    return code


def add_redrive(sub) -> None:  # noqa: ANN001
    """The ``redrive`` subcommand's parser, registered by ``cli.register_cli``."""
    summary = ("Run a gate failure's stored event again, past the watchdog's three re-drives; "
               "the gate reads the live PR first, so an old event starts nothing")
    redrive = sub.add_parser("redrive", help=summary, description=summary)
    redrive.add_argument("event", metavar="ID",
                         help="the gate failure's id, as `explain` and the watchdog's alert print it")
    redrive.set_defaults(func=cmd_redrive)
