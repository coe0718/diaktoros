"""The live issue an issue-seat turn acts on (#1349, split from the core): ``triage_issue`` and
``triage_blocker`` for triage (#213, #849), ``issue_fix_issue`` and ``issue_fix_dependencies`` for
an issue fix (#214, #775), each read as the reader and refused or retried, never guessed, plus
the limits on what triage may post. The core's names are reached through the package
(``run_supervisor.X``); callers use ``issue_inputs.<name>``.
"""
from __future__ import annotations

from .. import run_supervisor


TRIAGE_TITLE_MAX = 256


# Why an issue fix's issue no longer qualifies once it is closed: matched exactly, so a turn it
# ends is logged, never noticed (``fix_settle``, #2248).
ISSUE_CLOSED = 'no longer eligible: the issue is no longer open'


TRIAGE_BODY_MAX = 8000


TRIAGE_COMMENT_MAX = 1000


def triage_issue(loop: dict, number: int) -> dict:
    """The live issue a triage run may act on, or raise (#213).

    Read as the reader, right before launch and again by the broker before any write: an issue
    that closed, turned out to be a pull request, changed author, or that a person has since
    labelled from the triage list is no longer this run's to triage.
    """
    from .. import gh
    triage = loop.get('triage') or {}
    if not triage.get('route'):
        raise ValueError('issue triage is off for this loop')
    issue = gh.api(loop, f"/repos/{loop['repo']}/issues/{number}", login=loop['read_token'])
    if not isinstance(issue, dict) or issue.get('number') != number:
        raise run_supervisor.RetryableError('issue unreadable (GitHub read failed)')
    why = triage_blocker(loop, issue)
    if why:
        raise ValueError(why)
    return issue


def triage_blocker(loop: dict, issue: dict) -> str:
    """Why this issue is not (or no longer) triage's, or ``''`` when it is (#213, #849).

    The one rule for the run's launch, the broker's write and the watchdog's recovery sweep.
    """
    triage = loop.get('triage') or {}
    if 'pull_request' in issue:
        return 'not an issue (a pull request)'
    if issue.get('state') != 'open':
        return 'issue no longer open'
    author = str((issue.get('user') or {}).get('login') or '').lower()
    if author not in (triage.get('authors') or ()):
        return 'issue author is not in triage.authors'
    present = {str((label or {}).get('name') or '').casefold()
               for label in issue.get('labels') or [] if isinstance(label, dict)}
    if present & {name.casefold() for name in triage.get('labels') or []}:
        return 'issue already carries a triage label (a person labelled it)'
    return ''


def fix_authors(loop: dict) -> set[str]:
    """Whose issues a maintainer's fix label may hand to the fixer: ``triage.authors``, and the
    identities the loop files issues as itself (#1794), the reader (shadow-found issues, #914)
    and the reviewer seat (reviewer-filed issues, #247). The host wrote those; the list exists
    to keep strangers' issues from the fixer, and a person still applies the label."""
    from .. import config
    own = (loop.get('read_token'), config.seat_login(loop, 'reviewer'))
    return ({str(a).lower() for a in (loop.get('triage') or {}).get('authors') or ()}
            | {str(a).lower() for a in own if a})


def issue_fix_issue(loop: dict, number: int) -> dict:
    """The live issue an issue-fix run may act on, or raise (#214).

    Read as the reader at the gate, before launch and again by the broker before any write: it
    must still be an open issue (not a PR) by an allowlisted author, still carrying the fix
    label a maintainer applied.
    """
    from .. import config, gh
    triage = loop.get('triage') or {}
    if not triage.get('route') or not triage.get('fix_label'):
        raise ValueError('issue fixes are off for this loop')
    issue = gh.api(loop, f"/repos/{loop['repo']}/issues/{number}", login=loop['read_token'])
    if not isinstance(issue, dict) or issue.get('number') != number:
        error = gh.last_error()                   # GitHub's answer: a 404 is not an outage (#1655)
        raise run_supervisor.RetryableError(
            'issue unreadable (GitHub read failed' + (f': {gh.failure_reason(error)})' if error else ')'))
    if 'pull_request' in issue:
        raise ValueError('not an issue (a pull request)')
    if issue.get('state') not in ('open', 'closed'):
        # Only GitHub's own word closes it (#2559 review): an unreadable state is a failed read.
        raise run_supervisor.RetryableError('issue state unreadable (GitHub read failed)')
    if issue.get('state') == 'closed':
        raise run_supervisor.IssueIneligible(ISSUE_CLOSED)
    author = str((issue.get('user') or {}).get('login') or '').lower()
    if author not in fix_authors(loop):
        raise run_supervisor.IssueIneligible('no longer eligible: the issue author is not in triage.authors')
    listed = author in {str(a).lower() for a in triage.get('authors') or ()}
    present = {str((label or {}).get('name') or '').casefold()
               for label in issue.get('labels') or [] if isinstance(label, dict)}
    # A maintainer's fix label, or (#232) a triage label the loop auto-offers (never with P0-P2).
    # An issue the loop filed itself counts only with the fix label: a person must apply it,
    # and an auto-offer label is not one (review of #1804, F5).
    if (triage['fix_label'].casefold() not in present
            and not (listed and config.auto_fix_eligible(loop, present))):
        offered = [str(x) for x in triage.get('auto_fix_labels') or []]
        if not listed:
            raise run_supervisor.IssueIneligible(
                f"no longer eligible: the {triage['fix_label']!r} label is no longer on the issue "
                "(an issue the loop filed itself needs it; an auto-offer label does not count)")
        if offered and config.issue_fixes_enabled(loop):
            raise run_supervisor.IssueIneligible(
                f"no longer eligible: neither the fix label ({triage['fix_label']!r}) nor an "
                f"auto-offer label ({', '.join(offered)}) is on it (an auto-offer label never "
                "counts beside a P0-P2 label)")
        raise run_supervisor.IssueIneligible(f"no longer eligible: the {triage['fix_label']!r} label is "
                                             "no longer on the issue")
    return issue


def issue_fix_dependencies(loop: dict, number: int) -> None:
    """Raise ``RetryableError`` while a declared prerequisite of the issue is unmet or
    unreadable (#775): checked at launch and at the broker's publication boundary. Held only on
    what could not be read, it is ``DependencyUnknown`` (#1655)."""
    from .. import issue_deps
    why, unknown = issue_deps.hold(loop, number)
    if why:
        raise (run_supervisor.DependencyUnknown if unknown
               else run_supervisor.RetryableError)(f'issue #{number} {why}')
