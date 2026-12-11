"""A watchdog run that finds nothing to do for a loop, and stops (#2991 step 2).

A loop on ``ingress: sweep`` waits for the watchdog, so its job wants to run every couple of
minutes, and a full sweep reads every open pull request. Most runs would read them to learn
nothing. This is the cheap pass in between: after the listing, when nothing a sweep acts on can
have changed since the last full one, the run ends there. One job sweeps every loop, so every
loop is given it (the maintainer's decision in #2991): a job shortened for a sweep loop must
not make each webhook loop beside it read all its pull requests every two minutes.

"Nothing can have changed" is all of:

- the listing's fingerprint is the last full sweep's: each open pull request's number, head,
  ``updated_at``, draft flag and requested reviewers, with the loop's pause flag and arming
  time. A push, a request, a review, a comment and a label each move ``updated_at``;
- with triage on, the newest activity among the repository's issues is the same too
  (``_issues``): a new issue, a maintainer's reply and a label are work for a sweep, and the
  pull-request listing shows none of them;
- no delivery is still owed a decision, no seat has queued work, and the last sweep left
  nothing standing in its own record (``STANDING``: a stall alert, a stacked wait, ...);
- on a loop with webhooks, its reviewer is not a pending requested reviewer anywhere: the
  sweep delivers a request whose webhook was lost after a wait (#532), and that wait is a
  clock no fingerprint sees. (A sweep loop delivers a request at once, and what it delivered
  is the owed delivery above.);
- this run has said nothing (the health check, a healed route, a re-driven failure);
- the last full sweep read everything it meant to; and
- it was less than ``FULL_EVERY_S`` ago.

So a full sweep still runs at least that often however often the job fires: stall alerts and
every other time-based check keep the cadence a 15-minute job gave them. With the job at 15
minutes every run is a full sweep and nothing here applies.

Anything unknown is not quiet. A listing entry without ``updated_at`` cannot be fingerprinted,
an issues read that fails is no fingerprint, and the sweep is a full one.

A timestamp must also have settled (``SETTLE_S``). GitHub's ``updated_at`` is a whole second, so
a second change in the second of the first leaves it as it was: two comments, or, for the one
newest issue the issues read returns, another issue changing in that same second. A fingerprint
taken while that second could still be the current one would call the later change no change.
So a pull request or a newest issue updated in the last minute gives no fingerprint: runs are
full until it is older than that, and from then on any change carries a later second. The
minute is also the margin for this host's clock running ahead of GitHub's. A timestamp that
does not parse, or lies in the future, is no fingerprint either.

What a webhook loop gives up: on an install that runs the job faster than 12 minutes on
purpose, its clock-driven checks (stall alerts, a finished CI run whose webhook was lost) come
at the full sweep's cadence, not the job's. Anything that changes a pull request or, with
triage on, an issue still brings a full sweep on the next run.
"""
from __future__ import annotations

import hashlib
import json

from . import config, gh, review_kick, watch_mode, watch_sweep_ingress
from .util import iso_epoch

FULL_EVERY_S = 12 * 60            # under a 15-minute job's interval, so each of its runs is full
SETTLE_S = 60                     # an ``updated_at`` this recent may still gain a change unseen
KEY = "quiet"                     # in the watch state: {"at": <full sweep's clock>, "print": <hex>}
SEATS = ("reviewer", "fixer", "triage")
# What a sweep keeps in the watch state while something is unresolved, and re-reads each run:
# standing stall alerts (a stall that clears and returns must alert at once, so its mark has to
# be dropped by the run that no longer sees it), GitHub read alerts, a covered gate failure, a
# stacked pull request waiting on its parent, a stale approval. While any stands, no run is quiet.
STANDING = ("alerts", "github_alerts", "gate_failure_covered", "stacked_wait", "stale_approvals")


def _issues(loop: dict):
    """The newest activity among the repository's issues, as ``[number, updated_at]``; ``[]``
    for a loop with triage off (no issue is its work) or a repository with none; None when it
    cannot be read. One read: GitHub's issues listing, any state, newest update first, one
    entry. It counts pull requests as issues, which only makes the fingerprint move more."""
    if not config.triage_enabled(loop):
        return []
    newest = gh.api(loop, f"/repos/{loop['repo']}/issues?state=all&sort=updated&direction=desc"
                          "&per_page=1")
    if not isinstance(newest, list):
        return None
    if not newest:
        return []
    number, updated = (newest[0].get("number"), newest[0].get("updated_at")) \
        if isinstance(newest[0], dict) else (None, None)
    return [number, updated] if type(number) is int and isinstance(updated, str) else None


def _settled(stamp, now: float) -> bool:
    """Whether ``stamp`` is a time, and one old enough that no change still to come can share
    its second (``SETTLE_S``, the module's note)."""
    at = iso_epoch(stamp) if isinstance(stamp, str) else None
    return at is not None and at <= now - SETTLE_S


def fingerprint(loop_state, prs, issues=(), now: float | None = None) -> str | None:
    """What a sweep acts on in ``prs`` (and ``issues``, from ``_issues``), as one hash, or None
    when an entry cannot be read for it or has not settled (then nothing is called unchanged)."""
    now = watch_mode.now() if now is None else now
    if issues is None or (issues and not _settled(issues[1], now)):
        return None
    rows = []
    for pr in prs:
        if not isinstance(pr, dict):
            return None
        number, head, updated = pr.get("number"), (pr.get("head") or {}).get("sha"), pr.get("updated_at")
        if type(number) is not int or not (isinstance(head, str) and head) \
                or not _settled(updated, now):
            return None
        rows.append([number, head, updated, bool(pr.get("draft")), _asked(pr)])
    flag, armed_at = watch_sweep_ingress.snapshot(loop_state)
    rows.sort()
    return hashlib.sha256(json.dumps([rows, flag, armed_at, list(issues)]).encode()).hexdigest()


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
    if watch_mode.TEST:                   # test mode: every sweep acts now, as its waits are zero
        watch.pop(KEY, None)
        sweep.listing_print = None
        return False
    sweep.listing_print = fingerprint(sweep.st, sweep.prs, _issues(loop), sweep.now)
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
    if any(sweep.st.queue_items(seat) for seat in SEATS) or any(watch.get(key) for key in STANDING):
        return False
    hooked = not config.sweep_ingress(loop)
    for pr in sweep.prs:
        if review_kick.owed(loop, pr["number"], pr["head"]["sha"]):
            return False
        if hooked and review_kick.already_requested(loop, pr):
            return False                  # the lost-webhook wait (#532) is running, or may be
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
