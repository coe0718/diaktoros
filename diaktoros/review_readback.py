"""A review's POST and what it did, read back from GitHub when its answer does not say (#1927).

The review is written once, under the host's durable claim (``review_receipt.submit``). Two
answers used to end the run ``uncertain`` with the reviewer seat held until an operator settled it:

- An answer naming the review's ID, whose read-back by that ID failed. GitHub can answer 404
  for a moment after the POST that created the review (#3117, #3136 on 2026-12-15), so that read
  is tried again for about a minute, then the PR's review list is read for the same ID.
- An answer naming no ID: a 5xx, or no answer at all (#1924). A review that did land may be
  missing from the PR's review list for a while, so the list is read over about three minutes.

What the reads find:

- **found**: the reviewer's review at this head (the same ID, or, with no ID, the same body),
  in the verdict's state. The run is confirmed and nothing is posted again.
- **absent**: the POST named no ID, every list read that answered held no review by this
  reviewer at this head with this body, at least two answered, and the last one, after the
  whole window, answered too. Nothing was published: the claim is released and the run is a
  pre-write failure that may run again (``ReviewNotPosted``).
- anything else is unknown, and the run stays uncertain as before (``ReviewPostUnconfirmed``).
"""
import time

from . import gh
from .review_receipt import (ReceiptDenied, ReviewedPrIneligible, ReviewPostUnconfirmed,
                             generation_for, ineligibility)

# Seconds before each read of the review by the ID its POST named: about a minute in all.
BY_ID_WAITS = (0, 3, 7, 15, 35)
# Seconds before each read of the PR's reviews for that ID, once the reads by ID have failed.
LISTED_BY_ID_WAITS = (0, 30)
# Seconds before each read of the PR's reviews after a POST that named no ID: about three minutes.
LISTED_WAITS = (0, 15, 30, 45, 90)


class ReviewNotPosted(ReceiptDenied):
    """The review POST failed and the read-back proved the review is not on the PR (#1927).

    Its claim was released, so nothing stands written for the run: a pre-write failure, which the
    seat may send again in the same turn and the run may run again. ``reason`` is host wording.
    """
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def post_and_confirm(loop, scope, ledger, verdict, body, state, principal_id, login, path,
                     reader):
    """POST the review, find it on GitHub, re-resolve the PR; return the review ID.

    Everything here runs after the durable claim, so every failure but ``ReviewNotPosted`` is a
    post-POST failure: ``submit`` answers each as ``ReviewPostUnconfirmed``, never as a
    pre-write refusal.
    """
    endpoint = path + '/reviews'
    want = {'state': state, 'head': scope.head, 'principal_id': principal_id, 'login': login,
            'body': body}
    try:
        response = gh.api(loop, endpoint, method='POST', login=login,
                          body={'commit_id': scope.head, 'event': verdict, 'body': body})
    except Exception:
        response = None
    review_id = response.get('id') if isinstance(response, dict) else None
    if type(review_id) is int and review_id > 0:
        _by_id(loop, endpoint, scope.number, review_id, reader, want)
    else:
        review_id = _listed(loop, ledger, scope.number, reader, want, _post_failure())
    final = gh.api(loop, path, login=reader)
    reason = ineligibility(final, loop, scope.number)
    if reason:
        ledger.mark_posted(review_id, state, principal_id)
        raise ReviewedPrIneligible(reason)
    if generation_for(final, loop, scope.number, scope.head) != ledger.generation:
        raise ReviewPostUnconfirmed('generation changed after POST')
    ledger.confirm(review_id, state, principal_id)
    return review_id


def _post_failure():
    """How the POST failed, in host wording only: its HTTP status, or that no answer came."""
    status = gh.last_status()
    return f'the review POST failed (HTTP {status})' if status else \
        'the review POST got no answer'


def _by_id(loop, endpoint, number, review_id, reader, want):
    """The review its POST named, read back by that ID, then from the PR's review list."""
    for wait in BY_ID_WAITS:
        time.sleep(wait)
        try:
            readback = gh.api(loop, f'{endpoint}/{review_id}', login=reader)
        except Exception:
            readback = None
        if readback is None:          # not served yet just after the POST, or no answer
            continue
        if not _mine(readback, want, review_id) or readback.get('state') != want['state']:
            raise ReviewPostUnconfirmed('exact-ID readback mismatch')
        return
    found, _ = _scan(loop, number, reader, want, review_id, LISTED_BY_ID_WAITS)
    if found is None:
        raise ReviewPostUnconfirmed('exact-ID readback failed')


def _listed(loop, ledger, number, reader, want, failure):
    """The review a POST with no ID may have made, found in the PR's review list; or, proven
    absent, its claim released and ``ReviewNotPosted`` raised."""
    found, absent = _scan(loop, number, reader, want, None, LISTED_WAITS)
    if found is not None:
        return found
    if not absent:
        raise ReviewPostUnconfirmed(f'{failure} and the PR\'s reviews could not be read back')
    try:
        ledger.release(want['principal_id'])
    except Exception as exc:
        raise ReviewPostUnconfirmed(f'{failure}; the review is not on the PR, but the host '
                                    'could not release its claim') from exc
    raise ReviewNotPosted(f'{failure} and the PR\'s reviews, read back over '
                          f'{sum(LISTED_WAITS) // 60 or 1} minutes, do not hold it')


def _scan(loop, number, reader, want, review_id, waits):
    """``(id, absent)``: the matching review's ID (the lowest, if it was posted twice), or None
    with whether the reads prove it absent (see the module docstring)."""
    answered, last_answered, seen_other = 0, False, False
    for wait in waits:
        time.sleep(wait)
        try:
            items, error = gh.reviews_read(loop, number, login=reader)
        except Exception:
            items, error = None, 'unreadable'
        last_answered = items is not None and not error
        if not last_answered:
            continue
        answered += 1
        mine = [r for r in items if _mine(r, want, review_id)]
        found = sorted(r['id'] for r in mine if r.get('state') == want['state'])
        if found:
            return found[0], False
        seen_other = seen_other or bool(mine)   # e.g. dismissed meanwhile: never "absent"
    return None, last_answered and answered >= 2 and not seen_other and review_id is None


def _mine(review, want, review_id):
    """Whether ``review`` is this reviewer's at this head: the same ID when the POST named one,
    else the same body. Its state is the caller's to check."""
    user = review.get('user') if isinstance(review, dict) else None
    return (isinstance(user, dict) and type(review.get('id')) is int and review['id'] > 0
            and (review_id is None or review['id'] == review_id)
            and review.get('commit_id') == want['head']
            and type(user.get('id')) is int and user['id'] == want['principal_id']
            and str(user.get('login', '')).casefold() == want['login'].casefold()
            and (review_id is not None or _same_text(review.get('body'), want['body'])))


def _same_text(got, sent):
    """GitHub's copy of a body against the one sent: line endings and outer space aside."""
    return (isinstance(got, str) and isinstance(sent, str)
            and got.replace('\r\n', '\n').strip() == sent.replace('\r\n', '\n').strip())
