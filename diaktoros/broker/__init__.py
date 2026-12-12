"""Trusted, narrow GitHub REST broker primitives for broker_ipc's scoped UDS.

These operations run only in the credential-owning control plane. A launcher can
mount only a per-run socket capability into the agent, not credentials or config.
The gate still blocks agent dispatch until that launcher is wired in.
"""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import re
import sys
import time

from .. import gh, github_app, hostdirs

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


class BrokerDenied(Exception):
    """Fail closed: the requested operation is not authorized at this PR head."""


class PlanRequired(BrokerDenied):
    """``authorize_issue_fix(..., plan_first=True)`` refused: the issue it just read is plan-first
    and no maintainer has approved a plan (``fix_hold.plan_required``, #2334)."""


class BrokerNotSent(BrokerDenied):
    """Refused with nothing written: locally before any request (a missing credential too), or by
    GitHub with a definite 4xx rejection other than 408 (a request timeout, whose outcome is
    unknown). The caller may try again once the cause is fixed, unlike a write whose outcome is
    unknown (a timeout, a 5xx, an answer that is not an issue)."""


class BrokerUnchecked(BrokerDenied):
    """Fail closed because live policy could not be checked now (a GitHub read failed), not
    because it refused: still a denial to every caller, but one a caller may word as "could not
    be checked now" rather than "not authorized now" (#2335)."""


class BrokerConflict(BrokerDenied):
    """An APPROVE refused because the live PR conflicts with its base (#1243): no review body can
    cure it, so the caller ends the reviewer's turn rather than asking for a resubmission."""


failure_reason = gh.failure_reason    # moved to gh with #1655; callers keep this name


def _write(loop: dict, path: str, method: str, body, login: str | None):
    """``gh.api`` for a write: ``(payload, reason)``; reason says why it failed, if it did."""
    gh._LAST.error = ""
    data = gh.api(loop, path, method=method, body=body, login=login)
    error = gh.last_error()
    return data, failure_reason(error) if error else ""


def _denied(message: str, why: str) -> BrokerDenied:
    return BrokerDenied(f"{message}: {why}" if why else message)


def _verify_identities(loop: dict, identities: tuple, names: str, *,
                       denied: type[Exception] = BrokerDenied, fetch=None) -> None:
    """The four-identity rule for the accounts a write depends on: distinct logins (in any case),
    each mapped to its own credential file, with a token that is there, resolving to that very
    account, and no two to one principal. ``names`` says who, for the denial. ``trusted_fetch``
    shares it (#1498): ``denied`` is the exception raised, ``fetch(identity)`` the transport
    ``gh.principal`` reads that account through (``None``: its own). A GitHub read the check
    could not make (a principal, an App's token mint, #2750) is ``BrokerUnchecked`` when ``denied``
    is ``BrokerDenied`` (#1704): the check failed, not the policy; else ``denied`` as before."""
    unchecked = BrokerUnchecked if denied is BrokerDenied else denied
    if (not all(isinstance(i, str) and i for i in identities)
            or len({i.casefold() for i in identities}) != len(identities)):
        raise denied(f"{names} must use distinct identities")
    mapped = [gh.credential_path(loop, identity) for identity in identities]
    if any(path is None for path in mapped):
        raise denied(f"{names} credential mappings required")
    if len({path.resolve() for path in mapped}) != len(identities):
        raise denied(f"{names} must use distinct credential files")
    principals = []
    for identity in identities:
        try:
            if not gh.token(loop, identity):
                raise denied(f"empty token for {identity}")
        except github_app.AppError as exc:     # an App's token: minted over the network
            cause = f" ({gh.failure_reason(str(exc))})"     # GitHub's answer (#1655)
            raise unchecked(f"could not mint a token for {identity}{cause}") from exc
        except gh.GitHubError as exc:          # no token file
            raise denied(f"missing token for {identity}") from exc
        gh._LAST.error = ""
        account = gh.principal(loop, identity, None if fetch is None else fetch(identity))
        if account is None:
            error = gh.last_error()           # GitHub's answer: a 404 is not an outage (#1655)
            cause = f" ({failure_reason(error)})" if error else ""
            raise unchecked(f"token principal cannot be verified{cause}")
        if (not isinstance(account, dict) or type(account.get("id")) is not int
                or not isinstance(account.get("login"), str)
                or account["login"].casefold() != identity.casefold()):
            raise denied("token principal cannot be verified")
        principals.append(account["id"])
    if len(set(principals)) != len(identities):
        raise denied(f"{names} tokens resolve to the same principal")


NO_FIXER = "this loop has no fixer seat"


def has_fixer(loop: dict) -> bool:
    """``config.has_fixer``, for ``trusted_fetch`` (which imports this module, not ``config``)."""
    from .. import config
    return config.has_fixer(loop)


def loop_identities(loop: dict, *more: str | None, the: str = "") -> tuple[tuple, str]:
    """The accounts every write and every code fetch on ``loop`` verifies together, and their
    names for a denial: the reader, the reviewer, the fixer when the loop has one
    (``config.has_fixer``), then ``more`` (the adjudicator's comment login).

    The rule is the same for every loop: each identity it has, all distinct, each with its own
    credential and principal. A loop that only reviews (#2965) has two, and nothing it could
    write as a fixer is authorized at all (``NO_FIXER``). A loop that lists fixers and has no
    fixer seat still has a fixer to verify, and fails on the missing login as before."""
    from .. import config
    seats = loop.get("seats") or {}
    names = [f"{the}read{'er' if the else ''}", "reviewer"]
    found = [loop.get("read_token"), (seats.get("reviewer") or {}).get("login")]
    if config.has_fixer(loop):
        names.append("fixer")
        found.append((seats.get("fixer") or {}).get("login"))
    for name, login in zip(("adjudicator",), more):
        names.append(name)
        found.append(login)
    return tuple(found), f"{', '.join(names[:-1])} and {names[-1]}"


def _live_pr(loop: dict, repo: str, number: int, head: str, branch: str) -> dict:
    """The PR re-read as the reader right before a write: still this open, non-draft PR on the
    loop's base, at ``head``, on ``branch`` in this repository (no fork). It, or a denial; a PR
    that can't be read is ``BrokerUnchecked`` (#1704), a failed check rather than a refusal."""
    current = gh.api(loop, f"/repos/{repo}/pulls/{number}", login=loop.get("read_token"))
    if not isinstance(current, dict):
        raise BrokerUnchecked("cannot verify live PR")
    pr_head = current.get("head") or {}
    pr_base = current.get("base") or {}
    # An omitted or wrong-shaped draft flag is unknown, never an eligible PR.
    # The same check runs before every REST write and at each push checkpoint.
    if (type(current.get("number")) is not int or current["number"] != number
            or current.get("state") != "open" or current.get("draft") is not False):
        raise BrokerDenied("PR identity, state or draft status changed")
    if (pr_base.get("repo") or {}).get("full_name") != repo:
        raise BrokerDenied("PR base repository mismatch")
    if pr_base.get("ref") != loop.get("base"):
        raise BrokerDenied("PR base branch mismatch")
    if pr_head.get("sha") != head:
        raise BrokerDenied("stale PR head")
    if pr_head.get("ref") != branch or not branch or branch.startswith("-"):
        raise BrokerDenied("wrong destination branch")
    if (pr_head.get("repo") or {}).get("full_name") != repo:
        raise BrokerDenied("fork head not permitted for credentialed writes")
    return current


def authorize(loop: dict, *, repo: str, number: int, head: str, role: str,
              branch: str, operation: str, require_verdict: bool = True,
              approve: bool = False) -> str:
    """Return the seat login only after checking exact live PR identity and credentials.

    No caller-supplied path, URL, token, reviewer or destination enters an API request.
    A missing explicit seat/read mapping is denied even in stubbed tests. Fetch a fresh
    PR immediately before EACH write; the push path separately enforces exact-head CAS.
    """
    if not _REPO.fullmatch(repo) or repo != loop.get("repo"):
        raise BrokerDenied("wrong repository")
    if type(number) is not int or number <= 0 or not _SHA.fullmatch(head):
        raise BrokerDenied("invalid PR number or head SHA")
    if role not in ("reviewer", "fixer") or operation not in ("review", "request_review", "push",
                                                              "answers", "file_issue"):
        raise BrokerDenied("unsupported role or operation")
    if (role, operation) not in (("reviewer", "review"), ("fixer", "request_review"), ("fixer", "push"),
                                 ("fixer", "answers"), ("reviewer", "file_issue")):
        raise BrokerDenied("operation not permitted for role")
    from .. import config
    if role == "fixer" and not config.has_fixer(loop):
        raise BrokerDenied("this loop has no fixer seat")   # NO_FIXER, a literal for the
        #                                                     selftest's denial inventory
    login = ((loop.get("seats") or {}).get(role) or {}).get("login")
    reader = loop.get("read_token")
    if not login or not reader or not gh.credential_path(loop, login) or not gh.credential_path(loop, reader):
        raise BrokerDenied("explicit seat and read credential mappings required")
    _verify_identities(loop, *loop_identities(loop))
    current = _live_pr(loop, repo, number, head, branch)
    if approve and (current.get("mergeable") is False or current.get("mergeable_state") == "dirty"):
        # #1243: on the read made right before the write, so a base that moved during the turn
        # is caught. Only a conflict GitHub computed counts; an uncomputed state (null) does not.
        raise BrokerConflict(f"#{number} now conflicts with {loop.get('base')}")
    if role == "fixer":
        user = current.get("user")
        author = user.get("login") if isinstance(user, dict) else None
        allowed = loop.get("fixers")
        if (not isinstance(author, str) or not isinstance(allowed, list)
                or author.casefold() not in {login.casefold() for login in allowed
                                             if isinstance(login, str) and login}):
            raise BrokerDenied("PR author is not an authorized fixer")
        if require_verdict:
            from .. import gate
            reviews = gh.reviews(loop, number)
            if not isinstance(reviews, list):
                raise BrokerDenied("cannot verify latest fixer verdict")
            latest = gate.latest_effective_review_at_head(reviews, loop, head)
            if latest is None or gh.review_state(latest) != "CHANGES_REQUESTED":
                raise BrokerDenied("fixer verdict no longer current")
    return login


def _signed(loop: dict, body: str, seat: str, head: str) -> str:
    """``body`` as the loop posts it: with its attribution footer unless the loop opted out
    (#197). Applied here, at the POST, so every write this module sends is signed exactly once."""
    from .. import attribution
    try:
        return attribution.stamp(loop, body, seat=seat, head=head)
    except attribution.AttributionError as exc:
        raise BrokerDenied(str(exc)) from None


# A reviewer write must move the loop: an approval cues the merge, changes-requested wakes the
# fixer. A COMMENT is neither, so it would spend the reviewer's one write and stall the PR.
REVIEW_VERDICTS = ("APPROVE", "REQUEST_CHANGES")

# Every review says what it did not check, so a thin review looks thin (`Not verified: nothing`
# when the list is empty). A line that starts with the label and says something after it.
_NOT_VERIFIED = re.compile(r"^[ \t>*_#-]*Not verified:[ \t*_]*\S", re.IGNORECASE | re.MULTILINE)
NOT_VERIFIED_REFUSAL = ("review has no `Not verified:` line: add one listing what you did not "
                        "check (or `Not verified: nothing`); nothing was written, resubmit")


def has_not_verified(body: str) -> bool:
    return bool(_NOT_VERIFIED.search(body or ""))


# #538: a change to a refusal, a gate, a broker check or a sweep rule is reviewed against its
# neighbours on the same path (which runs first; does either ask for what the other refuses).
# The host decides which PRs those are from the diff's paths: a fixed list, never the seat's call.
# ``fnmatch`` globs (``config.path_hits``): ``*`` crosses ``/``. The reviewer's prompt lists the
# same paths (``prompts.ISOLATED_REVIEWER``; ``tests/test_interactions.py`` checks they agree).
INTERACTION_PATHS = (
    "diaktoros/broker/**", "diaktoros/gate/**", "diaktoros/safe_push.py",
    "diaktoros/findings.py", "diaktoros/issue_facts.py", "diaktoros/ci.py",
    "diaktoros/merge_check.py", "scripts/gate_*.py", "scripts/watchdog.py",
)
_INTERACTIONS = re.compile(r"^[ \t>*_#-]*Interactions:[ \t*_]*(.*)$", re.IGNORECASE)
# #2765: the paths are matched in any repository, so the refusal says so: a loop over another
# repository may hold a file there that is no refusal, gate or check of this plugin.
INTERACTIONS_REFUSAL = (
    "review has no `Interactions:` line, and this PR changes {names}, the paths of this plugin's "
    "refusals, gates and checks (matched by path in any repository, so in another one the file "
    "may be unrelated): add one listing each neighbouring check on the same path, which runs "
    "first, and whether either asks for what the other refuses (or `Interactions: none`, saying "
    "why, such as a file unrelated to this plugin); nothing was written, resubmit")


def has_interactions(body: str) -> bool:
    """Whether ``body`` has an ``Interactions:`` line that says something (like ``Not verified:``,
    the line may follow a list marker or heading, and may carry the list below it).

    The prompt asks for an ``Interactions:`` heading with the neighbouring checks listed under
    it, so a bare label counts when its next non-blank line is its content: anything but the
    start of another section (``issue_facts.starts_section``: a heading, a ``Requirements`` or
    other section label, a verdict word, a numbered finding, the ``Not verified:`` line). An
    empty label does not count."""
    from .. import issue_facts
    lines = (body or "").splitlines()
    for index, line in enumerate(lines):
        match = _INTERACTIONS.match(line)
        if not match:
            continue
        if match.group(1).strip(" \t*_"):
            return True
        below = next((rest for rest in lines[index + 1:] if rest.strip()), "")
        if below and not issue_facts.starts_section(below):
            return True
    return False


def _pr_paths(files: list) -> list[str]:
    """Every path a PR file listing names: each file, and the one a rename moved it from."""
    paths = []
    for item in files:
        for key in ("filename", "previous_filename"):
            if isinstance(item.get(key), str):
                paths.append(item[key])
    return paths


def interactions_refusal(loop: dict, number: int, body: str) -> str:
    """Why this review must be refused for a missing ``Interactions:`` line (#538), or ''.

    Required on every review (either verdict) of a PR whose diff touches ``INTERACTION_PATHS``,
    read live from GitHub, never from the seat. A body that has the line is never read against
    the diff. An unreadable listing refuses (the seat may add the line, or retry). A PR past
    GitHub's 3,000-file listing limit is judged on the files GitHub lists: a reserved path
    beyond them is not seen here (``human_paths`` holds such a PR for a person, #478)."""
    from .. import config
    if has_interactions(body):
        return ""
    files, error = gh.pr_files_read(loop, number)
    if files is None:
        return (f"the PR's file list could not be read ({error[:200]}), so the loop cannot tell "
                "whether this review needs an `Interactions:` line: add one, or retry; nothing "
                "was written")
    hits = config.path_hits(INTERACTION_PATHS, _pr_paths(files))
    if not hits:
        return ""
    names = ", ".join(hits[:5]) + (f" and {len(hits) - 5} more" if len(hits) > 5 else "")
    return INTERACTIONS_REFUSAL.format(names=names)


# The operations `perform` itself writes (a subset of what `authorize` permits).
PERFORMED_OPERATIONS = ("review", "request_review")


def perform(loop: dict, *, repo: str, number: int, head: str, role: str,
            branch: str, operation: str, verdict: str = "", body: str = "",
            require_verdict: bool = True) -> object:
    """One allowlisted REST write, with server-side destination and reviewer selection.

    For GitHub review submissions, commit_id pins the review to the exact checked head.
    This does not implement push (which needs a separate safe, transactional design).
    ``require_verdict=False`` is only for a fixer's request after its own confirmed push:
    the verdict was checked at the old head before the push, and the new head cannot have one.
    """
    login = authorize(loop, repo=repo, number=number, head=head, role=role,
                      branch=branch, operation=operation, require_verdict=require_verdict,
                      approve=operation == "review" and verdict == "APPROVE")
    # `authorize` also permits push, answers and file_issue, which have their own write paths.
    # This function sends only the two REST writes below; anything else is refused here, so a
    # new authorized operation can never fall through into a request-review POST.
    if operation not in PERFORMED_OPERATIONS:
        raise BrokerDenied("operation is not performed by this write path")
    if operation == "review":
        if verdict not in REVIEW_VERDICTS or not body.strip():
            raise BrokerDenied("invalid review verdict or empty body")
        path = f"/repos/{repo}/pulls/{number}/reviews"
        payload = {"commit_id": head, "event": verdict, "body": _signed(loop, body, role, head)}
    else:  # request_review
        if verdict or body:
            raise BrokerDenied("unexpected request-review fields")
        seat = loop.get("reviewer_seat")
        if not seat or seat != ((loop.get("seats") or {}).get("reviewer") or {}).get("login"):
            raise BrokerDenied("reviewer seat mapping missing or inconsistent")
        from .. import config
        if config.reviewer_is_app(loop):
            # GitHub ignores a review request for an App bot (#1163): authorized and audited as
            # a request, and the caller delivers it to the reviewer gate itself.
            _audit(loop, repo, number, head, branch, role, operation, login)
            return {"handoff": "gate", "requested_reviewer": seat}
        path = f"/repos/{repo}/pulls/{number}/requested_reviewers"
        payload = {"reviewers": [seat]}
    result, why = _write(loop, path, method="POST", body=payload, login=login)
    if not isinstance(result, dict) or result.get("message") and result.get("documentation_url"):
        raise _denied("GitHub write did not return a successful response", why)
    _audit(loop, repo, number, head, branch, role, operation, login)
    return result


# Every role a ``broker-audit.jsonl`` line is written with: this module's ``_audit``, the shadow
# reader's filings (``broker_filing``) and ``safe_push``'s receipts (a host merge push is
# ``review_only_update`` or ``update_behind``). The Desktop's records reader names exactly these
# and reads any other as ``unknown`` (#2293); a test pins the writers and the page to this list.
AUDIT_ROLES = ("reviewer", "fixer", "triage", "adjudicator", "issue_fixer", "reader",
               "review_only_update", "update_behind")
# Every operation those writers record, read and pinned the same way (#2404).
AUDIT_OPERATIONS = ("review", "push", "answers", "labels", "comment", "open_pr", "request_review",
                    "remove_review_request", "issue_comment", "file_issue", "ruling_comment",
                    "issue_branch", "update_branch", "labels_failed", "ruled_approval",
                    "ruled_dismissal", "file_shadow_issue", "file_ruling_issue",
                    "shadow_issue_labels", "shadow_issue_labels_missing", "ruling_issue_labels",
                    "ruling_issue_labels_missing", "issue_link")


def audit_vocabulary(role, operation) -> None:
    """Refuse an audit line whose role or operation is not in ``AUDIT_ROLES`` or
    ``AUDIT_OPERATIONS``, before it is written (#2637). The static drift guard
    (``tests/_audit_writers.py``) catches drift in ordinary code; this backstop catches what no
    static scan can, so a line is never written with a value the Desktop would read as ``unknown``."""
    if role not in AUDIT_ROLES or operation not in AUDIT_OPERATIONS:
        raise BrokerDenied(f"audit line refused: role {role!r} or operation {operation!r} is not "
                           "in the audit vocabulary")


def _audit(loop: dict, repo: str, number: int, head: str, branch: str,
           role: str, operation: str, login: str) -> None:
    audit_vocabulary(role, operation)
    # The GitHub write already happened; a worker never recreates the loop's state dir to
    # record it (hostdirs, #108). One line, and the operation still reports its real outcome.
    # Checks only: on the host, the mkdir below creates it as before.
    if hostdirs.in_worker() and not pathlib.Path(loop["state_dir"]).expanduser().is_dir():
        print(f"diaktoros broker: audit record not written: {loop['state_dir']} is gone; "
              "a worker never recreates host state", file=sys.stderr)
        return

    # Metadata only; never token or model-produced body. Lock an append-only file.
    from ..config import state_dir
    path = state_dir(loop) / "broker-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        record = {"at": time.time(), "repo": repo, "pr": number, "head": head,
                  "branch": branch, "role": role, "operation": operation, "login": login}
        append_audit_line(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def append_audit_line(fd: int, line: bytes) -> None:
    """Append one whole line to the audit file or fail (shared with safe_push._audit).

    The caller holds the exclusive flock. A short write is an error, and the partial bytes are
    cut off again so a truncated JSON line is never left as the record of a write."""
    start = os.fstat(fd).st_size
    try:
        written = os.write(fd, line)
    except OSError:
        written = -1
    if written != len(line):
        try:
            os.ftruncate(fd, start)
        except OSError:
            pass
        raise OSError("short audit write")


def post_fixer_answers(loop: dict, *, repo: str, number: int, head: str, branch: str,
                       login: str, text: str) -> int:
    """POST one issue comment as the fixer identity; return its id or raise. Never retried."""
    result, why = _write(loop, f"/repos/{repo}/issues/{number}/comments", method="POST",
                    body={"body": _signed(loop, text, "fixer", head)}, login=login)
    if not isinstance(result, dict) or type(result.get("id")) is not int:
        raise _denied("GitHub comment write did not return a successful response", why)
    _audit(loop, repo, number, head, branch, "fixer", "answers", login)
    return result["id"]


def authorize_adjudicator(loop: dict, *, repo: str, number: int, head: str, branch: str,
                          review_only: bool = False) -> str:
    """The adjudicator login, cleared to write at this live head, or deny: a fourth identity at
    the open, non-draft, same-repository head of an authorized fixer's PR (or, with
    ``review_only``, a review-only author's: the ruling comment's, #2755). The ruling comment
    and the approval on an ACCEPT (#905) both need it; each adds its own checks. A GitHub read it
    depends on that failed (a principal, the live PR) raises ``BrokerUnchecked`` (#1704), so the
    ACCEPT's sweep waits for its next pass instead of recording a refusal."""
    from .. import config
    if not _REPO.fullmatch(repo) or repo != loop.get("repo"):
        raise BrokerDenied("wrong repository")
    if type(number) is not int or number <= 0 or not _SHA.fullmatch(head):
        raise BrokerDenied("invalid PR number or head SHA")
    login = config.adjudicator_login(loop)
    if not login:
        raise BrokerDenied("no adjudicator identity configured")
    _verify_identities(loop, *loop_identities(loop, login))
    current = _live_pr(loop, repo, number, head, branch)
    user = current.get("user")
    author = user.get("login") if isinstance(user, dict) else None
    authors = {f.casefold() for f in loop.get("fixers") or () if isinstance(f, str)}
    if review_only:
        authors |= {a.casefold() for a in config.review_only(loop)}
    from .. import review_grant     # #2607: with review_only, a granted PR's author too
    if not isinstance(author, str) or (author.casefold() not in authors and not (
            review_only and review_grant.review_only_at(loop, number, author.lower()))):
        raise BrokerDenied("PR author is not an authorized fixer"
                           + (" or a review-only author" if review_only else ""))
    return login


def human_paths_check(loop: dict, number: int) -> tuple[str, str]:
    """``(refusal, held)`` for an APPROVE under ``human_paths`` (#478).

    ``refusal``: the file list could not be read, so nothing can be judged; the seat may
    retry. ``held``: the approval is a person's, naming why: the diff touches a reserved
    path, or it is too large for GitHub to list in full. Both empty: the APPROVE proceeds.
    The diff is read live from GitHub, never from the seat or the PR. The reviewer's broker and
    the adjudicator's approval on an ACCEPT (#905) both ask it.
    """
    from .. import config
    if not config.human_paths(loop):
        return "", ""
    files, error = gh.pr_files_read(loop, number)
    if files is None:
        return (f"the PR's file list could not be read ({error[:200]}), so the loop cannot "
                "check it against human_paths; nothing was written, retry"), ""
    if len(files) >= gh.PR_FILES_LISTING_LIMIT:
        return "", (f"GitHub lists at most {gh.PR_FILES_LISTING_LIMIT} changed files and "
                    "this PR reaches that limit, so it cannot be checked in full")
    hits = config.human_path_hits(loop, _pr_paths(files))
    if not hits:
        return "", ""
    names = ", ".join(hits[:10]) + (f" and {len(hits) - 10} more" if len(hits) > 10 else "")
    return "", f"it touches {names}"


class TriageSkipped(BrokerDenied):
    """The issue is no longer this triage's to label (a person labelled it, it closed, …)."""


def authorize_triage(loop: dict, *, repo: str, number: int) -> str:
    """Return the login triage writes as, or deny (#213).

    The login is ``triage.login`` (else the reviewer seat's), never the reader; its token must
    resolve to that very account. The issue is re-read as the reader: it must still be an open
    issue (not a pull request) by an allowlisted author, with no label from the triage list —
    a person who labelled it first wins, and the triage is skipped.
    """
    from .. import config, run_supervisor
    from ..run_supervisor import issue_inputs
    if not _REPO.fullmatch(repo) or repo != loop.get("repo"):
        raise BrokerDenied("wrong repository")
    if type(number) is not int or number <= 0:
        raise BrokerDenied("invalid issue number")
    login = config.triage_login(loop)
    if not login:              # triage off, or no triage or reviewer seat login
        raise BrokerDenied("no triage identity configured")
    if gh.credential_path(loop, login) is None:
        raise BrokerDenied("triage credential mapping required")
    # Distinct from the reader in any case: ``_verify_identities`` is the one place that decides
    # it, for triage as for every writer (#1499).
    _verify_identities(loop, (str(loop.get("read_token") or ""), login), "the reader and triage")
    try:
        issue_inputs.triage_issue(loop, number)
    except run_supervisor.RetryableError as exc:
        raise BrokerDenied(str(exc)) from None
    except ValueError as exc:
        raise TriageSkipped(str(exc)) from None
    return login


def post_triage(loop: dict, *, repo: str, number: int, login: str, labels: list[str],
                body: str) -> int | None:
    """Add the labels (never removing one), then post the comment; the comment's id, or None."""
    if labels:
        result, why = _write(loop, f"/repos/{repo}/issues/{number}/labels", method="POST",
                        body={"labels": list(labels)}, login=login)
        if not isinstance(result, list):
            raise _denied("GitHub label write did not return a successful response", why)
        _audit(loop, repo, number, "", "", "triage", "labels", login)
    if not body:
        return None
    result, why = _write(loop, f"/repos/{repo}/issues/{number}/comments", method="POST",
                    body={"body": _signed(loop, body, "triage", "")}, login=login)
    if not isinstance(result, dict) or type(result.get("id")) is not int:
        raise _denied("GitHub comment write did not return a successful response", why)
    _audit(loop, repo, number, "", "", "triage", "comment", login)
    return result["id"]


def authorize_issue_fix(loop: dict, *, repo: str, number: int, plan_first: bool = False) -> str:
    """Return the fixer login an issue fix (#214) writes as, or deny.

    The repository must have issue fixes on (which includes its unattended fixer pushes); the
    fixer, reviewer and reader must be distinct accounts whose tokens resolve to themselves; and
    the issue, re-read as the reader, must still be an open issue by an allowlisted author with
    the fix label a maintainer applied. An issue GitHub could not be read for raises
    ``BrokerUnchecked`` (a ``BrokerDenied``): the check failed, not the policy (#2335). With
    ``plan_first`` (a PR is about to be opened), that same read must also pass the plan-first
    rule (``fix_hold.plan_required``), else ``PlanRequired``: one read decides both, so a label
    added between two reads cannot slip through (#2334).
    """
    from .. import config, run_supervisor
    from ..run_supervisor import issue_inputs
    if not _REPO.fullmatch(repo) or repo != loop.get("repo"):
        raise BrokerDenied("wrong repository")
    if type(number) is not int or number <= 0:
        raise BrokerDenied("invalid issue number")
    if not config.has_fixer(loop):        # first: such a loop can never have them enabled,
        raise BrokerDenied(NO_FIXER)      # and "not enabled" would send the operator to enable it
    if not config.issue_fixes_enabled(loop):
        raise BrokerDenied("issue fixes are not enabled by the host operator")
    fixer = config.seat_login(loop, "fixer")
    _verify_identities(loop, *loop_identities(loop))
    try:
        live = issue_inputs.issue_fix_issue(loop, number)
    except run_supervisor.RetryableError as exc:      # the issue read failed, not the policy
        raise BrokerUnchecked(str(exc)) from None
    except ValueError as exc:
        raise BrokerDenied(str(exc)) from None
    try:
        issue_inputs.issue_fix_dependencies(loop, number)
    except run_supervisor.RetryableError as exc:      # unread, not unmet: retried (#1655)
        unread = isinstance(exc, run_supervisor.DependencyUnknown)
        raise (BrokerUnchecked if unread else BrokerDenied)(str(exc)) from None
    if plan_first:
        from .. import fix_hold, state as state_mod
        if fix_hold.plan_required(state_mod.state_for(loop), number, live):
            raise PlanRequired(
                f"issue #{number} needs a plan first: it is plan-first (the "
                f"`{fix_hold.PLAN_LABEL}` label or a body over {fix_hold.PLAN_BODY_MAX} "
                f"characters) and no maintainer has approved a plan (`{fix_hold.APPROVE}`)")
    return fixer


ISSUE_PR_TITLE_MAX = 120


def open_issue_pr(loop: dict, *, repo: str, number: int, branch: str, title: str, body: str,
                  login: str, restarts: int | None = None, batch=()) -> int:
    """Open the issue fix's PR as the fixer, against the loop's base; its number, or raise.
    ``restarts``: the closed PR a restarted fix builds on (#2794), named host-side. ``batch``:
    the other issues it fixes (#2565), each with its own ``Fixes`` line."""
    again = (f"\n\nRestarts #{restarts}, closed after its ruled round: this fix starts from its "
             "last head.") if restarts else ""
    fixes = "\n".join(f"Fixes #{n}" for n in (number, *batch))
    text = f"{body.strip()}{again}\n\n{fixes}"
    result, why = _write(loop, f"/repos/{repo}/pulls", method="POST", login=login,
                    body={"title": title, "head": branch, "base": loop["base"],
                          "body": _signed(loop, text, "fixer", ""), "draft": False})
    if (not isinstance(result, dict) or type(result.get("number")) is not int
            or (result.get("head") or {}).get("ref") != branch):
        raise _denied("GitHub PR create did not return a successful response", why)
    _audit(loop, repo, result["number"], "", branch, "issue_fixer", "open_pr", login)
    label_issue_pr(loop, repo=repo, number=number, pr=result["number"], login=login, batch=batch)
    return result["number"]


def issue_pr_labels(loop: dict, issue: dict) -> list[str]:
    """The labels an issue fix's PR copies from its issue (#2031): every label on the issue the
    host re-read, minus the ones that hand work to the loop — ``triage.fix_label``, every
    ``triage.auto_fix_labels`` entry (set or not in force) and the hold label — so that no label
    on a PR ever reads as a hand-off. Type, priority, area and provenance labels go as they are."""
    from .. import pr_hold
    triage = loop.get("triage") or {}
    triggers = {str(x).casefold() for x in triage.get("auto_fix_labels") or []}
    triggers |= {str(triage.get("fix_label") or "").casefold(), pr_hold.LABEL.casefold()}
    names = [str((label or {}).get("name") or "") for label in issue.get("labels") or []
             if isinstance(label, dict)]
    return [name for name in names if name and name.casefold() not in triggers]


def label_issue_pr(loop: dict, *, repo: str, number: int, pr: int, login: str,
                   batch=()) -> None:
    """Label the issue fix's new PR like its issue (#2031), as the fixer: one write, right after
    the PR exists; a batch's (#2565), its issues' labels (``fix_batch.pr_labels``). The labels come from the host's own re-read of the issue
    (``issue_fix_issue``), never from the model. Best effort: a failure is logged and audited
    (``labels_failed``) and never raised, so the PR open, the review request and the ledger's
    ``opened`` state stand. Only a failed write is ``labels_failed``: the audit line is written
    after the write is judged, so a failure to write it never says confirmed labels failed (#2035)."""
    from ..run_supervisor import issue_inputs
    from ..util import log
    operation = "labels"
    try:
        labels = [issue_pr_labels(loop, issue_inputs.issue_fix_issue(loop, n))
                  for n in (number, *batch)]
        from ..fix_batch import pr_labels
        labels = pr_labels(labels) if batch else labels[0]
        if not labels:
            return
        result, why = _write(loop, f"/repos/{repo}/issues/{pr}/labels", method="POST",
                             body={"labels": labels}, login=login)
        if not isinstance(result, list):
            raise _denied("GitHub label write did not return a successful response", why)
    except Exception as exc:  # noqa: BLE001 - the PR is open: its outcome stands
        log(f"PR #{pr} (fix of #{number}) not labeled like its issue: "
            f"{type(exc).__name__}: {exc}")
        operation = "labels_failed"
    try:
        _audit(loop, repo, pr, "", "", "issue_fixer", operation, login)
    except Exception as audit_exc:  # noqa: BLE001
        log(f"audit record {operation} not written for PR #{pr}: {audit_exc}")


def request_issue_pr_review(loop: dict, *, repo: str, pr: int, login: str) -> None:
    """Ask the loop's reviewer seat to review the issue fix's PR, as the fixer (the handoff)."""
    from .. import config
    reviewer = config.seat_login(loop, "reviewer")
    if config.reviewer_is_app(loop):
        # An App reviewer cannot be requested (#1163); the PR's `opened` wakes the reviewer gate.
        _audit(loop, repo, pr, "", "", "issue_fixer", "request_review", login)
        return
    result, why = _write(loop, f"/repos/{repo}/pulls/{pr}/requested_reviewers", method="POST",
                    login=login, body={"reviewers": [reviewer]})
    if not isinstance(result, dict) or type(result.get("number")) is not int:
        raise _denied("GitHub review request did not return a successful response", why)
    _audit(loop, repo, pr, "", "", "issue_fixer", "request_review", login)


def post_issue_comment(loop: dict, *, repo: str, number: int, login: str, body: str) -> int:
    """The issue fixer's one comment when it could not fix the issue; its id, or raise."""
    result, why = _write(loop, f"/repos/{repo}/issues/{number}/comments", method="POST",
                    body={"body": _signed(loop, body, "fixer", "")}, login=login)
    if not isinstance(result, dict) or type(result.get("id")) is not int:
        raise _denied("GitHub comment write did not return a successful response", why)
    _audit(loop, repo, number, "", "", "issue_fixer", "issue_comment", login)
    return result["id"]


def approve_on_ruling(loop: dict, *, repo: str, number: int, head: str, branch: str,
                      login: str, text: str) -> int:
    """POST one APPROVE review at ``head`` as the adjudicator identity, on its ACCEPT ruling
    (#905); the review's id, or raise. ``commit_id`` pins it: GitHub refuses a moved head."""
    result, why = _write(loop, f"/repos/{repo}/pulls/{number}/reviews", method="POST",
                         body={"commit_id": head, "event": "APPROVE",
                               "body": _signed(loop, text, "adjudicator", head)}, login=login)
    if (not isinstance(result, dict) or type(result.get("id")) is not int
            or gh.review_state(result) != "APPROVED" or result.get("commit_id") != head):
        raise _denied("GitHub review write did not return the approval", why)
    _audit(loop, repo, number, head, branch, "adjudicator", "ruled_approval", login)
    return result["id"]


def dismiss_on_ruling(loop: dict, *, repo: str, number: int, head: str, branch: str,
                      login: str, review_id: int, message: str) -> None:
    """Dismiss the reviewer's change request ``review_id``, which the adjudicator's ACCEPT
    overruled (#905), as the adjudicator identity; raise unless GitHub says it is dismissed."""
    result, why = _write(loop, f"/repos/{repo}/pulls/{number}/reviews/{review_id}/dismissals",
                         method="PUT", body={"message": message, "event": "DISMISS"}, login=login)
    if not isinstance(result, dict) or gh.review_state(result) != "DISMISSED":
        raise _denied("GitHub dismissal did not return a dismissed review", why)
    _audit(loop, repo, number, head, branch, "adjudicator", "ruled_dismissal", login)


