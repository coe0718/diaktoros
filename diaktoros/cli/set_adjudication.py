"""``hermes dk set``'s adjudication change: ``--adjudicator-profile``/``--adjudicator-route``
turn ruling on, ``--adjudicator off`` turns it off (#1349, split from ``set_command``).
"""
from __future__ import annotations

from .. import (
    config,
    route_intent,
    route_rebind,
    routes,
)
from ..gate import shims as gate_shims
from . import as_seen
from . import common as cli_common
from ..config import credentials
from ..config import settings_form


def unbound(args, loop: dict, alone: bool = True) -> str:
    """Why ``set`` refuses ``--if-config`` (``as_seen``, #3378), or "". The flag is the wizard's
    "is this still the loop I showed" for turning adjudication on, and for nothing else ``set``
    does: with no ``--adjudicator-profile`` it is refused, and with another setting beside it
    (``alone=False``: ``set`` found one). A file that is already another is refused at once, so
    nothing is checked or said about a loop the person did not see; the comparison that counts
    is the one ``_commit`` makes under the write lock."""
    if not getattr(args, "if_config", ""):
        return ""
    if not alone:
        return (f"refused: {as_seen.FLAG} binds turning adjudication on, alone: drop the other "
                "settings, or make them in a second `set`; nothing written")
    if not getattr(args, "adjudicator_profile", None):
        return (f"refused: {as_seen.FLAG} goes with --adjudicator-profile: it binds turning "
                "adjudication on to the loop that was shown, and no other change; nothing written")
    wrong = as_seen.changed(args, as_seen.read(loop["id"]))
    return f"refused: {wrong}; nothing written" if wrong else ""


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


def _commit(plan, args=None) -> int:
    """Write a plan from ``_check`` (0 or None: nothing to change). On: the route is written
    the way ``init --adjudicator-route`` writes it (ownership check, intent record, shim) and the
    ``adjudicator`` block with it. Off: the route, its intent record and its shim go, and so does
    the block; the ledger's breach markers and rulings stay. A failed route write puts the
    config and the registry back.

    ``args``: with ``--if-config`` (``as_seen``, #3378), turning it on is refused unless the
    config file is the one named, compared under the lock every config write takes and held to
    the end of the change, as ``setup --add-fixer`` holds it.
    """
    if not isinstance(plan, dict):
        return plan or 0    # None: no adjudication flag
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

    route, profile = plan["route"], plan["profile"]
    names = {route, *([old_route] if old_route else [])}
    with route_rebind.rebinding(updated), config.push_policy_lock():
        previous_config = path.read_bytes()
        wrong = as_seen.changed(args, previous_config)
        if wrong:
            print(f"refused: {wrong}; nothing written")
            return 2
        previous_routes = {name: routes.route(name) for name in names}
        try:
            cli_common._write_config_locked(updated)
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
