"""The host's own notice destination (#3132): where a refused config is said when no loop can say it.

A refused loop config can't carry its own notice, so ``config_refused`` sends it through another
loop's observer, then through a snapshot of one. A host whose only loop never loaded with an
observer has neither. This is the operator's fallback for that case: one observer destination
for the whole host, set by the operator's own commands (``hermes dk set --host-notice-route``,
``init``, ``setup``, the settings form) and by nothing else, so the plugin trusts it as it trusts
a loop file. The gateway's route registry is never authority for it on its own: the route must
match what this file authorizes (``observer._target``), exactly as a loop's does.

It lives in ``$HERMES_HOME/diaktoros-host.json`` (``config.HOST_FILES["host_notice"]``) beside,
never in, ``diaktoros.d/``: any non-loop ``*.json`` there refuses the whole config. Both of its
names are new with #3132, so neither has a name from before the rename. It holds the gateway's
webhook host and the observer block (route, profile, platform), never a credential. Its route is
written like a loop's observer route, with an intent record in its own state directory
(``host_notice_state``), so ``remove`` and a re-``set`` find what the plugin wrote.

A notice through it is sent as a loop named ``HOST_ID`` (:func:`pseudo_loop`), whose repository is
the one the notice is about; its ledger is that state directory's.
"""
from __future__ import annotations

import json

from . import config, host_notice_route
from .config import blocks
from .util import atomic_write, log

HOST_ID = "host-notice"          # the loop id its notices are sent and recorded as
DEFAULT_ROUTE = "diaktoros-host-notice"
KEY = "notice"


class Unreadable(Exception):
    """The host settings file exists and can't be read: nothing overwrites it."""


def path():
    return config.host_path("host_notice")


def state_dir():
    return config.host_path("host_notice_state")


def _read_file() -> dict:
    file = path()
    try:
        raw = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise Unreadable(f"{file}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise Unreadable(f"{file}: not JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise Unreadable(f"{file}: not a JSON object")
    return data


def read() -> dict | None:
    """The destination as ``{"host", "observer"}``, or None when none is set or it is unusable
    (logged). Never raises: a notice that can't use it falls back to the watchdog's own line."""
    try:
        notice = _read_file().get(KEY)
    except Unreadable as exc:
        log(f"host notice destination unreadable: {exc}")
        return None
    if not notice:
        return None
    if not isinstance(notice, dict):
        log(f"host notice destination ignored: {KEY} is not a JSON object")
        return None
    observer = blocks.normalize_observer(notice.get("observer"))
    if not observer or observer.get("misconfigured"):
        log(f"host notice destination ignored: {observer.get('misconfigured') or 'no observer'}")
        return None
    try:
        host = config.webhook_host(notice.get("host"), required=True)
    except config.ConfigError as exc:
        log(f"host notice destination ignored: {exc}")
        return None
    return {"host": host, "observer": observer}


def pseudo_loop(repo: str = "") -> dict | None:
    """The loop a notice about ``repo`` is sent as, or None when no destination is set."""
    notice = read()
    if notice is None:
        return None
    return {"id": HOST_ID, "repo": repo, "host": notice["host"], "base": "main", "cap": 0,
            "state_dir": str(state_dir()), "observer": notice["observer"]}


def describe() -> str:
    """One line for ``status`` and ``set``'s summary."""
    try:
        raw = _read_file().get(KEY)
    except Unreadable as exc:
        return f"unreadable ({exc})"
    if not raw:
        return "not set"
    notice = read()
    if notice is None:
        return "set but unusable (see the log)"
    obs = notice["observer"]
    return f"route {obs['route']} ({obs['deliver']}, profile {obs['profile']}) via {notice['host']}"


def check(route: str, deliver: str, host: str, profile: str = "", also: tuple = ()) -> dict:
    """The entry ``set`` writes, checked: raises ValueError with what is wrong. ``also``: loops
    not written yet whose routes it must not take (``init``'s new loop, #3162 review F1)."""
    route, deliver = str(route or "").strip(), str(deliver or "telegram").strip() or "telegram"
    if not route:
        raise ValueError("a route name is required")
    if any(c.isspace() or c in "/\\" for c in route):
        raise ValueError(f"route {route!r}: no spaces or slashes")
    host_notice_route.refuse_taken(route, _own(), also)        # (#3162 review F1, F7)
    try:
        checked_host = config.webhook_host(host, required=True)
    except config.ConfigError as exc:
        raise ValueError(str(exc)) from exc
    observer = {"route": route, "deliver": deliver, "profile": str(profile or "default").strip()
                or "default"}
    return {"host": checked_host, "observer": observer}


def _own() -> dict:
    """What the destination's own route intent is recorded under."""
    return {"id": HOST_ID, "state_dir": str(state_dir())}


def write(entry: dict | None) -> None:
    """Store ``entry`` (from :func:`check`), or remove the destination with None. Other keys in
    the file are kept. Raises Unreadable rather than overwrite a file it can't read."""
    data = _read_file()
    if entry is None:
        data.pop(KEY, None)
    else:
        data[KEY] = entry
    file = path()
    file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(file, json.dumps(data, indent=2, sort_keys=True) + "\n", mode=0o600)


def install(entry: dict) -> str:
    """Write ``entry``'s route (a delivery-only observer route, as a loop's), its intent record
    and the host file, in that order, under the rebind lock; on a failure each step done is put
    back and ValueError says what failed. A moved route's old name is removed. What changed."""
    from . import prompts, route_intent, route_rebind, routes
    loop = {"id": HOST_ID, "repo": "", "host": entry["host"], "state_dir": str(state_dir()),
            "observer": entry["observer"]}
    before = read()
    old = (before or {}).get("observer", {}).get("route")
    name = entry["observer"]["route"]
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with route_rebind.rebinding(loop):
        host_notice_route.refuse_foreign(name, _own())      # again, now that nothing can move it
        existing = routes.route(name)
        try:
            written = routes.new_route(
                name, profile=entry["observer"]["profile"], prompt=prompts.OBSERVER,
                events=["pull_request"], script="observe.py", deliver=entry["observer"]["deliver"],
                deliver_only=True, host=entry["host"],
                description="Diaktoros host notices: a refused loop config no loop can report")
            route_intent.record(loop, {name: written})
            write(entry)
        except (OSError, ValueError, Unreadable, route_intent.IntentError) as exc:
            try:
                routes.restore_entries({name: existing})
            except (OSError, ValueError) as undo:
                raise ValueError(f"{exc}; ROLLBACK FAILED: {undo} — inspect route {name!r}") from undo
            raise ValueError(str(exc)) from exc
        kept = _drop_route(loop, old) if old and old != name else ""
    return f"host notice destination: {describe()}{kept}"


def clear() -> str:
    """Remove the destination, its route and its intent. What changed."""
    from . import route_rebind
    before = read()
    write(None)
    old = (before or {}).get("observer", {}).get("route")
    kept = ""
    if old:
        with route_rebind.rebinding(_own()):
            kept = _drop_route(_own(), old)
    return "host notice destination: removed" + (kept or (f" (route {old})" if old else ""))


def _drop_route(loop: dict, name: str) -> str:
    """Remove the destination's old route ``name`` and its intent, under the caller's rebind
    lock. Only while it is still the route this destination wrote (#3162 review F8): one that
    was replaced since is someone else's live subscription, and is left. ``""``, or what was
    left and why, for the operator."""
    from . import route_intent, routes
    try:
        live = routes.route(name)
        if live is not None and not host_notice_route.vouched(name, live, loop):
            route_intent.forget(loop, [name])
            return f"; route {name!r} left in place: it is no longer the one this destination wrote"
        routes.remove_route(name)
        route_intent.forget(loop, [name])
    except (OSError, ValueError, route_intent.IntentError) as exc:
        log(f"host notice: old route {name!r} not removed: {exc}")
        return f"; route {name!r} not removed ({type(exc).__name__})"
    return ""
