"""What merged between a release tag and a target, for a draft of release notes (#3154).

Read-only. GitHub is read as the loop's reader (GET only) and the run ledger is opened
read-only. Nothing here writes: no tag, release, comment or post, and nothing is saved.

The range is the first-parent chain from the target back to the tag's merge base. Each commit
on it is one entry: a pull request's merge commit (a merge or a squash), or a commit pushed
directly. A PR is matched by ``merge_commit_sha``, so it is listed once however many of its own
commits are in the range.

Every statement is from something read: a kind is a label, an explicit mark or a listed title
prefix; an agent is a loop login, a ledger row or the ``agent-authored`` label, and a
maintainer's account may be the maintainer or an agent working as them; and what could not
be read is in ``gaps`` rather than guessed. From
the ledger only counts leave (turns per seat on a PR, whether the issue fixer opened it): no
review, finding or prompt text.
"""
from __future__ import annotations

from . import release_notes_who
from .gh import status_of
from .release_notes_entry import entry as _entry, named as _named, pair_reverts as _pair_reverts
from .util import iso_epoch

COMPARE_PAGES_MAX = 30      # 100 commits a page
PR_PAGES_MAX = 20           # 100 closed PRs a page
COMMIT_READS_MAX = 50       # commits the closed list did not match, each asked about alone

_KEPT = ("sha", "url")      # ours, not text from GitHub: never passed to the redactor


class UnknownTag(ValueError):
    """``--since`` names a tag GitHub does not have (or could not be asked about)."""


def collect(loop: dict, db, since: str, to: str | None, get, redact=str) -> dict:
    """The facts for the notes. ``get(path)`` is one GitHub GET as ``(payload, error)``.
    Every string GitHub supplied passes ``redact`` before it is returned, so the Markdown, the
    announcement and the JSON all carry the redacted text (#3179 review F3)."""
    repo, gaps = loop["repo"], []
    base = _tag(repo, since, get, gaps)
    ref = to or _default_branch(repo, get, gaps)
    commits, whole, merge_base = _range(repo, since, ref, get, gaps)
    chain, tip = _first_parents(repo, ref, commits, whole, merge_base["sha"], get, gaps)
    by_sha = _listed(repo, get, gaps, merge_base["at"], {c["sha"] for c in chain}) if chain else {}
    entries, directs, asked, unasked = [], [], 0, 0
    for commit in chain:
        pr, checked, named = by_sha.get(commit["sha"]), True, _named(commit["subject"])
        if pr is None and asked >= COMMIT_READS_MAX:
            checked, unasked = False, unasked + 1
        elif pr is None:
            asked += 1
            pr, found, error = _of_commit(repo, commit["sha"], get)
            named = found or named
            if error:
                checked = False
                gaps.append(f"{commit['sha'][:7]}: its pull request, if it has one, could not "
                            f"be read ({error})")
        if pr is None:
            directs.append({"sha": commit["sha"], "subject": redact(commit["subject"]),
                            "login": commit["login"], "names": named, "checked": checked})
        else:
            entries.append(_entry(repo, pr, commit["sha"], redact))
    if unasked:
        gaps.append(f"{unasked} commit{'s' * (unasked != 1)} not in the closed list "
                    f"{'were' if unasked != 1 else 'was'} not asked about (more than "
                    f"{COMMIT_READS_MAX} were): listed as direct commits, not checked")
    _pair_reverts(entries, gaps)
    release_notes_who.attribute(loop, db, entries, gaps)
    # The target's own commit: read, or the tag's commit when the range is whole and empty.
    # Never a commit that only happens to be the last one read ("" when it is not known, #3181).
    target = {"ref": ref, "sha": tip if tip is not None else "",
              "tag": _is_tag(repo, to, get, gaps) if to else False,
              "release": _release(repo, to, get, gaps) if to else None}
    return redacted({"repo": repo, "since": base, "to": target, "pulls": entries,
                     "direct": directs, "gaps": list(dict.fromkeys(gaps))}, redact)


def redacted(value, redact):
    """``value`` with every string in it passed through ``redact``, at any depth."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redacted(item, redact) for item in value]
    if isinstance(value, dict):
        return {key: item if key in _KEPT else redacted(item, redact)
                for key, item in value.items()}
    return value


def _tag(repo: str, tag: str, get, gaps: list) -> dict:
    ref, error = get(f"/repos/{repo}/git/ref/tags/{tag}")
    if not isinstance(ref, dict):
        raise UnknownTag(f"no tag {tag!r} in {repo}" + (f" ({error})" if error else ""))
    return {"tag": tag, "sha": str((ref.get("object") or {}).get("sha") or ""),
            "release": _release(repo, tag, get, gaps)}


def _is_tag(repo: str, ref: str, get, gaps: list) -> bool:
    """Whether the target is a tag, and not a branch or a commit (#3450)."""
    data, error = get(f"/repos/{repo}/git/ref/tags/{ref}")
    if not isinstance(data, dict) and status_of(error) != 404:
        gaps.append(f"whether {ref} is a tag could not be read" + (f" ({error})" if error else ""))
    return isinstance(data, dict)


def _release(repo: str, tag: str, get, gaps: list) -> dict | None:
    """What GitHub's release for ``tag`` is: published, a prerelease or a draft. None: GitHub
    answered that there is none (a 404: a bare tag, or a branch). Any other failure is not
    "no release" (#3180): the kind is ``unknown`` and the gap says so."""
    data, error = get(f"/repos/{repo}/releases/tags/{tag}")
    if isinstance(data, dict):
        kind = ("draft" if data.get("draft") else "prerelease" if data.get("prerelease")
                else "published")
        return {"kind": kind, "published_at": data.get("published_at")}
    if status_of(error) == 404:
        return None
    gaps.append(f"the release for {tag} could not be read" + (f" ({error})" if error else "")
                + ": whether it is published is not known")
    return {"kind": "unknown", "published_at": None}


def _default_branch(repo: str, get, gaps: list) -> str:
    data, error = get(f"/repos/{repo}")
    name = (data or {}).get("default_branch") if isinstance(data, dict) else None
    if not name:
        gaps.append("the default branch could not be read; HEAD was used"
                    + (f" ({error})" if error else ""))
    return str(name or "HEAD")


def _range(repo: str, since: str, ref: str, get, gaps: list) -> tuple[list, bool, dict]:
    """The range's commits, whether that is all of them, and the merge base (its commit and
    date: where the range starts). A page that fails is skipped, not the end: the later pages
    hold the target's own commits.

    Pages that do not agree are not a whole range, however many commits they hold: a commit
    given twice, or a total or a merge base that changed between pages, is what a target that
    moved while it was read looks like, and counting a repeat once made 100 commits pass for
    101 (#3241)."""
    commits, total, pages, merge_base = [], None, 1, {"sha": "", "at": None}
    page, agree = 0, True
    while page < min(pages, COMPARE_PAGES_MAX):
        page += 1
        data, error = get(f"/repos/{repo}/compare/{since}...{ref}?per_page=100&page={page}")
        if not isinstance(data, dict):
            gaps.append(f"page {page} of the range could not be read" + (f" ({error})" if error else ""))
            continue
        start = data.get("merge_base_commit") or {}
        was = (total, merge_base["sha"])
        total = int(data.get("total_commits") or 0)
        pages = -(-total // 100)
        merge_base = {"sha": str(start.get("sha") or ""), "at": iso_epoch(
            ((start.get("commit") or {}).get("committer") or {}).get("date"))}
        agree = agree and was in ((None, ""), (total, merge_base["sha"]))
        commits.extend({"sha": str(c["sha"]),
                        "parents": [str(p.get("sha")) for p in c.get("parents") or []],
                        "subject": str((c.get("commit") or {}).get("message") or "").split("\n")[0],
                        "login": str((c.get("author") or {}).get("login") or "")}
                       for c in data.get("commits") or [] if isinstance(c, dict) and c.get("sha"))
    agree = agree and len({c["sha"] for c in commits}) == len(commits)
    whole = total is not None and agree and len(commits) == total
    if not agree:
        gaps.append("the pages of the range do not agree (a commit given twice, or a total or a "
                    "starting point that changed between pages): the target may have moved "
                    "while it was read, and the range is not taken as whole")
    elif total is not None and not whole:
        gaps.append(f"the range has {total} commits and {len(commits)} were read")
    return commits, whole, merge_base


def _first_parents(repo: str, ref: str, commits: list, whole: bool, base: str, get,
                   gaps: list) -> tuple[list, str | None]:
    """The first-parent chain, newest first (the commits that landed on the target itself),
    and the target's own commit, None when it could not be learned.

    It starts at the target's own commit. A whole range ends with it. A range with a part
    missing may end anywhere, a pull request's own side commit included, so there the target
    is asked for, and a chain that cannot be started or followed says so (#3181).

    A whole range's chain must lead back to where the range starts. Pages can agree with each
    other and still be cut from two histories: a force-push between two page reads that keeps
    the count and the merge base. The chain then stops at a commit that was never read (#3251
    review F1). It may also stop, rightly, at an ancestor of the merge base (a tag on a branch
    that was merged in), so that one case costs a read to tell apart."""
    by_sha = {c["sha"]: c for c in commits}
    tip = commits[-1]["sha"] if commits else base
    if not whole:
        data, error = get(f"/repos/{repo}/commits/{ref}")
        tip = (str(data.get("sha") or "") or None) if isinstance(data, dict) else None
        if tip not in by_sha:
            gaps.append("the target's own commit was not among those read"
                        + (f" ({error})" if error else "") + ": no entry is listed")
            return [], tip
    chain, at = [], tip
    while at in by_sha:
        chain.append(by_sha[at])
        parents = by_sha[at]["parents"]
        at = parents[0] if parents else None
    if not whole and at and at != base:
        gaps.append(f"the commits before {chain[-1]['sha'][:7]} were not read: older entries "
                    "are missing")
    elif chain and at and at != base:
        data, _error = get(f"/repos/{repo}/compare/{at}...{base}?per_page=1")
        if not (isinstance(data, dict) and data.get("status") in ("ahead", "identical")):
            gaps.append(f"the commits before {chain[-1]['sha'][:7]} do not lead back to where "
                        "the range starts: the target may have been rewritten while it was "
                        "read, and older entries may be missing")
    return chain, tip


def _listed(repo: str, get, gaps: list, since_at: float | None, wanted: set) -> dict:
    """Merged PRs by merge commit, from the closed list, newest-updated first, until every
    chain commit is matched, the list is older than the range, or the page cap.

    "Older than the range" is the merge base's date, never the release's: a release is often
    published days after its tag, and a PR merged between the two is in the range (#3179
    review F1). A commit this list does not match is asked about on its own by the caller, so
    stopping early costs reads, never an entry."""
    found: dict = {}
    for page in range(1, PR_PAGES_MAX + 1):
        batch, error = get(f"/repos/{repo}/pulls?state=closed&sort=updated&direction=desc"
                           f"&per_page=100&page={page}")
        if not isinstance(batch, list):
            gaps.append(f"page {page} of the closed pull requests could not be read"
                        + (f" ({error})" if error else ""))
            break
        for pr in batch:
            if isinstance(pr, dict) and pr.get("merged_at") and pr.get("merge_commit_sha") in wanted:
                found.setdefault(pr["merge_commit_sha"], pr)
        older = since_at is not None and any(
            (iso_epoch(pr.get("updated_at")) or since_at) < since_at
            for pr in batch if isinstance(pr, dict))
        if len(batch) < 100 or older or len(found) == len(wanted):
            break
    return found


def _of_commit(repo: str, sha: str, get) -> tuple[dict | None, int | None, str]:
    """GitHub's own answer for one commit: the PR it is the merge commit of, else the number
    of a PR it only belongs to (a cherry-pick, a rebased commit), else neither; and the error
    when the question failed."""
    data, error = get(f"/repos/{repo}/commits/{sha}/pulls")
    if not isinstance(data, list):
        return None, None, error or "no answer"
    prs = [pr for pr in data if isinstance(pr, dict) and pr.get("number")]
    merged = next((pr for pr in prs if pr.get("merged_at") and pr.get("merge_commit_sha") == sha),
                  None)
    return merged, (None if merged or not prs else int(prs[0]["number"])), ""
