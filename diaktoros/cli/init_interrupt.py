"""Taking ``hermes dk init`` back when it is interrupted (#2920).

Each of init's steps takes the earlier ones back when it fails. Ctrl-C is not a failure
(``KeyboardInterrupt`` is no ``Exception``), so it used to leave whatever had been written by
then: a config with some of its routes, shims or hooks. Since #2923 that loop is marked
unfinished and nothing runs it, but it still had to be taken back by hand or by ``setup``.

``take_back`` is what ``init`` now does about it, once, around all of its steps: it puts back
everything an install writes, in the reverse of the order it is written, and the caller
re-raises the interrupt. It needs no record of how far the install got, because each undo
restores what was there before the first write (``before``), which is right for a step that
never ran:

    hooks         the repo hooks at this loop's route URLs. init refuses to start when any
                  exist (``_stale_hooks_refusal``, checked under the install lock), so any
                  there now are this install's. Only looked for once the hook step began.
    gate shims    each file as it was: removed if it was not there, its bytes and mode put
                  back if it was. One that was there is never removed, whoever wrote it.
    routes        each put back to what it was before (absent, on a first install), with each
                  sharing loop's record of it, under the rebind lock, unless a rebind has
                  changed it since (``init_routes.take_back``, #2996 review F6).
    route intent  the plugin's own copy of those routes: the record as it was, or removed if
                  it was not there. Only forgetting the routes would leave an empty record.
    config        removed: init never runs over an existing one.

With the config gone, the marker goes too (``install_marker.marked``), and the next ``init``
or ``setup`` starts from clean. A step that cannot be undone is named, and the rest still are;
if the config is one of them the loop stays marked, and ``setup`` says how to take it back.

Nothing is undone once the marker is gone: the install had finished, and undoing a finished
install with no marker could leave an unmarked half of one. The interrupt then only stops the
command.

The rollback always ends. Every step is given a time and then ended (``shield.bounded``):
``STEP_LIMIT`` seconds for one on this host, which can wait on a lock another process holds
(the route registry's has no timeout), and ``HOOKS_LIMIT`` for the hooks, whose GitHub calls
have timeouts that do not cover what comes before the request (a credential, a cache
read). Past ``shield.GRACE`` seconds Ctrl-C ends it too. Either way it stops there: the step it was on
and the ones after it are named as not undone, the config among them, so the loop is still
marked, as after a death. The locks themselves are untouched: a normal install waits on
them as it always did.
"""
from __future__ import annotations

import os
import pathlib
import stat

from .. import config, gh, route_intent, util
from ..config import install_marker
from ..gate import shims as gate_shims
from . import common as cli_common
from . import init_routes
from .shield import GRACE, Stalled, bounded, shielded

STEP_LIMIT = 10.0     # seconds for one step on this host (a file, a lock) before it is ended
HOOKS_LIMIT = 120.0   # seconds for the hook step: a few GitHub calls, each with a timeout


def _remove_hooks(loop: dict, login: str | None) -> None:
    """Delete this loop's repo hooks, and read back that none is left."""
    login = login or loop.get("read_token")
    hooks, error = cli_common._loop_hooks(loop, login)
    if hooks is None:
        raise config.ConfigError(f"could not read the repo's hooks ({error})")
    failed = []
    for hook in hooks:
        _, error = gh.fetch(loop, f"/repos/{loop['repo']}/hooks/{hook['id']}", method="DELETE",
                            login=login)
        if error:
            failed.append(f"{hook['id']} ({error})")
    if failed:
        raise config.ConfigError("not deleted: " + ", ".join(failed))
    left, error = cli_common._loop_hooks(loop, login)
    if left is None:
        raise config.ConfigError(f"deleted, but the read-back failed ({error})")
    if left:
        raise config.ConfigError("still there after DELETE: "
                                 + ", ".join(str(hook["id"]) for hook in left))


ABSENT = None         # there was no such file
UNREAD = False        # something was there that is not a readable regular file: left alone


def _was(path: pathlib.Path):
    """``path`` before the install: ``(bytes, mode)``, ``ABSENT`` or ``UNREAD``."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ABSENT
    except OSError:
        return UNREAD
    if not stat.S_ISREG(info.st_mode):
        return UNREAD
    try:
        return path.read_bytes(), stat.S_IMODE(info.st_mode)
    except OSError:
        return UNREAD


def _put_back(path: pathlib.Path, was) -> None:
    """Make ``path`` what ``_was`` saw. Only a regular file is ever removed or replaced."""
    now = _was(path)
    if was is UNREAD or now is UNREAD or now == was:
        return
    if was is ABSENT:
        path.unlink()
    else:
        util.atomic_write(path, was[0], mode=was[1])


def before(loop: dict) -> dict:
    """What ``take_back`` puts back, read before the install's first write: the loop's
    route-intent record, and each gate shim file this install would write."""
    shims = {}
    for profile, script in gate_shims.wanted(loop):
        try:
            target = pathlib.Path(gate_shims.home_for(profile)) / "scripts" / script
        except config.ConfigError:
            continue                          # no home to write into: nothing to put back
        shims[target] = _was(target)
    return {"intent": _was(route_intent.path(loop)), "shims": shims}


def _restore_intent(loop: dict, was, names: list) -> None:
    if was is UNREAD:
        route_intent.forget(loop, names)     # what a failed step does: these routes, no more
    else:
        _put_back(route_intent.path(loop), was)


def _restore_shims(shims: dict) -> None:
    failed = []
    for target, was in shims.items():
        try:
            _put_back(target, was)
        except OSError as exc:
            failed.append(f"{target} ({exc})")
    if failed:
        raise config.ConfigError("not put back: " + ", ".join(failed))


def take_back(loop: dict, receipt, was: dict, *, hooks_as: str | None,
              hooking: bool, said: str = "init interrupted") -> None:
    """Undo an interrupted install of ``loop`` and say what happened. The interrupt is the
    caller's to re-raise. ``receipt`` is init's ``init_routes.Receipt``; ``was`` is
    ``before(loop)``; ``hooking``: the hook step had begun
    (``hooks_as`` is its login). ``said`` names another reason the install is being taken
    back whole (a loop that was to be born held and could not be, #3024)."""
    if not os.path.lexists(install_marker.path(loop["id"])):
        print("\ninit interrupted after the install had finished: the loop is installed.")
        return
    steps = [
        ("gate shims", lambda: _restore_shims(was["shims"])),
        ("routes", lambda: init_routes.take_back(loop, receipt)),
        ("route intent", lambda: _restore_intent(loop, was["intent"], receipt.names)),
        ("config", lambda: (config.config_dir() / f"{loop['id']}.json").unlink(missing_ok=True)),
    ]
    if hooking:
        steps.insert(0, ("hooks", lambda: _remove_hooks(loop, hooks_as)))
    names, failed, at = [what for what, _ in steps], [], 0
    try:
        with shielded():
            for at, (what, undo) in enumerate(steps):   # noqa: B007  read by the except below
                try:
                    with bounded(HOOKS_LIMIT if what == "hooks" else STEP_LIMIT):
                        undo()
                except Stalled:
                    raise
                except Exception as exc:
                    failed.append(f"{what}: {exc}")
    except (KeyboardInterrupt, Stalled) as stop:
        why = (f"{names[at]} was {stop}" if isinstance(stop, Stalled) else
               f"Ctrl-C ended it after more than {GRACE:g}s, on {names[at]}")
        print(f"\n{said}, and its rollback was stopped: {why}. NOT UNDONE: "
              + ", ".join(names[at:]) + ("; FAILED: " + "; ".join(failed) if failed else "")
              + ". The loop is still marked unfinished.")
        if isinstance(stop, Stalled):
            return                            # the first interrupt is the caller's to re-raise
        raise
    print(f"\n{said}. " + (
        "ROLLBACK FAILED — inspect before retrying: " + "; ".join(failed) if failed else
        f"What it had written was taken back ({', '.join(names)}); nothing is installed."))
