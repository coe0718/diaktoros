"""``hermes dk set``'s route writers: the observer's routes and an App's (split from
``set_command``). Each writes its route and its intent record under the loop's rebind lock, so
the self-heal never sees one without the other (#1419).
"""
from __future__ import annotations

from .. import (
    config,
    prompts,
    route_intent,
    route_rebind,
    routes,
)
from ..gate import shims as gate_shims
from . import common as cli_common


class Refused(Exception):
    """A ``set`` step refused and has said why; ``cmd_set`` returns 2 (#1349)."""


def observer_route(loop: dict, updated: dict, before: dict, after: dict,
                   destination_changed: bool) -> bool:
    """Write the observer's route and its intent when its destination moves; False when a
    shim could not be written."""
    shims_ok = True
    if destination_changed and after:
        name = after["route"]
        with route_rebind.rebinding(updated):
            existing = routes.route(name)       # under the lock: what a rollback restores (#2996 F5)
            try:
                host = config.webhook_host(updated.get("host"), required=True)
                written = routes.new_route(name, profile=config.seat_profile(updated, "observer"),
                                           prompt=prompts.OBSERVER,
                                           events=["pull_request"], script="observe.py",
                                           deliver=after["deliver"], deliver_only=True, host=host,
                                           description=f"{updated['repo']} — read-only observer feed")
            except (OSError, ValueError, config.ConfigError) as exc:
                print(f"observer route could not be reconciled; loop config unchanged: {exc}")
                raise Refused from exc
            try:
                route_intent.record(updated, {name: written})
            except (OSError, ValueError) as exc:
                # Without the record, self-heal would put the *old* route back: undo the route too.
                try:
                    routes.restore_entries({name: existing})
                except (OSError, ValueError) as rollback_exc:
                    print(f"ROLLBACK FAILED: {rollback_exc} — inspect route {name!r} manually")
                print(f"observer route intent could not be recorded; loop config unchanged: {exc}")
                raise Refused from exc
        shims_ok = cli_common._install_shims(updated)
    return shims_ok


def urgent_route(loop: dict, updated: dict, before: dict, after: dict, urgent_changed: bool,
                 shims_ok: bool) -> bool:
    """Write the observer's urgent route when it changes."""
    if urgent_changed and after.get("urgent_route"):
        urgent = after["urgent_route"]
        with route_rebind.rebinding(updated):
            try:
                host = config.webhook_host(updated.get("host"), required=True)
                written = routes.new_route(
                    urgent, profile=config.seat_profile(updated, "observer_urgent"),
                    prompt=prompts.OBSERVER, events=["pull_request"], script="observe.py",
                    deliver=after.get("urgent_deliver") or after["deliver"], deliver_only=True,
                    host=host, description=f"{updated['repo']} — read-only observer feed: urgent "
                                           "notices only")
                route_intent.record(updated, {urgent: written})
            except (OSError, ValueError, config.ConfigError) as exc:
                print(f"observer urgent route could not be reconciled; loop config unchanged: {exc}")
                raise Refused from exc
        shims_ok = cli_common._install_shims(updated) and shims_ok
    return shims_ok


def app_route(loop: dict, updated: dict, app_route: str) -> list:
    """Install the App's route with the config (#1239), both restored on failure; returns the
    shim lines to print."""
    shim_lines = []
    if app_route and app_route != config.app_route(loop):
        loop_file = config.config_dir() / f"{updated['id']}.json"
        with route_rebind.rebinding(updated):
            previous_config = loop_file.read_bytes()
            previous_route = routes.route(app_route)
            try:
                cli_common._write_config(updated)
                cli_common._install_routes(updated, roles=("app",))
                # The route runs gate_app.py from the default profile's scripts: without its shim
                # the gateway resolves no script and drops every delivery.
                shim_lines = gate_shims.install(updated, report=True)
                route_intent.record_live(updated, [app_route])
            except Exception as exc:
                try:
                    routes.restore_entries({app_route: previous_route})
                    cli_common._restore_config(loop_file, previous_config)
                except Exception as rollback_exc:
                    print(f"ROLLBACK FAILED: {rollback_exc} — inspect {loop_file} and route {app_route}")
                    raise Refused from rollback_exc
                print(f"App route install FAILED: {exc}; config and route restored")
                raise Refused from exc
    return shim_lines


def retire_routes(updated: dict, before: dict, after: dict, destination_changed: bool) -> None:
    """Remove the observer routes this change replaced; a failure only warns."""
    if before.get("urgent_route") and before["urgent_route"] != after.get("urgent_route"):
        try:
            route_intent.forget(updated, [before["urgent_route"]])
            routes.remove_route(before["urgent_route"])
        except (OSError, ValueError) as exc:
            print(f"warning: old urgent route {before['urgent_route']!r} remains; "
                  f"remove it manually: {exc}")
    if destination_changed and before.get("route") and before["route"] != after.get("route"):
        try:
            route_intent.forget(updated, [before["route"]])
            routes.remove_route(before["route"])
        except (OSError, ValueError) as exc:
            print(f"warning: old observer route {before['route']!r} remains; remove it manually: {exc}")
