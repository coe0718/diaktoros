"""What ``try``'s one token can see of a repository, read before a turn is spent (#2857).

Four reads, all GETs through ``trusted_fetch``'s bounded transport with the token ``try`` was
given: the open pull requests to choose from, the one that was chosen, whose token it is
(the wizard's review step, #2965) and whether that account may push (#3113). They let a face say
"this token cannot read that" in a second, before it asks for a model or starts a sandbox.

Nothing here decides what is reviewed. ``try_stage.stage`` reads the pull request again and
checks everything itself; a pull request that passes ``readable`` can still be refused there.

What GitHub returns is the repository's text (a title, a login). It is returned as it came, for
the face to clean before showing: nothing here prints.
"""
from __future__ import annotations

import pathlib
from typing import NamedTuple

from . import gh, trusted_fetch, try_stage
from .trusted_fetch import FetchDenied

SHOWN = 10                       # pull requests offered to choose from
_LIST_BYTES = 4 * 1024 * 1024    # GitHub's list entries are large: each carries both repositories

# Why GitHub would not answer, from its status. Any other failure keeps trusted_fetch's words.
_STATUS = {
    401: "GitHub did not accept this token",
    403: "GitHub refused this token (no access to it, or the token's rate limit is spent)",
    404: "GitHub shows nothing there to this token (a typo, or private and the token cannot "
         "see it)",
}


class Pull(NamedTuple):
    number: int
    title: str              # the repository's text, as GitHub gave it
    author: str             # "" when GitHub's answer is not a login
    draft: bool


def why(exc: FetchDenied) -> str:
    """``exc`` in words a person can act on. Never holds the token."""
    return _STATUS.get(getattr(exc.__cause__, "code", None), str(exc))


def _loop(token_file, repo: str) -> dict:
    if not isinstance(repo, str) or not trusted_fetch._REPO.fullmatch(repo):
        raise FetchDenied("invalid repository")
    return try_stage._loop(repo, pathlib.Path(token_file))


def open_pulls(token_file, repo: str) -> tuple[list[Pull], bool]:
    """Up to ``SHOWN`` open pull requests of ``repo``, most recently updated first, and whether
    there are more. Raises ``FetchDenied`` when the token cannot list them."""
    rows = trusted_fetch._json(
        _loop(token_file, repo), f"/repos/{repo}/pulls?state=open&sort=updated&direction=desc"
        f"&per_page={SHOWN + 1}", try_stage.READER, _LIST_BYTES)
    if not isinstance(rows, list):
        raise FetchDenied("invalid GitHub response")
    pulls = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] < 1:
            raise FetchDenied("invalid GitHub response")
        login = (row.get("user") or {}).get("login") if isinstance(row.get("user"), dict) else ""
        pulls.append(Pull(
            row["number"], row["title"] if isinstance(row.get("title"), str) else "",
            login if isinstance(login, str) and try_stage._LOGIN.fullmatch(login) else "",
            row.get("draft") is True))
    return pulls[:SHOWN], len(pulls) > SHOWN


def readable(token_file, repo: str, number: int) -> None:
    """Raises ``FetchDenied`` unless the token reads pull request ``number`` of ``repo`` and it
    is one ``try`` can name: open, in that repository, with a well-formed head."""
    if type(number) is not int or number < 1:
        raise FetchDenied("invalid PR identity")
    try_stage._pull(_loop(token_file, repo), repo, number)


def login(token_file, repo: str) -> str:
    """The GitHub login ``token_file``'s token acts as. Raises ``FetchDenied`` when GitHub does
    not say, or says something that is not a login."""
    loop = _loop(token_file, repo)
    # Through the one seam an identity is resolved by (``gh.principal``, #1163), with this
    # module's bounded transport as its read.
    account = gh.principal(loop, try_stage.READER,
                           fetch=lambda path: trusted_fetch._json(loop, path, try_stage.READER))
    name = account.get("login") if account else None
    if not isinstance(name, str) or not try_stage._LOGIN.fullmatch(name):
        raise FetchDenied("invalid GitHub response")
    return name


def can_push(token_file, repo: str) -> bool | None:
    """Whether the account ``token_file``'s token acts as may push to ``repo``, as GitHub's
    ``permissions.push`` says; ``None`` when its answer says nothing either way. Raises
    ``FetchDenied`` when the repository cannot be read.

    It speaks of the account's role in the repository. A token granted less than its account
    has (a fine-grained one limited to reading) is not known to be told apart by it (#3113),
    so True is "this account can push", never "this token can"."""
    found = trusted_fetch._json(_loop(token_file, repo), f"/repos/{repo}", try_stage.READER)
    rights = found.get("permissions") if isinstance(found, dict) else None
    push = rights.get("push") if isinstance(rights, dict) else None
    return push if isinstance(push, bool) else None
