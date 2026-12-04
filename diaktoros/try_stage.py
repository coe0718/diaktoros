"""Stage one pull request's head for a look that writes nothing (``hermes dk try``, #2857).

``try`` runs one sandboxed reviewer turn and prints the review. It has one read-only token and no
loop, so it cannot go through ``trusted_fetch.stage``: that path is the loop's, and before it
exports anything it requires three distinct GitHub identities and a pull request the loop could
act on. This module is the same export with those two requirements taken off, and nothing else.

Kept, because each protects the host or the reader from the pull request:

* the pull request is open and belongs to the repository that was asked for;
* the tree is the one at the head's exact SHA, checked against the commit and tree GitHub returns;
* the head is re-read before, during and after the export, and a moved head refuses;
* ``trusted_fetch``'s bounds on file count, total bytes, path length and response size;
* symlinks, submodules and ``.gitmodules`` are not exported, and are reported;
* the tarball is read from GitHub's API with the token, or from the one place the API redirects
  to (codeload), where the token is not sent; no other host, and no second redirect;
* the export appears at its destination whole or not at all, and never over an existing path or
  over the token's own file.

Dropped, and why that is safe when nothing is written:

* **Three distinct identities** (``broker._verify_identities``). That rule stops a reviewer from
  approving its own work and a seat from acting as another. ``try`` has no reviewer or fixer
  identity and posts nothing, so there is no principal to confuse.
* **A same-repository head, on the loop's base branch, not a draft** (``_live_head``). Those bound
  what a credentialed fixer may push to and what the loop spends turns on. Here the tree is named
  by its SHA alone, so a fork's pull request, a draft, and one aimed at another branch are all
  just a tree to read. GitHub keeps a fork's pull request head in the base repository as
  ``refs/pull/N/head`` and serves it from there; what of that was checked against GitHub, and
  what was not, is in #2871.

What this does not do:

* It does not make the tree safe to run. It is the pull request author's code, and it goes
  nowhere but a sandbox.
* It does not leave out files that look like credentials (``.env``, a key file). Neither does the
  loop's export: a file the pull request commits is the pull request's content, the reviewer is
  the one who should say it does not belong there, and it cannot say so about a file it was not
  shown. So such a file is exported and is not in ``not_exported``. An earlier version of this
  docstring said otherwise, from a filter that belongs to a different export (the Hermes source
  snapshot, ``trusted_turn``); #2871's review caught it. The host's own credentials are a
  separate matter: the token is never written into the export, and the export never lands on it.
"""
from __future__ import annotations

import pathlib
import re
from typing import NamedTuple

from . import trusted_fetch
from .trusted_fetch import FetchDenied

# A name for the one token in call counts and messages. Not a GitHub login: ``try`` never needs
# to know whose token it is to read with it.
READER = "try"
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?\Z")
_REF = re.compile(r"[^\x00-\x20\x7f~^:?*\[\\]{1,255}\Z")


class Staged(NamedTuple):
    checkout: pathlib.Path
    head: str
    ref: str                # the head branch's name, as GitHub gives it: a label, never a path
    base: str
    author: str             # "" when GitHub's answer is not a login
    fork: bool              # the head is in another repository (or its repository is gone)
    draft: bool
    not_exported: list      # paths the export left out: symlinks, submodules, .gitmodules


def _loop(repo: str, token_file: pathlib.Path) -> dict:
    """What ``trusted_fetch``'s transport reads from a loop: the repository and one credential."""
    return {"repo": repo, "read_token": READER, "tokens": {READER: str(token_file)}}


def _pull(loop: dict, repo: str, number: int) -> dict:
    """The pull request, if it is open and in ``repo``, with a head this module can name."""
    pr = trusted_fetch._json(loop, f"/repos/{repo}/pulls/{number}", READER)
    if not isinstance(pr, dict) or pr.get("number") != number or pr.get("state") != "open":
        raise FetchDenied("PR unavailable or closed")
    base, head = pr.get("base"), pr.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise FetchDenied("invalid PR repository or ref")
    base_repo = base.get("repo")
    if (not isinstance(base_repo, dict) or not isinstance(base_repo.get("full_name"), str)
            or base_repo["full_name"].lower() != repo.lower()):
        raise FetchDenied("PR is not in this repository")
    sha, ref, target = head.get("sha"), head.get("ref"), base.get("ref")
    if not isinstance(sha, str) or not trusted_fetch._SHA.fullmatch(sha):
        raise FetchDenied("invalid PR head")
    if not all(isinstance(name, str) and _REF.fullmatch(name) for name in (ref, target)):
        raise FetchDenied("invalid PR repository or ref")
    return pr


def _live(loop: dict, repo: str, number: int, head: str, _ref: str, _reader: str) -> None:
    """Still open, still in this repository, still at ``head``. Nothing about where it points."""
    if _pull(loop, repo, number)["head"]["sha"] != head:
        raise FetchDenied("stale PR head")


def stage(token_file: pathlib.Path, *, repo: str, number: int,
          sandbox_root: pathlib.Path) -> Staged:
    """Export pull request ``number`` of ``repo`` at its current head into ``sandbox_root``.

    Raises ``FetchDenied`` for anything this module does not accept; the message never holds the
    token. ``sandbox_root`` must not exist: the export is published there in one step."""
    if (not isinstance(repo, str) or not trusted_fetch._REPO.fullmatch(repo)
            or type(number) is not int or number <= 0):
        raise FetchDenied("invalid PR identity")
    loop = _loop(repo, pathlib.Path(token_file))
    pr = _pull(loop, repo, number)
    head, ref = pr["head"]["sha"], pr["head"]["ref"]
    skipped: list[str] = []
    checkout = trusted_fetch._stage(
        loop, repo=repo, number=number, head=head, ref=ref, role="reviewer",
        sandbox_root=sandbox_root, not_exported=skipped, reader=READER, live=_live,
        logins=(READER,))
    author = (pr.get("user") or {}).get("login") if isinstance(pr.get("user"), dict) else None
    head_repo = pr["head"].get("repo")
    same = isinstance(head_repo, dict) and str(head_repo.get("full_name")).lower() == repo.lower()
    return Staged(checkout=checkout, head=head, ref=ref, base=pr["base"]["ref"],
                  author=author if isinstance(author, str) and _LOGIN.fullmatch(author) else "",
                  fork=not same, draft=pr.get("draft") is True, not_exported=skipped)
