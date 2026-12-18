"""The gate's side of the pause (#431, #1053), split out of ``failures``, which is at its size cap.

While a migration holds the install, or a backup copies it, a delivery does nothing and is
recorded as deferred, then re-driven once the pause ends. The check is held through the gate's
whole run (``migrate.admitting``, #1053 review F2), so a backup that starts meanwhile waits for
the run before it copies. Neither function ever raises: a check that cannot be made acts, as an
unreadable marker always has.
"""
from __future__ import annotations

import contextlib
from collections.abc import Callable

from ..util import log


def _held():
    try:
        from ..state import migrate
        return migrate.admit()
    except Exception as err:  # noqa: BLE001
        log(f"migration marker check failed: {type(err).__name__}: {err}")
        return None, contextlib.ExitStack()


def run_admitted(main: Callable[[], None]) -> dict | None:
    """Run ``main`` unless the install is paused, holding the check until it returns; what
    holds the install (``migrate.paused``) when ``main`` did not run, else ``None``."""
    paused, hold = _held()
    with hold:
        if paused is None:
            main()
    return paused


def paused_now() -> dict | None:
    """What holds the install now, not held: for a re-drive about to be claimed (#1053 review,
    F3), whose gate takes its own hold when it runs."""
    paused, hold = _held()
    hold.close()
    return paused


def refund_deferred(ledger, key: str, entry: dict, began: float) -> dict:
    """A re-drive whose gate found the install paused and deferred again (a backup that started
    after the re-drive was claimed, #1053 review round 2, F3) did not run the gate: the re-drive
    it was claimed with is given back, so the cap counts only gate runs. The sweep owns the
    entry's claim, so no other sweep writes it meanwhile. Returns the entry as it now stands."""
    from .failures import DEFERRED
    if (entry.get("kind") != DEFERRED or entry.get("resolved")
            or float(entry.get("last_at") or 0) < began or not int(entry.get("redrives") or 0)):
        return entry
    try:
        ledger.update(key, {"redrives": int(entry["redrives"]) - 1})
    except Exception as err:  # noqa: BLE001 - the re-drive stays counted: the cap still holds
        log(f"re-drive refund failed for {key}: {type(err).__name__}: {err}")
        return entry
    return ledger.current(key) or entry
