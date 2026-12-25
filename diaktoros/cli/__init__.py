"""``hermes dk`` — install, inspect and drive the loop from the CLI.

The plugin does not try to own the gateway. Everything the loop needs beyond its own scripts —
webhook routes, GitHub hooks, a cron entry — is written through the same config surfaces the
operator would touch by hand, so `hermes dk uninstall` is really just the inverse of
`init` and nothing lives in a place you cannot see.
"""

from __future__ import annotations

from ..config import settings_form
from . import checks as cli_checks
from . import install as cli_install
from . import lifecycle as cli_lifecycle
from . import operations as cli_operations
from . import reports as cli_reports
from . import apply_command
from . import fix_command
from . import identity_command
from . import redrive_command
from . import release_command
from . import set_parser
from . import settings as cli_settings
from . import setup_parser
from . import triage_command
from . import start_command
from . import try_command
from . import update as cli_update
# Every command lives in its own module with its parser (#676): register_cli below lists them in
# help order. `cli.cmd_*` stays usable through these re-exports; the parser dispatches to the
# module's own function, so patch a command there, never here.
from . import common as cli_common
# Constants, re-exported here for doctor, backup and gate_shims, which read them as cli.<NAME>.
from .common import (  # noqa: F401
    BRANCH_PUSH_REFUSAL,
    GATE_SCRIPT,
    SHARED_JOB_NAME,
    SHARED_JOB_NAMES,
    SHIM,
    SHIM_NAME,
    _ROUTE_PROMPT,
    _hook_route_name,
)
from .checks import (  # noqa: F401
    cmd_app_webhook,
    cmd_arm,
    cmd_create_apps,
    cmd_protect,
    cmd_corpus,
    cmd_doctor,
    cmd_onboard,
    cmd_selftest,
)
from .install import cmd_init  # noqa: F401
from .setup_command import cmd_setup  # noqa: F401
from .update import cmd_update  # noqa: F401
from .lifecycle import (  # noqa: F401
    cmd_backup,
    cmd_migrate,
    cmd_restore,
    cmd_uninstall,
)
from .operations import (  # noqa: F401
    cmd_cancel,
    cmd_cleanup,
    cmd_depends,
    cmd_drain,
    cmd_observer,
    cmd_continue,
    cmd_escalate,
    cmd_explain,
    cmd_list,
    cmd_ready,
    cmd_regression,
    cmd_retry,
    cmd_review,
    cmd_status,
    cmd_unstick,
)
from .reports import (  # noqa: F401
    cmd_calls,
    cmd_history,
    cmd_models,
    cmd_report,
    cmd_stats,
    cmd_trace,
)
from .apply_command import cmd_apply  # noqa: F401
from .identity_command import (  # noqa: F401
    cmd_fixer_push,
    cmd_identity,
)
from .settings import (  # noqa: F401
    cmd_settings,
    cmd_show,
)
from .set_command import cmd_set  # noqa: F401
from .triage_command import cmd_triage  # noqa: F401
from .try_command import cmd_try  # noqa: F401
from .start_command import cmd_start  # noqa: F401
from .fix_command import cmd_fix  # noqa: F401
from .release_command import cmd_release  # noqa: F401
from .redrive_command import cmd_redrive  # noqa: F401

# -- verbs ----------------------------------------------------------------------


# Every ``hermes dk`` command after ``list`` and ``init`` (those two need the settings), in the
# order help lists them: a new command adds its registrar here, and ``register_cli`` stays as is.
_COMMANDS = (
    start_command.add_start, try_command.add_try, setup_parser.add_setup, cli_operations.add_status, cli_reports.add_stats, cli_reports.add_calls,
    cli_reports.add_report, release_command.add_release,
    cli_operations.add_review, cli_operations.add_escalate, cli_operations.add_depends,
    fix_command.add_fix,
    cli_operations.add_regression, cli_operations.add_explain, cli_reports.add_history,
    cli_operations.add_ready,
    cli_reports.add_trace, cli_lifecycle.add_migrate, cli_lifecycle.add_backup,
    cli_lifecycle.add_restore, cli_checks.add_doctor, cli_checks.add_selftest,
    cli_checks.add_onboard, cli_update.add_update, cli_checks.add_corpus, cli_reports.add_models,
    set_parser.add_set, identity_command.add_identity, apply_command.add_apply,
    cli_settings.add_settings, cli_settings.add_show, cli_checks.add_arm, cli_checks.add_protect,
    cli_checks.add_app_webhook, cli_checks.add_create_apps, triage_command.add_triage,
    identity_command.add_fixer_push, cli_operations.add_retry, redrive_command.add_redrive, cli_operations.add_unstick,
    cli_operations.add_cancel,
    cli_operations.add_continue, cli_operations.add_drain, cli_operations.add_observer,
    cli_operations.add_cleanup, cli_lifecycle.add_uninstall,
)


def _refusing_named_launch(func):
    """``func`` behind the named-launch refusal (#2944, ``config.launch``): started from a named
    Hermes profile, a command prints what to run instead and exits 2 before it does anything."""
    def run(args) -> int:  # noqa: ANN001
        from .. import config
        from ..config import launch
        if name := launch.named(config.home()):
            print(launch.refusal(name))
            return 2
        return func(args)
    run.__wrapped__ = func
    return run


def _guard(parser) -> None:  # noqa: ANN001
    """Put every command of ``parser``, its subcommands' too, behind the named-launch refusal."""
    import argparse
    func = parser.get_default("func")
    if func is not None and not hasattr(func, "__wrapped__"):
        parser.set_defaults(func=_refusing_named_launch(func))
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in {id(p): p for p in action.choices.values()}.values():
                _guard(child)


def register_cli(ctx, settings: dict | None = None) -> None:
    """Wire ``hermes diaktoros`` and its short name ``hermes dk`` (``hermes review-loop`` went in
    v0.6.0, #1089).

    ``settings`` is the plugin-level settings form. It supplies the defaults a new loop starts
    from, and what ``apply`` pushes onto an existing loop; it never rewrites a loop behind the
    operator's back.
    """
    cli_common._SETTINGS = dict(settings or {})
    cli_common._CTX = ctx
    d = settings_form.settings_defaults(settings)
    # Both seats agreeing is the only case where a loop-level default says anything useful: when
    # they disagree the differing seat carries its value explicitly (see _init_seat_concurrency).
    both = settings_form.settings_loop_concurrency(d)

    def setup(parser) -> None:  # noqa: ANN001
        """Build the command's argparse tree.

        The framework hands this the parser for ``hermes dk`` itself — the subcommands are
        ours to create. (Claiming a subparsers action here compiles, loads, validates, and then
        quietly offers zero subcommands: ``hermes dk list`` is "unrecognized arguments".)
        """
        sub = parser.add_subparsers(dest="command", metavar="<command>")
        cli_common._PARSER = parser

        def _usage(_args) -> int:      # bare `hermes dk` prints the commands, not an error
            parser.print_help()
            return 0

        parser.set_defaults(func=_usage)
        cli_operations.add_list(sub)
        cli_install.add_init(sub, d, both)
        for add in _COMMANDS:                          # the rest, in help order
            add(sub)
        _guard(parser)                                 # a named launch is refused (#2944)

    summary = "Diaktoros — bounded, autonomous software maintenance: review, fix, triage"
    description = ("Configure, inspect and drive Diaktoros loops. Each loop is one JSON file under "
                   "~/.hermes/diaktoros.d/, and it drives two webhook routes, two GitHub hooks "
                   "and (optionally) one cron watchdog job.")

    # The full name last: a host that keeps one registration keeps that one.
    ctx.register_cli_command("dk", summary + " (short for `hermes diaktoros`)", setup,
                             description=description)
    ctx.register_cli_command("diaktoros", summary, setup, description=description)
