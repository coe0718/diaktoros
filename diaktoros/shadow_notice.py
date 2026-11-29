"""The observer's ``shadow`` notice (#1424): what the shadow review decided at an approved head.

Sent only when the shadow decides something: the reviewer's effective review at the head is its
own standing approval (``gate.shadows.approval_stands``, the rule ``shadow_escalation`` uses). A
recorded APPROVE is routine and names the merge check's last posted state; a REQUEST_CHANGES is
urgent and says whether it went for a ruling; with ``shadow.escalate`` on, a run that ended with
no verdict (failed, cancelled, uncertain) is urgent and says whether the merge check waits on it,
from ``gate.shadows.shadow_state``, the same source ``ready`` and the merge check read (#1683: only
a newer reviewer turn's lost shadow holds the head; a single turn's is a note). With escalate off,
a shadow with no verdict sends nothing (#218: it is only a sample).

Two callers, one rule: the shadow's own finish (``ShadowTurns._shadow_notice``) and the watchdog
sweep at an approved head (``reconcile``, from ``scripts/watchdog._approved``). The sweep covers
every end the finish does not see or could not finish: a GitHub read that failed at the finish, a
run cancelled before launch (``RunIntake.cancel``), a worker lost and its run ended by
``recover``. The observer key is per run and outcome (``identity=run_id``), so the two never send
it twice.

The sweep has no time limit (#2773 review 2): a run whose notice was never handed to the observer
stays owed for as long as the head is open and approved, however long GitHub or the watchdog was
down. What stops a resend once the observer ledger forgets a delivered notice
(``observer.RETENTION_S``) is ``FILE``: one entry per PR naming the head, the run and each kind
of notice of that run the observer's ledger has taken (sent, queued for a digest, or failed and
left to its retries). It is kept per kind, as the observer key is (#2799): an operator retry
re-arms the same run id, so a shadow that failed (its no-verdict notice settled) and then
recorded a verdict still owes that verdict's notice. A run that owes none is never settled; the
sweep re-decides it from local reads only (the reviews are the sweep's own). A new head or run
replaces the entry, so the file holds one small entry per PR.

The same retry overwrites the run's state and verdict, so a notice the ended run still owed (its
finish's GitHub read failed, or no finish ran: a cancel, a lost worker) would be lost with them
when the retry comes before the sweep (#2802 review F2). ``owe``, called by ``retry`` once it
will re-arm a shadow run, keeps that run's end in the entry (``owed``: head, run and kind → state
and verdict). ``owe`` never changes the entry's head, run or settled kinds, and no settlement
drops what is owed (#2802 review F4: a retry of an old head's shadow must not erase the current
head's). Only ``reconcile``, at the PR's current approved head, disposes of it: it sends each end
owed by a run of the head's active reviewer turn before that turn's current end, and drops an end
owed at another head or by an older turn's run (#2802 review F3). Those are superseded, as an older
turn's unsent end always was: the newer turn's own shadow is the one the merge check waits on.
"""
from __future__ import annotations

from . import config, gate, gh, merge_check, observer, transition

EVENT = "shadow"
# {PR: {"head", "run", "kinds", "owed"}}: the run's settled notices, and the ends it owes one for
FILE = "shadow-notices.json"


def read_reviews(loop: dict, st, number: int, head: str):
    """The effective reviews at ``head``, read live (raises when GitHub cannot be read)."""
    return transition.effective_reviews(loop, st, number, head, gh.reviews(loop, number))


def _ruling_words(escalated: str | None) -> str:
    """What became of a dissent, from ``shadow_escalation``'s outcome."""
    if escalated in ("new", "already"):
        return "sent for a ruling"
    return f"not sent for a ruling ({escalated or 'not tried'})"


def _no_verdict_words(loop: dict, number: int, head: str, state: str, db=None) -> str:
    """The no-verdict notice's middle: whether the merge check waits on the shadow, as
    ``shadow_state`` decides it, and the remedy."""
    kind, held, note = gate.shadows.shadow_state(loop, number, head, db=db)
    if held:
        wait = f"the merge check stays {kind or 'pending'}: {held}"
    else:
        wait = f"the merge check does not wait on it ({note or 'nothing to wait for'})"
    if state in ("failed", "cancelled"):
        nxt = f"hermes dk retry --loop {loop.get('id')} --pr {number} --seat shadow"
    else:
        nxt = f"hermes dk explain --loop {loop.get('id')} --pr {number}"
    return f"next: {nxt} · {wait}"


def compose(loop: dict, st, number: int, head: str, state: str, verdict: str,
            escalated: str | None, db=None) -> tuple[str, str] | None:
    """``(kind, outcome)`` of the notice for a shadow run that ended ``state`` with ``verdict``
    (``""`` for none), or None when it sends nothing. Approval is the caller's check."""
    if state in gate.shadows.SHADOW_OPEN:
        return None
    verdict = verdict if verdict in ("APPROVE", "REQUEST_CHANGES") else ""
    if not verdict and not config.shadow_escalate(loop):
        return None                          # #218: a shadow with no verdict is only a sample
    short = head[:7]
    check = merge_check.posted_state(st, number, head) or "not posted"
    if verdict == "APPROVE":
        return "approved", f"shadow approved @{short} · merge check: {check}"
    if verdict == "REQUEST_CHANGES":
        return "disagrees", (f"shadow disagrees @{short} · {_ruling_words(escalated)} · "
                             f"merge check: {check}")
    return "no-verdict", (f"shadow ended {state} with no verdict @{short} · "
                          f"{_no_verdict_words(loop, number, head, state, db)}")


def _key(loop: dict, number: int, head: str, run_id: str, kind: str) -> str:
    return observer.key_for(loop, number, head, EVENT, run_id, kind)


def send(loop: dict, st, number: int, head: str, run_id: str, state: str, verdict: str,
         escalated: str | None, reviews, db=None) -> bool:
    """Send the notice for one ended shadow run, if it owes one: whether it was handed to the
    observer (its ledger dedups a second call). ``reviews`` are the effective reviews."""
    if observer.configured(loop) or not observer.subscribes(loop, EVENT):
        return False
    got = compose(loop, st, number, head, state, verdict, escalated, db)
    if got is None or not gate.shadows.approval_stands(loop, st, number, head, reviews):
        return False
    kind, outcome = got
    key = _key(loop, number, head, run_id, kind)
    if settled(st, number, head, run_id, kind) or observer.recorded(st, key):
        _settle(st, number, head, run_id, kind)
        return False                         # already sent (the finish, or an earlier sweep)
    observer.notify(loop, st, "shadow", number, head, identity=run_id, outcome=outcome[:400],
                    outcome_kind=kind)
    if observer.recorded(st, key):
        _settle(st, number, head, run_id, kind)  # in the observer's ledger: its retries take over
    return True


def _data(st) -> dict:
    data = st.kv_get(st.dir / FILE, {})
    return data if isinstance(data, dict) else {}


def _entry(data: dict, number: int, head: str, run_id: str) -> dict:
    """The PR's entry as ``{"head", "run", "kinds", "owed"}`` for this run at ``head``: another
    head or run starts its kinds afresh; what is owed (``owe``) is kept whatever head or run."""
    entry = data.get(str(number))
    entry = entry if isinstance(entry, dict) else {}
    owed = entry.get("owed")
    owed = {k: v for k, v in owed.items() if isinstance(v, dict)} if isinstance(owed, dict) else {}
    same = entry.get("head") == head and entry.get("run") == run_id
    kinds = entry.get("kinds") if same else []
    return {"head": head, "run": run_id, "owed": owed,
            "kinds": [k for k in kinds if isinstance(k, str)] if isinstance(kinds, list) else []}


def _owed_key(head: str, run_id: str, kind: str) -> str:
    return f"{head}:{run_id}:{kind}"


def settled(st, number: int, head: str, run_id: str, kind: str) -> bool:
    """Whether ``FILE`` says this run's ``kind`` of notice at ``head`` was already handed to the
    observer."""
    with st.locked():
        return kind in _entry(_data(st), number, head, run_id)["kinds"]


def _settle(st, number: int, head: str, run_id: str, kind: str) -> None:
    """Record that this run's ``kind`` of notice is settled: the PR's one entry, which a newer
    head or run replaces, and to which another kind of the same run is added."""
    with st.locked():
        data = _data(st)
        entry = _entry(data, number, head, run_id)
        entry["owed"].pop(_owed_key(head, run_id, kind), None)
        if kind not in entry["kinds"]:
            entry["kinds"].append(kind)
        data[str(number)] = entry
        st.kv_set(st.dir / FILE, data)


def owe(loop: dict, st, number: int, head: str, run_id: str, state: str, verdict: str,
        db=None) -> None:
    """Keep the notice an ended shadow run owes, once ``RunIntake.retry`` will re-arm it and
    overwrite its state and verdict (see the module docstring); nothing when it owes none or
    its notice is settled. Only what is owed changes: the entry's head, run and kinds stay as
    they are. ``reconcile`` sends it, or drops it once superseded."""
    got = compose(loop, st, number, head, state, verdict, None, db)
    if got is None:
        return
    with st.locked():
        data = _data(st)
        entry = _entry(data, number, head, run_id)
        if got[0] in entry["kinds"]:
            return
        entry["owed"][_owed_key(head, run_id, got[0])] = {"head": head, "run": run_id,
                                                           "state": state, "verdict": verdict}
        kept = data.get(str(number))
        kept = kept if isinstance(kept, dict) else {"head": head, "run": run_id, "kinds": []}
        data[str(number)] = {**kept, "owed": entry["owed"]}
        st.kv_set(st.dir / FILE, data)


def _owed(st, number: int) -> list:
    """``[(key, run_id, state, verdict)]``: every end the PR's entry keeps owed (``owe``)."""
    with st.locked():
        entry = _entry(_data(st), number, "", "")
    return [(key, end["run"], str(end.get("state") or ""), str(end.get("verdict") or ""))
            for key, end in entry["owed"].items() if isinstance(end.get("run"), str)]


def _drop_owed(st, number: int, keys: list) -> None:
    """Forget owed ends that ``reconcile`` found superseded."""
    with st.locked():
        data = _data(st)
        entry = data.get(str(number))
        if isinstance(entry, dict) and isinstance(entry.get("owed"), dict):
            for key in keys:
                entry["owed"].pop(key, None)
            st.kv_set(st.dir / FILE, data)


def _active_runs(loop: dict, number: int, head: str, db=None):
    """``(run_ids, newest)`` for the shadow runs of the head's active reviewer turn (#1683):
    their ids, and ``(run_id, state, verdict)`` of the newest (None when there is none). None
    when the ledger cannot be read."""
    from . import run_supervisor
    con = run_supervisor.views.read_only_connect(db or run_supervisor.production_ledger())
    if con is None:
        return None
    try:
        repo = loop["repo"]
        turn = gate.shadows._active_turn(con, repo, number, head)
        scope, args = ("", ()) if turn is None else (" AND turn_key=?", (turn,))
        rows = con.execute("SELECT id, state FROM runs WHERE repo=? AND pr=? AND head=? "
                           f"AND seat='shadow'{scope} ORDER BY created DESC, updated DESC",
                           (repo, number, head, *args)).fetchall()
        review = rows and con.execute("SELECT verdict FROM shadow_reviews WHERE run_id=? ORDER "
                                      "BY created DESC LIMIT 1", (rows[0][0],)).fetchone()
    except Exception:
        return None
    finally:
        con.close()
    if not rows:
        return set(), None
    return ({str(r[0]) for r in rows},
            (str(rows[0][0]), str(rows[0][1]), str(review[0]) if review else ""))


def reconcile(loop: dict, st, number: int, head: str, reviews, escalated: str | None,
              db=None) -> bool:
    """The sweep's pass at an approved head: send the notice the newest ended shadow run of the
    active reviewer turn still owes, however long ago it ended, after each end a retry overwrote
    that is still owed by a run of that turn (see the module docstring). ``escalated`` is the
    sweep's own ``shadow_escalation`` outcome for the head."""
    active = _active_runs(loop, number, head, db)
    if active is None:
        return False                         # the ledger cannot be read: all of it waits
    ids, run = active
    sent, superseded = False, []
    for key, run_id, state, verdict in _owed(st, number):
        if run_id not in ids:                # a run at another head, or of an older turn
            superseded.append(key)
            continue
        sent = send(loop, st, number, head, run_id, state, verdict, escalated, reviews, db) or sent
    if superseded:
        _drop_owed(st, number, superseded)
    if run is None:
        return sent
    run_id, state, verdict = run
    got = compose(loop, st, number, head, state, verdict, escalated, db)
    if got is None or settled(st, number, head, run_id, got[0]):
        return sent                          # owes none, or handed over already
    return send(loop, st, number, head, run_id, state, verdict, escalated, reviews, db) or sent
