"""Taking ``hermes dk init`` back when it is interrupted (#2920).

Each of init's steps takes the earlier ones back when it fails. Ctrl-C is not a failure
(``KeyboardInterrupt`` is no ``Exception``), so it used to leave whatever had been written by
then: a config with some of its routes, shims or hooks. Since #2923 that loop is marked
unfinished and nothing runs it, but it still had to be taken back by hand or by ``setup``.

``take_back`` is what ``init`` now does about it, once, around all of its steps: it undoes
everything an install writes, in the reverse of the order it is written, and the caller
re-raises the interrupt. It needs no record of how far the install got, because each undo is
written to be right for a step that never ran:

    hooks         the repo hooks at this loop's route URLs. init refuses to start when any
                  exist (``_stale_hooks_refusal``, checked under the install lock), so any
                  there now are this install's. Only looked for once the hook step began.
    gate shims    the ones no other loop needs.
    routes        each put back to what it was before (absent, on a first install).
    route intent  the plugin's own copy of those routes: the record put back as it was
                  (``intent_record``, read before the first write), or removed if it was not
                  there. Only forgetting the routes would leave an empty record behind.
    config        removed: init never runs over an existing one.

With the config gone, the marker goes too (``install_marker.marked``), and the next ``init``
or ``setup`` starts from clean. A step that cannot be undone is named, and the rest still are;
if the config is one of them the loop stays marked, and ``setup`` says how to take it back.
"""
from __future__ import annotations

from .. import config, gh, route_intent, routes, util
from ..gate import shims as gate_shims
from . import common as cli_common
from .shield import shielded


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


UNREAD = False        # a record that is there and could not be read: never replaced or removed


def intent_record(loop: dict) -> bytes | None | bool:
    """The loop's route-intent record as it is now, for ``take_back`` to put back: its bytes,
    ``None`` when there is none (a first install), ``UNREAD`` when it is there and unreadable."""
    try:
        return route_intent.path(loop).read_bytes()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return UNREAD


def _restore_intent(loop: dict, before, names: list) -> None:
    target = route_intent.path(loop)
    if before is UNREAD:
        route_intent.forget(loop, names)     # what a failed step does: these routes, no more
    elif before is None:
        target.unlink(missing_ok=True)
    elif not target.is_file() or target.read_bytes() != before:
        util.atomic_write(target, before)


def take_back(loop: dict, previous_routes: dict, intent_before, *, hooks_as: str | None,
              hooking: bool) -> None:
    """Undo an interrupted install of ``loop`` and say what happened. The interrupt is the
    caller's to re-raise. ``hooking``: the hook step had begun (``hooks_as`` is its login)."""
    steps = [
        ("gate shims", lambda: gate_shims.remove(loop, [
            other for other in config.all_loops() if other["id"] != loop["id"]])),
        ("routes", lambda: routes.restore_entries(previous_routes)),
        ("route intent", lambda: _restore_intent(loop, intent_before, list(previous_routes))),
        ("config", lambda: (config.config_dir() / f"{loop['id']}.json").unlink(missing_ok=True)),
    ]
    if hooking:
        steps.insert(0, ("hooks", lambda: _remove_hooks(loop, hooks_as)))
    failed = []
    with shielded():
        for what, undo in steps:
            try:
                undo()
            except Exception as exc:
                failed.append(f"{what}: {exc}")
    print("\ninit interrupted. " + (
        "ROLLBACK FAILED — inspect before retrying: " + "; ".join(failed) if failed else
        f"What it had written was taken back ({', '.join(what for what, _ in steps)}); "
        "nothing is installed."))
