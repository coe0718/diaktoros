"""Read back a reviewer run whose review post is unknown, on each watchdog sweep (#1927).

A review POST the turn could not confirm is never sent again in that turn (the maintainer's
decision on #3140, F5): its run ends ``uncertain``, holding only its PR (``run_supervisor.
review_posts``). This reads the PR's reviews for it once per sweep, and only once its worker is
positively gone, so no worker can post after the read:

* **found**: a review by the run's reviewer, at its head, in the state its verdict was sent in,
  whose body carries the attempt's mark (``review_readback.mark``). The PR is read again first,
  as the turn would have (``review_readback.post_and_confirm``): unreadable, the run stays
  uncertain; no longer eligible, or not at the generation the review was claimed for, the
  receipt is ``posted`` (never trusted) and the run final; otherwise its findings are recorded
  (once, ``_findings``), the run is ``succeeded`` with its receipt confirmed, and the PR's merge
  check refreshed. A PR read that shows no generation either way leaves it uncertain. Nothing
  is posted again.
* **absent**: the listing answered, whole, and holds no review with that mark. One such read
  starts (or keeps) a run of them; once that run has lasted ``review_posts.SETTLE_AFTER_S``, the
  run is ``failed``, its claim released, and the next event or request at that head starts a
  fresh turn, which posts once.
* anything else (a failed read, a review with the mark it can't tell apart, one in another
  state) ends the run of absent reads and leaves the run uncertain; its notices still go out.
"""
from __future__ import annotations

import json
import re

from . import config, gh, review_receipt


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
        found, body, absent = _read_back(loop, run)
        if found is not None:
            lines += _confirm(loop, sup, run, found, body)
            continue
        review_posts.unseen(sup, run['id'], absent)
        if absent and review_posts.settle(sup, run['id'], None):
            lines.append(f"Diaktoros [{loop['id']}] #{run['pr']}: the review a reviewer run "
                         f"could not confirm at {run['head'][:7]} never showed up on the PR "
                         f"in {review_posts.SETTLE_AFTER_S // 60} minutes of reads; the next "
                         "event at that head starts a fresh review.")
    return lines


def _confirm(loop: dict, sup, run, found: int, body: str) -> list[str]:
    """Settle a run whose review ``found`` is on the PR, after reading the PR again (F7 on
    #3140); the operator line, or none while it stays uncertain."""
    from .run_supervisor import review_posts
    try:
        pr = gh.api(loop, f"/repos/{run['repo']}/pulls/{run['pr']}",
                    login=loop.get('read_token'))
    except Exception:
        pr = None
    if not _whole(pr, run, loop.get('base')):
        return []                               # unreadable, or not plainly either way
    reason = review_receipt.ineligibility(pr, loop, run['pr'])
    try:
        current = review_receipt.generation_for(pr, loop, run['pr'], run['head'])
    except review_receipt.ReceiptDenied:
        current = None
    if not reason and current != run['generation']:
        if not _moved(pr, run):
            return []                           # not readable as a generation: still unknown
        reason = 'changed after the review was claimed (its head or base moved)'
    where = (f"Diaktoros [{loop['id']}] #{run['pr']}: the review a reviewer run could not "
             f"confirm at {run['head'][:7]} is on the PR (review {found})")
    if reason:
        if not review_posts.settle(sup, run['id'], found, ineligible=reason):
            return []
        return [f"{where}, but the PR is no longer as reviewed ({reason}); the review is not "
                "counted as a clean verdict, the run is final and nothing was posted again."]
    if not _findings(loop, sup, run, found, body) or not review_posts.settle(sup, run['id'],
                                                                             found):
        return []
    from . import merge_check
    merge_check.refresh_quietly(loop, int(run['pr']))
    return [f"{where}; the run is confirmed and nothing was posted again."]


# What no git branch name holds (``git check-ref-format``): such a base ref is an unreadable
# read, not a retarget.
_NOT_A_BRANCH = re.compile(r'[\s~^:?*\[\\\x00-\x1f\x7f]|\.\.|@\{|^$|^[/.]|[/.]$|\.lock$')


def _whole(pr, run, configured) -> bool:
    """Whether the PR read says, in so many words, whether it is open, a draft and on which
    base (F7, round 7): ``ineligibility`` reads a missing state as closed and a missing draft
    flag as a draft, and any string as a retarget, so a read missing any of them, or with a base
    ref that is not a branch name git could have made (``_NOT_A_BRANCH``; empty, say, round 8),
    shows nothing and leaves the run uncertain. The loop's own base (``configured``) is always a
    branch name, whatever characters it holds (round 9)."""
    base = pr.get('base') if isinstance(pr, dict) else None
    return (isinstance(pr, dict) and pr.get('number') == run['pr']
            and pr.get('state') in ('open', 'closed') and isinstance(pr.get('draft'), bool)
            and isinstance(base, dict) and isinstance(base.get('ref'), str)
            and (base['ref'] == configured or not _NOT_A_BRANCH.search(base['ref'])))


def _moved(pr: dict, run) -> bool:
    """Whether the PR shows, in a well-formed SHA, a head or base other than the ones the review
    was claimed at (F7, round 6): a PR missing either, or naming them in another form, shows
    nothing and leaves the run uncertain."""
    try:
        claimed = json.loads(run['generation'])
        was = (claimed['head'], claimed['base_sha'])
    except (TypeError, ValueError, KeyError):
        return False
    now = tuple((pr.get(side) or {}).get('sha') if isinstance(pr.get(side), dict) else None
                for side in ('head', 'base'))
    return any(isinstance(sha, str) and review_receipt.SHA.fullmatch(sha) and sha != old
               for sha, old in zip(now, was, strict=True))


def _findings(loop: dict, sup, run, review_id: int, body: str) -> bool:
    """Record the found review's findings, as ``RunBroker._write_done`` does in the turn, before
    the run is settled (F8 on #3140), so no interruption leaves a trusted receipt without them:
    once per review ID (``findings.record_once``), so a sweep that repeats it after an
    interruption records nothing twice; not over a later review of the PR claimed since. The
    merge check needs no such care: every watchdog sweep refreshes it. Whether to settle: a
    record that failed leaves the run for the next sweep."""
    from . import findings
    from .run_supervisor import review_posts
    try:
        if not review_posts.later_review(sup, run['id']):
            findings.record_once(loop, int(run['pr']), run['head'], body, review_id)
    except Exception:
        return False
    return True


def _read_back(loop: dict, run) -> tuple[int | None, str | None, bool]:
    """``(id, body, absent)``: the run's review (the lowest ID, if posted twice) and its body
    as posted, or None with whether this read proves it absent (see the module docstring)."""
    try:
        items, error = gh.reviews_read(loop, int(run['pr']), login=loop.get('read_token'))
    except Exception:
        items, error = None, 'unreadable'
    if not isinstance(items, list) or error:
        return None, None, False
    found, unsure = {}, False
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
            found[rid] = body
        else:
            unsure = True                       # the mark, but not as sent: the operator's
    if found:
        return min(found), found[min(found)], False
    return None, None, not unsure
