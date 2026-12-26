"""``triage --enable ... --if-config SHA256``: triage is turned on, or changed, only on the loop
that was shown (#3378).

The wizard shows a loop, waits for a yes, and then runs ``triage --enable``. ``triage`` reads
the loop afresh, so without the flag it changes whatever is there by then. With it the whole
change is made under the two locks a config write and a route write take, held from the first
read to the last write and its rollback, on the loop parsed from the very bytes whose SHA-256
was named: that loop gets its triage, or nothing is written. (The host's install lock, which
keeps an uninstall out, is ``cmd_triage``'s own: ``host_lock``.)

It goes with ``--enable`` and with nothing that is not that one change: not ``--disable``, not
``--dry-run``, and not ``--admin-token``, whose hook work talks to GitHub and is not done under
the config lock. An empty or malformed value is refused; it is not the flag left out, and
neither is an empty ``--admin-token``.
"""
from __future__ import annotations

import functools
import json
import re

from .. import config, route_rebind
from . import as_seen, host_lock

SHA256 = re.compile(r"[0-9a-f]{64}")
APART = (("disable", "--disable"), ("dry_run", "--dry-run"), ("admin_token", "--admin-token"))


def add(parser) -> None:  # noqa: ANN001
    as_seen.add(parser)
    parser.set_defaults(if_config=None)         # left out is not "": "" is refused


def wrong(args) -> str:
    """Why this use of ``--if-config`` is refused, before anything is read or written; "" when
    it is fine or was not given."""
    given = getattr(args, "if_config", None)
    if given is None:
        return ""
    if not SHA256.fullmatch(str(given).strip().lower()):
        return (f"refused: {as_seen.FLAG} takes the SHA-256 of the loop's config file, 64 hex "
                "digits; nothing written")
    if not args.enable:
        return (f"refused: {as_seen.FLAG} binds turning triage on: give --enable with it; "
                "nothing written")
    # Given, not truthy: an empty ``--admin-token`` is not the flag left out (#3440).
    beside = [flag for name, flag in APART if getattr(args, name, None) not in (None, False)]
    if beside:
        return (f"refused: {as_seen.FLAG} binds the one change that turns triage on, and "
                f"{', '.join(beside)} was given beside it; run that apart. Nothing written")
    return ""


def shown(args) -> dict | None:
    """The loop a bound run is made on: the one parsed from the bytes that were compared.
    ``None`` on a run that is not bound, which loads the loop itself."""
    return getattr(args, "dk_shown_loop", None)


def held(args) -> bool:
    """Whether this run is a bound one, which holds the config lock around ``cmd_triage``."""
    return hasattr(args, "dk_shown_loop")


def bound(command):
    """Decorate ``cmd_triage``: a run with ``--if-config`` is checked, then made under the
    rebind and config locks on the loop that was named. Any other run is as it was."""
    def run(args) -> int:
        if getattr(args, "if_config", None) is None:
            return command(args)
        if (why := wrong(args)):
            print(why)
            return 2
        path = config.config_dir() / f"{args.loop}.json"
        with route_rebind.rebinding({"id": args.loop}), config.push_policy_lock():
            try:
                config.load_id(args.loop)         # the loader's own refusals, said as it says them
                seen = path.read_bytes()
                changed = as_seen.changed(args, seen)
                loop = None if changed else config.normalize(json.loads(seen), path)
                if loop is not None and loop["id"] != args.loop:
                    raise config.ConfigError(f"{path}: loop ID does not match filename")
            except (OSError, ValueError, config.ConfigError) as exc:
                print(f"refused: no such loop: {exc}; nothing written")
                return 2
            if changed:
                print(f"refused: {changed}; nothing written")
                return 2
            args.dk_shown_loop = loop
            try:
                return command(args)
            finally:
                del args.dk_shown_loop
    # Not ``functools.wraps``: ``__wrapped__`` is how ``cli`` knows a verb is already behind
    # the named-launch refusal (#2944), and this one is not.
    functools.update_wrapper(run, command)
    del run.__wrapped__
    return run


def command(*, reads):
    """``cmd_triage``'s two wrappers as one: the host's install lock outside (``host_lock``;
    not for a run that only shows, ``reads``), and inside it a bound run's own locks."""
    return lambda func: host_lock.exclusive(reads=reads)(bound(func))
