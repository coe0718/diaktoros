"""What merged between a release tag and a target, for a draft of release notes (#3154).

Read-only. GitHub is read as the loop's reader (GET only) and the run ledger is opened
read-only. Nothing here writes: no tag, release, comment or post, and nothing is saved.

The range is the first-parent chain from the target back to the tag's merge base. Each commit
on it is one entry: a pull request's merge commit (a merge or a squash), or a commit pushed
directly. A PR is matched by ``merge_commit_sha``, so it is listed once however many of its own
commits are in the range.

Every statement is from something read: a kind is a label or an explicit mark, an agent is a
loop login or a ledger row, and what could not be read is in ``gaps`` rather than guessed. From
the ledger only counts leave (turns per seat on a PR, whether the issue fixer opened it): no
review, finding or prompt text.
"""
from __future__ import annotations

import re

from . import release_notes_who
from .util import iso_epoch

COMPARE_PAGES_MAX = 30      # 100 commits a page
PR_PAGES_MAX = 20           # 100 closed PRs a page
SINGLE_READS_MAX = 50       # PRs a commit names that the listing did not give

KINDS = ("breaking", "feature", "fix", "docs", "other")
_LABEL_KIND = {"breaking": "breaking", "breaking-change": "breaking", "enhancement": "feature",
               "feature": "feature", "bug": "fix", "documentation": "docs", "docs": "docs"}
_NAMED = (re.compile(r"Merge pull request #(\d+) "), re.compile(r"\(#(\d+)\)\s*\Z"))
_REVERTS = re.compile(r"\bReverts (?:[\w.-]+/[\w.-]+)?#(\d+)")
_BACKPORT_OF = re.compile(r"\b[Bb]ackport(?:s| of)? (?:[\w.-]+/[\w.-]+)?#(\d+)")
_AREA = re.compile(r"([A-Za-z][\w ./-]{0,30}?)(!?):\s")


class UnknownTag(ValueError):
    """``--since`` names a tag GitHub does not have (or could not be asked about)."""


def collect(loop: dict, db, since: str, to: str | None, get) -> dict:
    """The facts for the notes. ``get(path)`` is one GitHub GET as ``(payload, error)``."""
    repo, gaps = loop["repo"], []
    base = _tag(repo, since, get)
    ref = to or _default_branch(repo, get, gaps)
    commits, total, merge_base = _range(repo, since, ref, get, gaps)
    chain = _first_parents(commits)
    if len(commits) < total:
        gaps.append(f"the range has {total} commits and {len(commits)} were read, oldest "
                    f"first: the notes stop at {commits[-1]['sha'][:7] if commits else 'the tag'}, "
                    "short of the target")
    by_sha = _listed(repo, get, gaps, base["at"] or merge_base["at"], {c["sha"] for c in chain})
    entries, directs, singles = [], [], 0
    for commit in chain:
        pr = by_sha.get(commit["sha"])
        named = _named(commit["subject"])
        if pr is None and named is not None:
            if singles >= SINGLE_READS_MAX:
                gaps.append(f"#{named}: named by {commit['sha'][:7]}, not read (more than "
                            f"{SINGLE_READS_MAX} pull requests were missing from the listing)")
            else:
                singles += 1
                one, error = get(f"/repos/{repo}/pulls/{named}")
                if not isinstance(one, dict):
                    gaps.append(f"#{named}: named by {commit['sha'][:7]}, could not be read"
                                + (f" ({error})" if error else ""))
                elif one.get("merge_commit_sha") == commit["sha"]:
                    pr = one
        if pr is None:
            directs.append({**commit, "names": named})
        else:                                   # one merge commit, one PR: never listed twice
            entries.append(_entry(repo, pr, commit["sha"]))
    _pair_reverts(entries)
    release_notes_who.attribute(loop, db, entries, gaps)
    target = {"ref": ref, "sha": commits[-1]["sha"] if commits else merge_base["sha"],
              "release": _release(repo, to, get) if to else None}
    return {"repo": repo, "since": base, "to": target, "pulls": entries, "direct": directs,
            "gaps": list(dict.fromkeys(gaps))}


def _tag(repo: str, tag: str, get) -> dict:
    ref, error = get(f"/repos/{repo}/git/ref/tags/{tag}")
    if not isinstance(ref, dict):
        raise UnknownTag(f"no tag {tag!r} in {repo}" + (f" ({error})" if error else ""))
    release = _release(repo, tag, get)
    return {"tag": tag, "sha": str((ref.get("object") or {}).get("sha") or ""),
            "release": release, "at": iso_epoch((release or {}).get("published_at"))}


def _release(repo: str, tag: str, get) -> dict | None:
    """What GitHub's release for ``tag`` is: published, a prerelease or a draft. None: a tag
    (or a branch) with no release."""
    data, _error = get(f"/repos/{repo}/releases/tags/{tag}")
    if not isinstance(data, dict):
        return None
    kind = "draft" if data.get("draft") else "prerelease" if data.get("prerelease") else "published"
    return {"kind": kind, "published_at": data.get("published_at")}


def _default_branch(repo: str, get, gaps: list) -> str:
    data, error = get(f"/repos/{repo}")
    name = (data or {}).get("default_branch") if isinstance(data, dict) else None
    if not name:
        gaps.append("the default branch could not be read; HEAD was used"
                    + (f" ({error})" if error else ""))
    return str(name or "HEAD")


def _range(repo: str, since: str, ref: str, get, gaps: list) -> tuple[list, int, dict]:
    """The range's commits, oldest first, how many GitHub says there are, and the merge base
    (its commit and date: where the range starts)."""
    commits, total, merge_base = [], 0, {"sha": "", "at": None}
    for page in range(1, COMPARE_PAGES_MAX + 1):
        data, error = get(f"/repos/{repo}/compare/{since}...{ref}?per_page=100&page={page}")
        if not isinstance(data, dict):
            gaps.append(f"page {page} of the range could not be read" + (f" ({error})" if error else ""))
            break
        total = int(data.get("total_commits") or 0)
        start = data.get("merge_base_commit") or {}
        merge_base = {"sha": str(start.get("sha") or ""), "at": iso_epoch(
            ((start.get("commit") or {}).get("committer") or {}).get("date"))}
        batch = [c for c in data.get("commits") or [] if isinstance(c, dict) and c.get("sha")]
        commits.extend({"sha": str(c["sha"]),
                        "parents": [str(p.get("sha")) for p in c.get("parents") or []],
                        "subject": str((c.get("commit") or {}).get("message") or "").split("\n")[0],
                        "login": str((c.get("author") or {}).get("login") or "")} for c in batch)
        if len(commits) >= total or not batch:
            break
    return commits, total, merge_base


def _first_parents(commits: list) -> list:
    """The first-parent chain, newest first: the commits that landed on the target itself."""
    by_sha = {c["sha"]: c for c in commits}
    chain, at = [], commits[-1]["sha"] if commits else None
    while at in by_sha:
        chain.append(by_sha[at])
        parents = by_sha[at]["parents"]
        at = parents[0] if parents else None
    return chain


def _listed(repo: str, get, gaps: list, since_at: float | None, wanted: set) -> dict:
    """Merged PRs by merge commit, from the closed list, newest-updated first, until every
    chain commit is matched, the list is older than the tag, or the page cap."""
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


def _named(subject: str) -> int | None:
    for pattern in _NAMED:
        match = pattern.search(subject)
        if match:
            return int(match.group(1))
    return None


def _entry(repo: str, pr: dict, sha: str) -> dict:
    title, body = str(pr.get("title") or ""), str(pr.get("body") or "")
    labels = sorted(str(lb.get("name") or "").lower() for lb in pr.get("labels") or []
                    if isinstance(lb, dict))
    area = _AREA.match(title)
    kinds = [_LABEL_KIND[lb] for lb in labels if lb in _LABEL_KIND]
    if "BREAKING CHANGE" in body or (area and area.group(2)):
        kinds.append("breaking")
    reverts = _REVERTS.search(body)
    backport = "backport" in labels or bool(re.search(r"\bbackport\b", title, re.I))
    of = _BACKPORT_OF.search(body)
    user = pr.get("user") or {}
    return {"number": int(pr["number"]), "title": title, "sha": sha,
            "url": f"https://github.com/{repo}/pull/{int(pr['number'])}",
            "author": str(user.get("login") or ""), "bot": user.get("type") == "Bot",
            "labels": labels, "kind": min(kinds, key=KINDS.index) if kinds else "other",
            "area": area.group(1).strip().lower() if area else "",
            "reverts": int(reverts.group(1)) if reverts
            else (0 if title.startswith('Revert "') else None),
            "backport": backport, "backport_of": int(of.group(1)) if backport and of else None,
            "reverted_by": None}


def _pair_reverts(entries: list) -> None:
    """A revert and the PR it reverts, when both are in the range: neither is a change."""
    by_number = {e["number"]: e for e in entries}
    by_title = {e["title"]: e for e in entries}
    for entry in entries:
        if entry["reverts"] == 0:            # titled a revert, naming no number: by its title
            entry["reverts"] = (by_title.get(entry["title"][len('Revert "'):-1]) or {}).get("number")
        target = by_number.get(entry["reverts"]) if entry["reverts"] else None
        if target is not None and target is not entry:
            target["reverted_by"] = entry["number"]
