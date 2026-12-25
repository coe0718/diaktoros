"""A change to a loop that is there holds the host's install lock (#3407).

``uninstall`` runs wholly inside that lock (``install_marker.removing``), and so do ``init``,
``restore`` and ``backup``. It takes neither a loop's rebind lock nor the config lock, so those
two cannot keep an uninstall out of a change to the loop it is removing: the change could write
a route for a loop whose config had just gone, or put back a config the uninstall had deleted.

With the lock held by every command that changes a loop, no uninstall begins while one is being
made, and no change begins while an uninstall runs: it is refused with nothing written. It is
taken first, outside the rebind and config locks, the order ``init`` takes them in. A block
inside another in the same process holds the one lock, so a command run by another in-process
(the wizard, ``setup``) is not refused by its caller.
"""
from __future__ import annotations

import functools

from ..config import install_marker

BUSY = ("refused: an `init`, `uninstall` or `backup` is running on this host right now. "
        "Wait for it, then run this again; nothing written")


def held(change) -> int:
    """``change()`` under the host's install lock, or 2 with the reason said."""
    try:
        with install_marker.held():
            return change()
    except install_marker.Busy:
        print(BUSY)
    except install_marker.Unusable as exc:
        print(f"refused: {exc}. Remove it, then run this again; nothing written")
    return 2


def _dry(args) -> bool:
    return bool(getattr(args, "dry_run", False))


def exclusive(command=None, *, reads=_dry):
    """Decorate a ``cmd_*``: it runs under ``held`` unless ``reads(args)`` says this run only
    shows (a dry run by default), which nothing needs kept out for."""
    def wrap(func):
        def locked(args):
            return func(args) if reads(args) else held(lambda: func(args))
        # Not ``functools.wraps``: its ``__wrapped__`` is how ``cli`` knows a verb is already
        # behind the named-launch refusal (#2944), and this one is not.
        functools.update_wrapper(locked, func)
        del locked.__wrapped__
        locked.host_locked = True
        return locked
    return wrap(command) if command is not None else wrap
