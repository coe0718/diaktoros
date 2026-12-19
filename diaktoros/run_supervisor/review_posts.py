"""The ledger side of a reviewer run whose review POST the host could not confirm (#1927).

A review POST that failed, or whose review could not be read back in the turn, is never sent
again in that turn: a review GitHub is slow to list may still show up, so a few minutes of empty
reads prove nothing (the maintainer's decision on #3140, F5). Once its worker has exited, such a
run ends ``uncertain`` with its error starting ``UNKNOWN`` (``tag``), and from then on:

* it holds only its own PR and head, never a slot of the reviewer seat (``SEAT_FREE``, read by
  ``_blocked`` and ``seat_holds``), so other PRs' reviews start. Every other uncertain run, a
  worker that may still be alive included, keeps its slot as before, and so does one a restore
  marked (``RESTORED``), whose worker the readback may never prove gone;
* the watchdog reads it back on each sweep (``review_settle``) and ends it here: ``succeeded``
  with its receipt confirmed when its review shows up at the generation it was claimed for,
  nothing posted again (``failed`` and final, its receipt only ``posted``, when the PR changed
  under it); or ``failed``, its
  claim released, once every read has answered without it for ``SETTLE_AFTER_S`` since the POST,
  so the next event or request at that head starts a fresh turn. A read that fails or can't be
  told apart keeps it uncertain, and its notices still go out.
"""
from __future__ import annotations

import time

UNKNOWN = 'review post outcome unknown: '
# A reviewer run a restore caught in flight (``state.restore_settle``, #1053): read back like any
# other, but it keeps its slot (#1053 review round 3, F6) — its worker is never proven gone.
RESTORED = UNKNOWN + 'in flight when the backup was taken: restored as uncertain (#1053)'
SETTLED_ABSENT = 'review post settled: not on the PR: '
# Seconds every read must answer without the review, at the least, before its claim is released.
SETTLE_AFTER_S = 30 * 60
# The runs read back: uncertain reviewer runs whose review post is unknown.
_READ = ("({r}seat='reviewer' AND {r}state='uncertain' AND "
         f"substr(COALESCE({{r}}error,''),1,{len(UNKNOWN)})='{UNKNOWN}')")
# The runs that keep a slot of their seat: all but those read back, a restored one excepted.
SEAT_FREE = "(" + _READ.format(r='') + f" AND COALESCE(error,'')<>'{RESTORED}')"


def frees_seat(error) -> bool:
    """Whether an uncertain reviewer run with ``error`` holds only its PR (``SEAT_FREE``)."""
    error = str(error or '')
    return error.startswith(UNKNOWN) and error != RESTORED


def tag(receipt, error):
    """``error`` for a run that ends uncertain: marked ``UNKNOWN`` when ``receipt`` is the
    claimed review receipt of a stopped worker, kept with its attempt's mark (one claimed before
    marks were kept can't be found later, so it keeps its slot)."""
    if receipt is None or not receipt['attempt'] or str(error or '').startswith(UNKNOWN):
        return error
    return UNKNOWN + (error or 'the turn ended before the review was confirmed')


def held(sup, repo: str) -> list:
    """The runs ``review_settle`` reads back in ``repo``: uncertain reviewer runs marked
    ``UNKNOWN`` with a claimed receipt that keeps its attempt's mark."""
    with sup._connect() as con:
        return con.execute(
            "SELECT r.id,r.repo,r.pr,r.head,r.generation,x.principal_id,x.attempt,x.sent,x.created,"
            "x.absent_since FROM runs r JOIN review_receipts x ON x.run_id=r.id "
            "WHERE r.repo=? AND x.state='claimed' AND x.generation=r.generation AND "
            "x.attempt IS NOT NULL AND " + _READ.format(r='r.') + " ORDER BY r.updated,r.id",
            (repo,)).fetchall()


def unseen(sup, run_id: str, absent: bool, now: float | None = None) -> float | None:
    """Record one read: ``absent`` (it answered, without the review) starts or keeps the run of
    such reads; anything else ends it. Returns when that run began, or None."""
    now = time.time() if now is None else now
    with sup._connect() as con:
        con.execute('BEGIN IMMEDIATE')
        con.execute("UPDATE review_receipts SET absent_since=CASE WHEN ? THEN "
                    "COALESCE(absent_since, ?) ELSE NULL END WHERE run_id=? AND state='claimed'",
                    (absent, now, run_id))
        row = con.execute("SELECT absent_since FROM review_receipts WHERE run_id=?",
                          (run_id,)).fetchone()
        con.execute('COMMIT')
    return row['absent_since'] if row is not None else None


def settle(sup, run_id: str, review_id: int | None, now: float | None = None,
           ineligible: str = '') -> bool:
    """End a run ``held`` lists: ``succeeded`` with its receipt confirmed when ``review_id`` is
    its review, found on the PR (``failed`` and final, the receipt only ``posted``, with the
    ``ineligible`` reason the PR changed under it, as ``record_review_ineligible``); with None,
    ``failed`` and its claim released, only once its reads have answered without it for
    ``SETTLE_AFTER_S``. Checked again under the ledger's lock, with its worker gone. Whether
    it settled: only one caller ever sees True for a run."""
    now = time.time() if now is None else now
    with sup._connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute("SELECT pid,state,error,seat,launch_intent,repo,pr,head FROM runs "
                          "WHERE id=? AND " + _READ.format(r=''), (run_id,)).fetchone()
        receipt = con.execute("SELECT x.sent,x.created,x.absent_since FROM review_receipts x "
                              "JOIN runs r ON r.id=x.run_id WHERE x.run_id=? AND "
                              "x.state='claimed' AND x.generation=r.generation",
                              (run_id,)).fetchone()
        if row is None or receipt is None or not sup._turn_gone(row) or not (
                review_id is not None or _long_absent(con, run_id, receipt, now)):
            con.execute('COMMIT')
            return False
        if review_id is not None and ineligible:
            from . import REVIEWED_PR_INELIGIBLE
            con.execute("UPDATE review_receipts SET state='posted',review_id=?,verdict=? "
                        "WHERE run_id=? AND state='claimed'", (review_id, receipt['sent'], run_id))
            state, error = 'failed', f'{REVIEWED_PR_INELIGIBLE} {ineligible}'
        elif review_id is not None:
            con.execute("UPDATE review_receipts SET state='confirmed',review_id=?,verdict=?,"
                        "confirmed=? WHERE run_id=? AND state='claimed'",
                        (review_id, receipt['sent'], now, run_id))
            state, error = 'succeeded', None
        else:
            con.execute("DELETE FROM review_receipts WHERE run_id=? AND state='claimed'",
                        (run_id,))
            state = 'failed'
            error = (f"{SETTLED_ABSENT}every read of its reviews for "
                     f"{int(now - receipt['absent_since']) // 60} minutes answered without it")
        con.execute("UPDATE runs SET state=?,error=?,lease=NULL,updated=?,finished=? "
                    "WHERE id=? AND state='uncertain'", (state, error, now, now, run_id))
        con.execute('COMMIT')
    from . import workers
    workers._release_claim(row, run_id)
    return True


def _long_absent(con, run_id: str, receipt, now: float) -> bool:
    """Whether a run's reads have answered without its review for ``SETTLE_AFTER_S`` since the
    POST, and nothing else it may have written stands (a reviewer-filed issue of unknown
    outcome keeps it for the operator)."""
    since = receipt['absent_since']
    if since is None or since < receipt['created'] or now - since < SETTLE_AFTER_S:
        return False
    return not con.execute("SELECT 1 FROM filed_issues WHERE run_id=? AND state IN "
                           "('recorded','uncertain')", (run_id,)).fetchone()


def later_review(sup, run_id: str) -> bool:
    """Whether a review of the run's PR was claimed after its own (by another run): its findings
    are already recorded over this one's, which must not be applied on top of them."""
    with sup._connect() as con:
        return con.execute(
            "SELECT 1 FROM review_receipts x JOIN runs r ON r.id=x.run_id "
            "JOIN runs s ON s.id=? JOIN review_receipts o ON o.run_id=s.id "
            "WHERE r.repo=s.repo AND r.pr=s.pr AND r.id<>s.id AND x.created>o.created",
            (run_id,)).fetchone() is not None
