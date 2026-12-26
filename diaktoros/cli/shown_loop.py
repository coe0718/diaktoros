"""A change made on the loop that was shown, or not at all (``--if-config``, #3378).

The wizard shows a loop, waits for a yes, and then runs a verb. A verb reads the loop afresh,
so without a binding it changes whatever is there by then. ``run`` makes the verb's change under
the two locks a config write and a route write take, held from the first read to the verb's
last write and its rollback, on the loop parsed from the very bytes whose SHA-256 was named.
That loop is changed, or nothing is written.

The verb takes its loop from ``of`` and, while ``held``, writes with the ``_locked`` writers:
the config lock is not one a process can take twice. Keeping an uninstall out is not this
module's: that is the host's install lock (``host_lock``), which the verb holds around it.
"""
from __future__ import annotations

import json

from .. import config, route_rebind
from . import as_seen


def of(args) -> dict | None:
    """The loop a bound run is made on: the one parsed from the bytes that were compared.
    ``None`` on a run that is not bound, which loads the loop itself."""
    return getattr(args, "dk_shown_loop", None)


def held(args) -> bool:
    """Whether this run is a bound one, which holds the config lock around the verb."""
    return hasattr(args, "dk_shown_loop")


def run(args, change) -> int:
    """``change(args)`` under the rebind and config locks, on the loop ``--if-config`` named.
    2, with the reason said and nothing written, when the loop is not that one or does not
    load. The caller has checked the flag's own form."""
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
            return change(args)
        finally:
            del args.dk_shown_loop
