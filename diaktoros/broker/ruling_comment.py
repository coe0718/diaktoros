"""The adjudicator's ruling comment (#2755 split): who may post it and where, its text, and its
POST. Moved from ``broker``; only #2755 changed it. What it shares with the broker's
other writes (``authorize_adjudicator``, ``_write``, ``_signed``, ``_audit``, ``BrokerDenied``)
is read from ``broker`` at call time, so a patch there reaches it too.
"""
from __future__ import annotations

from .. import broker, gh


def authorize_ruling_comment(loop: dict, *, repo: str, number: int, head: str,
                             branch: str, shadow: bool = False) -> str:
    """Return the adjudicator's comment login, or deny; never touches the seats' write paths.

    A sibling of :func:`broker.authorize`, not a relaxation of it: the reviewer/fixer role and
    operation table there is unchanged. Only an *optional* ``seats.adjudicator.login`` can
    comment, and only if it is a fourth identity — distinct login, distinct credential file and a
    distinct principal (``/user`` for a PAT; ``/app`` and ``/users/<slug>[bot]`` for a GitHub
    App) from the reader and both seats — at a live PR that is still the
    open, non-draft, same-repository (or granted fork's, #2607), unapproved head the ruling
    was made on.

    #2755: a review-only author's PR gets the comment too (it is the record of the decision and
    hands nothing to a fixer). A ruling on a shadow review (``shadow``) is made on an approved
    head: the reviewer's approval there is what the shadow disputed, so it is not refused.
    """
    from .. import gate
    login = broker.authorize_adjudicator(loop, repo=repo, number=number, head=head,
                                         branch=branch, review_only=True)
    if shadow:
        return login
    reviews = gh.reviews(loop, number)
    if not isinstance(reviews, list):
        raise broker.BrokerDenied("cannot verify the head is still unapproved")
    latest = gate.latest_effective_review_at_head(reviews, loop, head)
    if latest is not None and gh.review_state(latest) == "APPROVED":
        raise broker.BrokerDenied("head was approved after the breach")
    return login


def ruling_comment_body(verdict: str, body: str, *, head: str, turn_key: str, run_id: str,
                        cap: object) -> str:
    rounds = turn_key.split(":", 1)[1] if turn_key.startswith("breach:") else "?"
    return (f"**Adjudicator ruling: {verdict}**\n\n"
            f"Head `{head}` · verdicts counted: {rounds} of {cap} · run `{run_id}`\n\n"
            f"{body.strip()}\n\n"
            "_The adjudicator does not merge, push or review. The operator decides._")


def post_ruling_comment(loop: dict, *, repo: str, number: int, head: str, branch: str,
                        login: str, text: str) -> int:
    """POST one issue comment as the adjudicator identity; return its id or raise."""
    result, why = broker._write(loop, f"/repos/{repo}/issues/{number}/comments", method="POST",
                                body={"body": broker._signed(loop, text, "adjudicator", head)}, login=login)
    if not isinstance(result, dict) or type(result.get("id")) is not int:
        raise broker._denied("GitHub comment write did not return a successful response", why)
    broker._audit(loop, repo, number, head, branch, "adjudicator", "ruling_comment", login)
    return result["id"]
