"""Settle a ruling's PR comment whose POST outcome is unknown (#2909).

A ruling comment ends ``uncertain`` when its POST raised after it may have been sent, and stays
``posting`` when the process died mid-POST. The loop never posts it again: GitHub may have applied
it. But the comment can be found. ``ruling_comment_body`` writes the run id into it
(``run `<run_id>```), and it is posted as the adjudicator's login, so a comment by that login on
that PR carrying that run id is the ruling's and nothing else's.

The watchdog's sweep reads each such PR's issue comments once and never posts:
- **found:** a comment by the login the POST went out as (``comment_login``) that names the run:
  the ruling is recorded ``posted`` with that comment's id, so ``explain`` and the merge check
  link it from then on (a feed or operator notice already sent keeps the unknown outcome: each
  is sent once and never changed, #2977);
- **not found** once ``SETTLE_S`` has passed since the outcome became unknown (GitHub's listing
  can lag a POST): recorded ``denied``, as not posted, so nothing reads it as on the PR;
- **unreadable**: left as it is for the next sweep.

A ruling from before ``comment_login`` was recorded is left as it is: the login its POST went out
as is unknown, so no comment can be shown to be its own, nor its absence to mean anything
(#2925 review F3, F5). ``python -m diaktoros.run_supervisor rulings`` still shows it.

A ``posting`` row is read only once its run has provably ended (``ENDED``; a lost run's
``uncertain`` does not prove its broker gone, and it may still record the outcome, #2925 review
F4). It becomes ``uncertain`` first, since ``posting`` only ever leaves for an outcome, and its
window starts then (F2). Each sweep takes the ``LIMIT`` least recently checked, and a check that
settles nothing moves the ruling to the back, so unreadable PRs never starve the rest (F1).
"""
from __future__ import annotations

import time

from . import config, gh

SETTLE_S = 10 * 60
LIMIT = 20            # rulings per sweep; the rest wait for the next one
ENDED = ("succeeded", "failed", "cancelled")   # written only once the run's worker is gone
NOT_FOUND = "POST not applied: no comment by {login} with run {run_id} on the PR"


def marker(run_id: str) -> str:
    """The text of ``ruling_comment_body`` that names the ruling's run."""
    return f"run `{run_id}`"


def _unsettled(db, repo: str) -> list[dict]:
    """The loop's rulings whose comment outcome is unknown, least recently checked first."""
    from .run_supervisor import views
    con = views.read_only_connect(db)
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT x.run_id,x.pr,x.comment,x.updated,x.comment_login,x.comment_since "
            "FROM rulings x "
            "LEFT JOIN runs r ON r.id=x.run_id WHERE x.repo=? AND x.comment_login IS NOT NULL "
            "AND x.comment_login<>'' AND (x.comment='uncertain' OR "
            f"(x.comment='posting' AND r.state IN ({','.join('?' * len(ENDED))}))) "
            "ORDER BY COALESCE(x.comment_checked,0),x.updated,x.run_id LIMIT ?",
            (repo, *ENDED, LIMIT)).fetchall()
    finally:
        con.close()
    return [dict(row) for row in rows]


def _found(comments: list, login: str, run_id: str) -> int | None:
    """The id of the oldest comment by ``login`` that names ``run_id``, or None."""
    for comment in sorted((c for c in comments if isinstance(c, dict)
                           and type(c.get("id")) is int), key=lambda c: c["id"]):
        user = comment.get("user")
        author = str(user.get("login") or "") if isinstance(user, dict) else ""
        if author.casefold() == login.casefold() and marker(run_id) in str(comment.get("body") or ""):
            return comment["id"]
    return None


def _settle(supervisor, row: dict, comments: list | None, now: float, log) -> bool:
    """Record the ruling's comment outcome if the PR's comments establish it; whether it did."""
    run_id, number, login = row["run_id"], int(row["pr"]), row["comment_login"]
    if comments is None:
        return False                      # unreadable: the next sweep tries again
    found = _found(comments, login, run_id)
    if found is not None:
        supervisor.ruling_status(run_id, comment="posted", comment_id=found, comment_error="")
        log(f"#{number}: ruling {run_id[:7]}'s comment found on the PR ({found})")
        return True
    since = row["comment_since"] if row["comment_since"] is not None else row["updated"]
    if now - float(since) >= SETTLE_S:      # comment_since: notices also move `updated` (F6)
        supervisor.ruling_status(run_id, comment="denied",
                                 comment_error=NOT_FOUND.format(login=login, run_id=run_id))
        log(f"#{number}: ruling {run_id[:7]}'s comment is not on the PR; recorded not posted")
        return True
    return False


def sweep(loop: dict, log=lambda _line: None, now: float | None = None, db=None) -> int:
    """Settle what can be settled of this loop's unknown ruling comments; how many were."""
    from .run_supervisor import Supervisor
    db = db or config.host_path("ledger")
    now = time.time() if now is None else now
    supervisor, comments, settled = None, {}, 0
    for row in _unsettled(db, loop["repo"]):
        supervisor = supervisor or Supervisor(db)
        run_id, number = row["run_id"], int(row["pr"])
        if row["comment"] == "posting":       # its run ended mid-POST: the outcome is unknown
            supervisor.ruling_status(run_id, comment="uncertain", since=now,
                                     comment_error="POST outcome unknown: its run ended mid-POST")
            row["comment_since"] = now        # the settle window starts now (#2925 review F2)
        if number not in comments:
            comments[number] = gh.issue_comments_read(loop, number)[0]
        if _settle(supervisor, row, comments.get(number), now, log):
            settled += 1
        else:
            supervisor.ruling_status(run_id, checked=now)     # to the back of the queue
    return settled
