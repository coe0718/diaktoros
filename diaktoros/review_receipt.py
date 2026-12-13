"""Host-owned, root-base-only review generation and exact-ID receipt.

A stacked generation cannot be associated here: #23's parent-chain resolver is
not part of this branch. Never infer parent association from head SHA alone.
"""
import json
import re
import time

from . import gh
from .state import ledger

SHA = re.compile(r'[0-9a-f]{40}\Z')
REF_NAME = re.compile(r'[A-Za-z0-9._/-]{1,60}\Z')


class ReceiptDenied(ValueError):
    pass


class ReviewPostUnconfirmed(ReceiptDenied):
    """A failure after the review POST was sent: the review may well be on GitHub.

    Never answered to the seat as a pre-write refusal ("write denied", i.e. nothing was
    published): the claim is spent, so a retry is refused too. ``reason`` is fixed host wording.
    """
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class ReviewedPrIneligible(ReviewPostUnconfirmed):
    """The review POST succeeded, then the PR read back closed, draft or retargeted.

    Final: the review exists on GitHub, so the run is never retried or replayed.
    """
    OUTCOME = 'reviewed_pr_ineligible'

    def __init__(self, reason):
        super().__init__(reason)
        self.args = (f'{self.OUTCOME}: {reason}',)


def ineligibility(pr, loop, number):
    """Why an eligible PR no longer is (closed, draft, retargeted to X), or ''."""
    if not isinstance(pr, dict) or pr.get('number') != number:
        return ''
    if pr.get('state') != 'open':
        return 'closed'
    if pr.get('draft') is not False:
        return 'draft'
    base = pr.get('base')
    ref = base.get('ref') if isinstance(base, dict) else None
    if isinstance(ref, str) and ref != loop.get('base'):
        return f'retargeted to {quote_ref(ref)}'
    return ''


def quote_ref(ref):
    """A GitHub-supplied ref name as a quoted literal, or fixed wording if it is not plainly one.

    The result lands in text the seat reads as host instructions (broker_ipc's review outcome)
    and in the ledger, so a PR-controlled ref must not pass through as prose: only a short
    name of ref-safe characters is shown, always in double quotes; anything else is withheld.
    """
    if isinstance(ref, str) and REF_NAME.fullmatch(ref):
        return f'"{ref}"'
    return 'a branch whose name is not shown'


def generation_for(pr, loop, number, head):
    """Resolve an unstacked generation; reject unknown or retargeted bases."""
    if not isinstance(pr, dict) or type(pr.get('number')) is not int or pr['number'] != number or pr.get('state') != 'open' or pr.get('draft') is not False:
        raise ReceiptDenied('PR identity/state unknown')
    from . import review_grant
    base, child = pr.get('base'), pr.get('head')
    if not isinstance(base, dict) or not isinstance(child, dict):
        raise ReceiptDenied('incomplete generation')
    ref, base_sha = base.get('ref'), base.get('sha')
    if (ref != loop.get('base') or not isinstance(base_sha, str) or not SHA.fullmatch(base_sha)
            or (base.get('repo') or {}).get('full_name') != loop.get('repo')
            or child.get('sha') != head or not SHA.fullmatch(head)
            or ((child.get('repo') or {}).get('full_name') != loop.get('repo')
                and not review_grant.fork_granted(loop, pr))):     # #2607: a granted fork's
        raise ReceiptDenied('stale or unresolvable generation')
    # This branch knows only the configured root base. In particular it does not
    # identify an open PR whose head is the base ref; stacked releases need #23.
    return json.dumps({'head': head, 'base_ref': ref, 'base_sha': base_sha,
                       'parents': [], 'parent_chain_verified': False},
                      sort_keys=True, separators=(',', ':'))


def _partial_view(con, run_id):
    """The run's recorded partial-view reason, or '' (a ledger that predates the column: none)."""
    if 'partial_view' not in {c[1] for c in con.execute('PRAGMA table_info(runs)')}:
        return ''
    row = con.execute('SELECT partial_view FROM runs WHERE id=?', (run_id,)).fetchone()
    return (row[0] or '') if row else ''


def partial_view(db, run_id):
    """Read-only: why the host could not show this run the whole change, or ''."""
    con = ledger.read_only(db)
    try:
        return _partial_view(con, run_id)
    finally:
        con.close()


class ReceiptLedger:
    """The worker's own SQLite run claim, never a caller-supplied receipt."""
    def __init__(self, db, run_id, generation):
        self.db, self.run_id, self.generation = db, run_id, generation
        if not db or not run_id or not generation:
            raise ReceiptDenied('unclaimed generation')

    def _connect(self):
        return ledger.connect(self.db, timeout=ledger.LOCK_WAIT_S, isolation_level=None,
                              pragmas=(ledger.BUSY_TIMEOUT, 'synchronous=FULL'))

    def claim(self, principal_id, verdict=None):
        if type(principal_id) is not int or principal_id <= 0:
            raise ReceiptDenied('invalid reviewer principal')
        with ledger.claim_lock(self.db) as held, self._connect() as con:   # #2634 F4: claim_lock
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT generation,seat,state,cancel_requested FROM runs WHERE id=?',
                              (self.run_id,)).fetchone()
            if row is None or tuple(row[:3]) != (self.generation, 'reviewer', 'running'):
                raise ReceiptDenied('generation not owned by running reviewer')
            if row[3] is not None:
                # Asked to stop (an operator's cancel, #1148, or for the shadow its turn owes and
                # could not have, #2634): its review is never posted, even before the stop lands.
                raise ReceiptDenied('this reviewer turn was asked to stop: no review is posted')
            if ledger.owes(held, con, self.run_id):      # its stop could not be written either
                raise ReceiptDenied('this reviewer turn owes a shadow it does not have: no review')
            # The durable half of the partial-view rule (#93, #110): whatever scope the caller
            # holds, an approval from a run the host recorded as not seeing the whole change is
            # refused here, inside the claim's transaction and before any POST.
            if verdict == 'APPROVE' and _partial_view(con, self.run_id):
                raise ReceiptDenied('approval refused: the host could not show this run the '
                                    'whole change')
            con.execute('INSERT INTO review_receipts(run_id,state,generation,principal_id,created) '
                        'VALUES(?,?,?,?,?)', (self.run_id, 'claimed', self.generation,
                                            principal_id, time.time()))
            con.execute('COMMIT')

    def mark_posted(self, review_id, verdict, principal_id):
        """The review exists on GitHub but the PR became ineligible under it: not confirmed."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            changed = con.execute('UPDATE review_receipts SET state=?,review_id=?,verdict=? '
                'WHERE run_id=? AND state=? AND generation=? AND principal_id=?',
                ('posted', review_id, verdict, self.run_id, 'claimed',
                 self.generation, principal_id)).rowcount
            if changed != 1:
                raise ReceiptDenied('receipt claim unavailable')
            con.execute('COMMIT')

    def confirm(self, review_id, verdict, principal_id):
        if type(review_id) is not int or review_id <= 0:
            raise ReceiptDenied('invalid review ID')
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            changed = con.execute('UPDATE review_receipts SET state=?,review_id=?,verdict=?,confirmed=? '
                'WHERE run_id=? AND state=? AND generation=? AND principal_id=?',
                ('confirmed', review_id, verdict, time.time(), self.run_id, 'claimed',
                 self.generation, principal_id)).rowcount
            if changed != 1:
                raise ReceiptDenied('receipt claim unavailable')
            con.execute('COMMIT')


def _post_and_confirm(loop, scope, ledger, verdict, body, state, principal_id, login, path,
                      endpoint, reader):
    """POST the review, read it back by exact ID, re-resolve the PR; return the review ID.

    Everything here runs after the durable claim, so every failure is a post-POST failure:
    ``submit`` answers each as ``ReviewPostUnconfirmed``, never as a pre-write refusal.
    """
    response = gh.api(loop, endpoint, method='POST', login=login,
                      body={'commit_id': scope.head, 'event': verdict, 'body': body})
    review_id = response.get('id') if isinstance(response, dict) else None
    if type(review_id) is not int or review_id <= 0:
        raise ReviewPostUnconfirmed('POST acknowledgement lacks exact review ID')
    readback = gh.api(loop, endpoint + '/' + str(review_id), login=reader)
    if (not isinstance(readback, dict) or type(readback.get('id')) is not int
            or readback['id'] != review_id or readback.get('state') != state
            or readback.get('commit_id') != scope.head or
            not isinstance(readback.get('user'), dict) or
            type(readback['user'].get('id')) is not int or
            readback['user']['id'] != principal_id or
            str(readback['user'].get('login', '')).casefold() != login.casefold()):
        raise ReviewPostUnconfirmed('exact-ID readback mismatch')
    final = gh.api(loop, path, login=reader)
    reason = ineligibility(final, loop, scope.number)
    if reason:
        ledger.mark_posted(review_id, state, principal_id)
        raise ReviewedPrIneligible(reason)
    if generation_for(final, loop, scope.number, scope.head) != ledger.generation:
        raise ReviewPostUnconfirmed('generation changed after POST')
    ledger.confirm(review_id, state, principal_id)
    return review_id


def submit(loop, scope, ledger, verdict, body):
    """Claim before POST, read exact returned ID, then re-resolve generation."""
    from . import broker
    expected = {'APPROVE': 'APPROVED', 'REQUEST_CHANGES': 'CHANGES_REQUESTED'}
    # Verdicts only (broker.REVIEW_VERDICTS): a COMMENT would spend the one write and stall the PR.
    if verdict not in expected or not isinstance(body, str) or not body.strip():
        raise ReceiptDenied('invalid verdict')
    login = broker.authorize(loop, repo=scope.repo, number=scope.number, head=scope.head,
                             role='reviewer', branch=scope.branch, operation='review',
                             approve=verdict == 'APPROVE')
    path = f'/repos/{scope.repo}/pulls/{scope.number}'
    reader = loop['read_token']
    if generation_for(gh.api(loop, path, login=reader), loop, scope.number, scope.head) != ledger.generation:
        raise ReceiptDenied('generation changed before POST')
    principal = gh.principal(loop, login)
    if not isinstance(principal, dict) or type(principal.get('id')) is not int or principal['id'] <= 0 or str(principal.get('login', '')).casefold() != login.casefold():
        raise ReceiptDenied('reviewer identity changed')
    principal_id = principal['id']
    # Signed (#197) before the durable point: a body that cannot be signed is never claimed or sent.
    from . import attribution
    try:
        body = attribution.stamp(loop, body, seat='reviewer', head=scope.head)
    except attribution.AttributionError as exc:
        raise ReceiptDenied(str(exc)) from None
    ledger.claim(principal_id, verdict)  # No retry after this durable point, even if POST throws.
    endpoint = path + '/reviews'
    try:
        review_id = _post_and_confirm(loop, scope, ledger, verdict, body, expected[verdict],
                                      principal_id, login, path, endpoint, reader)
    except ReviewPostUnconfirmed:
        raise
    except Exception as exc:
        # The POST was sent (or its answer lost): whatever failed from here on, the review may
        # exist on GitHub. Never let it surface as a refusal made before the write.
        raise ReviewPostUnconfirmed(f'{type(exc).__name__} after the review POST') from exc
    try:
        broker._audit(loop, scope.repo, scope.number, scope.head, scope.branch,
                      'reviewer', 'review', login)
    except Exception as exc:
        # The review is confirmed on GitHub; a failed audit write must not read as a refusal.
        raise ReviewPostUnconfirmed(f'{type(exc).__name__} writing the audit record after '
                                    'the review POST') from exc
    return {'id': review_id}


def confirmed_receipts(db, repo, number, head, base):
    """Confirmed exact-ID receipts for one PR head on the root base, keyed by review ID.

    Read-only: the host ledger is the only writer. Each receipt must belong to an isolated
    *reviewer* run for this repo/PR/head whose pinned generation names the same head and the
    configured root base; anything else (another seat, a different head, a stacked base, an
    unparseable generation) is simply not a receipt for this situation. An absent ledger means
    no receipt was ever confirmed (``{}``); an unreadable one is unknown and raises — callers
    must not mistake a failed read for "no trusted review", nor for a trusted one.
    """
    import os
    if not isinstance(head, str) or not SHA.fullmatch(head) or type(number) is not int:
        return {}
    if not db or not os.path.exists(db):
        return {}
    con = ledger.read_only(db)
    try:
        rows = con.execute(
            "SELECT r.review_id, r.verdict, r.principal_id, r.generation FROM review_receipts r "
            "JOIN runs u ON u.id = r.run_id WHERE r.state='confirmed' AND u.seat='reviewer' "
            "AND u.repo=? AND u.pr=? AND u.head=? AND r.generation = u.generation",
            (repo, number, head)).fetchall()
    finally:
        con.close()
    found = {}
    for review_id, verdict, principal_id, generation in rows:
        try:
            pinned = json.loads(generation)
        except (TypeError, ValueError):
            continue
        if (not isinstance(pinned, dict) or pinned.get('head') != head
                or pinned.get('base_ref') != base or pinned.get('parents') != []
                or type(review_id) is not int or review_id <= 0):
            continue
        found[review_id] = {'verdict': verdict, 'principal_id': principal_id}
    return found
