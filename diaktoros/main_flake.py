"""Rerun main's failed CI jobs once when the failure looks like a flake, before a red-main notice
(#1784, ``main_flake_rerun``, off unless set).

A flaky test on main sent a ``main_red`` notice blaming whatever merged last (#1778: one timeout in
the 3.11 shard, green in the 3.14 shard of the same run and on a rerun by hand). With the setting
on, ``main_check.sweep`` first asks ``decide`` about the failed required checks at main's head. A
check counts as a flake when either:

* every failing test in it also ran in a passed required job at the same head (a sibling shard or
  Python version) and passed there; or
* every failure in it is a timeout: the job hit its time limit, or each failure's traceback is a
  ``TimeoutExpired``/``TimeoutError``.

When every failed check is one, the host reruns the failed jobs of each workflow run once
(``POST /actions/runs/{id}/rerun-failed-jobs``) as a maintainer whose token the loop holds (never a
seat's login) and sends nothing yet. A rerun that comes back green sends one routine ``main_flaked``
notice naming the test(s), so flakes are counted rather than lost; a second red sends ``main_red``
as before, saying a rerun was tried. Never on a PR, once per main head, and anything it cannot read
is no flake: the notice goes out as today.

Which tests failed and passed is read from the jobs' log text, which the tests write to (#2865):
a test that prints a pass can make a real failure look like a flake. What that buys is one rerun
before the notice, never a silenced red: a second red sends ``main_red`` all the same.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import time

from . import ci, ci_tests, config, gh, gh_text, main_check

TESTS_MAX = 10
# How long a rerun may take to show at the head before a red read of the old jobs counts as red.
RERUN_WAIT_S = 2 * 3600
_BANNER = re.compile(r"^(?:\S+Z )?(?:FAIL|ERROR): test\w* \([\w.]+\)")
_END = re.compile(r"^(?:\S+Z )?(?:={20,}|Ran \d+ tests? in )")
_TIMEOUT = re.compile(r"\b(?:TimeoutExpired|TimeoutError|timed out)\b")


@dataclass
class Decision:
    """What ``main_check.sweep`` does with a red main head: ``notice`` (with ``note`` added to the
    ``main_red`` outcome), ``rerun`` (``record`` it, no notice) or ``wait`` (a rerun under way).
    ``keep`` is said in the outcome whole, never cut for length: a flake verdict and the log-text
    caveat it rests on (#2865 review, F8)."""
    action: str
    note: str = ""
    record: dict = field(default_factory=dict)
    keep: str = ""


def rerun_login(loop: dict) -> str:
    """Who reruns: the first listed maintainer (``maintainers``, #1222) the loop holds a token for,
    never a seat's login; '' when there is none."""
    tokens = {str(name).lower() for name in (loop.get("tokens") or {})}
    seats = {str((seat or {}).get("login") or "").lower()
             for seat in (loop.get("seats") or {}).values() if isinstance(seat, dict)}
    seats.add(config.triage_login(loop).lower())
    for login in config.listed_maintainers(loop):
        if login in tokens and login not in seats:
            return login
    return ""


def timeouts(log: str) -> bool:
    """Every unittest failure in ``log`` is a timeout, and there is at least one."""
    blocks, current = [], None
    for line in log.splitlines():
        line = ci_tests._ANSI.sub("", line)
        if _BANNER.match(line):
            current = [line]
            blocks.append(current)
        elif current is not None:
            if _END.match(line):
                current = None
            else:
                current.append(line)
    return bool(blocks) and all(_TIMEOUT.search("\n".join(block)) for block in blocks)


def _failed_job(loop: dict, view: ci.CIState, name: str, head: str, runs: dict):
    """``(run id, conclusion, log)`` of a failed check that is an Actions job of this repository at
    ``head``; None when it is not one, or anything is unreadable. A log over ``LOG_LIMIT`` is
    unreadable too: ``gh_text.read_text`` keeps only its tail, and a failure cut off above the tail
    must not let the rest pass for a flake (#2285). One byte past the limit is read to tell."""
    job_id = view.ids.get(name)
    if type(job_id) is not int:
        return None
    job = ci_tests._job_at_head(loop, job_id, head, runs)
    if job is None:
        return None
    log = gh_text.read_text(loop, f"/repos/{loop['repo']}/actions/jobs/{job_id}/logs",
                       login=loop.get("read_token"), limit=ci_tests.LOG_LIMIT + 1)
    if not log or len(log.encode()) > ci_tests.LOG_LIMIT:
        return None                               # no log, or only its tail (#2285)
    return job["run_id"], job.get("conclusion"), log


def flake(loop: dict, view: ci.CIState, head: str) -> dict | None:
    """``{"runs", "tests", "why"}`` when every failed required check at ``head`` looks like a
    flake, else None."""
    required = config.required_checks(loop)
    if not required or not view.failed:
        return None
    runs, tests, why, passed, checked = set(), set(), set(), None, {}
    for name in view.failed:
        found = _failed_job(loop, view, name, head, checked)
        if found is None:
            return None
        run_id, conclusion, log = found
        failing = {test for test, result in ci_tests.parse(log).items() if result in ("FAIL", "ERROR")}
        if conclusion == "timed_out" or timeouts(log):
            why.add("timed out")
            tests |= failing or {f"{name} (timed out)"}
        else:
            passed = ci_tests.read(loop, view, required, head) if passed is None else passed
            if not failing or any(passed.get(test) != "ok" for test in failing):
                return None
            why.add("passed in a sibling job")
            tests |= failing
        runs.add(run_id)
    return {"runs": sorted(runs), "tests": sorted(tests)[:TESTS_MAX], "why": " / ".join(sorted(why))}


def decide(loop: dict, memory: dict, view: ci.CIState, head: str, now: float | None = None) -> Decision:
    """What to do about a red main ``head`` before its ``main_red`` notice (see the module)."""
    if not config.main_flake_rerun(loop):
        return Decision("notice")
    now = time.time() if now is None else now
    tried = memory.get("rerun")
    if isinstance(tried, dict) and tried.get("head") == head:
        return _after_rerun(tried, view, now)
    who = rerun_login(loop)
    if not who:
        return Decision("notice", " (main_flake_rerun is on, but the loop holds no maintainer "
                                  "token that is not a seat's: no rerun was tried.)")
    found = flake(loop, view, head)
    if found is None:
        return Decision("notice")
    for run_id in found["runs"]:
        gh.api(loop, f"/repos/{loop['repo']}/actions/runs/{run_id}/rerun-failed-jobs",
               method="POST", login=who)
        if gh.last_error():
            return Decision("notice", keep=f" It looked like a flake ({found['why']}; {LOG_SOURCE}),"
                                           f" but the rerun of run {run_id} failed: "
                                           f"{gh.last_error()[:60]}.")
    ids = sorted(i for i in (view.ids.get(name) for name in view.failed) if type(i) is int)
    return Decision("rerun", record={**found, "head": head, "ids": ids, "checks": list(view.failed),
                                     "at": now, "by": who})


def _after_rerun(tried: dict, view: ci.CIState, now: float) -> Decision:
    """A red read of a head whose failed jobs were rerun: ``wait`` while only the jobs that were
    rerun show red, inside RERUN_WAIT_S; else a notice whose note says what this red is (#2284).
    "Failed again" only when a check the rerun covered shows red under a new check-run id; a red
    from a check it never covered (one still pending when it was decided), an id that cannot be
    read, or a rerun that never showed is said as that, not as the rerun failing; after the wait,
    a rerun that showed in part (a covered check under a new id, perhaps still running) is said
    as that, not as one that never showed (#2554)."""
    old = set(tried.get("ids") or ())
    covered = tried.get("checks")              # None: a record from before #2284 names no checks
    again, other, unread = [], [], []
    for name in view.failed:
        check_id = view.ids.get(name)
        if type(check_id) is not int:
            unread.append(name)
        elif check_id not in old:
            (again if covered is None or name in covered else other).append(name)
    tried_ = " A rerun of the failed jobs was tried"
    if again:
        return Decision("notice", f"{tried_}, and it failed again.")
    if other:
        return Decision("notice", f"{tried_}; this red is from {ci._names(other)}, which it "
                                  "did not rerun.")
    if unread:
        return Decision("notice", f"{tried_}; whether it failed again could not be read (no "
                                  f"check-run id for {ci._names(unread)}).")
    if now - (tried.get("at") or 0) < RERUN_WAIT_S:
        return Decision("wait")                   # still the jobs that were rerun
    hours = RERUN_WAIT_S // 3600
    # A covered check under a new id is the rerun showing (#2554): part of it is there, so it is
    # not said to have never shown; one still pending is said to be in progress.
    shown = [name for name in covered or () if type(view.ids.get(name)) is int
             and view.ids[name] not in old]
    if shown:
        running = [name for name in shown if name in view.pending]
        progress = f" (still in progress: {ci._names(running)})" if running else ""
        return Decision("notice", f"{tried_}; after {hours} hours part of it had shown at this "
                                  f"head{progress}, but {ci._names(view.failed)} still showed "
                                  "its red from before the rerun.")
    return Decision("notice", f"{tried_}, but it had not shown at this head after {hours} hours.")


def flaked_outcome(tried: dict) -> str:
    """The ``main_flaked`` notice's words for a rerun that came back green, within
    ``main_check.OUTCOME_MAX``: the test names give way, never the log-text caveat (#2865 review, F7)."""
    tail = (f" ({str(tried.get('why') or 'flake')[:120]}); its failed jobs were rerun once as "
            f"{str(tried.get('by') or 'a maintainer')[:60]} and passed. No PR is blamed. "
            + LOG_TEXT)
    lead = "main flaked: "
    tests = _names_within([str(name) for name in tried.get("tests") or []],
                          main_check.OUTCOME_MAX - len(lead) - len(tail))
    return lead + (tests or "the failed jobs") + tail


def _names_within(names: list[str], room: int) -> str:
    """As many of ``names`` as fit in ``room`` characters, then how many more; '' for none."""
    for count in range(len(names), 0, -1):
        more = f" and {len(names) - count} more" if count < len(names) else ""
        shown = ", ".join(names[:count]) + more
        if len(shown) <= room:
            return shown
    return f"{len(names)} test(s)" if names else ""


# What every flake verdict rests on, said with it (#2865 review, F3); LOG_SOURCE is its short
# form, inside a main_red verdict that must fit beside the merged-PR list (F8).
LOG_SOURCE = "read from the jobs' log text, which the tests write to"
LOG_TEXT = ("Which tests failed and passed was read from the jobs' log text, which the tests "
            "write to: check the log if this flake surprises you.")
