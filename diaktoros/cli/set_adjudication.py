"""``hermes dk set``'s adjudication change: ``--adjudicator-profile``/``--adjudicator-route``
turn ruling on, ``--adjudicator off`` turns it off (#1349, split from ``set_command``).
"""
from __future__ import annotations

import json
import re

from .. import (
    config,
    route_intent,
    route_rebind,
    routes,
)
from ..gate import shims as gate_shims
from . import as_seen
from . import common as cli_common
from ..config import credentials, install_marker
from ..config import settings_form


BOUND = ("loop", "if_config", "adjudicator_profile")     # all a bound ``set`` may be given


def unbound(args) -> str:
    """Why ``set`` refuses ``--if-config`` (``as_seen``, #3378) as it was given, or "". Asked
    before ``set`` does anything at all, the host-wide notice flags included.

    The flag is the wizard's "is this still the loop I showed" for turning adjudication on, and
    for nothing else ``set`` does. So it is refused without ``--adjudicator-profile``, and with
    any other flag beside it, whether or not that flag would change anything: the test is what
    was given, not what would differ. An empty value is not the flag left out (a caller's empty
    variable must not turn the binding off), and neither is anything that is not a SHA-256."""
    wanted = getattr(args, "if_config", None)
    if wanted is None:
        return ""
    if not re.fullmatch(r"[0-9A-Fa-f]{64}", wanted.strip()):
        return (f"refused: {as_seen.FLAG} takes the SHA-256 of the loop's config file, 64 hex "
                "digits, and was given something else (an empty value is not the flag left "
                "out); nothing written")
    if not getattr(args, "adjudicator_profile", None):
        return (f"refused: {as_seen.FLAG} goes with --adjudicator-profile: it binds turning "
                "adjudication on to the loop that was shown, and no other change; nothing written")
    defaults = getattr(args, "dk_set_defaults", None)
    if not defaults:              # not through `set`'s parser: what else was given is unknown
        return (f"refused: {as_seen.FLAG} was given to a `set` that cannot tell what else it "
                "was given; nothing written")
    beside = sorted("--" + dest.replace("_", "-") for dest, default in defaults.items()
                    if dest not in BOUND and getattr(args, dest, default) != default)
    if beside:
        return (f"refused: {as_seen.FLAG} binds turning adjudication on, alone, and "
                f"{', '.join(beside)} {'was' if len(beside) == 1 else 'were'} given beside it: "
                "make other changes in a second `set`; nothing written")
    return ""


FLAGS = ("adjudicator_profile", "adjudicator_route", "adjudicator")    # an adjudication change


def host_held(change) -> int:
    """``change()``, under the host's install lock. ``uninstall`` holds that lock for the whole
    of its run, and so do ``init`` and ``backup``; it takes neither the rebind nor the config
    lock, so nothing else keeps an uninstall out of a change to the loop it is removing
    (#3391 F6, #3407). With this, no uninstall begins while the change is being made, and a
    change does not begin while one runs: it is refused with nothing written. Taken first,
    outside the other two, the order ``init`` takes them in."""
    try:
        with install_marker.held():
            return change()
    except install_marker.Busy:
        print("refused: an `init`, `uninstall` or `backup` is running on this host right now. "
              "Wait for it, then run this again; nothing written")
    except install_marker.Unusable as exc:
        print(f"refused: {exc}. Remove it, then run this again; nothing written")
    return 2


def bound(args, busy) -> int:
    """``_bound`` under the host's install lock (``host_held``)."""
    return host_held(lambda: _bound(args, busy))


def _bound(args, busy) -> int:
    """``set --adjudicator-profile P --if-config SHA256``, all of it: the one change, on the
    loop whose config file was named, or nothing.

    Held from the first read to the last write are the two locks a config and a route write
    take, so no ``hermes dk`` verb changes the loop in between. And the loop the change is built
    from is parsed from the very bytes that were compared, not read a second time (#3391 F1: a
    loop loaded while the file was another, with the named file put back before the comparison,
    was written over it). ``busy(loop)`` is ``set``'s refusal while the adjudicator has a run in
    flight; it raises."""
    path = config.config_dir() / f"{args.loop}.json"
    with route_rebind.rebinding({"id": args.loop}), config.push_policy_lock():
        try:
            config.load_id(args.loop)             # the loader's own refusals, said as it says them
            seen = path.read_bytes()
            wrong = as_seen.changed(args, seen)
            loop = None if wrong else config.normalize(json.loads(seen), path)
            if loop is not None and loop["id"] != args.loop:
                raise config.ConfigError(f"{path}: loop ID does not match filename")
        except (OSError, ValueError, config.ConfigError) as exc:
            print(f"refused: no such loop: {exc}; nothing written")
            return 2
        if wrong:
            print(f"refused: {wrong}; nothing written")
            return 2
        busy(loop)
        plan = _check(args, loop)
        if not isinstance(plan, dict):
            return plan or 0
        if (rc := _write_on(plan, path, seen)):
            return rc
    return _after_on(plan)


def _check(args, loop: dict):
    """``set --adjudicator-profile P`` / ``--adjudicator-route NAME`` / ``--adjudicator off``,
    checked and not yet written (#1972): ``set`` writes it with ``_commit`` only once its other
    flags have passed their checks, so a refused check writes nothing (a route write after
    ``_commit`` can still refuse: #2212).

    Returns 2 when refused and 0 when there is nothing to change (both said here), or the
    plan ``_commit`` writes: its ``updated`` is the loop as the change leaves it.
    """
    current = dict(loop.get("adjudicator") or {})
    old_route = str(current.get("route") or "")
    plan = {"loop": loop, "old_route": old_route}
    if getattr(args, "adjudicator", None) == "off":
        if getattr(args, "adjudicator_profile", None) or getattr(args, "adjudicator_route", None):
            print("refused: --adjudicator off cannot be combined with --adjudicator-profile "
                  "or --adjudicator-route")
            return 2
        if not old_route:
            print(f"[{loop['id']}] adjudication already off")
            return 0
        seats = {seat: dict(cfg) for seat, cfg in loop["seats"].items()}
        adj_seat = seats.pop("adjudicator", None) or {}
        adj_seat.pop("login", None)
        if adj_seat:
            seats["adjudicator"] = adj_seat
        try:
            updated = config.normalize({**loop, "adjudicator": {}, "seats": seats})
        except config.ConfigError as exc:
            print(f"refused: {exc}")
            return 2
        return {**plan, "off": True, "updated": updated}

    d = settings_form.settings_defaults(cli_common._SETTINGS)
    profile = (str(getattr(args, "adjudicator_profile", None) or "").strip()
               or str(current.get("profile") or "") or d["adjudicator_profile"] or "default")
    route = (str(getattr(args, "adjudicator_route", None) or "").strip() or old_route
             or cli_common.routes_for(loop)["adjudicator"])
    try:
        updated = config.normalize({**loop, "adjudicator": {**current, "route": route,
                                                            "profile": profile}})
        config.webhook_host(updated.get("host"), required=True)
        credentials.verify_seats(updated, {"adjudicator"})
        cli_common._verify_routes(updated, {"adjudicator"})
        gate_shims.install(updated, dry_run=True, report=False)
    except config.ConfigError as exc:
        print(f"refused: {exc}")
        return 2
    if (updated.get("adjudicator") or {}) == current and routes.route(route):
        print(f"[{loop['id']}] adjudication already on (route {route}, profile {profile})")
        return 0
    return {**plan, "off": False, "updated": updated, "route": route, "profile": profile}


def _commit(plan) -> int:
    """Write a plan from ``_check`` (0 or None: nothing to change). On: the route is written
    the way ``init --adjudicator-route`` writes it (ownership check, intent record, shim) and the
    ``adjudicator`` block with it. Off: the route, its intent record and its shim go, and so does
    the block; the ledger's breach markers and rulings stay. A failed route write puts the
    config and the registry back.

    Either way the host's install lock is held (``host_held``), so no uninstall of the loop
    begins meanwhile. Turning it on also holds the lock every config write takes for the whole
    change and its rollback, as ``setup --add-fixer`` does (``_write_on``; a ``set`` bound with ``--if-config``
    goes through ``bound``, which holds it from the first read).
    """
    if not isinstance(plan, dict):
        return plan or 0    # None: no adjudication flag
    return host_held(lambda: _committed(plan))


def _committed(plan: dict) -> int:
    """``_commit``'s writes, on or off, with the host's install lock held."""
    loop, updated, old_route = plan["loop"], plan["updated"], plan["old_route"]
    path = config.config_dir() / f"{loop['id']}.json"
    if plan["off"]:
        with route_rebind.rebinding(loop):      # what a rollback restores, read under it (#2996 F5)
            previous_config, previous_route = path.read_bytes(), routes.route(old_route)
            try:
                cli_common._write_config(updated)
                routes.remove_route(old_route)
                route_intent.forget(loop, [old_route])
            except Exception as exc:
                try:
                    routes.restore_entries({old_route: previous_route})
                    cli_common._restore_config(path, previous_config)
                except Exception as rollback_exc:
                    print(f"ROLLBACK FAILED: {rollback_exc} — inspect {path} and route {old_route}")
                    return 2
                print(f"adjudication off FAILED: {exc}; config and route restored")
                return 2
        shims = gate_shims.remove({**loop, "seats": {}, "triage": {}, "observer": {}},
                                  [updated, *[other for other in config.all_loops()
                                              if other["id"] != loop["id"]]])
        print(f"[{loop['id']}] adjudication off: route {old_route} removed — a spent cap now "
              "writes only the breach marker (existing markers and rulings stay in the ledger)")
        for line in shims:
            print(f"  {line}")
        return 0

    with route_rebind.rebinding(updated), config.push_policy_lock():
        if (rc := _write_on(plan, path, None)):
            return rc
    return _after_on(plan)


def _write_on(plan: dict, path, seen: bytes | None) -> int:
    """Turning adjudication on, under both locks: the config, the route and its intent record
    as one change, put back if any of it fails. ``seen``: the config file the plan was built
    from, when the change is bound to it; the file must still be those bytes."""
    updated, old_route, route = plan["updated"], plan["old_route"], plan["route"]
    # Both callers hold the rebind lock already; taking it again here (it nests) keeps what a
    # rollback restores, the registry write and its record under it whoever calls, which
    # test_route_rebind and test_route_rebind_rollback hold every rebinder to.
    with route_rebind.rebinding(updated):
        previous_config = path.read_bytes()
        if seen is not None and previous_config != seen:
            print(f"refused: [{updated['id']}] was changed by something else while this was "
                  "being made, outside the lock; nothing written")
            return 2
        previous_routes = {name: routes.route(name)
                           for name in {route, *([old_route] if old_route else [])}}
        try:
            written = cli_common._write_config_locked(updated).read_bytes()
            cli_common._install_routes(updated, roles=("adjudicator",))
            route_intent.record_live(updated, [route])
        except Exception as exc:
            try:
                routes.restore_entries(previous_routes)
                cli_common._restore_config_locked(path, previous_config)
            except Exception as rollback_exc:
                print(f"ROLLBACK FAILED: {rollback_exc} — inspect {path} and route {route}")
                return 2
            print(f"adjudication install FAILED: {exc}; config and route restored")
            return 2
        # The locks hold off every writer that takes them. `uninstall` takes neither (#3391 F6):
        # it can delete the config while the route is being written, and this would then report
        # an adjudicator for a loop that is gone. So the file must still be the one written. If
        # it is not, the route is taken back and the config is left as the other writer made
        # it: putting the old file back would undo an uninstall.
        try:
            still = path.read_bytes()
        except OSError:
            still = None
        if still != written:
            try:
                route_intent.forget(updated, [route])
                routes.restore_entries(previous_routes)
            except Exception as rollback_exc:
                print(f"ROLLBACK FAILED: {rollback_exc} — inspect route {route}")
                return 2
            print(f"adjudication NOT turned on: [{updated['id']}] was "
                  f"{'removed' if still is None else 'changed'} by something else while its route "
                  "was being written. The route was taken back; the config is as that left it.")
            return 2
    return 0


def _after_on(plan: dict) -> int:
    """What follows the write, outside the locks: the old route, the gate shim, what to run."""
    loop, updated, old_route = plan["loop"], plan["updated"], plan["old_route"]
    route, profile = plan["route"], plan["profile"]
    print(f"[{loop['id']}] adjudication on: profile {profile}, route {route} written")
    if old_route and old_route != route:
        try:
            route_intent.forget(updated, [old_route])
            routes.remove_route(old_route)
            print(f"  old route {old_route} removed")
        except (OSError, ValueError) as exc:
            print(f"warning: old adjudicator route {old_route!r} remains; remove it manually: {exc}")
    shims_ok = cli_common._install_shims(updated)
    print("  no repo hook is needed: the loop wakes the adjudicator itself when the cap is spent")
    print(f"  next: hermes dk doctor --loop {loop['id']}")
    return 0 if shims_ok else 1


def freed(plan) -> str:
    """The adjudicator route a plan from ``_check`` gives up (turned off, or renamed), or "".
    ``_commit`` removes it before the observer's routes are written, so another route may take
    the name in the same ``set`` (#2168 review)."""
    if not isinstance(plan, dict) or not plan["old_route"]:
        return ""
    return plan["old_route"] if plan["off"] or plan["route"] != plan["old_route"] else ""
