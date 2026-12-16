"""Whose a route name is, before the host notice destination takes it (#3132).

``host_notice.install`` writes a delivery-only observer route under the name the operator gave.
Written over a name something else uses, it would take that route's gateway subscription. So a
name is refused unless it is provably free or already the host notice's own:

* a loop that loads names it (or one ``init`` is about to write, #3162 review F1);
* a loop file that does *not* load names it (#3162 review F7). The destination exists for the
  host whose config is refused, so that is the case that matters: the file is read raw, and
  when even that tells nothing (unreadable, not JSON, not a loop's shape) the name is refused
  too, because whose it is can't be established;
* the gateway's registry already holds a route of that name that the host notice's own intent
  record does not vouch for (same secret, as ``route_intent.recorded_ours`` asks of a loop's).

The same proof is asked before a route is *removed* (``vouched``, #3162 review F8): clearing or
moving the destination deletes its old route only while it is still the one it wrote.
"""
from __future__ import annotations

import json

from . import config, route_intent, routes


def names(loop) -> set:
    """Every route name a loop (loaded, or a refused file's raw JSON) owns: what
    ``route_intent.routes_of`` lists (both seats, the adjudicator, triage, the observer's, and
    the App's derived ingress route), the one spelling every route writer reads (#3162 review
    F7, round 3). Wider where a raw file may be half-written: an urgent route with no observer
    route beside it, and the route of an App named without the ingress mode, still count.
    Raises TypeError/AttributeError on a shape that is not a loop's."""
    found = set(route_intent.routes_of(loop).values())
    found.add(str((loop.get("observer") or {}).get("urgent_route") or ""))
    app = loop.get("ingress_app")
    if app:
        found.add(config.APP_ROUTE_PREFIX + str(app).lower().removesuffix("[bot]"))
    return found - {""}


def _raw_names(stem: str) -> set | None:
    """A loop file that doesn't load, read raw: its route names, or None when it tells nothing."""
    try:
        return names(json.loads((config.config_dir() / f"{stem}.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return None


def refuse_taken(route: str, own: dict, also: tuple = ()) -> None:
    """Raise ValueError saying why ``route`` can't be the host notice's. ``own``: the host
    notice's pseudo loop (id and state directory), whose intent record proves a live route its."""
    try:
        loops, skipped = config.readable_loops()
    except Exception as exc:  # noqa: BLE001 - whatever it is, no name can be shown free
        raise ValueError(f"can't tell whose route {route!r} is: the loop config can't be read "
                         f"({type(exc).__name__})") from exc
    for loop in [*also, *loops]:
        if route in names(loop):
            raise ValueError(f"route {route!r} is loop {loop.get('id')}'s: pick a name of its own")
    for stem, _why in skipped:
        raw = _raw_names(stem)
        if raw is None:
            raise ValueError(f"can't tell whether route {route!r} is {stem}.json's: that loop "
                             "file doesn't load and its routes can't be read. Repair or move it "
                             "first")
        if route in raw:
            raise ValueError(f"route {route!r} is named in {stem}.json, a loop file that doesn't "
                             "load now: pick a name of its own")
    refuse_foreign(route, own)


def refuse_foreign(route: str, own: dict) -> None:
    """Raise ValueError when the registry holds ``route`` and it is not the host notice's own."""
    try:
        live = routes.route(route)
    except (OSError, ValueError) as exc:
        raise ValueError(f"can't tell whose route {route!r} is: the route registry can't be "
                         f"read ({type(exc).__name__})") from exc
    if live is not None and not vouched(route, live, own):
        raise ValueError(f"route {route!r} already exists and is not one this destination "
                         "wrote: pick a name of its own, or remove that route first")


def vouched(route: str, live, own: dict) -> bool:
    """Does the destination's intent record vouch for the live entry ``route`` (same secret)?"""
    mine = route_intent.load_or_empty(own).get(route)
    secret = live.get("secret") if isinstance(live, dict) else None
    return bool(isinstance(mine, dict) and secret and mine.get("secret") == secret)
