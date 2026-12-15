"""A required check on a PR that failed before any test ran is infrastructure, not the PR (#670).

A runner that never started, or a job that died in ``Install bubblewrap`` (an apt mirror down),
went to the fixer as red CI: a CI-fix turn spent on code that was never tested, and a fixer told
to fix what no commit can. Now, before a red head is handed to the fixer, the host reads each
failed required check's job from the Actions jobs API and classifies it by its *steps*, never by
its log text (a log can say anything; a step's name and conclusion are GitHub's):

* **no runner**: the job failed with no steps at all and no runner named, or GitHub reports a
  ``startup_failure``;
* **setup**: the first failed step (``failure``, ``timed_out``, ``cancelled`` ...) is a setup
  step and every step before it is a setup step too. A setup step is GitHub's own ``Set up job``
  or ``Initialize containers``, a checkout, setup-* or cache action at a ref (``Run
  actions/checkout@v7``; ``SETUP``), or a step whose exact name the loop lists in
  ``ci_setup_steps`` (default none). A name is never guessed from (review of #3092, F7): a step
  called ``Install tests`` that is not listed is a test step. Any other step is a test step, so
  one that ran first makes a later setup failure the PR's (a ``Post`` step is never setup).

A check is infrastructure only when its job is proven to have run at this head in this
repository (``ci_tests._job_at_head``); a check that is not an Actions job, a fork's run, or
anything unreadable is not, and goes to the fixer as before. The head is infrastructure-red only
when **every** failed required check is: one red test step is the fixer's.

Then no CI-fix turn is queued (``ci_fix.fixer_first`` and the sweep's plan; a CI-fix turn queued
before the head read as infrastructure ends at launch, ``ci_fix.INFRA_ENDED``, spending none of
the budget), the review is held as for any red head whether or not the fixer takes the PR's red,
and the watchdog's sweep (``handle``) re-runs each workflow run's infrastructure jobs once, as the
first maintainer whose token the loop holds and never a seat (``main_flake.rerun_login``), with
``pr_infra_rerun`` on (the default). A run whose one infrastructure job is its only failure but
for jobs that failed or timed out in a test step re-runs that job alone (``POST /actions/jobs/{id}/rerun``,
which also re-runs the jobs that need it; ``alone``), so an optional job that failed in a test
step in the same run is not re-run with it (#3104, #3114). Any other run re-runs its failed jobs
(``POST /actions/runs/{id}/rerun-failed-jobs``), optional ones included: one with several
infrastructure jobs (GitHub re-runs one job of a run, or all its failed jobs, and a second job's
re-run cannot be posted while the first one's attempt is running), or a cancelled or unfinished
job, or a job list that can't be read, so no job that failed in setup is left out.

The record is per workflow run, by its id and the attempt that failed (review of #3092, F3): a
second workflow that fails in setup later gets its own once-only re-run, and a *repeat* is a
failure at a later attempt of a run the host re-ran. Each re-run is reserved first, under the
loop's state lock and with a write that raises (F1): no reservation written, no POST, and a
second sweep finds the reservation and never posts again. A reservation whose POST has no
recorded outcome (the process died, or the call raised) is never replayed: past ``RESERVE_S``
it is *uncertain*, for a person. A re-run that went through but whose run shows no new attempt
within ``STALL_S`` is *stalled* (F5), for a person, with its own notice. Nothing is ever
dropped from the record by age (F10): a reservation forgotten while its PR still sat at that head
would be posted again, so every run's entry is kept. It stays small: one entry of a few hundred
bytes per workflow run that failed in setup and was re-run or refused. A record file that
is there but can't be read, or is not a record (F9), is never read as "no re-run yet" and never
overwritten: nothing is posted or written for any PR, every run reads *unreadable*, for a person,
and the notice names the file to repair.

A re-run that passes ends the hold; one that fails in a test step goes to the fixer as any red
does; one that fails in setup again, an uncertain or stalled one, and one that is off, has no
one to run it, or is refused are held for a person. Each failed job is one ``ci_failed`` notice,
keyed by the job, so a repeat (a new job id) is a new notice and a re-read is not; a stall or an
uncertain re-run is one more. A new head starts over: the record is kept per PR and per head
(F1), so a sweep that read an older head never erases a newer head's reservations. A job whose
run attempt GitHub does not give, in a run already re-run, is never taken for the first attempt
(F8): its run is ``unknown``, for a person, and nothing is posted for it.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import time

from . import ci, ci_cache, ci_tests, config, gh

FILE = "pr-infra-reruns.json"
STEP_MAX = 120
RESERVE_S = 600              # a reserved re-run with no recorded POST outcome is uncertain after
STALL_S = 1800               # a re-run whose run shows no new attempt is stalled after this
NO_RUNNER = "(no runner)"    # the step name of a job that never got a runner
SETUP = re.compile(r"^(?:set up job|initialize containers"
                   r"|(?:run |pre run )?[\w.-]+/(?:checkout|setup-[\w.-]+|cache(?:/restore)?)"
                   r"@\S+)$", re.IGNORECASE)
_STOPPED = ci.FAILED_CONCLUSIONS | {"cancelled"}
_RAN = {"success", "failure", "timed_out", "cancelled", "action_required", "neutral"}


def enabled(loop: dict) -> bool:
    """Whether the host re-runs a PR's infrastructure-red jobs once per head (``pr_infra_rerun``,
    #670). On unless set to false."""
    return loop.get("pr_infra_rerun") is not False


def setup_names(loop: dict) -> tuple[str, ...]:
    """The loop's ``ci_setup_steps``: step names that count as setup, exactly as written."""
    names = loop.get("ci_setup_steps")
    return tuple(n for n in names if isinstance(n, str)) if isinstance(names, list) else ()


def setup_step(name: str, names=()) -> bool:
    """Whether a step named ``name`` is setup, not a test step: ``SETUP``, or exactly one of
    ``names`` (``setup_names``)."""
    name = str(name or "").strip()
    return bool(SETUP.match(name)) or name in names


def setup_failure(job, names=()) -> str | None:
    """The setup step a completed, failed job stopped in (``NO_RUNNER`` when it never got a
    runner), or None when it is not infrastructure: a test step failed, or one ran first."""
    if not isinstance(job, dict) or job.get("status") != "completed":
        return None
    if job.get("conclusion") not in ci.FAILED_CONCLUSIONS:
        return None
    steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
    if not steps:
        return (NO_RUNNER if job.get("conclusion") == "startup_failure"
                or not job.get("runner_name") else None)
    for step in sorted(steps, key=lambda s: s.get("number") if type(s.get("number")) is int else 0):
        name = str(step.get("name") or "")
        if step.get("conclusion") in _STOPPED:
            return name[:STEP_MAX] if setup_step(name, names) else None
        if step.get("conclusion") in _RAN and not setup_step(name, names):
            return None                         # a test step ran before anything failed
    return None


def _attempt(loop: dict, job: dict) -> int | None:
    """The workflow run attempt ``job`` ran in: its ``run_attempt``, else 1 when its run was
    never re-run (the run's own ``run_attempt`` is 1), else None: not known (F8)."""
    if type(job.get("run_attempt")) is int:
        return job["run_attempt"]
    run = gh.api(loop, f"/repos/{loop['repo']}/actions/runs/{job['run_id']}",
                 login=loop.get("read_token"))
    return 1 if isinstance(run, dict) and run.get("run_attempt") == 1 else None


def _job(loop: dict, job_id: int, head: str, runs: dict) -> dict | None:
    """``{"run": id, "attempt": n|None, "step": str|None}`` for a failed job at ``head``, or None
    when it did not run there or is unreadable. A completed job never changes, so its answer is
    kept on disk, unless its attempt is not known (``_attempt``), which is read again."""
    names = setup_names(loop)
    key = ("infra-job", head, job_id, SETUP.pattern, sorted(names), 3)
    hit = ci_cache.load(loop, *key)
    if (hit and type(hit.get("run")) is int and type(hit.get("attempt")) is int
            and (hit.get("step") is None or isinstance(hit.get("step"), str))):
        return hit
    job = ci_tests._job_at_head(loop, job_id, head, runs)
    if job is None:
        return None
    found = {"run": job["run_id"], "attempt": _attempt(loop, job),
             "step": setup_failure(job, names)}
    if job.get("status") == "completed" and found["attempt"] is not None:
        ci_cache.save(loop, *key, value=found)
    return found


def classify(loop: dict, head: str, state: ci.CIState | None,
             failed: list[str]) -> dict[str, dict] | None:
    """``{check: {"job", "run", "attempt", "step"}}`` when every one of the ``failed`` required checks at
    ``head`` is infrastructure, else None (see the module)."""
    if not failed or state is None:
        return None
    found, runs = {}, {}
    for name in failed:
        job_id = state.ids.get(name)
        if type(job_id) is not int:
            return None
        job = _job(loop, job_id, head, runs)
        if job is None or job["step"] is None:
            return None
        found[name] = {"job": job_id, "run": job["run"], "attempt": job["attempt"],
                       "step": job["step"]}
    return found


class Unreadable(Exception):
    """``FILE`` is there but is not a readable record (F9): whether a run was re-run is unknown,
    never "not yet", so nothing is posted and nothing is written over it."""


def _stamped(item) -> bool:
    return isinstance(item, dict) and isinstance(item.get("at"), (int, float))


def _ledger(path) -> dict:
    """The record file at ``path``, ``{}`` when there is none; ``Unreadable`` when it is there
    (a link whose target is gone too) but can't be read or is not ``{pr: {"at", "heads": {head:
    {"at", "runs": {run: {...}}}}}}``. Never read as empty: a write over it would drop every
    PR's reservations, and the next sweep would post again."""
    try:
        if not os.path.lexists(path):
            return {}
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise Unreadable(f"{path} is unreadable ({type(exc).__name__}); repair or remove it "
                         "(no infrastructure re-run is posted until then)") from None
    ok = isinstance(data, dict) and all(
        _stamped(pr) and isinstance(pr.get("heads"), dict) and all(
            _stamped(rec) and isinstance(rec.get("runs"), dict)
            and all(isinstance(e, dict) for e in rec["runs"].values())
            for rec in pr["heads"].values())
        for pr in data.values())
    if not ok:
        raise Unreadable(f"{path} is not an infrastructure re-run record; repair or remove it "
                         "(no infrastructure re-run is posted until then)")
    return data


def _path(loop: dict, st=None):
    return (st.dir if st is not None else config.state_dir(loop)) / FILE


def record(loop: dict, number: int, head: str, st=None) -> dict | None:
    """The re-run record of PR ``number`` at ``head``, else None: ``{"head", "at", "runs": {run
    id: entry}}``, from the loop state ``st``'s directory when given (the sweep), else the
    loop's. Each head has its own (``_store``). ``Unreadable`` when the file is (``_ledger``)."""
    rec = ((_ledger(_path(loop, st)).get(str(number)) or {}).get("heads") or {}).get(head)
    return None if rec is None else {**rec, "head": head, "runs": dict(rec["runs"])}


def _runs(found: dict) -> dict[int, dict]:
    """The failed workflow runs of ``found``: ``{run id: {"attempt", "jobs"}}``; a run with a
    job whose attempt is not known has ``attempt`` None (F8)."""
    out: dict[int, dict] = {}
    for job in found.values():
        entry = out.setdefault(job["run"], {"attempt": 0, "jobs": []})
        attempt = job.get("attempt")
        entry["attempt"] = (None if attempt is None or entry["attempt"] is None
                            else max(entry["attempt"], attempt))
        entry["jobs"] = sorted(entry["jobs"] + [job["job"]])
    return out


def status(entry, attempt: int | None, now: float) -> str:
    """What became of one workflow run's re-run, from its record ``entry`` and the ``attempt``
    failing now: ``owed`` (none yet), ``refused``, ``reserved`` (its POST under way), ``uncertain``
    (reserved, no outcome recorded past ``RESERVE_S``), ``rerun`` (posted, the new attempt still
    to come), ``stalled`` (no new attempt past ``STALL_S``), ``repeat`` (a later attempt of the
    run the host re-ran failed in setup again) or ``unknown`` (the attempt is not known, F8)."""
    if attempt is None:
        return "unknown"
    if not isinstance(entry, dict):
        return "owed"
    if entry.get("state") == "refused":
        return "refused"
    done = entry.get("attempt")
    if type(done) is int and attempt > done:
        return "repeat"
    at = entry.get("at") if isinstance(entry.get("at"), (int, float)) else 0
    if entry.get("state") == "posted":
        return "stalled" if now - at > STALL_S else "rerun"
    return "uncertain" if now - at > RESERVE_S else "reserved"


PERSON = ("repeat", "stalled", "uncertain", "refused", "unknown", "unreadable")
NOTICED = ("stalled", "uncertain", "unreadable")   # a run's own notice besides its jobs'


def _view(loop: dict, number: int, head: str, st=None):
    """``record``, or its ``Unreadable`` (for ``statuses``) instead of raising."""
    try:
        return record(loop, number, head, st)
    except Unreadable as exc:
        return exc


def statuses(rec: dict | None, found: dict, now: float) -> dict[int, tuple[str, dict]]:
    """``{run id: (status, its record entry)}`` for every failed workflow run of ``found``."""
    if isinstance(rec, Unreadable):            # F9: every run is unknown, for a person
        return {run: ("unreadable", {"attempt": failed["attempt"], "why": str(rec)})
                for run, failed in sorted(_runs(found).items())}
    runs = (rec or {}).get("runs") or {}
    return {run: (status(runs.get(str(run)), failed["attempt"], now), runs.get(str(run)) or {})
            for run, failed in sorted(_runs(found).items())}


def _store(st, number: int, head: str, run: int, entry: dict, now: float) -> None:
    """Write ``entry`` as PR ``number``'s record of workflow ``run`` at ``head``, or raise. Every
    head keeps its own runs (F1): a stale sweep's write for an older head leaves a newer head's
    reservations standing. Nothing is dropped by age (F10): an entry forgotten while its PR
    still sits at that head would read "no re-run yet", and the next sweep would post again."""
    path = st.dir / FILE
    data = _ledger(path)                        # Unreadable: nothing is written (F9)
    heads = dict((data.get(str(number)) or {}).get("heads") or {})
    runs = dict((heads.get(head) or {}).get("runs") or {})
    runs[str(run)] = entry
    heads[head] = {"at": now, "runs": runs}
    data[str(number)] = {"at": now, "heads": heads}
    st.kv_set_strict(path, data)


def _refusal(loop: dict) -> tuple[str, str]:
    """``(who re-runs, "")``, or ``("", why no one does)``: off, or no maintainer token."""
    if not enabled(loop):
        return "", "pr_infra_rerun is off"
    from . import main_flake
    who = main_flake.rerun_login(loop)
    return (who, "") if who else ("", "the loop holds no maintainer token that is not a seat's")


def _reserve(loop: dict, st, number: int, head: str, run: int, failed: dict, now: float,
             log) -> str:
    """Reserve workflow ``run``'s re-run under the state lock, with a write that raises: the
    login to POST as, or '' when nothing is to be posted: the run already has a record, the
    re-run is refused up front (``_refusal``, recorded), or the reservation was not written."""
    with st.locked():
        try:
            rec = record(loop, number, head, st)
            if rec is not None and str(run) in rec["runs"]:
                return ""
            who, why = _refusal(loop)
            entry = {"attempt": failed["attempt"], "jobs": failed["jobs"], "at": now, "by": who,
                     "state": "refused" if why else "reserved", "why": why}
            _store(st, number, head, run, entry, now)
        except Unreadable as exc:   # F9: not "no re-run yet"; a person repairs the file
            log(f"#{number} @ {head[:7]} infrastructure re-run of run {run} not posted: {exc}")
            return ""
        except Exception as exc:  # noqa: BLE001 - nothing reserved: no POST; the next sweep tries
            log(f"#{number} @ {head[:7]} infrastructure re-run of run {run} not reserved "
                f"({type(exc).__name__}: {exc}); nothing posted")
            return ""
    return who


def alone(loop: dict, run: int, attempt: int, jobs: list[int]) -> list[int]:
    """``jobs`` when workflow ``run``'s one infrastructure job can be re-run alone (#3104): GitHub
    lists every job of that ``attempt``, all completed, and each other one passed, was skipped
    or failed or timed out in a test step (#3114). Else ``[]``, and the run's failed jobs are
    re-run: a second job that failed in setup, was cancelled, has no steps, or has not finished
    (its check not read yet when the sweep classified the head) is never left out of the
    re-run (review of #3110, F2)."""
    if len(jobs) != 1:
        return []
    try:
        listed = gh.api(loop, f"/repos/{loop['repo']}/actions/runs/{run}/attempts/{attempt}"
                        "/jobs?per_page=100", login=loop.get("read_token"))
    except Exception:  # noqa: BLE001 - unread: the run's failed jobs, as before
        return []
    found = listed.get("jobs") if isinstance(listed, dict) else None
    if (not isinstance(found, list) or listed.get("total_count") != len(found)
            or jobs[0] not in [j.get("id") for j in found if isinstance(j, dict)]):
        return []
    names = setup_names(loop)
    for job in found:
        if not isinstance(job, dict) or job.get("status") != "completed":
            return []
        if job.get("id") == jobs[0] or job.get("conclusion") in ("success", "skipped", "neutral"):
            continue
        if (job.get("conclusion") not in ("failure", "timed_out") or not job.get("steps")
                or setup_failure(job, names) is not None):
            return []
    return list(jobs)


def rerun_path(loop: dict, run: int, jobs: list[int]) -> str:
    """The POST that re-runs workflow ``run``: its one job in ``jobs`` alone (``alone``), else
    the run's failed jobs (see the module, #3104)."""
    if len(jobs) == 1:
        return f"/repos/{loop['repo']}/actions/jobs/{jobs[0]}/rerun"
    return f"/repos/{loop['repo']}/actions/runs/{run}/rerun-failed-jobs"


def _post(loop: dict, st, number: int, head: str, run: int, jobs: list[int], who: str,
          now: float, log) -> None:
    """POST reserved workflow ``run``'s re-run of its ``jobs`` as ``who`` (``rerun_path``), then
    record what came of it. A POST that raises, or an outcome that can't be written, leaves the
    reservation standing: the outcome is unknown, so it is never posted again (``status`` turns
    it ``uncertain``)."""
    try:
        gh.api(loop, rerun_path(loop, run, jobs), method="POST", login=who)
        error = gh.last_error()
    except Exception as exc:  # noqa: BLE001
        log(f"#{number} @ {head[:7]} re-run of run {run} as {who}: outcome unknown "
            f"({type(exc).__name__}: {exc}); never posted again")
        return
    with st.locked():
        try:
            entry = ((record(loop, number, head, st) or {}).get("runs") or {}).get(str(run))
            if entry is None:
                return
            entry = {**entry, "state": "refused" if error else "posted", "at": now,
                     "why": (f"the re-run of run {run} as {who} was refused: {error[:120]}"
                             if error else "")}
            _store(st, number, head, run, entry, now)
        except Exception as exc:  # noqa: BLE001
            log(f"#{number} @ {head[:7]} re-run of run {run}: outcome not recorded "
                f"({type(exc).__name__}: {exc}); never posted again")
            return
    if not error:
        log(f"#{number} @ {head[:7]} infrastructure red: run {run}'s "
            + (f"job {jobs[0]}" if jobs else "failed jobs") + f" re-run as {who}")


def act(loop: dict, st, number: int, head: str, found: dict, now: float | None = None,
        log=lambda _msg: None) -> dict[int, tuple[str, dict]]:
    """Re-run each failed workflow run of ``found`` once (reserved first, ``_reserve``), and
    return what became of each (``statuses``)."""
    now = time.time() if now is None else now
    for run, failed in sorted(_runs(found).items()):
        if failed["attempt"] is None:
            continue                     # not known which attempt failed: nothing posted (F8)
        if who := _reserve(loop, st, number, head, run, failed, now, log):
            jobs = alone(loop, run, failed["attempt"], failed["jobs"])
            _post(loop, st, number, head, run, jobs, who, now, log)
    return statuses(_view(loop, number, head, st), found, now)


def step_words(check: str, step: str) -> str:
    """What failed, in a notice or a held line: the check and the setup step it stopped in."""
    if step == NO_RUNNER:
        return f"{ci._names([check])} never got a runner"
    return f"{ci._names([check])} failed in setup step {step!r} before any test ran"


_YOURS = "re-run the failed job(s) on GitHub or push; no CI-fix turn is spent on it"


def _run_words(loop: dict, stat: str, entry: dict) -> str:
    """Who takes one workflow run's infrastructure red next, from its re-run ``stat``."""
    by = entry.get("by") or "a maintainer"
    if stat == "owed":
        why = _refusal(loop)[1]
        return (f"you: {why} — {_YOURS}" if why else
                "the watchdog's next sweep re-runs its failed jobs once (no CI-fix turn)")
    if stat == "refused":
        return f"you: {_YOURS} ({entry.get('why') or 'the re-run was refused'})"
    if stat == "repeat":
        return f"you: it failed in setup again after the host re-ran it at this head — {_YOURS}"
    if stat == "stalled":
        return (f"you: the host re-ran the failed job(s) as {by}, but no new attempt has started "
                f"in {STALL_S // 60} min — {_YOURS}")
    if stat == "unknown":
        return (f"you: GitHub did not say which attempt of the workflow run failed, so the host "
                f"can't tell a first failure from a repeat and re-runs nothing — {_YOURS}")
    if stat == "unreadable":
        return (f"you: the host's re-run record can't be read, so it re-runs nothing for any PR "
                f"— {entry.get('why') or FILE}; meanwhile {_YOURS}")
    if stat == "uncertain":
        return (f"you: the host's re-run as {by} has no recorded outcome (it may not have gone "
                f"through) and is never posted twice — {_YOURS}")
    if stat == "reserved":
        return f"the re-run: the host is re-running the failed job(s) as {by}"
    return (f"the re-run: the host re-ran the failed job(s) once as {by}; a setup failure again "
            "waits for you, a test failure goes to the fixer")


def next_words(loop: dict, sts: dict[int, tuple[str, dict]]) -> str:
    """Who takes an infrastructure red head next: one run's words, or each run's by its id."""
    words = {run: _run_words(loop, stat, entry) for run, (stat, entry) in sts.items()}
    if len(set(words.values())) <= 1:
        return next(iter(words.values()), "")
    return "; ".join(f"workflow run {run}: {text}" for run, text in words.items())


def for_person(loop: dict, sts: dict[int, tuple[str, dict]]) -> bool:
    """Whether the head is left to a person: some run's re-run is refused, uncertain, stalled,
    unreadable or failed again, or none is owed that the host can make (off, or no one to run it)."""
    return any(stat in PERSON or (stat == "owed" and _refusal(loop)[1])
               for stat, _entry in sts.values())


def hold(loop: dict, number: int, head: str, state: ci.CIState | None,
         failed: list[str], now: float | None = None) -> tuple[bool, str] | None:
    """``(for a person, words)`` of the review hold at an infrastructure red head
    (``classify``), None when it is not one."""
    found = classify(loop, head, state, failed)
    if not found:
        return None
    sts = statuses(_view(loop, number, head), found, time.time() if now is None else now)
    what = "; ".join(step_words(name, job["step"]) for name, job in found.items())
    return for_person(loop, sts), f"infrastructure, not the PR: {what} — {next_words(loop, sts)}"


def held_line(loop: dict, number: int, head: str, state: ci.CIState | None,
              failed: list[str]) -> str:
    """The review hold's words for an infrastructure red head (``hold``), '' otherwise."""
    found = hold(loop, number, head, state, failed)
    return found[1] if found else ""


def handle(loop: dict, st, number: int, head: str, state: ci.CIState, found: dict,
           log=lambda _msg: None, now: float | None = None) -> None:
    """The sweep's turn at an infrastructure red head: each workflow run's once-only re-run
    (``act``), then one ``ci_failed`` notice per failed job, keyed by the job, and one more per
    run whose re-run is stalled, uncertain or unreadable, keyed by the run and its attempt."""
    from . import observer
    sts = act(loop, st, number, head, found, now, log)
    words = next_words(loop, sts)
    for name, job in found.items():
        outcome = f"infrastructure, not the PR: {step_words(name, job['step'])}"
        if link := state.urls.get(name, ""):
            outcome += f" — {link}"
        observer.notify(loop, st, "ci_failed", number, head,
                        identity=f"ci_failed:infra:{job['job']}", outcome=outcome[:400],
                        next_turn=words)
    for run, (stat, entry) in sts.items():
        if stat in NOTICED:
            observer.notify(loop, st, "ci_failed", number, head,
                            identity=f"ci_failed:infra:{stat}:{run}:{entry.get('attempt')}",
                            outcome=(f"infrastructure, not the PR: the host's re-run of workflow "
                                     f"run {run} is {stat}")[:400],
                            next_turn=_run_words(loop, stat, entry))
