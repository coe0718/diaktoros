"""Where a loop's events arrive, beyond what ``config`` itself holds (#2991).

``config.INGRESS_MODES`` names three: ``repo-hooks`` (a hook per seat on the repository),
``app-webhook`` (a GitHub App's own webhook, #1239) and ``sweep``, where nothing arrives at
all: the watchdog's sweep reads GitHub and delivers the loop's pull requests itself
(``watch_sweep_ingress``). The last two have no repo hooks on purpose.

These live here and not in ``config/__init__`` only for its size; they are re-exported there,
so callers write ``config.sweep_ingress(loop)``.
"""
from __future__ import annotations

INGRESS_MODES = ("repo-hooks", "app-webhook", "sweep")

# One help text for ``--ingress`` on ``init``, ``set`` and ``setup``, so they cannot drift.
INGRESS_HELP = ("where events arrive: repo-hooks (the default: per-loop repo hooks), app-webhook "
                "(a GitHub App's own webhook, --ingress-app; the loop then needs no repo hooks), "
                "or sweep (the watchdog's sweep delivers pull requests itself: no repo hooks and "
                "nothing GitHub has to reach; the loop needs the watchdog job)")


def has_fixer(loop: dict) -> bool:
    """Whether this loop has a fixer seat. A loop without one only reviews (#2965): it lists no
    ``fixers`` and has no ``seats.fixer``, and the pull requests it serves are its
    ``review_only`` authors'. Both must be absent: a loop that lists fixers and has lost its
    fixer seat is a broken loop with a fixer, and every check that names the fixer still does."""
    seats = loop.get("seats") if isinstance(loop.get("seats"), dict) else {}
    return bool(seats.get("fixer")) or bool(loop.get("fixers"))


def loop_seats(loop: dict) -> tuple[str, ...]:
    """The seats this loop has, in ``config.SEAT_KEYS`` order: the reviewer, and the fixer
    unless the loop only reviews (``has_fixer``). What is configured per seat (a profile, a
    route, a login, a credential) is asked of these, not of both names."""
    return ("reviewer", "fixer") if has_fixer(loop) else ("reviewer",)


def sweep_ingress(loop: dict) -> bool:
    """Whether this loop hears about pull requests from the watchdog's sweep and from nothing
    else: no repo hooks, and no address GitHub has to reach."""
    return loop.get("ingress") == "sweep"


def delivery_roles(loop: dict) -> tuple[str, ...]:
    """The seats whose routes a delivery is posted to, which ``doctor`` must find installed.

    For a loop on repo hooks they are the hooked roles. A loop on the sweep has no hooks and
    needs the same routes all the same: the sweep posts its deliveries to them. (A loop on its
    App's webhook is woken through the App's own route, which has its own check.)"""
    from . import hook_roles, triage_enabled
    if sweep_ingress(loop):
        return loop_seats(loop) + (("triage",) if triage_enabled(loop) else ())
    return hook_roles(loop)


def hookless(loop: dict) -> bool:
    """A loop with no repo hooks on purpose: its armed state is its own pause flag."""
    from . import app_ingress
    return app_ingress(loop) or sweep_ingress(loop)
