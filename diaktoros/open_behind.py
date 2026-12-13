"""A loop PR that opens behind its base is brought up to date before its review starts (#3015).

Without this, a PR that opened behind got its CI and its review on the stale head, and the host's
merge (``update_behind``, ``review_only_update``) landed later: it cancelled that CI run, left the
reviewer's verdict on a head that was no longer the PR's, and the review started over.

* **The gate hands the PR over.** When the reviewer gate sees ``opened``, ``ready_for_review`` or
  ``reopened`` on a loop PR the host may update, and GitHub reports it ``behind`` or has not yet
  computed it, the gate queues no review. It records the review as owed (``review_kick.owe``, so
  the watchdog's sweep delivers it if nothing else does), marks the PR, and starts this module's
  step, detached (``watchdog.py --open-behind``): a merge push does not fit in the gate's time.
  A fixer's own handoff, a maintainer's explicit request, a review the host itself delivers and
  a granted PR (#2607: never pushed) are reviewed as before.
* **The step merges, then asks for the review.** It waits for GitHub's mergeability. A PR still
  behind gets the same isolated merge the sweep makes (``base_merge.update``, or the review-only
  update in ``watch_conflicts``), with the same rules: only a clean merge with no workflow change
  is pushed, and one that is not is recorded as today (#2621). Then it delivers the review
  request at the PR's head as it now is, merged or not, so the review starts once, on that head.
* **A request meanwhile waits for the step.** A ``review_requested`` at the marked head while the
  step runs (an author asking right after opening) queues nothing: the step's own request
  follows. The mark lapses after ``MARK_S`` in any case.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import time

from . import config, gh, review_grant, review_kick, watch_mode
from .util import log

ACTIONS = frozenset({"opened", "ready_for_review", "reopened"})
MARKS = "open-behind.json"
MARK_S = 300.0                     # a step not done by then no longer holds the PR's requests
WAIT_S = 5.0                       # GitHub's mergeability, once more, after this
UNSETTLED = (None, "unknown")


def _state(live) -> object:
    return live.get("mergeable_state") if isinstance(live, dict) else None


def _updates(loop: dict, st, number: int, author: str) -> bool:
    """Whether the host may merge the base into this PR: the setting for its author's kind, and
    never a PR under a maintainer's grant alone (#2607)."""
    if review_grant.granted_only(loop, st, number, author):
        return False
    return (config.review_only_update(loop) if author in config.review_only(loop)
            else config.update_behind(loop))


def pending(st, number: int, head: str) -> bool:
    """Whether a step for ``head`` is running (marked less than ``MARK_S`` ago). Marks that can't
    be read hold nothing back: the request goes on as it did before #3015."""
    try:
        entry = (st.kv_get(st.dir / MARKS, {}) or {}).get(str(number))
    except Exception:
        return False
    return (isinstance(entry, dict) and entry.get("head") == head
            and time.time() - float(entry.get("at") or 0) < MARK_S)


def _mark(st, number: int, head: str | None) -> None:
    with st.locked():
        marks = st.kv_get(st.dir / MARKS, {})
        marks = marks if isinstance(marks, dict) else {}
        if head is None:
            marks.pop(str(number), None)
        else:
            marks[str(number)] = {"head": head, "at": time.time()}
        st.kv_set(st.dir / MARKS, marks)


def hand_off(loop: dict, st, payload: dict, number: int, head: str, author: str, live,
             decided: bool) -> str:
    """The reviewer gate's question: why this event queues no review because the PR is being
    brought up to date (the gate ends with it), or '' to go on as before. ``decided``: the event
    is a fixer's recorded handoff or a maintainer's explicit request, never held here."""
    action = payload.get("action")
    if decided or payload.get(review_kick.RECOVERED) is True:
        return ""
    if action == "review_requested":
        return (f"head {head[:7]} is being brought up to date with {loop['base']}: its review is "
                "requested once that is done (#3015)") if pending(st, number, head) else ""
    if action not in ACTIONS or not _updates(loop, st, number, author):
        return ""
    if _state(live) in UNSETTLED:                     # one more read: often computed by now
        again = gh.pr(loop, number)
        if isinstance(again, dict) and (again.get("head") or {}).get("sha") == head:
            live = again
    if _state(live) not in (*UNSETTLED, "behind"):
        return ""
    try:
        token = review_kick.owe(loop, number, head)
    except Exception as exc:
        log(f"#{number} @ {head[:7]}: not handed over to be brought up to date: its review "
            f"could not be recorded as owed ({type(exc).__name__}: {exc})")
        return ""
    _mark(st, number, head)
    if not _spawn(loop, number, head):
        _mark(st, number, None)
        review_kick.concluded(loop, number, head, token)
        return ""
    return (f"head {head[:7]} may be behind {loop['base']}: the host brings it up to date first, "
            "then its review starts (#3015)")


def _spawn(loop: dict, number: int, head: str) -> bool:
    if watch_mode.TEST:
        return True                               # tests drive ``run`` themselves
    try:
        subprocess.Popen([sys.executable, str(pathlib.Path(__file__).resolve().parents[1]
                                              / "scripts" / "watchdog.py"),
                          "--loop", loop["id"], "--open-behind", f"{number}:{head}"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
                         env=dict(os.environ))
        return True
    except Exception as exc:
        log(f"#{number} @ {head[:7]}: bring-up-to-date step not started ({type(exc).__name__}: "
            f"{exc}); reviewed as it is")
        return False


def _settled(loop: dict, number: int, head: str):
    """The live PR at ``head`` once GitHub has computed its mergeability (one wait at most), or
    None when it is gone, moved or unreadable."""
    for attempt in range(2):
        live = gh.pr(loop, number)
        if not isinstance(live, dict) or (live.get("head") or {}).get("sha") != head:
            return None
        if _state(live) not in UNSETTLED or attempt:
            return live
        if not watch_mode.TEST:
            time.sleep(WAIT_S)
    return None


def _merge(loop: dict, st, number: int, head: str, live: dict, author: str) -> None:
    """The sweep's own merge of the base into this behind PR, notices and records included."""
    from . import base_merge, watch_conflicts
    if author in config.review_only(loop):
        watch_conflicts._review_only_next(loop, st, number, head, author, None, {number: live})
    else:
        base_merge.update(loop, st, number, head, live)


def run(loop: dict, st, number: int, head: str) -> str:
    """The detached step: bring PR ``number`` at ``head`` up to date if it is behind, then ask
    for its review at its head as it now is. Returns that head ('' when none was asked)."""
    try:
        live = _settled(loop, number, head)
        if live is None:
            log(f"#{number} @ {head[:7]}: moved or unreadable; its owed review is the sweep's")
            return ""
        author = str((live.get("user") or {}).get("login") or "").lower()
        if _state(live) == "behind" and _updates(loop, st, number, author):
            try:
                _merge(loop, st, number, head, live, author)
            except Exception as exc:
                log(f"#{number} @ {head[:7]} not brought up to date: {type(exc).__name__}: {exc}")
            now = gh.pr(loop, number)
            if isinstance(now, dict) and (now.get("head") or {}).get("sha"):
                live = now
        target = str((live.get("head") or {}).get("sha") or head)
        if not review_kick.kick(loop, live, target, author, "open-behind", recovered=True):
            log(f"#{number} @ {target[:7]}: review request not delivered; the sweep delivers it")
        return target
    finally:
        _mark(st, number, None)


def from_watchdog(loops: list, arg: str) -> None:
    """``watchdog.py --open-behind PR:HEAD``: ``run`` for each of ``loops`` (the one named)."""
    from . import state as state_mod
    number, _, head = arg.partition(":")
    for loop in loops:
        run(loop, state_mod.state_for(loop), int(number), head)
