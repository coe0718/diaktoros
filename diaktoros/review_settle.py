"""Read back a reviewer run whose review post is unknown, on each watchdog sweep (#1927).

A review POST the turn could not confirm is never sent again in that turn (the maintainer's
decision on #3140, F5): its run ends ``uncertain``, holding only its PR (``run_supervisor.
review_posts``). This reads the PR's reviews for it once per sweep, and only once its worker is
positively gone, so no worker can post after the read:

* **found**: a review by the run's reviewer, at its head, in the state its verdict was sent in,
  whose body carries the attempt's mark (``review_readback.mark``). The run is ``succeeded`` and
  its receipt confirmed; nothing is posted again.
* **absent**: the listing answered, whole, and holds no review with that mark. One such read
  starts (or keeps) a run of them; once that run has lasted ``review_posts.SETTLE_AFTER_S``, the
  run is ``failed``, its claim released, and the next event or request at that head starts a
  fresh turn, which posts once.
* anything else (a failed read, a review with the mark it can't tell apart, one in another
  state) ends the run of absent reads and leaves the run uncertain; its notices still go out.
"""
from __future__ import annotations

from . import config, gh


def sweep(loop: dict, prs: list) -> list[str]:
    """Read back this loop's review-post-unknown runs; the operator lines for what settled.
    ``prs`` is the sweep's open-PR listing, unused: a closed PR's reviews are read the same."""
    del prs
    from .run_supervisor import Supervisor, presence_marker, review_posts
    ledger = config.host_path("ledger")
    if not ledger.exists():
        return []
    sup = Supervisor(ledger, presence=presence_marker())
    lines = []
    for run in review_posts.held(sup, loop['repo']):
        if not sup.push_worker_gone(run['id']):
            continue
        found, absent = _read_back(loop, run)
        if found is not None:
            if review_posts.settle(sup, run['id'], found):
                lines.append(f"Diaktoros [{loop['id']}] #{run['pr']}: the review a reviewer run "
                             f"could not confirm at {run['head'][:7]} is on the PR (review "
                             f"{found}); the run is confirmed and nothing was posted again.")
            continue
        review_posts.unseen(sup, run['id'], absent)
        if absent and review_posts.settle(sup, run['id'], None):
            lines.append(f"Diaktoros [{loop['id']}] #{run['pr']}: the review a reviewer run "
                         f"could not confirm at {run['head'][:7]} never showed up on the PR "
                         f"in {review_posts.SETTLE_AFTER_S // 60} minutes of reads; the next "
                         "event at that head starts a fresh review.")
    return lines


def _read_back(loop: dict, run) -> tuple[int | None, bool]:
    """``(id, absent)``: the run's review (the lowest ID, if posted twice), or None with
    whether this read proves it absent (see the module docstring)."""
    try:
        items, error = gh.reviews_read(loop, int(run['pr']), login=loop.get('read_token'))
    except Exception:
        items, error = None, 'unreadable'
    if not isinstance(items, list) or error:
        return None, False
    found, unsure = [], False
    for review in items:
        body = review.get('body') if isinstance(review, dict) else None
        if not isinstance(body, str):
            unsure = True                       # a body it can't read may be this one's
            continue
        if run['attempt'] not in body:
            continue
        user = review.get('user') if isinstance(review.get('user'), dict) else {}
        rid = review.get('id')
        if (type(rid) is int and rid > 0 and user.get('id') == run['principal_id']
                and review.get('commit_id') == run['head'] and review.get('state') == run['sent']):
            found.append(rid)
        else:
            unsure = True                       # the mark, but not as sent: the operator's
    if found:
        return min(found), False
    return None, not unsure
