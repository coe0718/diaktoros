"""The wizard's pull request at a terminal: what there is to choose from, and one read of the
choice with the token, before a model is asked for or a sandbox started (#2857).

The reads are ``try_target``'s. Titles and logins are the repository's text: each is cleaned
whole (control characters out, then redacted) before it is cut to fit a line.
"""
from __future__ import annotations

from .. import try_target
from ..trusted_fetch import FetchDenied
from .try_output import _line

TITLE = 70           # characters of a title shown


def show_open(repo: str, token, redact) -> bool:
    """Print ``repo``'s open pull requests. False after saying why there is none to choose."""
    name = _line(redact, repo)
    try:
        pulls, more = try_target.open_pulls(token, repo)
    except FetchDenied as exc:
        print(f"   can't read {name} with this token: {_line(redact, try_target.why(exc))}")
        return False
    if not pulls:
        print(f"   {name} has no open pull request this token can see, and a review needs one.")
        return False
    print(f"   Open pull requests in {name}, most recently updated first:")
    for pull in pulls:
        title = _line(redact, pull.title)
        title = title if len(title) <= TITLE else title[:TITLE - 1] + "…"
        notes = ", ".join(filter(None, (_line(redact, pull.author), "draft" * pull.draft)))
        print(f"     #{pull.number:<6} {title}" + (f"  ({notes})" if notes else ""))
    if more:
        print(f"     … and more: these are the {len(pulls)} most recent. Any open one's number "
              "works.")
    return True


def unreadable(repo: str, number: int, token, redact) -> str:
    """"" when the token reads the pull request, else why not, in a line fit to print."""
    try:
        try_target.readable(token, repo, number)
        return ""
    except FetchDenied as exc:
        return (f"can't read {_line(redact, repo)}#{number} with this token: "
                f"{_line(redact, try_target.why(exc))}")


def unwritable(repo: str, login: str, token, redact) -> str:
    """"" when ``login``, the account ``token`` acts as, may push to ``repo``, else why it
    cannot be this loop's reviewer or fixer (#3113). An answer that says nothing either way is
    not a refusal: it is said, and the step goes on.

    Asked before anything is installed: without it an account that was never added to the
    repository is found out by the loop's first review or first push, long after."""
    name = _line(redact, repo)
    try:
        allowed = try_target.can_push(token, repo)
    except FetchDenied as exc:
        return (f"can't tell whether {login} can write to {name}: "
                f"{_line(redact, try_target.why(exc))}")
    if allowed is None:
        print(f"   GitHub did not say whether {login} can write to {name}, so that is not "
              "checked here: make sure it can.")
    if allowed is False:
        return (f"{login} cannot write to {name}: GitHub says that account has no push access "
                f"there. Add {login} to the repository with write access, then give its token "
                "again")
    return ""
