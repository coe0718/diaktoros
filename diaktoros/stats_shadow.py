"""The shadow review's side of ``hermes dk stats`` (#3056 split): each shadow review (#218) set
beside the real reviewer's at the same head, one PR's shadow reviews for ``explain`` and the
Desktop drawer, and the issues shadow reviews found (#914). Moved from ``stats`` unchanged; the
two ``stats`` helpers it uses (``recorded_head``, ``_read_pr``) are read from there at call time.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from pathlib import Path

from . import stats
from .state.ledger import read_only


# A finding's citation, ``path/to/file.ext:12`` (line optional), which two reviews of one head
# match on (#218): in one file, when either has no line or the lines are at most this far apart.
_CITE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]+)(?::(\d+))?")
CITE_NEAR = 10
_VERDICT = {"APPROVE": "approved", "APPROVED": "approved", "REQUEST_CHANGES": "changes",
            "CHANGES_REQUESTED": "changes"}


def _citation(text: str) -> tuple[str, int | None] | None:
    found = _CITE.search(str(text or ""))
    if not found:
        return None
    return found.group(1).lstrip("./"), int(found.group(2)) if found.group(2) else None


def _matches(a, b) -> bool:
    return (a is not None and b is not None and a[0] == b[0]
            and (a[1] is None or b[1] is None or abs(a[1] - b[1]) <= CITE_NEAR))


def _match_findings(shadow: list, real: list) -> tuple[int, int, int]:
    """``(matched, shadow only, reviewer only)``: each finding pairs with at most one."""
    left = [_citation(t) for t in real]
    matched = 0
    for text in shadow:
        cite = _citation(text)
        hit = next((i for i, other in enumerate(left) if _matches(cite, other)), None)
        if hit is not None:
            matched += 1
            left.pop(hit)
    return matched, len(shadow) - matched, len(left)


# Values bound into one ``IN (...)`` list at most: under SQLite's oldest default limit (999
# host parameters), with room for the query's own (#3041). ``stats._batches`` reads it too.
IN_BATCH = 500


def _real_verdicts(con, repo: str, pairs) -> dict:
    """The real reviewer's posted verdict (``approved``/``changes``, ``other`` for any other
    word) at each ``(pr, head)`` of ``pairs`` that has one: the latest posted or confirmed
    receipt of a reviewer run at that head. One read per ``IN_BATCH // 2`` pairs, not one per
    shadow review (#3041); a pair with no receipt is absent."""
    wanted = {(pr, head) for pr, head in pairs}
    found = {}
    for part in stats._batches(sorted(wanted, key=str), IN_BATCH // 2):   # a PR and a head each
        pairs = ",".join("(?,?)" for _ in part)
        for pr, head, verdict in con.execute(
                f"WITH want(pr, head) AS (VALUES {pairs}) SELECT r.pr, r.head, x.verdict "
                "FROM want CROSS JOIN runs r ON r.repo=? AND r.pr=want.pr AND r.head=want.head "
                "AND r.seat='reviewer' JOIN review_receipts x ON x.run_id=r.id "
                "WHERE x.state IN ('posted','confirmed') ORDER BY x.created DESC",
                (*(value for pair in part for value in pair), repo)):
            # The first row of each pair wins, as the per-shadow ``ORDER BY x.created DESC
            # LIMIT 1`` read did, so receipts at an equal ``created`` resolve the same way.
            found.setdefault((pr, head), _VERDICT.get(str(verdict), "other"))
    return found


SHADOW_SHOWN = 10


def shadow_reviews_for(db: Path, repo: str, pr: int) -> tuple[list[dict], int]:
    """One PR's shadow reviews (#218), newest first, for `explain` and the Desktop drawer: the
    model, head, would-be verdict, its first new findings, a human_paths hold, and the real
    reviewer's verdict at that head (None while there is none) — at most ``SHADOW_SHOWN``, with
    how many older ones were left out. Read-only; ``([], 0)`` without a ledger or a review."""
    from . import findings as findings_mod, run_supervisor
    # Through the one read-only door: `explain` and the Desktop drawer create no -wal/-shm files.
    con = run_supervisor.views.read_only_connect(db)
    if con is None:
        return [], 0
    try:
        try:
            rows = con.execute("SELECT * FROM shadow_reviews WHERE repo=? AND pr=? "
                               "ORDER BY created DESC, run_id LIMIT ?",
                               (repo, pr, SHADOW_SHOWN)).fetchall()
            total = con.execute("SELECT COUNT(*) FROM shadow_reviews WHERE repo=? AND pr=?",
                                (repo, pr)).fetchone()[0]
        except sqlite3.OperationalError:
            return [], 0
        verdicts = _real_verdicts(con, repo, [(pr, row["head"]) for row in rows])
        out = []
        for row in rows:
            mine = _VERDICT.get(str(row["verdict"]), "other")
            real = verdicts.get((pr, row["head"]))
            own = [rest.lstrip(" :")[:200] for _, kind, rest
                   in findings_mod.parse(row["body"] or "") if kind == "new"]
            out.append({"model": str(row["model"] or "unknown"), "head": stats.recorded_head(row["head"]),
                        "verdict": mine, "real": real,
                        "agrees": None if real is None else real == mine,
                        "findings": own[:3], "more": max(0, len(own) - 3),
                        "held": str(row["held"] or ""), "created": row["created"]})
        return out, max(0, total - len(out))
    finally:
        con.close()


def shadow_outcomes(db: Path, repo: str, since: float, until: float,
                    tracked: dict | None) -> dict | None:
    """Shadow reviews (#218) recorded in ``[since, until)``, each set beside the real review at
    the same head: verdict agreement per shadow model, the disagreements both ways, and findings
    matched by cited file and line. The real verdict is the reviewer run's posted receipt at that
    head; its findings are the ones the loop's finding record (#475) opened at that head. A
    shadow whose head has no real verdict yet is pending. None when there is no ledger; ``{}``
    when it holds no shadow reviews."""
    from . import findings as findings_mod
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        try:
            shadows = con.execute("SELECT * FROM shadow_reviews WHERE repo=? AND created>=? "
                                  "AND created<? ORDER BY created, run_id",
                                  (repo, since, until)).fetchall()
        except sqlite3.OperationalError:
            return {}
        verdicts = _real_verdicts(con, repo, [(row["pr"], row["head"]) for row in shadows])
        real = {row["run_id"]: verdicts[(row["pr"], row["head"])] for row in shadows
                if (row["pr"], row["head"]) in verdicts}
    finally:
        con.close()
    if not shadows:
        return {}
    models: dict = {}
    blocked_approved, approved_blocked = [], []
    totals = [0, 0, 0]
    for row in shadows:
        model = models.setdefault(row["model"] or "unknown",
                                  {"shadowed": 0, "paired": 0, "agreed": 0})
        model["shadowed"] += 1
        verdict = real.get(row["run_id"])
        if verdict is None:
            continue
        model["paired"] += 1
        mine = _VERDICT.get(row["verdict"], "other")
        model["agreed"] += mine == verdict
        theirs = [item.get("text") or "" for item in
                  ((tracked or {}).get(str(row["pr"])) or {}).get("findings", {}).values()
                  if isinstance(item, dict) and item.get("head") == row["head"]]
        own = [rest for _, kind, rest in findings_mod.parse(row["body"] or "") if kind == "new"]
        for i, n in enumerate(_match_findings(own, theirs)):
            totals[i] += n
        case = {"pr": row["pr"], "head": row["head"], "model": row["model"],
                "findings": [f.lstrip(" :")[:120] for f in (own if mine == "changes" else theirs)][:3]}
        if mine == "changes" and verdict == "approved":
            blocked_approved.append(case)
        elif mine == "approved" and verdict == "changes":
            approved_blocked.append(case)
    return {"shadowed": len(shadows), "paired": sum(m["paired"] for m in models.values()),
            "agreed": sum(m["agreed"] for m in models.values()), "models": models,
            "blocked_approved": blocked_approved, "approved_blocked": approved_blocked,
            "findings": dict(zip(("matched", "shadow_only", "reviewer_only"), totals,
                                 strict=True))}


def shadow_found(db: Path, repo: str, since: float, until: float, pr_state) -> dict | None:
    """The issues shadow reviews found (#914) that were filed, recorded in ``[since, until)``,
    per shadow model, and how many were later fixed: an issue is fixed when an issue-fix PR the
    loop proposed for it (``issue_fixes``) is merged, read now with ``pr_state`` as
    ``fix_outcomes`` reads its PRs, so a later merge updates it. A fix made outside the loop is
    not counted. Only the shadow seat's rows (``shadow_issues`` also holds the adjudicator's,
    #1864); filed is ``posted`` or ``unlabelled``. None without a ledger; ``{}`` when none was
    filed in the window."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT i.issue_number, s.model FROM shadow_issues i JOIN runs r ON r.id=i.run_id "
                "LEFT JOIN shadow_reviews s ON s.run_id=i.run_id "
                "WHERE i.repo=? AND r.seat='shadow' "
                "AND i.state IN ('posted','unlabelled') AND i.issue_number IS NOT NULL "
                "AND i.created>=? AND i.created<? ORDER BY i.created, i.run_id, i.seq",
                (repo, since, until)).fetchall()
            numbers = sorted({row["issue_number"] for row in rows})
            fixes = con.execute(
                f"SELECT number, pr_number FROM issue_fixes WHERE repo=? AND kind='pr' AND "
                f"pr_number IS NOT NULL AND number IN ({','.join('?' * len(numbers))})",
                (repo, *numbers)).fetchall() if numbers else []
        except sqlite3.OperationalError:
            return {}
    finally:
        con.close()
    if not rows:
        return {}
    prs: dict = defaultdict(set)
    for fix in fixes:
        prs[fix["number"]].add(fix["pr_number"])
    reads, partial, models = {}, False, {}
    for row in rows:
        model = models.setdefault(row["model"] or "unknown", {"filed": 0, "fixed": 0})
        model["filed"] += 1
        for n in sorted(prs[row["issue_number"]]):
            partial |= stats._read_pr(reads, n, pr_state)
        got = {reads[n] for n in prs[row["issue_number"]]}
        model["fixed"] += "merged" in got
        partial |= None in got and "merged" not in got  # unread, not unfixed (#1981)
    return {"filed": len(rows), "fixed": sum(m["fixed"] for m in models.values()),
            "models": dict(sorted(models.items())), "partial": partial}
