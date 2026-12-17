"""``hermes dk set --host-notice-*`` (#3132): the host notice destination, host-wide.

The same entry ``init``, ``setup`` and the settings form write: ``host_notice.check`` refuses a
bad route name, a loop's route name or no gateway host, and ``host_notice.install`` writes the
route, its intent and the host file, or puts each back.
"""
from __future__ import annotations

from .. import config, host_notice

FLAGS = ("host_notice_route", "host_notice_deliver", "host_notice_profile")


def given(args) -> bool:
    return bool(getattr(args, "host_notice_off", False)
                or any(getattr(args, name, None) not in (None, "") for name in FLAGS))


def default_host(explicit: str | None) -> str:
    """``--host``, else the current destination's, else the only readable loop's."""
    if explicit:
        return explicit
    current = host_notice.read()
    if current:
        return current["host"]
    try:
        loops, _skipped = config.readable_loops()
    except Exception:  # noqa: BLE001 - no default then: check() says a host is needed
        return ""
    hosts = {str(lp.get("host") or "") for lp in loops} - {""}
    return hosts.pop() if len(hosts) == 1 else ""


def apply(args) -> int:
    """Apply the flags: 0 when done, 2 when refused (said)."""
    if getattr(args, "host_notice_off", False):
        if any(getattr(args, name, None) for name in FLAGS):
            print("refused: --host-notice-off with another --host-notice-* flag")
            return 2
        try:
            print(host_notice.clear())
        except (OSError, host_notice.Unreadable) as exc:
            print(f"refused: host notice destination not removed: {exc}")
            return 2
        return 0
    current = (host_notice.read() or {}).get("observer") or {}
    route = args.host_notice_route or current.get("route") or host_notice.DEFAULT_ROUTE
    deliver = args.host_notice_deliver or current.get("deliver") or "telegram"
    profile = args.host_notice_profile or current.get("profile") or "default"
    try:
        entry = host_notice.check(route, deliver, default_host(getattr(args, "host", None)),
                                  profile)
        print(host_notice.install(entry))
    except ValueError as exc:
        print(f"refused: host notice destination: {exc}")
        return 2
    return 0


# -- init and setup: the same entry, from their flags or the form ----------------------------


def add_init_flags(parser, d: dict) -> None:  # noqa: ANN001
    """``init``'s (and ``setup``'s) host notice flags, defaulting to the form's values."""
    parser.add_argument("--host-notice-route", default=d.get("host_notice_route") or "",
                        help="host-wide route for a refused loop config no loop can report "
                             "(#3132; written with the loop's --host; blank: none)")
    parser.add_argument("--host-notice-deliver", default=d.get("host_notice_deliver") or "",
                        help="where the gateway delivers host notices (default: telegram)")


def for_init(args, loop: dict) -> dict | None | int:
    """The entry ``init`` installs after the loop, checked before anything is written: None for
    none asked, 2 when refused (said)."""
    route = str(getattr(args, "host_notice_route", "") or "").strip()
    if not route:
        return None
    try:
        return host_notice.check(route, getattr(args, "host_notice_deliver", "") or "telegram",
                                 loop.get("host") or "", also=(loop,))
    except ValueError as exc:
        print(f"refused: --host-notice-route: {exc}; nothing written")
        return 2


def install_for_init(entry: dict | None) -> None:
    """Install ``init``'s entry after the loop is written; a failure is said, the loop stands."""
    if entry is None:
        return
    try:
        print(f"  {host_notice.install(entry)}")
    except ValueError as exc:
        print(f"  host notice destination NOT set: {exc}; run `hermes dk set "
              f"--host-notice-route {entry['observer']['route']}` once it is fixed")


def apply_form(form: dict, loop: dict, dry_run: bool) -> int:
    """``apply``'s push of the form's host notice destination (#3132): nothing when the form
    leaves it blank or the host's already matches; else install it with the loop's gateway host.
    0, or 1 when it could not be set (said; the loop's own apply stands)."""
    route = str(form.get("host_notice_route") or "").strip()
    if not route:
        return 0
    current = host_notice.read() or {}
    deliver = (str(form.get("host_notice_deliver") or "").strip()
               or (current.get("observer") or {}).get("deliver") or "telegram")
    profile = (current.get("observer") or {}).get("profile") or "default"
    try:
        entry = host_notice.check(route, deliver, loop.get("host") or current.get("host") or "",
                                  profile)
    except ValueError as exc:
        print(f"  host notice destination NOT set: {exc}")
        return 1
    if _same(entry, current):
        return 0
    if dry_run:
        print(f"  would set the host notice destination: route {route} ({deliver})")
        return 0
    try:
        print(f"  {host_notice.install(entry)}")
    except ValueError as exc:
        print(f"  host notice destination NOT set: {exc}")
        return 1
    return 0


def _same(entry: dict, current: dict) -> bool:
    fields = ("route", "deliver", "profile")
    return (entry.get("host") == current.get("host")
            and all(entry["observer"].get(k) == (current.get("observer") or {}).get(k)
                    for k in fields))
