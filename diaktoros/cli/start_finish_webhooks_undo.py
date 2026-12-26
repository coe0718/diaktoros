"""Putting back what the wizard's webhooks part did (``start_finish_webhooks``, #3378).

``undo`` deletes the webhooks that part created, by the IDs GitHub gave when it made them
(``hooks_made``), and no other: a hook that posts to this loop's address and is not one of
those is named and left. It then sets the loop back onto the sweep with ``set``, bound to the
loop as the part left it, and only while it is that loop. A loop that had no address gets none
back from ``set`` (which takes no blank one), so the one the part gave it is taken off again
under the same locks a config write takes, and only from exactly the loop ``set`` left. Then
``apply`` puts the routes back. What could not be done is returned, each with its command.
"""
from __future__ import annotations

import json
import shlex

from .. import config, gh, route_rebind
from . import as_seen, host_lock
from . import common as cli_common


def state(lid: str, before: bytes, host: str, now: bytes | None = None) -> str:
    """Where the loop is against the one the part showed: ``"moved"`` (that loop, on webhooks
    at ``host``, nothing else different), ``"as it was"``, ``"other"`` or ``"unknown"``.
    ``now``: the loop's bytes already read, for a caller that then binds a change to them."""
    try:
        was, now = json.loads(before), json.loads(as_seen.read(lid) if now is None else now)
    except (ValueError, TypeError, OSError, config.ConfigError):
        return "unknown"
    if now == was:
        return "as it was"
    return "moved" if now == {**was, "host": host, "ingress": "repo-hooks"} else "other"


def _hooks(moved: dict, made: list, admin: str) -> list[str]:
    left, repo = [], moved["repo"]
    there, error = cli_common._loop_hooks(moved, admin)
    if there is None:
        left.append(f"the repository's webhooks could not be read ({error}): see `gh api "
                    f"repos/{repo}/hooks`")
    present = None if there is None else {hook["id"] for hook in there}
    for number in made:
        if present is not None and number not in present:
            continue                                    # already gone: `apply` took it back
        _, error = gh.fetch(moved, f"/repos/{repo}/hooks/{number}", method="DELETE", login=admin)
        if error:
            left.append(f"webhook {number} was not deleted ({error}): `gh api -X DELETE "
                        f"repos/{repo}/hooks/{number}`")
    for number in sorted((present or set()) - set(made)):
        left.append(f"webhook {number} posts to this loop's address and is not one this part "
                    "created, so it was left. If it should not be there: `gh api -X DELETE "
                    f"repos/{repo}/hooks/{number}`")
    return left


def _unhost(lid: str, seen: bytes, host: str) -> bool:
    """Take ``host`` back off a loop that had no address: the shown bytes are written back,
    under the locks, only over exactly that loop with the address added."""
    path, done = config.config_dir() / f"{lid}.json", []

    def change() -> int:
        with route_rebind.rebinding({"id": lid}), config.push_policy_lock():
            if json.loads(path.read_bytes()) == {**json.loads(seen), "host": host}:
                cli_common._restore_config_locked(path, seen)
                done.append(True)
        return 0
    try:
        host_lock.held(change)
    except (OSError, ValueError, config.ConfigError):
        return False
    return bool(done)


def undo(lid: str, seen: bytes, host: str, made: list, admin: str, verb) -> list[str]:
    was = json.loads(seen)
    old = was.get("host")
    left = _hooks({**was, "host": host, "ingress": "repo-hooks"}, made, admin)
    by_hand = (f"`hermes dk set --loop {lid} " + (f"--host {shlex.quote(old)} " if old else "")
               + "--ingress sweep`")
    try:        # one read: the bytes checked as moved are the bytes the `set` is bound to
        now = as_seen.read(lid)
    except (OSError, config.ConfigError):
        now = b""
    at = state(lid, seen, host, now)
    if at != "moved":
        if at != "as it was":
            left.append("the loop is no longer as this part left it, so it was not set back "
                        f"onto the sweep. Look first (`hermes dk status --loop {lid}`), then: "
                        f"{by_hand}")
        return left
    if verb("set", f"--loop={lid}", *([f"--host={old}"] if old else []), "--ingress=sweep",
            f"{as_seen.FLAG}={as_seen.digest(now)}"):
        return [*left, f"the loop was not set back onto the sweep: {by_hand}"]
    if not old and not _unhost(lid, seen, host):
        left.append(f"the loop is back on the sweep, but the address {host} is still recorded "
                    f"on it, and it had none: see `hermes dk status --loop {lid}`")
    if verb("apply", f"--loop={lid}"):
        left.append(f"its routes were not put back: `hermes dk apply --loop {lid}`")
    return left
