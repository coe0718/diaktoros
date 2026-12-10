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

A ``Receipt`` keeps what the route step saw and wrote, all of it under the lock (an interrupted
route step too, #2999): the routes as
they were (``held``), the entries it wrote (``ours``) and each intent record it wrote, with its
bytes before (``records``). ``take_back`` then works under the lock too, and takes back only
what is still init's: a route still holding init's entry is put back to ``held``, and a sharing
loop's record still holding it has that one entry put back to what it was, the rest of the
record left as it now is (#2996 review F7). A route or record that holds
anything else was rebound since, and is left as it is. A sharing record that cannot be read or
written fails the take-back, named, and the App route is then left as init wrote it too, so the
two still agree and no heal puts init's entry back unreported (#2996 review F8). The sharing
records are put back all or none, so one that fails leaves none of the others holding the old
entry for its heal to put back over the route (#2996 review F9). This loop's own record is not touched
here: the loop is going away, and each caller already removes or restores it.
"""
from __future__ import annotations

import contextlib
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
        except BaseException:           # Ctrl-C: the interrupt rollback runs after the lock is let go
            if receipt.ours is None:    # so it needs what init wrote, to take back only that (#2999)
                receipt.ours = _written_so_far(receipt)
            raise
        return names


def _written_so_far(receipt: Receipt) -> dict | None:
    """The routes init's interrupted route step had written: each one now live that differs
    from what it held, read under the lock. ``None`` (all of it init's) if the registry can't be
    read just then: ``routes.all_routes`` reads an unreadable registry as empty, which would
    say init wrote nothing and leave its routes live (#3001 review F1)."""
    path = routes.subs_path()
    try:
        registry = routes._parse_for_write(path, path.read_bytes())
    except FileNotFoundError:
        registry = {}                   # no registry: nothing of init's is live
    except Exception:                   # an interrupt is on its way out: keep it
        return None
    return {name: registry[name] for name in receipt.names
            if isinstance(registry.get(name), dict) and registry[name] != receipt.held.get(name)}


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
        unrestored, split = _put_back_shared(loop, receipt)
        app = route_intent.routes_of(loop).get("app")
        # The sharing records still holding init's entry (#2996 review F8, F9) keep the App route
        # with them: put back alone, their next heal would put init's entry back live, unreported.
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
            + (f"; route {left} left as init wrote it, but the records disagree on it: "
               "restore them and it by hand" if left and split else
               f"; route {left} left as init wrote it, to match them: restore both by hand"
               if left else ""))


def _put_back_shared(loop: dict, receipt: Receipt) -> tuple[list[str], bool]:
    """Each sharing loop's record init wrote, with its App entry put back to what it was, if it
    still holds init's. Only that one entry: a later rebind or forget of another route in the same
    record is that record's now, and is kept (#2996 review F7).

    All of them or none (#2996 review F9): every record is locked and read first, and if one
    cannot be read (it may still hold init's entry, F8) none is written, so all still agree with
    the App route that ``take_back`` then leaves as init wrote it. A write that fails midway sets
    the ones already written back to init's entry. Returns the records that failed, each with
    why, and whether the records were left disagreeing (a failed write whose undo failed too)."""
    app, mine = route_intent.routes_of(loop).get("app"), route_intent.path(loop)
    if app not in (receipt.ours or {}):
        return [], False
    first = {}                          # target → (loop, bytes before init's first write)
    for owner, target, before in receipt.records:
        if target != mine:
            first.setdefault(str(target), (owner, target, before))
    unrestored, staged = [], []
    with contextlib.ExitStack() as held:
        for key in sorted(first):       # one order, so two take-backs cannot deadlock
            owner, target, before = first[key]
            try:
                old = json.loads(before)["routes"].get(app) if before is not None else None
                locked = held.enter_context(route_intent._lock(owner))
                current = route_intent.load(owner)   # unreadable: may still hold init's entry
            except _FAILED as exc:
                unrestored.append(f"{target} ({exc})")
                continue
            if isinstance(current, dict) and current.get(app) == receipt.ours[app]:
                rest = {name: entry for name, entry in current.items() if name != app}
                staged.append((owner, locked, current, rest if old is None else {**rest, app: old}))
            # else rebound or forgotten since: that is the record's now
        if unrestored:
            return unrestored, False    # none written: each still holds init's entry
        done = []
        for owner, locked, current, restored in staged:
            try:
                route_intent._write(locked, owner, restored)
            except _FAILED as exc:
                unrestored.append(f"{locked} ({exc})")
                break
            done.append((owner, locked, current))
        split = False
        for owner, locked, current in done if unrestored else ():
            try:
                route_intent._write(locked, owner, current)   # back to init's, with the rest
            except _FAILED as exc:
                unrestored.append(f"{locked} (put back, and could not be set to init's again: {exc})")
                split = True
    return unrestored, split


_FAILED = (OSError, ValueError, KeyError, TypeError, AttributeError, route_intent.IntentError)
