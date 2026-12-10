"""How long a pull request waits on a loop that hears from the watchdog's sweep (#2991 step 2).

Such a loop has no webhook: a review starts at the watchdog's next run after the request. So
the shared job's interval is the loop's latency, and the places that describe the loop say it
(``init``, ``set``, ``doctor``). The job is the scheduler's: nothing here changes it. A slow
one gets the scheduler's own two commands to replace it, as ``doctor``'s cron remedies do.

``EVERY`` is what ``setup`` offers such a loop. A run that finds nothing changed reads no pull
request (``watch_quiet``), and a full sweep still runs about every quarter of an hour, so a
short interval costs a listing a run.
"""
from __future__ import annotations

from .. import config, doctor
from .cron_checks import _watchdog_schedule_minutes, watchdog_job

EVERY = "2m"
SLOW_MIN = 5                      # a job slower than this is told how to be replaced


def line(loop: dict) -> str:
    """One sentence on the wait, or ``""`` for a loop not on the sweep or a job that cannot be
    read (``doctor``'s ``cron:job`` check says what is wrong with that)."""
    if not config.sweep_ingress(loop):
        return ""
    job = watchdog_job(loop)
    if job is None:
        return ""
    minutes = _watchdog_schedule_minutes(loop)
    if minutes is None:
        return (f"the watchdog job runs on its own schedule ({doctor._schedule_label(job)}): a "
                "pull request waits for its next run")
    said = (f"the watchdog job runs every {minutes}m: that is the longest a pull request waits "
            "for this loop")
    if minutes <= SLOW_MIN:
        return said
    # ``hermes cron create`` only appends, so the old job goes first (``doctor.cron_replace_fix``).
    replace = (f"`hermes cron remove {doctor._job_ref(job, doctor.watchdog_job_name(loop))}`, then "
               f"{doctor.cron_fix(loop, doctor._job_deliver(job), EVERY)}")
    return (f"{said}. To shorten it: {replace}. A run that finds nothing changed reads no pull "
            "request, and every loop shares the job")
