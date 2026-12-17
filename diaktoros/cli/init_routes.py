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

A route step interrupted while the registry could not be read does not know what it wrote. Its
App route is then judged by the sharing records, since a sharing loop's rebind records itself in
all of them: still at ``held``, the live entry is init's; all at the live entry, rebound since;
anything else is reported and the route left as it is (#3001 review F3). Every registry read
here is strict: ``routes.all_routes`` reads an unreadable registry as empty, which would read as
"nothing of init's live" or "no route before init" (#3001 review F1, F3).
"""
from __future__ import annotations

import contextlib
import json

from .. import config, observer, route_intent, route_rebind, routes
from . import set_host_notice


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
        registry = _registry()          # strict: unread, a live route would be held as missing
        receipt.held = {name: registry[name] if isinstance(registry.get(name), dict) else None
                        for name in receipt.names}
        try:
            names = list(install())
            registry = _registry()      # unread: ``undo`` below, not "init wrote nothing"
            receipt.ours = {name: registry[name] for name in names
                            if isinstance(registry.get(name), dict)}
            # what was just read strictly: ``record_live`` reads it again, best-effort (round 4)
            route_intent.record(loop, receipt.ours, replace=True, written=receipt.records)
        except Exception:
            undo()
            raise
        except BaseException:           # Ctrl-C: the interrupt rollback runs after the lock is let go
            if receipt.ours is None:    # so it needs what init wrote, to take back only that (#2999)
                receipt.ours = _written_so_far(receipt)
            raise
        return names


def _registry() -> dict:
    """The route registry, read strictly: ``{}`` if there is none, any other failure raised."""
    path = routes.subs_path()
    try:
        return routes._parse_for_write(path, path.read_bytes())
    except FileNotFoundError:
        return {}


def _written_so_far(receipt: Receipt) -> dict | None:
    """The routes init's interrupted route step had written: each one now live that differs
    from what it held, read under the lock. ``None`` (unknown: see ``_unread_app``) if the
    registry can't be read just then: ``routes.all_routes`` reads an unreadable registry as empty, which would
    say init wrote nothing and leave its routes live (#3001 review F1)."""
    try:
        registry = _registry()
    except Exception:                   # an interrupt is on its way out: keep it
        return None
    return {name: registry[name] for name in receipt.names
            if isinstance(registry.get(name), dict) and registry[name] != receipt.held.get(name)}


def take_back(loop: dict, receipt: Receipt) -> None:
    """Put back the routes and the sharing loops' records init wrote that are still init's.

    Raises ``IntentError`` naming what could not be put back, after trying all of it."""
    if receipt.held is None:
        return                          # the route step never ran: nothing of init's to take back
    app = route_intent.routes_of(loop).get("app")
    with route_rebind.rebinding(loop):
        try:
            registry = _registry()
        except Exception as exc:        # unread, a live route would look missing: init's to put back
            raise route_intent.IntentError(
                f"could NOT read the route registry to take init's routes back ({exc}): "
                "left as they are now, check them by hand") from exc
        live = {name: entry for name, entry in registry.items() if isinstance(entry, dict)}
        put, kept, unread = {}, [], "init"
        if receipt.ours is None and app in receipt.held:
            unread = _unread_app(loop, receipt, app, live.get(app))
        for name, before in receipt.held.items():
            if receipt.ours is None:    # interrupted, registry unread: only the App route can be
                if name != app or unread == "init":     # another loop's since (#3001 review F3)
                    put[name] = before
                elif unread == "rebound":
                    kept.append(name)
            elif name in receipt.ours and live.get(name) == receipt.ours[name]:
                put[name] = before
            elif name in receipt.ours:
                kept.append(name)
        unrestored, split = _put_back_shared(loop, receipt)
        # The sharing records still holding init's entry (#2996 review F8, F9) keep the App route
        # with them: put back alone, their next heal would put init's entry back live, unreported.
        left = app if unrestored and app in put else None
        if left:
            del put[app]
        if put:
            routes.restore_entries(put)
    for name in kept:
        print(f"  route {name}: rebound since init wrote it, so left as it is")
    if unread not in ("init", "rebound"):       # only an interrupt leaves ours unset: no records
        raise route_intent.IntentError(
            f"could NOT tell whether route {app} is still init's (its interrupted route step "
            f"could not read the registry, and {unread}): left as it is now, check it by hand")
    if unrestored:
        raise route_intent.IntentError(
            "could NOT put back the intent record(s) " + ", ".join(unrestored)
            + (f"; route {left} left as init wrote it, but the records disagree on it: "
               "restore them and it by hand" if left and split else
               f"; route {left} left as init wrote it, to match them: restore both by hand"
               if left else ""))


def _unread_app(loop: dict, receipt: Receipt, app: str, live) -> str:
    """Whose the live App route is, when the interrupted route step could not read what it wrote
    (#3001 review F3): ``"init"`` (put it back), ``"rebound"`` (a sharing loop's since: keep it),
    or why it cannot tell. Read under the rebind lock, so no rebind is half done. A sharing loop's
    rebind records the new entry in every record holding the route (``route_intent._share``)."""
    before = receipt.held.get(app)
    if live == before:
        return "init"                   # nothing of init's is live: putting it back is a no-op
    if any(target != route_intent.path(loop) for _, target, _ in receipt.records):
        return "it had begun recording it in the sharing loops"
    try:
        held = [record.get(app) for other in config.all_loops()
                if other.get("state_dir") and route_intent.routes_of(other).get("app") == app
                and route_intent.path(other) != route_intent.path(loop)
                for record in [route_intent.load(other)] if isinstance(record, dict) and app in record]
    except (config.ConfigError, route_intent.IntentError) as exc:
        return f"a sharing loop's record could not be read ({exc})"
    if all(entry == before for entry in held):
        return "init"                   # no sharing loop rebound it: the live entry is init's
    if all(entry == live for entry in held):
        return "rebound"
    return "the sharing loops' records disagree on it"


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


def add_flags(init, d) -> None:  # noqa: ANN001
    """``init``'s route flags: the optional adjudicator, observer and host notice routes (#3132)."""
    init.add_argument("--adjudicator-route", default="",
                      help="route name for the adjudicator (e.g. <id>-breach): setting it "
                           "turns adjudication on when the verdict cap is spent")
    init.add_argument("--adjudicator-login", default=None,
                      help="optional fourth GitHub account the ruling is also posted as (needs "
                           "--adjudicator-route and its own --token LOGIN=/path)")
    init.add_argument("--adjudicator-profile", default="",
                      help="Hermes profile for the adjudicator (default: the plugin setting, "
                           "else the launch profile)")
    init.add_argument("--observer-route", default="",
                      help="route name for the read-only observer feed "
                           "(default: <id>-observe)")
    init.add_argument("--observer-profile", default="",
                      help="Hermes profile the observer feed belongs to (its chat) — naming "
                           "one switches the feed on")
    init.add_argument("--observer-deliver", default="telegram",
                      help="where the gateway delivers the feed (telegram, discord, ...); "
                           "the feed never wakes an agent")
    init.add_argument("--observer-events", default="",
                      help="comma-separated transitions to send, from "
                           f"{','.join(observer.EVENTS)} (default: all)")
    init.add_argument("--observer-digest-min", type=int, default=0,
                      help="batch the feed into one message per this many minutes "
                           "(0 = one notice per transition)")
    init.add_argument("--observer-weekly-report", default="",
                      help="send the week's report to the feed once a week, at a weekday "
                           "and UTC time like 'mon 09:00' (default: none)")
    init.add_argument("--observer-urgent-route", default="",
                      help="second route for urgent notices (failed, held, escalation, ruling, "
                           "stall, conflict, uncertain); routine ones keep the main feed")
    init.add_argument("--observer-urgent-profile", default="",
                      help="profile for the urgent route (default: the observer profile)")
    init.add_argument("--observer-urgent-deliver", default="",
                      help="where the gateway delivers urgent notices (default: the feed's)")
    set_host_notice.add_init_flags(init, d)
