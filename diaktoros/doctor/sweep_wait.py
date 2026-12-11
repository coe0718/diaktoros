"""How long a pull request waits on a loop that hears from the watchdog's sweep (#2991 step 2).

Such a loop has no webhook: a review starts at the watchdog's next run after the request. So
the shared job's interval is the loop's latency, and the places that describe the loop say it
(``init``, ``set``, ``doctor``). The job is the scheduler's: nothing here changes it. A slow
one gets the scheduler's own two commands to replace it, as ``doctor``'s cron remedies do.

Nothing is said about a wait unless the job can be counted on to run: ``doctor``'s own checks
of the job and of its shim (``cron_checks``) both verify it. A job that is paused, disabled,
completed, runs something else or has no valid schedule bounds nothing, and saying its interval
would tell the operator a pull request waits two minutes on a loop that will never hear of one.
``trouble`` is what those checks found instead, for the same readers to say, and ``doubt`` is
what they could not tell. Every reader says one of the three: the wait, the trouble or the
doubt. None of them is silent about a job it cannot vouch for.

A stored schedule is still only what the job is set to do. Where this loop's own record proves
the scheduler has stopped firing it (``check_watchdog_last_run``: the last run is older than
twice the interval), that is trouble too and nothing is said about a wait. A loop the watchdog
has not swept yet has no such record either way, so the sentence says what it rests on: the
job running.

``EVERY`` is what ``setup`` offers such a loop. A run that finds nothing changed reads no pull
request (``watch_quiet``), and a full sweep still runs about every quarter of an hour, so a
short interval costs a listing a run.
"""
from __future__ import annotations

from .. import config, doctor
from .cron_checks import (
    _watchdog_schedule_minutes,
    check_cron_job,
    check_shim,
    check_watchdog_last_run,
    watchdog_job,
)

EVERY = "2m"
SLOW_MIN = 5                      # a job slower than this is told how to be replaced


def trouble(loop: dict) -> str:
    """Why the watchdog job cannot be counted on to sweep, in ``doctor``'s words, or ``""``.
    A check that is only unsure (one hand-made job on a one-loop install) is not trouble."""
    for check in (check_cron_job(loop), check_shim(loop), check_watchdog_last_run(loop)):
        if check.status in (doctor.MISMATCH, doctor.ABSENT):
            return f"{check.name}: {check.detail}"
    return ""


def doubt(loop: dict) -> str:
    """Why the job is neither known to run nor known to be broken, or ``""`` when it is one of
    those: a check ``doctor`` could only call unknown (a cron expression with no parser here to
    validate it, one hand-made job), or a verified job whose entry cannot be read. A reader
    with no wait to state and no trouble to name says this: silence would read as "it runs"."""
    if not config.sweep_ingress(loop) or line(loop) or trouble(loop):
        return ""
    for check in (check_cron_job(loop), check_shim(loop)):
        if check.status != doctor.VERIFIED:
            return f"{check.name}: {check.detail}"
    return "cron:job: its entry in the scheduler's store cannot be read"


def caveat(loop: dict) -> str:
    """What a reader says of the job when it has no wait to state: that it will not sweep this
    loop, or that it could not be verified to. ``""`` when ``line`` has the wait."""
    broken, unsure = trouble(loop), doubt(loop)
    if broken:
        return f"the watchdog job will not sweep this loop ({broken})"
    return f"the watchdog job could not be verified to run ({unsure})" if unsure else ""


def line(loop: dict) -> str:
    """One sentence on the wait, or ``""`` for a loop not on the sweep, and for a job that is
    not verified to run or cannot be read (``trouble`` and ``doctor`` say what is wrong)."""
    if not config.sweep_ingress(loop):
        return ""
    if any(check.status != doctor.VERIFIED for check in (check_cron_job(loop), check_shim(loop))):
        return ""
    if check_watchdog_last_run(loop).status == doctor.MISMATCH:    # set to run, and it has not
        return ""
    job = watchdog_job(loop)
    if job is None:
        return ""
    minutes = _watchdog_schedule_minutes(loop)
    if minutes is None:
        return (f"the watchdog job is set to run on its own schedule "
                f"({doctor._schedule_label(job)}): a pull request waits for its next run")
    said = (f"the watchdog job is set to run every {minutes}m: while it does, that is the longest "
            "a pull request waits for this loop")
    if minutes <= SLOW_MIN:
        return said
    # ``hermes cron create`` only appends, so the old job goes first (``doctor.cron_replace_fix``).
    replace = (f"`hermes cron remove {doctor._job_ref(job, doctor.watchdog_job_name(loop))}`, then "
               f"{doctor.cron_fix(loop, doctor._job_deliver(job), EVERY)}")
    return (f"{said}. To shorten it: {replace}. A run that finds nothing changed reads no pull "
            "request, and every loop shares the job")
