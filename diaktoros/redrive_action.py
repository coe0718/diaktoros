"""Run a recorded gate failure's event again, by hand (#3371): ``hermes dk redrive ID``.

The watchdog re-drives a failed reviewer or fixer event three times and then stops. GitHub can
redeliver most events, but not one the host recovered itself, which has no delivery there. Its
payload is kept with the failure, so this runs the same gate on it, as the sweep does. The gate
reads the live PR first, so an old event at a replaced or reviewed head starts nothing.
"""
from __future__ import annotations

import time
import uuid

from . import config, gate
from .gate import failures, pause, refused


def _find(event: str) -> tuple[dict | None, failures.Ledger | None]:
    """The loop and ledger holding ``event`` (an open entry first), or ``(None, None)``."""
    loops, _unreadable = config.readable_loops()
    places = [(loop, failures.loop_ledger(loop)) for loop in loops if loop.get("state_dir")]
    places.append((None, failures.fallback_ledger()))
    found = [(loop, ledger, entry) for loop, ledger in places
             if isinstance(entry := ledger.entries().get(event), dict)]
    if not found:
        return None, None
    loop, ledger, entry = min(found, key=lambda hit: bool(hit[2].get("resolved")))
    # The host's own ledger holds events of any loop: this one's is its repo's.
    return loop or next((at for at in loops if at["repo"] == entry.get("repo")), None), ledger


def _refusal(loop: dict | None, ledger: failures.Ledger, event: str, entry: dict) -> str:
    """Why this event cannot be run now, or ``""``. Read before the claim."""
    if entry.get("resolved"):
        return f"already settled: {entry.get('resolution') or 'resolved'}"
    if (entry.get("kind") == failures.CORRUPT or not entry.get("redrivable")
            or ledger.payload(event) is None):
        if entry.get("kind") == failures.CORRUPT:
            return "that entry is an unreadable ledger, not an event"
        return failures.not_driven({**ledger.with_payload_state(event, entry), "redrives": 0})
    if (paused := pause.paused_now()) is not None:
        from .state import migrate
        return f"nothing runs during {migrate.describe(paused)}; try again when it ends"
    if loop is None:
        return ""
    armed, why = gate.hooks_read(loop)
    if armed is False:
        return f"the loop is paused; `hermes dk arm --loop {loop['id']}` resumes it"
    # As the watchdog has it: an unread hook list is not a pause, a damaged pause flag may be one.
    if armed is None and config.hookless(loop):
        return f"{why} (`hermes dk arm --loop {loop['id']}`)"
    return ""


def perform(event: str) -> tuple[int, str]:
    """``(exit code, line)``: 0 the event completed, 1 it failed again, 2 nothing was run."""
    loop, ledger = _find(event)
    if ledger is None:
        return 2, f"no gate failure {event}: `hermes dk explain` names a PR's open ones"
    if why := _refusal(loop, ledger, event, ledger.current(event)):
        return 2, f"not run: {why}"
    me = uuid.uuid4().hex
    entry, why = refused.claim_by_hand(ledger, event, me, time.time())
    if why:
        return 2, f"not run: {why}"
    try:
        outcome = failures.redrive(ledger, event, str(entry.get("gate")), failures.SCRIPTS_DIR)
    finally:
        ledger.release(event, me, said=False)
    now = ledger.current(event)
    what = f"{entry.get('gate')} on {'#' + str(entry['pr']) if entry.get('pr') else 'no PR'}"
    if now.get("resolved"):
        return 0, f"{what}: {outcome}"
    if refused.dropped_last(now):
        return 2, f"{what}: {outcome}"
    return 1, f"{what}: {outcome}: {now.get('error') or 'no reason recorded'}"
