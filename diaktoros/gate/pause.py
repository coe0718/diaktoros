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
    entry's claim, so no other sweep writes it meanwhile. Returns the entry as it now stands.
    So is one whose gate dropped the event or found a token refused (``refused.spent_nothing``).

    The gate records a deferral in the host's fallback ledger, not the loop's (round 3, F3), so
    that copy is looked for there too. Found, it is resolved as a duplicate of this entry, which
    keeps the payload and is re-driven later; one another sweep already resolved so counts."""
    if not int(entry.get("redrives") or 0) or entry.get("resolved"):
        return entry
    from .refused import spent_nothing
    if not spent_nothing(entry, began) and not _deferred_since(entry, began) and not _deferred_elsewhere(ledger, key, began):
        return entry
    try:
        ledger.update(key, {"redrives": int(entry["redrives"]) - 1})
    except Exception as err:  # noqa: BLE001 - the re-drive stays counted: the cap still holds
        log(f"re-drive refund failed for {key}: {type(err).__name__}: {err}")
        return entry
    return ledger.current(key) or entry


def _deferred_since(entry, began: float, duplicate_too: bool = False) -> bool:
    """Whether ``entry`` is a deferral recorded since ``began``, still open (or, with
    ``duplicate_too``, resolved only as a duplicate of the same event elsewhere)."""
    from .failures import DEFERRED, _is_duplicate
    return (isinstance(entry, dict) and entry.get("kind") == DEFERRED
            and float(entry.get("last_at") or 0) >= began
            and (not entry.get("resolved") or duplicate_too and _is_duplicate(entry)))


def _deferred_elsewhere(ledger, key: str, began: float) -> bool:
    """Whether the re-driven gate deferred into the fallback ledger; its open copy is resolved
    there as a duplicate of ``ledger``'s entry, so only that one alerts and is re-driven."""
    from .failures import fallback_ledger
    try:
        spare = fallback_ledger()
        if spare.path == ledger.path:
            return False
        copy = spare.entries().get(key)
        if not _deferred_since(copy, began, duplicate_too=True):
            return False
        if not copy.get("resolved"):
            spare.resolve(key, f"duplicate of the same event in {ledger.path}; handled there",
                          settle=False, duplicate_of=str(ledger.path))
    except Exception as err:  # noqa: BLE001 - unreadable: the re-drive stays counted
        log(f"re-drive deferral not found for {key}: {type(err).__name__}: {err}")
        return False
    return True
