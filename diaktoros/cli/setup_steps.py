"""``ci_setup_steps`` on the command line (#670, review of #3092 F7): the exact names of the
workflow steps that count as setup for the infrastructure rerun (``ci_infra``), on every path
that sets a setting: ``init`` and ``setup`` (``--ci-setup-step``, else the plugin setting) and
``set`` (``--ci-setup-step`` replaces the list, ``--no-ci-setup-steps`` clears it). The form,
``apply``, ``show`` and the loop file's check are where every other setting's are.
"""
from __future__ import annotations

from ..config import lists

FLAG = "--ci-setup-step"
HELP = ("a workflow step, named exactly as GitHub shows it, that counts as setup: a PR job that "
        "failed there before any test ran is infrastructure, rerun once (#670); a step not "
        "listed is a test step, whatever its name (repeat it)")


def add(parser, *, replaces: bool = False) -> None:  # noqa: ANN001
    """The flag; with ``replaces`` (``set``) it replaces the list, and ``--no-ci-setup-steps``
    clears it."""
    if not replaces:
        parser.add_argument(FLAG, action="append", default=None, metavar="NAME",
                            help=HELP + " (default: the plugin setting, else none)")
        return
    group = parser.add_mutually_exclusive_group()
    group.add_argument(FLAG, action="append", default=None, metavar="NAME",
                       help=HELP + "; replaces the list")
    group.add_argument("--no-ci-setup-steps", action="store_true",
                       help="clear the list: only GitHub's own steps and the checkout, setup-* "
                            "and cache actions count as setup")


def init_value(args, d: dict) -> list[str]:  # noqa: ANN001
    """``init``'s list: the flags, else the plugin setting (``d``); checked, or ConfigError."""
    given = getattr(args, "ci_setup_step", None)
    return lists.check_ci_setup_steps(
        lists.split_check_names(d.get("ci_setup_steps")) if given is None else given, FLAG)


def setup_argv(args, d: dict) -> list[str]:  # noqa: ANN001
    """What ``setup`` hands ``init``: each name as asked, else the plugin setting's."""
    given = getattr(args, "ci_setup_step", None)
    names = lists.split_check_names(d.get("ci_setup_steps")) if given is None else given
    return [f"{FLAG}={name}" for name in names]


def set_change(args, loop: dict, changes: dict) -> None:  # noqa: ANN001
    """``set``: the new list into ``changes`` when it moves; ConfigError when it is refused."""
    if getattr(args, "ci_setup_step", None) is None and not getattr(args, "no_ci_setup_steps",
                                                                    False):
        return
    names = lists.check_ci_setup_steps([] if args.no_ci_setup_steps else args.ci_setup_step, FLAG)
    if names != (loop.get("ci_setup_steps") or []):
        changes["ci_setup_steps"] = names
