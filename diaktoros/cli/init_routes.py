"""``hermes dk init``'s routes as one undoable write (#1419, #2996 review F6).

init writes its routes under the host's rebind lock, and a later step (the gate shims, the repo
hooks, Ctrl-C) can still take the whole install back. That rollback used to put back a snapshot
of the routes read before the lock, outside it, and forget only this loop's intent record. Two
things went wrong:

* an App's route is shared (#1239): writing it also records it in every other loop that holds
  it (``route_intent._share``). The rollback put the registry back but left those records
  holding the failed install's entry, so the other loop's next heal put that entry back live;
* between the route step and the rollback another loop can complete a rebind of the same
  route. Putting the old snapshot back undid it until some later heal happened to repair it.

A ``Receipt`` keeps what the route step saw and wrote, all of it under the lock: the routes as
they were (``held``), the entries it wrote (``ours``) and each intent record it wrote, with its
bytes before (``records``). ``take_back`` then works under the lock too, and takes back only
what is still init's: a route still holding init's entry is put back to ``held``, and a sharing
loop's record still holding it has that one entry put back to what it was, the rest of the
record left as it now is (#2996 review F7). A route or record that holds
anything else was rebound since, and is left as it is. A sharing record that cannot be read or
written fails the take-back, named, and the App route is then left as init wrote it too, so the
two still agree and no heal puts init's entry back unreported (#2996 review F8). This loop's own record is not touched
here: the loop is going away, and each caller already removes or restores it.
"""
from __future__ import annotations

import json

from .. import route_intent, route_rebind, routes


class Receipt:
    """What init's route step saw and wrote; filled in by ``write``, read by ``take_back``."""

    def __init__(self, names):
        self.names = list(names)       # the loop's routes, as its config names them
        self.held = None               # name → entry before init (None: never locked, nothing written)
        self.ours = None               # name → the entry init wrote (None: not written yet)
        self.records = []              # (loop, record path, bytes before or None), as written


def write(loop: dict, receipt: Receipt, install, undo) -> list:
    """Under the rebind lock: run ``install()`` (the route writes, returning the names written)
    and record what it wrote. On a failure ``undo()`` runs under the same lock, with
    ``receipt.held`` read, and the failure is raised again (or ``undo``'s own, if it fails)."""
    with route_rebind.rebinding(loop):
        receipt.held = {name: routes.route(name) for name in receipt.names}
        try:
            names = list(install())
            registry = routes.all_routes()
            receipt.ours = {name: registry[name] for name in names
                            if isinstance(registry.get(name), dict)}
            route_intent.record_live(loop, names, replace=True, written=receipt.records)
        except Exception:
            undo()
            raise
        return names


def take_back(loop: dict, receipt: Receipt) -> None:
    """Put back the routes and the sharing loops' records init wrote that are still init's.

    Raises ``IntentError`` naming what could not be put back, after trying all of it."""
    if receipt.held is None:
        return                          # the route step never ran: nothing of init's to take back
    with route_rebind.rebinding(loop):
        put, kept = {}, []
        for name, before in receipt.held.items():
            if receipt.ours is None:    # interrupted inside the route step: all of it is init's
                put[name] = before
            elif name in receipt.ours and routes.route(name) == receipt.ours[name]:
                put[name] = before
            elif name in receipt.ours:
                kept.append(name)
        unrestored = _put_back_shared(loop, receipt)
        app = route_intent.routes_of(loop).get("app")
        # A sharing record still holding init's entry (#2996 review F8) keeps the App route with
        # it: put back alone, that loop's next heal would put init's entry back live, unreported.
        left = app if unrestored and app in put else None
        if left:
            del put[app]
        if put:
            routes.restore_entries(put)
    for name in kept:
        print(f"  route {name}: rebound since init wrote it, so left as it is")
    if unrestored:
        raise route_intent.IntentError(
            "could NOT put back the intent record(s) " + ", ".join(unrestored)
            + (f"; route {left} left as init wrote it, to match them: restore both by hand"
               if left else ""))


def _put_back_shared(loop: dict, receipt: Receipt) -> list[str]:
    """Each sharing loop's record init wrote, with its App entry put back to what it was, if it
    still holds init's (read under its lock). Only that one entry: a later rebind or forget of
    another route in the same record is that record's now, and is kept (#2996 review F7). The
    records that could not be read or put back, each with why: one that cannot be read may still
    hold init's entry (#2996 review F8)."""
    app, mine, unrestored = route_intent.routes_of(loop).get("app"), route_intent.path(loop), []
    for owner, target, before in reversed(receipt.records):
        if target == mine or app not in (receipt.ours or {}):
            continue                    # this loop's own record is each caller's to take back
        try:
            old = json.loads(before)["routes"].get(app) if before is not None else None
            with route_intent._lock(owner) as locked:
                current = route_intent.load(owner)   # unreadable: may still hold init's entry
                if not isinstance(current, dict) or current.get(app) != receipt.ours[app]:
                    continue            # rebound or forgotten since: that is the record's now
                rest = {name: entry for name, entry in current.items() if name != app}
                route_intent._write(locked, owner, rest if old is None else {**rest, app: old})
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                route_intent.IntentError) as exc:
            unrestored.append(f"{target} ({exc})")
    return unrestored
