"""Settle a ruling's PR comment whose POST outcome is unknown (#2909).

A ruling comment ends ``uncertain`` when its POST raised after it may have been sent, and stays
``posting`` when the process died mid-POST. The loop never posts it again: GitHub may have applied
it. But the comment can be found. ``ruling_comment_body`` writes the run id into it
(``run `<run_id>```), and it is posted as the adjudicator's login, so a comment by that login on
that PR carrying that run id is the ruling's and nothing else's.

The watchdog's sweep reads each such PR's issue comments once and never posts:
- **found:** the ruling is recorded ``posted`` with that comment's id, so ``explain``, the merge
  check and the notices link it;
- **not found** once ``SETTLE_S`` has passed since the outcome was recorded (GitHub's listing can
  lag a POST): recorded ``denied``, as not posted, so nothing reads it as on the PR;
- **unreadable**, or no adjudicator login to match: left as it is for the next sweep.

A ``posting`` row is read only once its run has ended (a live run may still record the outcome),
and becomes ``uncertain`` first: ``posting`` only ever leaves for an outcome.
"""
from __future__ import annotations

import time

from . import config, gh

SETTLE_S = 10 * 60
LIMIT = 20            # rulings per sweep; the rest wait for the next one
NOT_FOUND = "POST not applied: no comment by {login} with run {run_id} on the PR"


def marker(run_id: str) -> str:
    """The text of ``ruling_comment_body`` that names the ruling's run."""
    return f"run `{run_id}`"


def _unsettled(db, repo: str) -> list[dict]:
    """The loop's rulings whose comment outcome is unknown and whose run is no longer live."""
    from .run_supervisor import views
    con = views.read_only_connect(db)
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT x.run_id,x.pr,x.comment,x.updated FROM rulings x LEFT JOIN runs r "
            "ON r.id=x.run_id WHERE x.repo=? AND x.comment IN ('uncertain','posting') AND "
            "COALESCE(r.state,'') NOT IN ('claimed','launching','running') "
            "ORDER BY x.updated,x.run_id LIMIT ?", (repo, LIMIT)).fetchall()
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


def sweep(loop: dict, log=lambda _line: None, now: float | None = None, db=None) -> int:
    """Settle what can be settled of this loop's unknown ruling comments; how many were."""
    from .run_supervisor import Supervisor
    login = config.adjudicator_login(loop)
    if not login:
        return 0
    db = db or config.host_path("ledger")
    now = time.time() if now is None else now
    supervisor, comments, settled = Supervisor(db), {}, 0
    for row in _unsettled(db, loop["repo"]):
        run_id, number = row["run_id"], int(row["pr"])
        if row["comment"] == "posting":       # its run ended mid-POST: the outcome is unknown
            supervisor.ruling_status(run_id, comment="uncertain",
                                     comment_error="POST outcome unknown: its run ended mid-POST")
        if number not in comments:
            comments[number] = gh.issue_comments_read(loop, number)[0]
        if comments[number] is None:
            continue                          # unreadable: the next sweep tries again
        found = _found(comments[number], login, run_id)
        if found is not None:
            supervisor.ruling_status(run_id, comment="posted", comment_id=found, comment_error="")
            log(f"#{number}: ruling {run_id[:7]}'s comment found on the PR ({found})")
        elif now - float(row["updated"]) >= SETTLE_S:
            supervisor.ruling_status(run_id, comment="denied",
                                     comment_error=NOT_FOUND.format(login=login, run_id=run_id))
            log(f"#{number}: ruling {run_id[:7]}'s comment is not on the PR; recorded not posted")
        else:
            continue
        settled += 1
    return settled
