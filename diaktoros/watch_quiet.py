"""A watchdog run that finds nothing to do for a loop on the sweep, and stops (#2991 step 2).

A loop on ``ingress: sweep`` waits for the watchdog, so its job wants to run every couple of
minutes, and a full sweep reads every open pull request. Most runs would read them to learn
nothing. This is the cheap pass in between: after the listing, when nothing a sweep acts on can
have changed since the last full one, the run ends there.

"Nothing can have changed" is all of:

- the listing's fingerprint is the last full sweep's: each open pull request's number, head,
  ``updated_at``, draft flag and requested reviewers, with the loop's pause flag and arming
  time. A push, a request, a review, a comment and a label each move ``updated_at``;
- no delivery is still owed a decision, and no seat has queued work;
- this run has said nothing (the health check, a healed route, a re-driven failure);
- the last full sweep read everything it meant to; and
- it was less than ``FULL_EVERY_S`` ago.

So a full sweep still runs at least that often however often the job fires: stall alerts and
every other time-based check keep the cadence a 15-minute job gave them. With the job at 15
minutes every run is a full sweep and nothing here applies.

Anything unknown is not quiet. A listing entry without ``updated_at`` cannot be fingerprinted,
and the sweep is a full one.

A loop on webhooks is never given a quiet pass: its job's cadence is its operator's choice of
how often every check runs (#2991, open question there).
"""
from __future__ import annotations

import hashlib
import json

from . import config, review_kick, watch_mode, watch_sweep_ingress

FULL_EVERY_S = 12 * 60            # under a 15-minute job's interval, so each of its runs is full
KEY = "quiet"                     # in the watch state: {"at": <full sweep's clock>, "print": <hex>}
SEATS = ("reviewer", "fixer", "triage")


def fingerprint(loop_state, prs) -> str | None:
    """What a sweep acts on in ``prs``, as one hash, or None when an entry cannot be read for
    it (then nothing is called unchanged)."""
    rows = []
    for pr in prs:
        if not isinstance(pr, dict):
            return None
        number, head, updated = pr.get("number"), (pr.get("head") or {}).get("sha"), pr.get("updated_at")
        if type(number) is not int or not (isinstance(head, str) and head) \
                or not (isinstance(updated, str) and updated):
            return None
        rows.append([number, head, updated, bool(pr.get("draft")), _asked(pr)])
    flag, armed_at = watch_sweep_ingress.snapshot(loop_state)
    rows.sort()
    return hashlib.sha256(json.dumps([rows, flag, armed_at]).encode()).hexdigest()


def _asked(pr: dict) -> list[str]:
    users = [str(who.get("login")) for who in pr.get("requested_reviewers") or []
             if isinstance(who, dict)]
    teams = ["team:" + str(team.get("slug")) for team in pr.get("requested_teams") or []
             if isinstance(team, dict)]
    return sorted(users + teams)


def quiet(sweep) -> bool:
    """Whether this run may stop after its listing. Takes the listing's fingerprint for
    ``remember`` either way, and forgets the last full sweep when the answer is no: only a full
    sweep that finishes makes the next run eligible again."""
    loop, watch = sweep.loop, sweep.watch
    sweep.listing_print = fingerprint(sweep.st, sweep.prs) if config.sweep_ingress(loop) else None
    last = watch.pop(KEY, None)
    if sweep.listing_print is None or not isinstance(last, dict) or sweep.lines:
        return False
    if sweep.health is not None and (sweep.health.alerted or sweep.health.failing):
        return False
    at = watch_mode.valid_clock(last.get("at"), sweep.now)
    if at is None or sweep.now - at >= FULL_EVERY_S or last.get("print") != sweep.listing_print:
        return False
    if watch_mode.valid_clock(watch.get("armed_since"), sweep.now) is None:
        return False                      # its first armed sweep is never a quiet one
    if any(sweep.st.queue_items(seat) for seat in SEATS):
        return False
    for pr in sweep.prs:
        if review_kick.owed(loop, pr["number"], pr["head"]["sha"]):
            return False
    watch[KEY] = last                     # still the last full sweep: the next run measures from it
    return True


def remember(sweep) -> None:
    """A full sweep is finishing: the next run may be a quiet one if this one read everything
    (no review read failed, no mergeability was still unknown)."""
    complete = not (sweep.pr_failures or sweep.unjudged or sweep.unknown)
    mark = getattr(sweep, "listing_print", None)
    if complete and mark is not None:
        sweep.watch[KEY] = {"at": sweep.now, "print": mark}
    else:
        sweep.watch.pop(KEY, None)
