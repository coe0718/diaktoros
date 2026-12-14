"""A required check on a PR that failed before any test ran is infrastructure, not the PR (#670).

A runner that never started, or a job that died in ``Install bubblewrap`` (an apt mirror down),
went to the fixer as red CI: a CI-fix turn spent on code that was never tested, and a fixer told
to fix what no commit can. Now, before a red head is handed to the fixer, the host reads each
failed required check's job from the Actions jobs API and classifies it by its *steps*, never by
its log text (a log can say anything; a step's name and conclusion are GitHub's):

* **no runner**: the job failed with no steps at all and no runner named, or GitHub reports a
  ``startup_failure``;
* **setup**: the first failed step (``failure``, ``timed_out``, ``cancelled`` ...) is a setup
  step and every step before it is a setup step too. A setup step is one whose name matches
  ``SETUP``: GitHub's own ``Set up job`` and ``Initialize containers``, the checkout, setup-*
  and cache actions (named or unnamed: ``Run actions/checkout@v7``), and a step whose name
  starts ``Install`` or ``Set up``. Any other step is a test step, so one that ran first makes
  a later setup failure the PR's (a ``Post`` step after the tests is never setup).

A check is infrastructure only when its job is proven to have run at this head in this
repository (``ci_tests._job_at_head``); a check that is not an Actions job, a fork's run, or
anything unreadable is not, and goes to the fixer as before. The head is infrastructure-red only
when **every** failed required check is: one red test step is the fixer's.

Then no CI-fix turn is queued (``ci_fix.fixer_first`` and the sweep's plan), the review is held
as for any red head, and the watchdog's sweep (``handle``) re-runs the failed jobs of each
workflow run once per head (``POST /actions/runs/{id}/rerun-failed-jobs``), as the first
maintainer whose token the loop holds and never a seat (``main_flake.rerun_login``), with
``pr_infra_rerun`` on (the default). A re-run that passes ends the hold; one that fails in a test
step goes to the fixer as any red does; one that fails in setup again is held for a person, as is
a re-run that is off, has no one to run it, or is refused. Each failed job is one ``ci_failed``
notice, keyed by the head and the job, so a repeat (a new job id) is a new notice and a re-read
is not. A new head starts over: the record is kept per PR, for its current head only.
"""
from __future__ import annotations

import json
import re
import time

from . import ci, ci_cache, ci_tests, config, gh

FILE = "pr-infra-reruns.json"
STEP_MAX = 120
KEEP_S = 30 * 86400          # a PR's record outlives its head by at most this
NO_RUNNER = "(no runner)"    # the step name of a job that never got a runner
SETUP = re.compile(r"^(?:set up job|initialize containers"
                   r"|(?:run |pre run )?[\w.-]+/(?:checkout|setup-[\w.-]+|cache(?:/restore)?)"
                   r"(?:@\S*)?|(?:install|set up)\b.*)$", re.IGNORECASE)
_STOPPED = ci.FAILED_CONCLUSIONS | {"cancelled"}
_RAN = {"success", "failure", "timed_out", "cancelled", "action_required", "neutral"}


def enabled(loop: dict) -> bool:
    """Whether the host re-runs a PR's infrastructure-red jobs once per head (``pr_infra_rerun``,
    #670). On unless set to false."""
    return loop.get("pr_infra_rerun") is not False


def setup_step(name: str) -> bool:
    """Whether a step named ``name`` is setup, not a test step (``SETUP``)."""
    return bool(SETUP.match(str(name or "").strip()))


def setup_failure(job) -> str | None:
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
            return name[:STEP_MAX] if setup_step(name) else None
        if step.get("conclusion") in _RAN and not setup_step(name):
            return None                         # a test step ran before anything failed
    return None


def _job(loop: dict, job_id: int, head: str, runs: dict) -> dict | None:
    """``{"run": id, "step": str|None}`` for a failed job at ``head``, or None when it did not
    run there or is unreadable. A completed job never changes, so its answer is kept on disk."""
    key = ("infra-job", head, job_id, SETUP.pattern)
    hit = ci_cache.load(loop, *key)
    if hit and type(hit.get("run")) is int and (hit.get("step") is None
                                                 or isinstance(hit.get("step"), str)):
        return hit
    job = ci_tests._job_at_head(loop, job_id, head, runs)
    if job is None:
        return None
    found = {"run": job["run_id"], "step": setup_failure(job)}
    if job.get("status") == "completed":
        ci_cache.save(loop, *key, value=found)
    return found


def classify(loop: dict, head: str, state: ci.CIState | None,
             failed: list[str]) -> dict[str, dict] | None:
    """``{check: {"job", "run", "step"}}`` when every one of the ``failed`` required checks at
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
        found[name] = {"job": job_id, "run": job["run"], "step": job["step"]}
    return found


def record(loop: dict, number: int, head: str, st=None) -> dict | None:
    """The re-run record of PR ``number`` when it is for ``head``, else None. Read through the
    loop state ``st`` when given (the sweep), else from the loop's state directory."""
    try:
        data = (st.kv_get(st.dir / FILE, {}) if st is not None
                else json.loads((config.state_dir(loop) / FILE).read_text()))
    except Exception:  # noqa: BLE001 - missing or unreadable: no re-run is known
        return None
    rec = data.get(str(number)) if isinstance(data, dict) else None
    return rec if isinstance(rec, dict) and rec.get("head") == head else None


def _rerun(loop: dict, found: dict) -> tuple[str, str]:
    """Re-run the failed jobs of each workflow run in ``found``: ``(who, "")`` when every POST
    went through, else ``(who, why not)``."""
    if not enabled(loop):
        return "", "pr_infra_rerun is off"
    from . import main_flake
    who = main_flake.rerun_login(loop)
    if not who:
        return "", "the loop holds no maintainer token that is not a seat's"
    for run_id in sorted({job["run"] for job in found.values()}):
        gh.api(loop, f"/repos/{loop['repo']}/actions/runs/{run_id}/rerun-failed-jobs",
               method="POST", login=who)
        if gh.last_error():
            return who, f"the re-run of run {run_id} as {who} was refused: {gh.last_error()[:120]}"
    return who, ""


def _remember(st, number: int, rec: dict) -> None:
    """Keep PR ``number``'s record (one head per PR), dropping records past ``KEEP_S``."""
    path = st.dir / FILE
    data = st.kv_get(path, {})
    data = data if isinstance(data, dict) else {}
    cutoff = rec["at"] - KEEP_S
    data = {k: v for k, v in data.items()
            if isinstance(v, dict) and isinstance(v.get("at"), (int, float)) and v["at"] > cutoff}
    data[str(number)] = rec
    st.kv_set(path, data)


def act(loop: dict, st, number: int, head: str, found: dict, now: float | None = None) -> dict:
    """This head's re-run record, re-running its failed jobs first when none exists yet (once
    per head). A record after a re-run lists the jobs it re-ran; any other failed job is the
    re-run's own: ``repeat`` then names them, and nothing is re-run again."""
    rec = record(loop, number, head, st)
    if rec is None:
        who, why = _rerun(loop, found)
        rec = {"head": head, "jobs": sorted(job["job"] for job in found.values()),
               "at": time.time() if now is None else now, "by": who, "refused": why}
        _remember(st, number, rec)
        return rec
    old = set(rec.get("jobs") or ())
    return {**rec, "repeat": sorted(j["job"] for j in found.values() if j["job"] not in old)}


def step_words(check: str, step: str) -> str:
    """What failed, in a notice or a held line: the check and the setup step it stopped in."""
    if step == NO_RUNNER:
        return f"{ci._names([check])} never got a runner"
    return f"{ci._names([check])} failed in setup step {step!r} before any test ran"


def next_words(rec: dict | None) -> str:
    """Who takes an infrastructure red head next, from its re-run record (None: none yet)."""
    if rec is None:
        return "the watchdog's next sweep re-runs its failed jobs once (no CI-fix turn)"
    if rec.get("refused"):
        return (f"you: re-run the failed job(s) on GitHub or push ({rec['refused']}); no CI-fix "
                "turn is spent on it")
    if rec.get("repeat"):
        return ("you: it failed in setup again after the host re-ran it at this head — re-run "
                "it on GitHub or push; no CI-fix turn is spent on it")
    return (f"the re-run: the host re-ran the failed job(s) once as {rec.get('by')}; a setup "
            "failure again waits for you, a test failure goes to the fixer")


def for_person(rec: dict | None) -> bool:
    """Whether the re-run record leaves the head to a person: refused, or failed again."""
    return bool(rec and (rec.get("refused") or rec.get("repeat")))


def hold(loop: dict, number: int, head: str, state: ci.CIState | None,
         failed: list[str]) -> tuple[bool, str] | None:
    """``(for a person, words)`` of the review hold at an infrastructure red head
    (``classify``), None when it is not one. A repeat is told from the jobs now failing."""
    found = classify(loop, head, state, failed)
    if not found:
        return None
    rec = record(loop, number, head)
    if rec is not None:
        rec = {**rec, "repeat": [j["job"] for j in found.values()
                                 if j["job"] not in set(rec.get("jobs") or ())]}
    what = "; ".join(step_words(name, job["step"]) for name, job in found.items())
    return for_person(rec), f"infrastructure, not the PR: {what} — {next_words(rec)}"


def held_line(loop: dict, number: int, head: str, state: ci.CIState | None,
              failed: list[str]) -> str:
    """The review hold's words for an infrastructure red head (``hold``), '' otherwise."""
    found = hold(loop, number, head, state, failed)
    return found[1] if found else ""


def handle(loop: dict, st, number: int, head: str, state: ci.CIState, found: dict,
           log=lambda _msg: None) -> None:
    """The sweep's turn at an infrastructure red head: the once-per-head re-run (``act``), then
    one ``ci_failed`` notice per failed job, keyed by the head and the job."""
    from . import observer
    rec = act(loop, st, number, head, found)
    if not rec.get("repeat") and rec.get("by") and not rec.get("refused"):
        log(f"#{number} @ {head[:7]} infrastructure red: failed jobs re-run as {rec['by']}")
    for name, job in found.items():
        outcome = f"infrastructure, not the PR: {step_words(name, job['step'])}"
        if link := state.urls.get(name, ""):
            outcome += f" — {link}"
        observer.notify(loop, st, "ci_failed", number, head,
                        identity=f"ci_failed:infra:{job['job']}", outcome=outcome[:400],
                        next_turn=next_words(rec))
