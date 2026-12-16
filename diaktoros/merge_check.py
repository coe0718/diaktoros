"""The ``diaktoros/review`` merge check's state (#1163 M2b): what the loop says about a PR head,
as GitHub's merge button understands it.

``ready`` already decides whether a head may merge; this turns its reasons (``ready.assess_kinds``)
into one check state. Posting it is separate (a check run from the reviewer App, or a commit status
from the reviewer's PAT): this module reads and decides, it writes nothing.

* **success**: nothing the loop knows holds the head.
* **failure**: something needs a change or a person — changes requested at the head, red required
  CI, a conflict, a stale approval, an open gate failure, a human-paths hold, the shadow's hold or a
  ruling the operator decides.
* **pending**: everything left can still clear on its own — a review, the shadow, CI or a ruling
  still out, a draft, or a read that failed and will be retried.

GitHub's ``blocked`` is left out only while the PR's own base (the branch it targets: a stacked
PR's parent branch, not the loop's base) may require this check (#1227): with the
check required, GitHub reports ``blocked`` *because* the check is not green yet, and counting that
would keep the check from ever turning green. When the base is known not to require it,
``blocked`` is some other rule (required reviews, another required check), so it counts as a wait
(pending), as ``ready`` excludes the PR for it, instead of reading success while the merge button
refuses. A base whose protection could not be fully read (the classic protection read needs admin
access), or a PR whose base ref is missing from the listing, is taken as requiring the check:
guessing wrong that way only reads green early, the other way deadlocks. (GitHub's other verdicts
always count: a conflict or ``behind`` needs a change, an
uncomputed state is pending.) The per-PR reasons come from ``ready.build_kinds``, stacking
included. A PR outside the loop gets no check at all.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import struct
import sys

from . import ci, ready, util

NAME = ci.MERGE_CHECK
SUCCESS, PENDING, FAILURE = "success", "pending", "failure"
SUMMARY_MAX = 60_000          # GitHub's check-run summary allows 65535 characters


def decide(kinds: list[tuple[str, str]], required: bool = True) -> tuple[str | None, str]:
    """``(state, summary)`` from ``ready.assess_kinds``' reasons; state ``None`` when the PR is not
    the loop's (no check is posted). ``required`` (``base_requires_check``): whether the base may
    require this check; only then is GitHub's ``blocked`` left out, else it is a wait."""
    if any(kind == ready.OUTSIDE for kind, _ in kinds):
        return None, "not a loop PR"
    counted = [(ready.PENDING if kind == ready.GITHUB else kind, text) for kind, text in kinds
               if kind != ready.GITHUB or not required]
    failing = [text for kind, text in counted if kind == ready.FAILURE]
    failing.sort(key=lambda text: not text.startswith(ready.RULED))    # #2868: the ruling first
    waiting = [text for kind, text in counted if kind != ready.FAILURE]
    if failing:
        state = FAILURE
    elif waiting:
        state = PENDING
    else:
        return SUCCESS, "Approved at this head; nothing the loop knows holds it."
    lines = ([f"- {text}" for text in failing]
             + ([""] if failing and waiting else [])
             + ([f"- (waiting) {text}" for text in waiting] if failing else
                [f"- {text}" for text in waiting]))
    head = ("Blocked: what has to change, then what is still in progress."
            if state == FAILURE else "In progress: nothing needs a change yet.")
    return state, (head + "\n\n" + "\n".join(lines))[:SUMMARY_MAX]


def base_requires_check(loop: dict, base: str | None = None) -> bool:
    """Whether GitHub's ``blocked`` may be ``base`` (the loop's base when ``None``) waiting on this
    check (#1227): True when that branch requires ``diaktoros/review`` or a read of its protection
    did not answer; False only when both reads answered and neither requires it."""
    from . import protection
    found = protection.read({**loop, "base": base} if base else loop)
    return found.required or bool(found.unread)


def _blocked_counts(loop: dict, prs: list[dict], kinds: dict,
                    only: set[int] | None = None) -> dict[int, bool]:
    """``decide``'s ``required`` per PR for one refresh, from the protection of the branch each PR
    actually targets (a stacked PR targets its parent's branch, #1227). Only PRs carrying GitHub's
    ``blocked`` (and in ``only``, when given) are looked up, and each distinct base is read once.
    A PR whose base ref is missing or malformed has an unknown base: True, with no read (never the
    loop's base, which may differ in what it requires). A PR left out maps to True by its caller,
    which ``decide`` never consults without a ``blocked`` reason."""
    out: dict[int, bool] = {}
    by_base: dict[str, bool] = {}
    for pr in prs:
        number = pr.get("number")
        if only is not None and number not in only:
            continue
        if not any(kind == ready.GITHUB for kind, _ in kinds.get(number) or []):
            continue
        base = (pr.get("base") if isinstance(pr.get("base"), dict) else {}).get("ref")
        if not isinstance(base, str) or not base.strip():
            # Vex F1 round 2 on #1947: a missing or malformed base ref is an unknown base, never
            # the loop's: taken as requiring the check (no read), as an unread base is.
            out[number] = True
            continue
        if base not in by_base:
            by_base[base] = base_requires_check(loop, base)
        out[number] = by_base[base]
    return out


def title(state: str) -> str:
    """The one-line title GitHub shows next to the check."""
    return {SUCCESS: "Ready to merge", FAILURE: "Not mergeable",
            PENDING: "Waiting"}.get(state, "Waiting")


# -- posting (M2b-2) ---------------------------------------------------------------------------
#
# The host posts the state with the reviewer seat's credential: a check run when the reviewer is a
# GitHub App (it needs Checks: write; branch protection can pin the check to that App), else a
# commit status (the reviewer's PAT needs repo:status; it cannot be pinned). One record per PR in
# the loop's state dir keeps a write to a real change: a new head, state or summary.

FILE = "merge-check.json"
STATUS_DESCRIPTION_MAX = 140    # GitHub's commit-status description limit


LOCK = util.register_lock("merge-check.lock")


# Linux's open-file-description record locks (F_OFD_SETLK / F_OFD_SETLKW, Python 3.12+ names
# them): owned by the descriptor, like ``flock``, so two writers in one process exclude each other
# too, and closing the descriptor releases the lock. A plain ``lockf`` lock is per process.
# Elsewhere the numbers mean other commands, so there is no per-PR lock off Linux.
_OFD = sys.platform.startswith("linux")
_OFD_SETLK = getattr(fcntl, "F_OFD_SETLK", 37)
_OFD_SETLKW = getattr(fcntl, "F_OFD_SETLKW", 38)


def _lock_pr(fd: int, number: int, wait: bool) -> bool:
    """Take byte ``number`` of the lock file exclusively for this descriptor: one PR's writer
    lock (#1257). False when ``wait`` is off and another writer holds that PR. Off Linux, or on a
    filesystem without these locks, it takes the whole file instead (``flock``), so every PR's
    writers share one lock there, as before #1257: a mark then yields to a refresh posting any PR
    (delayed to the next refresh, never lost).

    Before the byte lock it takes a *shared* ``flock`` on the whole file: a writer of a version
    before #1257 takes that file with an exclusive ``flock`` and knows nothing of byte locks, so
    during an upgrade an old refresh still running and a new mark still exclude each other (review
    of #1953). Shared ``flock`` locks never conflict among themselves, so new writers are only
    scoped by the byte lock."""
    if _OFD:
        if not _flock(fd, fcntl.LOCK_SH, wait):
            return False                                # an old-version writer holds the file
        record = struct.pack("@hhqqi0q", fcntl.F_WRLCK, os.SEEK_SET, number, 1, 0)
        try:
            fcntl.fcntl(fd, _OFD_SETLKW if wait else _OFD_SETLK, record)
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return False
            if exc.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                raise
        fcntl.flock(fd, fcntl.LOCK_UN)                  # no byte locks here: the whole file below
    return _flock(fd, fcntl.LOCK_EX, wait)


def _flock(fd: int, kind: int, wait: bool) -> bool:
    """``flock`` ``fd`` with ``kind``; False when ``wait`` is off and another descriptor holds a
    conflicting lock."""
    try:
        fcntl.flock(fd, kind | (0 if wait else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return True


@contextlib.contextmanager
def _writer(st, number: int, wait: bool = True):
    """The one merge-check writer for PR ``number`` (#1251): held from reading what was posted
    through the POST to recording it, so two writers never both decide nothing is posted for a
    head and both create a run. Scoped to the PR (#1257): a refresh posting PR A never holds off
    a mark for PR B (the record they share is read and written under the state lock). Taken before
    the state lock, never inside it. Yields False when ``wait`` is off and another writer holds
    this PR. The lock file stays empty: a byte-range lock writes nothing."""
    st.dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(st.dir / LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:                                # closing the descriptor releases the lock
        yield _lock_pr(fd, int(number), wait)
    finally:
        os.close(fd)


def _digest(state: str, summary: str) -> str:
    import hashlib
    return hashlib.sha256(f"{state}\n{summary}".encode()).hexdigest()[:16]


def post(loop: dict, number: int, head: str, state: str, summary: str,
         run_id: int | None = None) -> tuple[int | None, str]:
    """Write one check (``(run id, "")``) or commit status (``(None, "")``) for ``head``; on a failed
    write ``(run_id, why)``. A check run already posted for this head is updated, not duplicated."""
    from . import config, gh
    login = config.seat_login(loop, "reviewer")
    repo = loop["repo"]
    if config.reviewer_is_app(loop):
        body = {"name": NAME, "head_sha": head,
                "output": {"title": title(state), "summary": summary}}
        if state == PENDING:
            body["status"] = "in_progress"
        else:
            body.update(status="completed", conclusion=state)
        if run_id:
            done = gh.api(loop, f"/repos/{repo}/check-runs/{run_id}", method="PATCH",
                          body={k: v for k, v in body.items() if k != "head_sha"}, login=login)
            if isinstance(done, dict) and done.get("id") == run_id:
                return run_id, ""
            if not gh.last_error().startswith("HTTP 404"):
                # #1230: only a run that is gone gets a new one; any other failure is retried on
                # the next refresh, so a head never carries two runs of the check.
                return run_id, gh.last_error() or "check run not updated"
        done = gh.api(loop, f"/repos/{repo}/check-runs", method="POST", body=body, login=login)
        if isinstance(done, dict) and type(done.get("id")) is int:
            return done["id"], ""
        return run_id, gh.last_error() or "check run not written"
    reasons, link = ruling_target([line[2:] for line in summary.splitlines()
                                   if line.startswith("- ")])
    first = reasons[0] if reasons else summary.splitlines()[0] if summary else ""
    body = {"state": state, "context": NAME,             # a status shows one line: the first reason
            "description": description(state, first), **({"target_url": link} if link else {})}
    done = gh.api(loop, f"/repos/{repo}/statuses/{head}", method="POST", body=body, login=login)
    if isinstance(done, dict) and done.get("context") == NAME:
        return None, ""
    return None, gh.last_error() or "commit status not written"


def ruling_target(reasons: list[str]) -> tuple[list[str], str]:
    """``(reasons, link)``: a ruled reason's link to the ruling's PR comment (``ready.RULING_LINK``,
    #2889) moved out of the reasons, for a commit status's ``target_url``; its one line keeps the
    words, which a 140-character description would otherwise cut for the link."""
    link, kept = "", []
    for reason in reasons:
        text, sep, url = reason.partition(ready.RULING_LINK)
        if sep and not link:
            link = url
        kept.append(text)
    return kept, link


def description(state: str, first: str) -> str:
    """A commit status's one line: the state's title and the first reason, within GitHub's 140
    characters. A longer reason loses its middle, not its end (#2313): the end is the turn's note
    (#753), and a held turn's note ends with when it resumes."""
    text = f"{title(state)}: {first}" if first else title(state)
    if len(text) <= STATUS_DESCRIPTION_MAX:
        return text
    keep = STATUS_DESCRIPTION_MAX - 1
    start = min(64, keep // 2)
    return text[:start] + "…" + text[len(text) - (keep - start):]


def refresh(loop: dict, st, only: set[int] | None = None, log=lambda _msg: None,
            reads: ready.SweepReads | None = None) -> int:
    """Post the merge check for every open loop PR (or those in ``only``) whose state changed since
    it was last posted; the number written. Nothing is read or written while the check is off. An
    unreadable PR listing writes nothing (never a guess). With ``only``, only those PRs (and the
    PRs they are stacked on) are read (#1645). ``reads``: the watchdog sweep's reads, shared with
    the ready-set notice (#3034); the listing is still this refresh's own."""
    from . import config
    if not config.merge_check_on(loop):
        return 0
    import time
    with st.locked():                   # what the store held before the listing (#1260)
        before = st.kv_get(st.dir / FILE, {})
    before = before if isinstance(before, dict) else {}
    prs, kinds, error = ready.collect_kinds(loop, st, only, reads)
    if error:
        log(f"merge check not refreshed: {error}")
        return 0
    path = st.dir / FILE
    written = 0
    required = _blocked_counts(loop, prs, kinds, only)
    for pr in prs:
        number = pr["number"]
        head = (pr.get("head") or {}).get("sha") or ""
        if not head or (only is not None and number not in only):
            continue
        state, summary = decide(kinds.get(number) or [], required.get(number, True))
        if state is None:
            continue                                   # not a loop PR: no check
        digest = _digest(state, summary)
        with _writer(st, number):
            with st.locked():
                memory = st.kv_get(path, {})
                memory = memory if isinstance(memory, dict) else {}
                last = memory.get(str(number)) if isinstance(memory.get(str(number)), dict) else {}
            if last.get("head") == head and last.get("digest") == digest:
                continue
            run_id = last.get("run_id") if last.get("head") == head else None
            run_id, why = post(loop, number, head, state, summary, run_id=run_id)
            if why:
                log(f"#{number} @ {head[:7]}: merge check not posted ({why})")
                continue
            with st.locked():
                memory = st.kv_get(path, {})
                memory = memory if isinstance(memory, dict) else {}
                memory[str(number)] = {"head": head, "state": state, "digest": digest,
                                       "at": time.time(), **({"run_id": run_id} if run_id else {})}
                # Drop only what the listing shows gone and was already there, unchanged, before
                # it (#1258): a pending mark made mid-refresh, for a PR the listing predates, is
                # kept. Compared by content, not by wall-clock stamps, so a clock stepped back
                # between the two reads cannot make a later mark look older (#1260).
                open_numbers = {str(p["number"]) for p in prs}
                memory = {k: v for k, v in memory.items()
                          if k in open_numbers or k not in before or v != before[k]}
                st.kv_set(path, memory)
        written += 1
        log(f"#{number} @ {head[:7]}: merge check {state}")
    return written


def posted_state(st, number: int, head: str) -> str | None:
    """The state ``merge-check.json`` last recorded posting for this PR at ``head`` (``success``,
    ``pending`` or ``failure``), or None when nothing is recorded for that head."""
    with st.locked():
        memory = st.kv_get(st.dir / FILE, {})
    last = memory.get(str(number)) if isinstance(memory, dict) else None
    if not isinstance(last, dict) or last.get("head") != head:
        return None
    return str(last.get("state") or "")


def has_head(st, number: int, head: str) -> bool:
    """Whether ``merge-check.json`` already holds ``head`` for this PR: the check was decided
    (or marked pending) for it, so nothing new has to be posted on its account."""
    return posted_state(st, number, head) is not None


def mark_pending(loop: dict, st, number: int, head: str, why: str) -> bool:
    """Post ``pending`` for a head nothing has been posted for yet (#1242): a PR entering the loop
    shows the check at once, not after the first refresh. One write, no PR listing, so it is cheap
    enough for a gate; the next ``refresh`` decides the real state and updates the same run.
    Best effort: True only when it wrote."""
    import time
    from . import config, gh
    try:
        if not config.merge_check_on(loop) or not head:
            return False
        path = st.dir / FILE
        with _writer(st, number, wait=False) as mine:
            if not mine:
                return False     # a refresh is posting this PR now: it writes the real state
            if has_head(st, number, head):
                return False                           # already posted for this head
            # Only what is known without reading the PR: the next refresh gives the real reasons.
            # A bullet, so a commit status reads "Waiting: review queued; …" (#1258), not twice.
            summary = (f"Waiting.\n\n- {why}; the full check follows once the loop reads this "
                       "head")
            run_id, failed = post(loop, number, head, PENDING, summary)
            if failed:
                return False
            with st.locked():
                memory = st.kv_get(path, {})
                memory = memory if isinstance(memory, dict) else {}
                memory[str(number)] = {"head": head, "state": PENDING, "at": time.time(),
                                       "digest": _digest(PENDING, summary),
                                       **({"run_id": run_id} if run_id else {})}
                st.kv_set(path, memory)
            return True
    except (Exception, gh.GateBudgetExceeded):
        # Never changes what the gate decided (shadow review of #1249): the turn is already armed,
        # so a gate budget spent on this extra write must not end the gate as a failure.
        return False


def refresh_new_head(loop: dict, st, number: int, head: str) -> None:
    """A gate declined an event at ``head`` (#1797): post the check for it now, with the reason
    the loop gives, instead of leaving the head without one until the next sweep. Best effort,
    like ``refresh_quietly``; nothing is read or written when the check is off or already holds
    this head, so a redelivered event costs nothing."""
    from . import config, gh
    try:
        if not config.merge_check_on(loop) or has_head(st, number, head):
            return
        refresh_quietly(loop, number)
    except (Exception, gh.GateBudgetExceeded):  # noqa: S110
        pass                   # a gate's spent budget must not turn its decision into a failure


def refresh_quietly(loop: dict, number: int | None = None) -> None:
    """``refresh`` after an event (a verdict, a shadow review, a ruling): best effort, never raises;
    the watchdog's sweep refreshes every open PR anyway."""
    try:
        from . import state as state_mod
        from .util import log
        refresh(loop, state_mod.state_for(loop), only=None if number is None else {number},
                log=log)
    except Exception as exc:              # a check that could not be posted never fails the event
        try:
            from .util import log
            log(f"merge check refresh failed: {type(exc).__name__}: {exc}")
        except Exception:  # noqa: S110  the fallback of the log line itself
            pass
