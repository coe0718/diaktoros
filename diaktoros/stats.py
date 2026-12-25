"""``hermes dk stats``: what one loop did over a window, and how long it took.

Two sources. The run ledger (local, read-only) has every seat turn: how it ended, how long it
ran and how long it waited to start — GitHub can't say how long a turn took. GitHub (``--github``,
read as the reader) knows the PRs: opened, merged, open-to-merge time, time to first review and
review rounds. Output is totals and timings only: no error text, path, prompt or token, so the
JSON and HTML forms are safe to publish.
"""
from __future__ import annotations

import html
import json
import re
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import config, findings as findings_mod, gate, provider_refusal, run_supervisor, stats_shadow
from .config import prices
from .state.ledger import read_only
from .util import plain_number

SEATS = ("reviewer", "fixer", "issue_fixer", "triage", "adjudicator")
STATES = ("succeeded", "failed", "waiting", "cancelled", "uncertain")
# Who a marker's ``escalated.by`` names besides the spent cap (a marker with no ``escalated``):
# the fixer's dispute (#894), the shadow review (#1004), the cycle (#754) and the operator (#659).
ESCALATION_KINDS = ("dispute", gate.REPEAT_ESCALATION, gate.SHADOW_ESCALATION,
                    gate.CYCLE_ESCALATION, gate.UNCHECKED_ESCALATION, "operator")
GITHUB_PAGES_MAX = 10
_SINCE = re.compile(r"^(\d{1,4})([hd])$")


def parse_since(text: str, now: float | None = None) -> float:
    """``7d``, ``24h`` or an ISO date (``2026-09-28``, UTC midnight) as an epoch; else ValueError."""
    now = time.time() if now is None else now
    text = str(text or "").strip()
    match = _SINCE.match(text)
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        return now - amount * (3600 if unit == "h" else 86400)
    try:
        day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError(f"--since {text!r}: use 7d, 24h or a date like 2026-09-28") from None
    return day.timestamp()


def summary(values: list[float]) -> dict | None:
    """n, mean, median, p90 and max of durations in seconds; None when there are none."""
    if not values:
        return None
    ordered = sorted(values)
    p90 = ordered[min(len(ordered) - 1, int(round(0.9 * (len(ordered) - 1))))]
    return {"n": len(ordered), "mean": statistics.mean(ordered),
            "median": statistics.median(ordered), "p90": p90, "max": ordered[-1]}


def ledger(db: Path, repo: str, since: float, until: float | None = None) -> dict | None:
    """Per seat: turns by final state, how long succeeded turns ran, how long turns waited to
    start, and how many needed a retry. None when there is no ledger. Opened read-only."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
        finished = "finished" if "finished" in columns else "NULL AS finished"
        retries = "retries" if "retries" in columns else "0 AS retries"
        rows = con.execute(f"SELECT seat, state, created, launch_intent, {finished}, updated, "
                           f"{retries}, error FROM runs WHERE repo=? AND created>=? AND created<?",
                           (repo, since, _end(until))).fetchall()
    finally:
        con.close()
    seats: dict[str, dict] = {}
    ran, waited = defaultdict(list), defaultdict(list)
    for row in rows:
        seat = seats.setdefault(row["seat"], {"turns": 0, "states": Counter(), "retried": 0,
                                              "held": 0, "refused": 0})
        seat["turns"] += 1
        seat["states"][row["state"]] += 1
        seat["retried"] += 1 if (row["retries"] or 0) > 0 else 0
        if row["state"] == "waiting" and str(row["error"] or "").startswith("held:"):
            seat["held"] += 1
        # A turn whose last error is a model provider's refusal (#3025), so stats names it (#3094).
        seat["refused"] += 1 if provider_refusal.refused(row["error"]) else 0
        start = row["launch_intent"]
        if start is None:
            continue
        if start >= row["created"]:
            waited[row["seat"]].append(start - row["created"])
        if row["state"] == "succeeded":
            end = row["finished"] if row["finished"] is not None else row["updated"]
            if end is not None and end >= start:
                ran[row["seat"]].append(end - start)
    for name, seat in seats.items():
        seat["states"] = dict(seat["states"])
        seat["ran"] = summary(ran[name])
        seat["waited"] = summary(waited[name])
    return seats


def _end(until: float | None) -> float:
    """A window's upper bound for ``created<?``: none given is open-ended (#3310)."""
    return float("inf") if until is None else until


def usage(db: Path, repo: str, since: float, until: float | None = None) -> list[dict] | None:
    """Tokens in and out (and provider-reported cost) summed per seat and model (#480). Turns
    with no recorded tokens (rows from before, or never reached the proxy) are left out of the
    sums; ``costed`` counts the turns whose provider reported a cost, so a cost of 0 with
    ``costed`` 0 reads as unknown. None when there is no ledger or no token columns."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
        if not {"tokens_in", "tokens_out", "cost"} <= columns:
            return None
        model = "model" if "model" in columns else "NULL"
        # #1649: the prompt cache's share of the input. Only turns whose provider reported it
        # count, and their own input is the denominator, so an unreporting provider reads as
        # unknown (``cached_of`` 0), never as a 0% hit rate.
        cache = "cache_read" if "cache_read" in columns else "NULL"
        rows = con.execute(
            f"SELECT seat, COALESCE({model}, 'unknown'), COUNT(*), SUM(tokens_in), "
            f"SUM(tokens_out), SUM(cost), COUNT(cost), SUM({cache}), "
            f"SUM(CASE WHEN {cache} IS NOT NULL THEN tokens_in END) FROM runs "
            "WHERE repo=? AND created>=? AND created<? "
            "AND tokens_in IS NOT NULL GROUP BY seat, 2 ORDER BY seat, 2",
            (repo, since, _end(until))).fetchall()
    finally:
        con.close()
    return [{"seat": seat, "model": model_name, "turns": turns, "tokens_in": t_in or 0,
             "tokens_out": t_out or 0, "cost": cost or 0.0, "costed": costed,
             "cache_read": cached or 0, "cached_of": of or 0}
            for seat, model_name, turns, t_in, t_out, cost, costed, cached, of in rows]


def cache_by_turn(db: Path, repo: str, since: float, limit: int = 60,
                  until: float | None = None) -> list[dict] | None:
    """The prompt cache's share of the input of each turn, oldest first (#1649), so the rounds of
    one PR can be compared: ``cache_read`` is None where the provider did not report it (unknown,
    never 0). Only turns with recorded tokens; the ``limit`` newest. None: no ledger or column."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
        if not {"tokens_in", "cache_read"} <= columns:
            return None
        rows = con.execute(
            "SELECT pr, seat, head, tokens_in, cache_read FROM runs WHERE repo=? AND created>=? "
            "AND created<? AND tokens_in IS NOT NULL ORDER BY created DESC, id DESC LIMIT ?",
            (repo, since, _end(until), limit)).fetchall()
    finally:
        con.close()
    return [{"pr": pr, "seat": seat, "head": run_head(seat, head), "tokens_in": t_in,
             "cache_read": cached}
            for pr, seat, head, t_in, cached in reversed(rows)]


def request_cache(db: Path, repo: str, since: float,
                  until: float | None = None) -> list[str] | None:
    """Per seat, what its model requests kept of the one before and, at most, what the cache
    served of what they resent (#1790, ``request_trace``). None: no ledger, no column or nothing traced."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        if "requests" not in {row[1] for row in con.execute("PRAGMA table_info(runs)")}:
            return None
        rows = con.execute("SELECT seat, requests FROM runs WHERE repo=? AND created>=? AND "
                           "created<? AND requests IS NOT NULL ORDER BY seat, created",
                           (repo, since, _end(until))).fetchall()
    finally:
        con.close()
    from . import request_trace
    turns: dict[str, list] = defaultdict(list)
    for seat, raw in rows:
        try:
            turns[seat].append(json.loads(raw))
        except ValueError:
            continue
    return [request_trace.line(seat, request_trace.summary(entries))
            for seat, entries in turns.items()] or None


REQUEST_CACHE = ("Prompt cache per model request (did each request keep the previous one's "
                 "history, and did the cache serve what it resent)")
CACHE_HEAD = ["pr", "seat", "head", "tokens in", "cached input (provider-reported)"]


def _cache_turn_rows(report: dict) -> list[list[str]]:
    return [[f"#{r['pr']}", r["seat"], r["head"], f"{r['tokens_in']:,}",
             cache_share({"cache_read": r["cache_read"], "cached_of": r["tokens_in"]})
             if r["cache_read"] is not None else "unknown"]
            for r in report.get("cache_turns") or []]


def cache_share(row: dict) -> str:
    """Cached input as a share of the input of the turns that reported it, or ``unknown``."""
    of = row.get("cached_of") or 0
    return f"{row.get('cache_read', 0):,} of {of:,} ({row.get('cache_read', 0) / of:.0%})" \
        if of else "unknown"


def _usage_rows(report: dict) -> list[list[str]]:
    api = _has_api_equivalent(report)
    return [[row["seat"], row["model"], str(row["turns"]), f"{row['tokens_in']:,}",
             f"{row['tokens_out']:,}",
             cache_share(row),
             f"{row['cost']:.4f}" if row["costed"] else "unknown",
             prices.estimate_text(row.get("estimate"))]
            + ([_api_text(row.get("api_equivalent"))] if api else [])
            for row in report.get("usage") or []]


USAGE_HEAD = ["seat", "model", "turns", "tokens in", "tokens out", "cached input (provider-reported)",
              "cost (provider-reported)", "cost (estimated from prices)"]
API_HEAD = "API-equivalent (subscription, not spent)"


def _has_api_equivalent(report: dict) -> bool:
    return any(row.get("api_equivalent") for row in report.get("usage") or [])


def _usage_head(report: dict) -> list[str]:
    """The usage table's columns: the API-equivalent one only when a row has a figure (#2241)."""
    return USAGE_HEAD + ([API_HEAD] if _has_api_equivalent(report) else [])


def _api_text(figure: dict | None) -> str:
    return prices.estimate_text(figure) if figure else ""


def usage_totals(report: dict) -> list[str]:
    """The lines under the usage table (#2241): estimated spend, summed over per-token models
    only, and the subscription models' API-equivalent, on its own line and never added to it."""
    out = []
    if report.get("spend"):
        out.append(f"estimated spend (per-token models): {prices.estimate_text(report['spend'])}")
    if report.get("api_equivalent"):
        out.append("API-equivalent of the subscription models (not spent): "
                   + prices.estimate_text(report["api_equivalent"]))
    return out


def revisions(db: Path, repo: str, since: float, until: float | None = None) -> dict | None:
    """Turns, verdicts and rounds grouped by prompt revision and by resolved model (#472). Rows
    from before the columns (or never launched) group as "unknown". A verdict is the review a
    turn posted (its receipt); rounds are the most turns one PR and seat took within the group."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
        rev = "r.prompt_rev" if "prompt_rev" in columns else "NULL"
        model = "r.model" if "model" in columns else "NULL"
        think = "r.thinking" if "thinking" in columns else "NULL"
        try:
            rows = con.execute(
                f"SELECT {rev} AS prompt_rev, {model} AS model, {think} AS thinking, r.seat, r.pr, x.verdict "
                "FROM runs r LEFT JOIN review_receipts x ON x.run_id=r.id AND x.state='posted' "
                "WHERE r.repo=? AND r.created>=? AND r.created<? AND r.seat!='shadow'",
                (repo, since, _end(until))).fetchall()
        except sqlite3.OperationalError:
            rows = con.execute(
                f"SELECT {rev} AS prompt_rev, {model} AS model, {think} AS thinking, r.seat, r.pr, NULL AS verdict "
                "FROM runs r WHERE r.repo=? AND r.created>=? AND r.created<? AND r.seat!='shadow'",
                (repo, since, _end(until))).fetchall()
    finally:
        con.close()
    out = {}
    for kind in ("prompt_rev", "model", "thinking"):
        groups: dict = {}
        for row in rows:
            g = groups.setdefault(row[kind] or "unknown",
                                  {"turns": 0, "verdicts": Counter(), "prs": Counter(),
                                   "seats": Counter()})
            g["turns"] += 1
            g["seats"][row["seat"]] += 1
            g["prs"][(row["seat"], row["pr"])] += 1
            if row["verdict"]:
                g["verdicts"][str(row["verdict"])] += 1
        out[kind] = {key: {"turns": g["turns"], "verdicts": dict(g["verdicts"]),
                           "seats": dict(g["seats"]), "rounds": summary(list(g["prs"].values()))}
                     for key, g in sorted(groups.items())}
    return out


LIVE_STATES = (*run_supervisor.NOT_ENDED, "uncertain")  # as explain.LIVE_TURN (#2073)
RECENT_FAILED_S = 24 * 3600
WHY_MAX = 160
CLIP_TRIM = " ;,:—-"   # what _clip trims before its ellipsis: the boundaries a cut may stop at


def _clip(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, ending in an ellipsis when anything was cut:
    a bare slice left a held line ending mid-word, as ``; n`` (#1700). The cut falls at the last
    space, hyphen or em dash in the back half of what fits. A line with none there (one long
    unbroken check name, say) is cut mid-token instead, so the rest of it still shows (#2104)."""
    if len(text) <= limit:
        return text
    head = text[:limit - 1]
    at = max(head.rfind(mark) for mark in " —-")
    if at >= len(head) // 2:
        head = head[:at]
    return head.rstrip(CLIP_TRIM) + "…"


def _why(state: str, error) -> str:
    """A short, host-written reason: a hold's own line, else the state's meaning. A failed or
    uncertain run's error is not repeated here (``explain`` shows it); never a turn's output."""
    text = str(error or "")
    if state == "waiting" and text.startswith("held:"):
        return _clip(text, WHY_MAX)
    if state in ("waiting", "failed") and provider_refusal.refused(text):
        # #3094: the refusal is named, not the provider's words (``explain`` has those).
        return ("waiting to retry: the model provider refused the turn" if state == "waiting"
                else "failed: the model provider refused the turn — see explain")
    return {"waiting": "waiting to retry", "uncertain": "needs an operator: may have written",
            "failed": "failed: see explain", "pending": "queued", "claimed": "starting",
            "launching": "starting", "running": "running",
            "cancelled": "cancelled before any write — retry re-arms it"}.get(state, state)


NOW_PAGE = 100          # rows of ``runs`` that ``now`` returns; the counts are never capped


def _now_filter(at: float) -> tuple[str, tuple]:
    """The WHERE clause that says what ``now`` covers (``repo`` is the first argument, then
    these): every live run, the policy-cancelled fixer runs an operator ``retry`` recovers (the
    one cancellation ``retry_action.offered`` draws the same line at; any other cancelled run is
    only history) and the last day's failures. ``now``'s page, its counts and ``stuck`` all read
    through it."""
    from .run_supervisor import POLICY_CANCELLATIONS
    marks = ",".join("?" * len(LIVE_STATES))
    cancelled = ",".join("?" * len(POLICY_CANCELLATIONS))
    return (f"repo=? AND seat!='shadow' AND (state IN ({marks}) "
            f"OR (state='cancelled' AND error IN ({cancelled})) "
            "OR (state='failed' AND updated>=?))",
            (*LIVE_STATES, *POLICY_CANCELLATIONS, at - RECENT_FAILED_S))


def recorded_head(value) -> str:
    """A recorded head's 7-character display form, or ``''`` unless it is a 40-lowercase-hex head:
    a malformed ledger value is withheld, never echoed. The one rule for every view that shows a
    run's head (``now`` and the Desktop ``/pr``)."""
    return value[:7] if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else ""


def run_head(seat, value) -> str:
    """``recorded_head``, but an issue seat's exact ``config.TRIAGE_HEAD`` is kept (#1696)."""
    from .run_supervisor import ISSUE_SEATS
    if seat in ISSUE_SEATS and value == config.TRIAGE_HEAD:
        return config.TRIAGE_HEAD
    return recorded_head(value)


def _now_run(row) -> dict:
    return {"pr": row["pr"], "seat": row["seat"], "head": run_head(row["seat"], row["head"]),
            "state": row["state"], "why": _why(row["state"], row["error"]),
            "since": row["updated"]}


def now(db: Path, repo: str, at: float | None = None, page: bool = True) -> dict | None:
    """What the loop is doing right now, for the Desktop: every live run (queued, running, held,
    uncertain), the fixer runs the push policy cancelled (a retry recovers them) and the last
    day's failures, newest first. None when there is no ledger. Opened read-only.

    ``counts`` and ``total`` cover the whole set. ``runs`` is its newest ``NOW_PAGE``, and
    ``truncated`` says so; ``page`` False reads and formats no rows, for counts alone (#3038).
    """
    db = Path(db)
    if not db.exists():
        return None
    at = time.time() if at is None else at
    where, args = _now_filter(at)
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(f"SELECT id, pr, seat, head, state, error, updated FROM runs WHERE {where} "
                           "ORDER BY updated DESC LIMIT ?", (repo, *args, NOW_PAGE)
                           ).fetchall() if page else []
        # ``held`` is the test ``_why`` makes: a waiting run whose error starts "held:".
        tally = con.execute("SELECT state, (state='waiting' AND substr(COALESCE(error,''),1,5)"
                            f"='held:') AS held, COUNT(*) AS n FROM runs WHERE {where} "
                            "GROUP BY 1, 2", (repo, *args)).fetchall()
    finally:
        con.close()
    counts: Counter = Counter()
    for row in tally:
        counts["held" if row["held"]
               else "running" if row["state"] in ("claimed", "launching", "running")
               else row["state"]] += row["n"]
    total = sum(counts.values())
    # ``id`` is the ledger row behind each run, for the Desktop's join; it never leaves the host.
    return {"repo": repo, "at": at, "runs": [{**_now_run(row), "id": row["id"]} for row in rows],
            "counts": dict(counts), "total": total, "truncated": page and total > len(rows)}


def _iso(text) -> float | None:
    from .util import iso_epoch
    return iso_epoch(text if isinstance(text, str) else None)


def github(loop: dict, since: float, until: float | None = None) -> dict:
    """The PRs opened in ``[since, until)`` and their reviews, read as the reader: whether each
    is merged or open, and its reviews, are as GitHub has them now (#3310). ``partial`` says a
    read failed; ``capped`` says the window held more PRs than the GITHUB_PAGES_MAX pages
    read, with no read failing. Either way the counts are a lower bound."""
    from . import gh
    repo, reader = loop["repo"], loop.get("read_token")
    reviewers = {login.lower() for login in loop.get("reviewers") or []}
    prs, partial, capped = [], False, False
    for page in range(1, GITHUB_PAGES_MAX + 1):
        batch = gh.api(loop, f"/repos/{repo}/pulls?state=all&sort=created&direction=desc"
                             f"&per_page=100&page={page}", login=reader)
        if not isinstance(batch, list):
            partial = True
            break
        opened = [(_iso(pr.get("created_at")) or 0) if isinstance(pr, dict) else 0
                  for pr in batch]
        prs.extend(pr for pr, at in zip(batch, opened, strict=True) if since <= at < _end(until))
        # Only a PR from before the window ends the paging: newer ones are skipped (#3310).
        if len(batch) < 100 or any(at < since for at in opened):
            break
    else:
        capped = True
    authors, merge_times, first, rounds = Counter(), defaultdict(list), defaultdict(list), Counter()
    verdicts, merged, still_open = Counter(), 0, 0
    for pr in prs:
        opened = _iso(pr.get("created_at"))
        author = str((pr.get("user") or {}).get("login") or "?")
        authors[author] += 1
        if pr.get("merged_at"):
            merged += 1
            done = _iso(pr["merged_at"])
            if opened is not None and done is not None:
                merge_times[author].append(done - opened)
                merge_times["all"].append(done - opened)
        elif pr.get("state") == "open":
            still_open += 1
        reviews, _error = gh.reviews_read(loop, pr.get("number"), login=reader)
        if reviews is None:
            partial = True
            continue
        seen, changes = set(), 0
        for review in sorted((r for r in reviews if isinstance(r, dict) and r.get("submitted_at")),
                             key=lambda r: r["submitted_at"]):
            login = str((review.get("user") or {}).get("login") or "?")
            verdicts[(login, str(review.get("state")))] += 1
            if login not in seen and opened is not None:
                seen.add(login)
                at = _iso(review["submitted_at"])
                if at is not None and at >= opened:
                    first[login].append(at - opened)
            if login.lower() in reviewers and review.get("state") == "CHANGES_REQUESTED":
                changes += 1
        if any(login.lower() in reviewers for login in seen):
            rounds[changes] += 1
    by_reviewer: dict[str, dict] = {}
    for (login, state), count in verdicts.items():
        by_reviewer.setdefault(login, {"reviews": 0, "states": {}})
        by_reviewer[login]["reviews"] += count
        by_reviewer[login]["states"][state] = count
    for login, waits in first.items():
        by_reviewer.setdefault(login, {"reviews": 0, "states": {}})["first_review"] = summary(waits)
    return {"opened": len(prs), "merged": merged, "open": still_open, "authors": dict(authors),
            "open_to_merge": {who: summary(times) for who, times in merge_times.items()},
            "reviewers": by_reviewer,
            "changes_requested_rounds": {str(k): v for k, v in sorted(rounds.items())},
            "partial": partial, "capped": capped}


def turns_report(loop: dict, db: Path, since: float, now: float | None = None) -> dict:
    """The window and its seat turns alone: what Desktop's Seat turns section reads (#3035).
    ``collect`` starts from this, so both give the same rows; None turns means no ledger."""
    now = time.time() if now is None else now
    return {"repo": loop["repo"], "loop": loop.get("id", ""), "since": since, "until": now,
            "turns": ledger(db, loop["repo"], since, now)}


def collect(loop: dict, db: Path, since: float, with_github: bool,
            now: float | None = None) -> dict:
    report = turns_report(loop, db, since, now)
    now = report["until"]
    report.update({"revisions": revisions(db, loop["repo"], since, now),
                   "usage": usage(db, loop["repo"], since, now)})
    table = prices.prices(loop)
    for row in report["usage"] or []:    # #1790: no provider reports a cost; the operator's prices
        row["estimate"] = prices.estimate(row, table)
        row["api_equivalent"] = prices.api_equivalent(row, table)       # #2241
    spent = [row["estimate"] for row in report["usage"] or []
             if row["estimate"] and not row["estimate"].get(prices.SUBSCRIPTION)]
    for key, figure in (("spend", prices.total(spent)), ("api_equivalent", prices.total(
            [row["api_equivalent"] for row in report["usage"] or [] if row["api_equivalent"]]))):
        if figure:          # only when there is one: a missing ledger keeps the pinned payload
            report[key] = figure
    cache_turns = cache_by_turn(db, loop["repo"], since, until=now)
    if cache_turns is not None:       # a missing ledger keeps the pinned desktop payload as it was
        report["cache_turns"] = cache_turns
    if (requests := request_cache(db, loop["repo"], since, now)) is not None:
        report["request_cache"] = requests
    try:
        from . import findings
        report["findings_missed"] = findings.missed_count(loop, since, now)
    except Exception:
        report["findings_missed"] = None
    if with_github:
        report["github"] = github(loop, since, now)
    return report


def review_window(db: Path, repo: str, since: float, until: float) -> dict | None:
    """Reviews and rulings in ``[since, until)`` from the run ledger alone: PRs reviewed,
    verdicts, rounds per PR, request-to-verdict time, rulings, and per resolved model the turns,
    failures, verdicts, time to verdict and rounds. None when there is no ledger."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
        model = "r.model" if "model" in columns else "NULL"
        runs = con.execute(f"SELECT r.id, r.pr, r.seat, r.state, {model} AS model, r.created "
                           "FROM runs r WHERE r.repo=? AND r.created>=? AND r.created<? "
                           "AND r.seat!='shadow'", (repo, since, until)).fetchall()
        try:
            receipts = con.execute("SELECT run_id, verdict, created, confirmed FROM review_receipts "
                                   "WHERE state IN ('posted','confirmed')").fetchall()
        except sqlite3.OperationalError:
            receipts = []
        try:
            rulings = con.execute("SELECT verdict FROM rulings WHERE repo=? AND created>=? "
                                  "AND created<?", (repo, since, until)).fetchall()
        except sqlite3.OperationalError:
            rulings = []
    finally:
        con.close()
    receipt = {row["run_id"]: row for row in receipts}
    names = {"APPROVE": "approved", "APPROVED": "approved", "REQUEST_CHANGES": "changes",
             "CHANGES_REQUESTED": "changes"}
    verdicts, per_pr, waits = Counter(), Counter(), []
    models: dict[str, dict] = {}
    for run in runs:
        group = models.setdefault(run["model"] or "unknown",
                                  {"turns": 0, "failed": 0, "verdicts": Counter(),
                                   "prs": Counter(), "waits": []})
        group["turns"] += 1
        group["failed"] += 1 if run["state"] == "failed" else 0
        got = receipt.get(run["id"]) if run["seat"] == "reviewer" else None
        if got is None:
            continue
        end = got["confirmed"] if got["confirmed"] is not None else got["created"]
        name = names.get(str(got["verdict"]), "other")
        verdicts[name] += 1
        per_pr[run["pr"]] += 1
        group["verdicts"][name] += 1
        group["prs"][run["pr"]] += 1
        if end is not None and end >= run["created"]:
            waits.append(end - run["created"])
            group["waits"].append(end - run["created"])
    return {"prs_reviewed": len(per_pr), "verdicts": dict(verdicts),
            "rounds": summary(list(per_pr.values())), "to_verdict": summary(waits),
            "rulings": dict(Counter(str(row["verdict"]) for row in rulings)),
            "models": {name: {"turns": g["turns"], "failed": g["failed"],
                              "verdicts": dict(g["verdicts"]),
                              "to_verdict": summary(g["waits"]),
                              "rounds": summary(list(g["prs"].values()))}
                       for name, g in sorted(models.items())}}


def escalations(db: Path, repo: str, since: float, until: float,
                breaches: dict | None = None) -> dict | None:
    """PRs sent for a ruling in ``[since, until)`` (#659), counted apart from the rulings.

    An escalation is an adjudicator turn in the run ledger: the cap breach and ``escalate`` both
    commit one, keyed ``breach:<rounds>`` at the head, and the ledger's unique turn index makes a
    redelivered breach the same row, so a retry never counts twice while a re-breach at a new head
    is a new one. ``ruled`` is those with a ruling, at any time; ``awaiting`` the rest. Who asked
    comes from the loop's breach markers (``breaches``, keyed ``repo#pr``), which keep only each
    PR's latest head: an older escalation, or one whose marker is gone, is ``unknown``, never
    guessed. A marker with ``escalated`` names who asked in its ``by``: ``dispute`` (the fixer),
    ``shadow`` (the shadow review), ``cycle`` (a finding asking for the PR's own work) or
    ``operator``; no ``escalated`` is the spent ``cap``. A marker
    in the window with no turn (no adjudicator configured) counts as well.
    None when there is no ledger."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute("SELECT id, pr, head, created FROM runs WHERE repo=? "
                           "AND seat='adjudicator' AND created>=? AND created<?",
                           (repo, since, until)).fetchall()
        try:
            ruled = {row[0] for row in con.execute("SELECT run_id FROM rulings WHERE repo=?",
                                                   (repo,))}
        except sqlite3.OperationalError:
            ruled = set()
    finally:
        con.close()
    markers = {}
    for key, marker in (breaches or {}).items():
        prefix, _, number = str(key).rpartition("#")
        if prefix == repo and isinstance(marker, dict) and (pr := plain_number(number)):
            markers[pr] = marker

    def by(pr: int, head: str) -> str:
        marker = markers.get(pr) or {}
        if marker.get("head") != head:
            return "unknown"
        escalated = marker.get("escalated")
        if not escalated:
            return "cap"
        # A marker with no recognised ``by`` reads as the operator's, as ``gate.breach`` does.
        kind = escalated.get("by") if isinstance(escalated, dict) else None
        return kind if kind in ESCALATION_KINDS else "operator"

    counts = Counter()
    seen = set()
    for row in rows:
        seen.add((row["pr"], row["head"]))
        counts["ruled" if row["id"] in ruled else "awaiting"] += 1
        counts[by(row["pr"], row["head"])] += 1
    for pr, marker in markers.items():
        at = _iso(marker.get("at"))
        if (at is not None and since <= at < until and (pr, marker.get("head")) not in seen):
            counts["awaiting"] += 1                 # no adjudicator turn: a person rules
            counts[by(pr, marker.get("head"))] += 1
    return {"total": counts["ruled"] + counts["awaiting"], "ruled": counts["ruled"],
            "awaiting": counts["awaiting"],
            "by": {kind: counts[kind] for kind in ("cap", *ESCALATION_KINDS, "unknown")}}


FINDING_OUTCOMES = ("fixed", "withdrawn", "deferred", "overruled", "upheld", "respecified", "disputed",
                    "open")


def finding_outcomes(db: Path, repo: str, since: float, until: float,
                     tracked: dict | None) -> dict | None:
    """What became of the reviewer's numbered findings raised in ``[since, until)`` (#660).

    ``tracked`` is the loop's finding record (``LoopState.findings_all``: per PR, each ``F<n>``
    with its latest state, the head it was raised at and when). A finding keeps its id across
    rounds, so it counts once however many reviews restate it. Its outcome, first match wins:

    - ``fixed`` / ``withdrawn``: the reviewer's own latest state for it. A ruling never claims
      such a finding: it rules on the findings still open, and this one was settled by then or
      at least is now;
    - ``upheld``: still open, and a REJECT ruling on its PR after it was raised (at that head or
      a later one: a finding still open was outstanding at every head since);
    - ``overruled``: still open, and an ACCEPT ruling after it (the adjudicator found it did
      not block: the one adjudication-confirmed false positive);
    - ``respecified``: still open, and a RESPEC ruling after it (the goal was in question);
    - ``disputed``: the fixer disputed the round after it was raised and no ruling followed;
    - ``open``: none of those yet.

    A dispute is not proof of a false positive, and an unchallenged finding is not proof of a
    true one: ``false_positives`` is bounded to what a ruling decided (overruled over overruled
    plus upheld). Per resolved model of the review that raised it (the reviewer run at that
    head), else ``unknown``. A finding recorded before its time was kept (no ``at``) cannot be
    placed in a window: ``undated`` counts them, outside every window. None without a ledger."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
        model = "model" if "model" in columns else "NULL"
        reviews = con.execute(f"SELECT pr, head, {model} AS model FROM runs WHERE repo=? "
                              "AND seat='reviewer' ORDER BY created", (repo,)).fetchall()
        try:
            rulings = con.execute("SELECT pr, verdict, created FROM rulings WHERE repo=? "
                                  "ORDER BY created", (repo,)).fetchall()
        except sqlite3.OperationalError:
            rulings = []
        try:
            disputes = con.execute("SELECT pr, created FROM disputes WHERE repo=?",
                                   (repo,)).fetchall()
        except sqlite3.OperationalError:
            disputes = []
    finally:
        con.close()
    models = {(row["pr"], row["head"]): row["model"] for row in reviews}   # the latest wins
    counts, by_model, undated = Counter(), {}, 0
    for number, entry in (tracked or {}).items():
        if (pr := plain_number(str(number))) is None or not isinstance(entry, dict):
            continue
        for item in (entry.get("findings") or {}).values():
            if not isinstance(item, dict):
                continue
            at = item.get("at")
            if not isinstance(at, (int, float)):
                undated += 1
                continue
            if not since <= at < until:
                continue
            outcome = finding_outcome(item, pr, rulings, disputes)
            counts[outcome] += 1
            name = models.get((pr, item.get("head"))) or "unknown"
            by_model.setdefault(name, Counter())[outcome] += 1

    def shaped(c: Counter) -> dict:
        return {"raised": sum(c.values()), **{name: c[name] for name in FINDING_OUTCOMES},
                "false_positives": {"overruled": c["overruled"],
                                    "ruled": c["overruled"] + c["upheld"]}}
    return {**shaped(counts), "undated": undated,
            "models": {name: shaped(c) for name, c in sorted(by_model.items())}}


def deciding_ruling(item: dict, pr: int, rulings) -> dict | None:
    """The ruling that decided finding ``item`` of PR ``pr`` (#660), or None: the first ruling on
    that PR at or after the finding was raised, while the finding is still open. A ruling decides
    the findings still open when it runs, whatever head it judged; the record keeps each finding's
    latest state, so only one open now was open at every ruling since it was raised, and a
    closed one keeps its outcome. ``rulings`` are rows in creation order."""
    at = item.get("at")
    if item.get("state") in findings_mod.CLOSED or not isinstance(at, (int, float)):
        return None
    return next((r for r in rulings if r["pr"] == pr and r["created"] >= at), None)


def finding_outcome(item: dict, pr: int, rulings, disputes) -> str:
    """One finding's outcome, one of ``FINDING_OUTCOMES``; the rules are ``finding_outcomes``'s.
    ``hermes dk history`` shows it per finding, so the two cannot disagree (#1657)."""
    ruled = deciding_ruling(item, pr, rulings)
    verdict = ruled["verdict"] if ruled else None
    if verdict in _RULED:
        return _RULED[verdict]
    state, at = item.get("state"), item.get("at")
    if state in findings_mod.CLOSED:
        return state
    if isinstance(at, (int, float)) and any(d["pr"] == pr and d["created"] >= at
                                            for d in disputes):
        return "disputed"
    return "open"


_RULED = {"REJECT": "upheld", "ACCEPT": "overruled", "RESPEC": "respecified"}


def regressions(db: Path, repo: str, since: float, until: float) -> dict | None:
    """Approved, then broke (#661): the bugs linked in ``[since, until)`` (when the link was
    recorded, which is when the attribution became known) to an approved PR that shipped them.

    Only links ``hermes dk regression`` verified against GitHub exist, so nothing here is
    guessed from text. The headline counts approved PRs, not bug reports: three issues about one
    regression are one PR that broke. A retracted link is left out and counted as ``retracted``;
    re-recording a link is the same row. ``from`` is when the first link was ever recorded: the
    table starts with this version, so earlier regressions are simply not linked, not zero.
    None without a ledger."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute("SELECT issue, pr, head, model, state FROM regressions WHERE repo=? "
                               "AND created>=? AND created<? ORDER BY pr, issue",
                               (repo, since, until)).fetchall()
            first = con.execute("SELECT MIN(created) FROM regressions WHERE repo=?",
                                (repo,)).fetchone()[0]
        except sqlite3.OperationalError:
            rows, first = [], None
    finally:
        con.close()
    live = [row for row in rows if row["state"] == "linked"]
    models = {}
    for row in live:
        models.setdefault(row["model"] or "unknown", set()).add(row["pr"])
    return {"prs": len({row["pr"] for row in live}), "issues": len(live),
            "retracted": len(rows) - len(live),
            "models": {name: len(prs) for name, prs in sorted(models.items())},
            "links": [{"issue": row["issue"], "pr": row["pr"], "head": recorded_head(row["head"]),
                       "model": row["model"] or "unknown"} for row in live],
            "from": first}


def overrides(db: Path, repo: str, since: float, until: float) -> dict | None:
    """Where a human overrode the loop (#220), by the time of the override (the merge) in
    ``[since, until)``. Only the merge over a changes-requested is recorded so far; dismissed
    reviews, reversed rulings and reverted pushes are not, so zero here is not zero overrides.
    ``findings`` is how many numbered findings (#475) were still open across them, and
    ``categories`` how many of those per category (``findings.CATEGORIES``; a record made without
    one counts as ``other``). None without a ledger."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute("SELECT pr, head, seat, model, findings, merged_at FROM overrides "
                               "WHERE repo=? AND kind='merged_over_changes' AND merged_at>=? "
                               "AND merged_at<? ORDER BY merged_at, pr", (repo, since, until)
                               ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    finally:
        con.close()
    cases, models, categories, found = [], Counter(), Counter(), 0
    for row in rows:
        try:
            listed = json.loads(row["findings"])
        except (TypeError, ValueError):
            listed = []
        # Each finding is {"id", "category"}; a bare id (no category recorded) is "other".
        pairs = [(str(item.get("id")), str(item.get("category") or "other"))
                 if isinstance(item, dict) else (str(item), "other")
                 for item in (listed if isinstance(listed, list) else [])]
        models[row["model"] or "unknown"] += 1
        categories.update(category for _, category in pairs)
        found += len(pairs)
        cases.append({"pr": row["pr"], "head": recorded_head(row["head"]), "seat": row["seat"],
                      "model": row["model"] or "unknown",
                      "findings": [f"{fid} ({category})" for fid, category in pairs]})
    return {"merged_over_changes": len(rows), "models": dict(sorted(models.items())),
            "findings": found, "categories": dict(categories.most_common()), "cases": cases}


FIX_READS_MAX = 100


def _read_pr(reads: dict, number: int, pr_state) -> bool:
    """Read PR ``number``'s outcome into ``reads`` once (``pr_state``; None when unreadable).
    At most ``FIX_READS_MAX`` reads per ``reads``: past it the PR is left None, unread, and
    True is answered, so the caller can say its counts are partial."""
    if number in reads:
        return False
    if len(reads) >= FIX_READS_MAX:
        reads[number] = None
        return True
    try:
        reads[number] = pr_state(number)
    except Exception:
        reads[number] = None
    return False


def _read_once(pr_state):
    """``pr_state``, asked at most once per PR for one ``report`` (#3157): the issue fixes and
    the shadow-found count read some of the same PRs, and two reads of one PR cost a GitHub
    call and can disagree. What the one real read gave is what both get; a read that raised
    is None, unreadable, which is what ``_read_pr`` makes of it. Only a read that was made is
    kept: a PR one section skipped at its ``FIX_READS_MAX`` is still read for the other.
    Nothing outlives the report."""
    made: dict = {}

    def read(number):
        if number not in made:
            try:
                made[number] = pr_state(number)
            except Exception:  # noqa: BLE001 - unreadable, as ``_read_pr`` counts it
                made[number] = None
        return made[number]
    return read


def _batches(values, size: int | None = None) -> list[list]:
    """``values`` in lists of at most ``size`` (``stats_shadow.IN_BATCH``, #3041), for
    ``IN (...)`` reads; none when empty."""
    values, size = list(values), size or stats_shadow.IN_BATCH
    return [values[i:i + size] for i in range(0, len(values), size)]


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _fix_history(con, repo: str, since: float, until: float) -> tuple:
    """What ``fix_outcomes`` reads for the fixes recorded in ``[since, until)``: the fixes, the
    launched runs and operator actions on their PRs (grouped by PR, every one from the PR's
    history, so a later turn or step is still there for the per-fix cutoff), which of the fixes'
    own runs launched, their stored proofs, and the repo's first operator action. Only the
    window's fixes' rows are read (#3041), in bounded ``IN`` lists; a table missing from an
    older ledger reads as empty."""
    try:
        fixes = con.execute("SELECT run_id, number, kind, pr_number, created FROM issue_fixes "
                            "WHERE repo=? AND created>=? AND created<? ORDER BY created",
                            (repo, since, until)).fetchall()
    except sqlite3.OperationalError:
        fixes = []
    prs = sorted({row["pr_number"] for row in fixes if row["kind"] == "pr"
                  and row["pr_number"] is not None})
    ids = [row["run_id"] for row in fixes]
    runs, actions, launched, proofs = defaultdict(list), defaultdict(list), set(), []
    for part in _batches(prs):
        for run in con.execute(f"SELECT id, pr, created FROM runs WHERE repo=? AND pr IN "
                               f"({_marks(part)}) AND seat NOT IN ('issue_fixer','shadow') "
                               "AND launch_intent IS NOT NULL", (repo, *part)):
            runs[run["pr"]].append(run)
    for part in _batches(ids):
        # ``+repo``: looked up by id (the key), never by scanning the repo's runs.
        launched.update(row[0] for row in con.execute(
            f"SELECT id FROM runs WHERE id IN ({_marks(part)}) AND +repo=? "
            "AND seat='issue_fixer' AND launch_intent IS NOT NULL", (*part, repo)))
    # #1043: the host's per-hunk check, from each fix's stored proof.
    try:
        for part in _batches(ids):
            proofs += [r[0] for r in con.execute(
                f"SELECT proof FROM repro_proofs WHERE run_id IN ({_marks(part)})", part)]
    except sqlite3.OperationalError:
        proofs = []
    try:
        for part in _batches(prs):
            for action in con.execute(f"SELECT pr, action, created FROM operator_actions "
                                      f"WHERE repo=? AND pr IN ({_marks(part)})", (repo, *part)):
                actions[action["pr"]].append(action)
        first = con.execute("SELECT MIN(created) FROM operator_actions WHERE repo=?",
                            (repo,)).fetchone()[0]
    except sqlite3.OperationalError:
        actions, first = defaultdict(list), None
    return fixes, runs, launched, proofs, actions, first


def fix_outcomes(db: Path, repo: str, since: float, until: float, pr_state) -> dict | None:
    """What became of the issue fixes proposed in ``[since, until)`` (#678).

    The cohort is the issue-fix writes the ledger recorded in the window, dated when they were
    recorded: a PR opened last week and merged this week stays in last week's cohort, and its
    outcome is read now, so a later merge updates it. A PR's outcome is GitHub's (``pr_state``:
    ``open``, ``merged``, ``closed`` or None when unreadable); a write with no PR number (its
    outcome uncertain) or an unreadable PR is ``unknown``, never guessed. Conversion is merged
    over decided (merged + closed), with open and unknown shown beside it.

    Turns per merged fix: the launched issue-fix turn plus every launched turn on its PR (review,
    fix, CI fix, conflict, ruling) — ledger rows, one per turn, so a redelivery cannot add one.
    Operator steps are the ``operator_actions`` on its PR after the proposal; the table exists
    from this version on, so ``steps_from`` is the first one recorded and older work reads as a
    lower bound. None when there is no ledger."""
    db = Path(db)
    if not db.exists():
        return None
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        fixes, runs, launched, proofs, actions, first = _fix_history(con, repo, since, until)
    finally:
        con.close()
    outcomes, turns, steps = Counter(), [], Counter()
    explained, partial, reads = 0, False, {}
    for fix in fixes:
        if fix["kind"] != "pr":
            explained += 1
            continue
        number = fix["pr_number"]
        if number is None:
            outcomes["unknown"] += 1
            continue
        partial |= _read_pr(reads, number, pr_state)
        outcome = reads[number] or "unknown"
        outcomes[outcome] += 1
        steps.update(a["action"] for a in actions[number] if a["created"] >= fix["created"])
        if outcome == "merged":
            turns.append((1 if fix["run_id"] in launched else 0)
                         + sum(1 for run in runs[number] if run["created"] >= fix["created"]))
    from . import repro_proof
    hunks, unguarded_fixes, text_hunks, text_fixes = Counter(), 0, 0, 0
    for raw in proofs:     # an unsigned unread run's hunks are unknown, not unguarded (#2865)
        try:
            proof = json.loads(raw)
            rows = [h for h in (repro_proof.as_read(proof).get("hunks") or [])
                    if isinstance(h, dict)]
            text = repro_proof.text_read(proof)
        except (ValueError, TypeError, AttributeError):
            continue
        hunks.update(str(h.get("status")) for h in rows)
        unguarded_fixes += any(h.get("status") == "unguarded" for h in rows)
        if text and rows:          # counted, but read from output a test can write (#2865, F9)
            text_hunks, text_fixes = text_hunks + len(rows), text_fixes + 1
    decided = outcomes["merged"] + outcomes["closed"]
    return {"hunks": {"guarded": hunks["guarded"], "unguarded": hunks["unguarded"],
                      "not checked": hunks["not checked"], "fixes_unguarded": unguarded_fixes,
                      "from_text": text_hunks, "fixes_from_text": text_fixes},
            "proposed": sum(outcomes.values()), "explained": explained,
            "outcomes": {name: outcomes[name] for name in ("merged", "closed", "open", "unknown")},
            "conversion": {"merged": outcomes["merged"], "decided": decided},
            "turns_per_merged": summary(turns), "steps": dict(sorted(steps.items())),
            "steps_from": first, "partial": partial}


def stuck(db: Path, repo: str, at: float) -> dict | None:
    """The longest-waiting run that is held, waiting or uncertain, with ``now``'s host-written
    reason; None when nothing is stuck. The ledger is asked for the oldest one, so it is the
    oldest of all of them, not of the page ``now`` returns."""
    db = Path(db)
    if not db.exists():
        return None
    where, args = _now_filter(at)
    con = read_only(db)
    try:
        con.row_factory = sqlite3.Row
        row = con.execute(f"SELECT pr, seat, head, state, error, updated FROM runs WHERE {where} "
                          "AND state IN ('waiting','uncertain') ORDER BY updated ASC LIMIT 1",
                          (repo, *args)).fetchone()
    finally:
        con.close()
    return _now_run(row) if row else None


def _breaches(loop: dict) -> dict:
    """The loop's breach markers, read-only; empty when they cannot be read."""
    try:
        from . import state as state_mod
        st = state_mod.state_for(loop)
        data = json.loads(Path(st.breach).read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _tracked_findings(loop: dict) -> dict:
    """The loop's numbered findings record, read-only; empty when it cannot be read."""
    try:
        from . import state as state_mod
        return state_mod.state_for(loop).findings_all()
    except Exception:
        return {}


def report(loop: dict, db: Path, since: float, until: float | None = None,
           breaches: dict | None = None, pr_state=None, tracked: dict | None = None) -> dict:
    """The digest for one loop over ``[since, until)`` plus the equal window before it, for
    week-over-week trends. The run ledger and the loop's breach markers, plus one GitHub read
    (as the reader) per issue-fix PR in the window for its outcome: one per PR for the whole
    report, shared by the sections that read it (``_read_once``, #3157)."""
    until = time.time() if until is None else until
    before = since - (until - since)
    repo = loop["repo"]
    breaches = _breaches(loop) if breaches is None else breaches
    tracked = _tracked_findings(loop) if tracked is None else tracked
    if pr_state is None:
        from . import fix_hold

        def pr_state(number):
            return fix_hold.pr_state(loop, number)
    pr_state = _read_once(pr_state)
    return {"repo": repo, "loop": loop.get("id", ""), "since": since, "until": until,
            "operator_agents": sorted(config.operator_agents(loop)),      # #757
            "turns": ledger(db, repo, since, until),
            "turns_before": ledger(db, repo, before, since),
            "reviews": review_window(db, repo, since, until),
            "reviews_before": review_window(db, repo, before, since),
            "escalations": escalations(db, repo, since, until, breaches),
            "escalations_before": escalations(db, repo, before, since, breaches),
            "fixes": fix_outcomes(db, repo, since, until, pr_state),
            "findings": finding_outcomes(db, repo, since, until, tracked),
            "regressions": regressions(db, repo, since, until),
            "overrides": overrides(db, repo, since, until),
            "shadows": stats_shadow.shadow_outcomes(db, repo, since, until, tracked),
            "shadow_found": stats_shadow.shadow_found(db, repo, since, until, pr_state),
            "stuck": stuck(db, repo, until)}


WEEK_S = 7 * 86400


def weekly(loop: dict, st, db: Path, now: float | None = None) -> bool:
    """The watchdog's weekly report (#658): when ``observer.weekly_report`` is set and its
    latest scheduled instant has no report yet, send ``report`` for the seven days before it.
    The same calculation as ``hermes dk report``. A missed week (the host was off) is not sent
    late: only the latest due window is. No model, no seat turn. True when one was delivered."""
    from . import observer
    spec = (loop.get("observer") or {}).get("weekly_report")
    if not spec or observer.configured(loop):
        return False
    now = time.time() if now is None else now
    due = observer.weekly_due(spec, now)
    if due is None:
        return False
    identity = _day(due)
    if observer.report_claimed(loop, st, identity):
        return False
    text = "📊 weekly report\n" + report_text(report(loop, db, due - WEEK_S, due))
    return observer.send_report(loop, st, identity, text)


def _total(seats: dict | None, state: str | None = None) -> int:
    return sum(seat["turns"] if state is None else seat["states"].get(state, 0)
               for seat in (seats or {}).values())


def _trend(value: int, before: int) -> str:
    return f"{value} ({value - before:+d} vs previous)"


def _escalations_line(escalated: dict, was_escalated: dict) -> str:
    """The digest's escalations line: the total against the window before, how many have a
    ruling, and who asked (``escalations()``'s ``by`` buckets, in the order it lists them)."""
    by = escalated["by"]
    asked = ", ".join(f"by {kind} {by.get(kind, 0)}" for kind in ("cap", *ESCALATION_KINDS))
    return (f"escalations: {_trend(escalated['total'], was_escalated.get('total', 0))}"
            f" · ruled {escalated['ruled']}, awaiting {escalated['awaiting']}"
            f" · {asked}, unknown {by['unknown']}")


def _shadow_lines(data: dict) -> list[str]:
    """The digest's shadow lines: the shadow reviews beside the real ones (``shadow_outcomes``)
    and the issues they found that were filed, per model, with how many were later fixed
    (``shadow_found``, #914). Empty when there is neither."""
    out = []
    shadows = data.get("shadows")
    if shadows:
        paired = shadows["findings"]
        out.append(f"shadow reviews: {shadows['shadowed']} ({shadows['paired']} beside a real "
                   f"verdict) · verdicts agreed {shadows['agreed']}/{shadows['paired']} · "
                   + ", ".join(f"{name} {m['agreed']}/{m['paired']}"
                               for name, m in shadows["models"].items())
                   + f" · findings: {paired['matched']} matched, {paired['shadow_only']} shadow "
                     f"only, {paired['reviewer_only']} reviewer only")
        for label, cases in (("shadow blocked, reviewer approved", shadows["blocked_approved"]),
                             ("shadow approved, reviewer blocked", shadows["approved_blocked"])):
            out += [f"  {label}: #{case['pr']} at {str(case['head'])[:7]}"
                    + (f" ({case['findings'][0]})" if case["findings"] else "")
                    for case in cases[:10]]
    found = data.get("shadow_found")
    if found:
        out.append(f"shadow-found issues: {found['filed']} filed, {found['fixed']} later fixed · "
                   + ", ".join(f"{name} {m['filed']} filed, {m['fixed']} fixed"
                               for name, m in found["models"].items())
                   + (" (some PRs not read)" if found["partial"] else ""))
    return out


def _turns_lines(turns: dict, was) -> list[str]:
    """The digest's turns line and its table per seat: turns, failed, held and the turns a model
    provider refused (#3094; an older report has no ``refused``)."""
    out = [f"turns: {_trend(_total(turns), _total(was))} · failed "
           f"{_trend(_total(turns, 'failed'), _total(was, 'failed'))} · "
           f"held {sum(s['held'] for s in turns.values())} · "
           f"refused {sum(s.get('refused', 0) for s in turns.values())}"]
    if turns:
        out += ["", *_table(["seat", "turns", "failed", "held", "refused"],
                            [[seat, str(d["turns"]), str(d["states"].get("failed", 0)),
                              str(d["held"]), str(d.get("refused", 0))]
                             for seat, d in sorted(turns.items())])]
    return out


def _hunk_lines(hunk: dict) -> list[str]:
    """The report's hunk-check line, saying how many of its hunks were read from the tests'
    printed output (a macOS or pre-signing proof), which a test can write to (#2865, F9)."""
    if not any(hunk.get(k) for k in ("guarded", "unguarded", "not checked")):
        return []
    text = (f" · {hunk['from_text']} of these hunk(s), in {hunk['fixes_from_text']} fix(es), "
            "read from the tests' printed output, which a test can write to"
            if hunk.get("from_text") else "")
    return [f"hunk check: {hunk['unguarded']} unguarded hunk(s) in {hunk['fixes_unguarded']} "
            f"fix(es) · guarded {hunk['guarded']} · not checked {hunk['not checked']}{text}"]


def report_text(data: dict) -> str:
    days = (data["until"] - data["since"]) / 86400
    out = [f"{data['repo']} (loop {data['loop']}) · {_day(data['since'])} → "
           f"{_day(data['until'])} ({days:.1f} days)"]
    if data.get("operator_agents"):
        out.append("operator agents (post as the operator's account; issue-fix steps counted "
                   "apart as \"agent hold\"): " + ", ".join(data["operator_agents"]))
    reviews = data["reviews"]
    if reviews is None:
        return "\n".join(out + ["no run ledger yet"])
    prior = data["reviews_before"] or {}
    verdicts, old = reviews["verdicts"], prior.get("verdicts", {})
    out.append("PRs reviewed: " + _trend(reviews["prs_reviewed"], prior.get("prs_reviewed", 0)))
    out.append("verdicts: approved " + _trend(verdicts.get("approved", 0), old.get("approved", 0))
               + " · changes requested "
               + _trend(verdicts.get("changes", 0), old.get("changes", 0)))
    rounds, wait = reviews["rounds"], reviews["to_verdict"]
    out.append(f"review rounds per PR: median {rounds['median']:.0f}, max {rounds['max']}"
               if rounds else "review rounds per PR: -")
    out.append(f"request → verdict: median {duration(wait and wait['median'])}, "
               f"max {duration(wait and wait['max'])}")
    rulings = reviews["rulings"]
    escalated, was_escalated = data.get("escalations"), data.get("escalations_before") or {}
    if escalated is not None:
        out.append(_escalations_line(escalated, was_escalated))
    out.append("rulings: " + (", ".join(f"{n} {v}" for v, n in sorted(rulings.items()))
                              if rulings else "none"))
    found = data.get("findings")
    if found is not None:
        fp = found["false_positives"]
        out.append(f"findings: {found['raised']} raised · "
                   + ", ".join(f"{name} {found[name]}" for name in FINDING_OUTCOMES)
                   + f" · adjudicated false positives: {fp['overruled']} of {fp['ruled']} ruled"
                   + (f" · {found['undated']} undated, in no window" if found["undated"] else ""))
    broke = data.get("regressions")
    if broke is not None:
        out.append(f"approved, then broke: {broke['prs']} PRs ({broke['issues']} bug reports)"
                   + (" · " + ", ".join(f"{name} {n}" for name, n in broke["models"].items())
                      if broke["models"] else "")
                   + (f" · {broke['retracted']} retracted" if broke["retracted"] else "")
                   + (f" · linked from {_day(broke['from'])}" if broke["from"]
                      else " · none linked yet (`hermes dk regression`)"))
        out += [f"  #{link['issue']} ← PR #{link['pr']} approved at {link['head'] or '?'} "
                f"({link['model']})" for link in broke["links"][:10]]
    over = data.get("overrides")
    if over is not None:
        out.append(f"human overrides: {over['merged_over_changes']} merged over a "
                   "changes-requested"
                   + (" · " + ", ".join(f"{name} {n}" for name, n in over["models"].items())
                      if over["models"] else "")
                   + (f" · {over['findings']} open finding(s) overridden: "
                      + ", ".join(f"{name} {n}" for name, n in over["categories"].items())
                      if over["findings"] else ""))
        out += [f"  #{case['pr']} merged at {case['head'] or '?'} over {case['seat']} ({case['model']})"
                + (f": {', '.join(case['findings'])}" if case["findings"] else "")
                for case in over["cases"][:10]]
    out += _shadow_lines(data)
    fixes = data.get("fixes")
    if fixes is not None:
        got, conv, per = fixes["outcomes"], fixes["conversion"], fixes["turns_per_merged"]
        steps = fixes["steps"]
        out.append(f"issue fixes: {fixes['proposed']} PRs proposed"
                   f" ({fixes['explained']} explained without a PR) · merged {got['merged']},"
                   f" closed {got['closed']}, open {got['open']}, unknown {got['unknown']}"
                   + (" (some PRs not read)" if fixes["partial"] else ""))
        out.append(f"merge conversion: {conv['merged']}/{conv['decided']} decided"
                   f" · turns per merged fix: "
                   + (f"median {per['median']:.0f}, max {per['max']}" if per else "-")
                   + " · operator steps: "
                   + (f"{sum(steps.values())} (" + ", ".join(f"{name} {n}" for name, n in
                                                            steps.items()) + ")"
                      if steps else "none")
                   + (f", recorded from {_day(fixes['steps_from'])}" if fixes["steps_from"]
                      else ", none recorded yet"))
        out += _hunk_lines(fixes.get("hunks") or {})
    out += _turns_lines(data["turns"] or {}, data["turns_before"])
    if found and found["models"]:
        rows = [[name, str(g["raised"]), str(g["fixed"]), str(g["withdrawn"]),
                 str(g["overruled"]), str(g["upheld"]),
                 f"{g['false_positives']['overruled']}/{g['false_positives']['ruled']}"]
                for name, g in found["models"].items()]
        out += ["", "Findings by model", *_table(["model", "raised", "fixed", "withdrawn",
                                                 "overruled", "upheld", "false positives"],
                                                rows)]
    if reviews["models"]:
        rows = [[name, str(g["turns"]), str(g["failed"]), str(g["verdicts"].get("approved", 0)),
                 str(g["verdicts"].get("changes", 0)),
                 duration(g["to_verdict"] and g["to_verdict"]["median"]),
                 f"{g['rounds']['median']:.0f}" if g["rounds"] else "-"]
                for name, g in reviews["models"].items()]
        out += ["", "By model", *_table(["model", "turns", "failed", "approved", "changes",
                                        "to verdict (median)", "rounds (median)"], rows)]
    run = data["stuck"]
    out += ["", "most stuck: " + (f"PR #{run['pr']} ({run['seat']}) since {_day(run['since'])}: "
                                  f"{run['why']}" if run else "nothing")]
    return "\n".join(out)


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 90 * 60:
        return f"{seconds / 60:.1f} min"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"


def _day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _turn_rows(report: dict) -> list[list[str]]:
    rows = []
    turns = report.get("turns") or {}
    for seat in sorted(turns, key=lambda s: (SEATS.index(s) if s in SEATS else len(SEATS), s)):
        data = turns[seat]
        states = data["states"]
        other = data["turns"] - sum(states.get(s, 0) for s in STATES)
        ran, waited = data.get("ran"), data.get("waited")
        rows.append([seat, str(data["turns"]),
                     *(str(states.get(s, 0)) for s in STATES), str(other), str(data["retried"]),
                     str(data.get("refused", 0)),          # the provider refused it (#3094)
                     duration(ran and ran["median"]), duration(ran and ran["mean"]),
                     duration(ran and ran["max"]), duration(waited and waited["median"])])
    return rows


TURN_HEAD = ["seat", "turns", *STATES, "other", "retried", "refused", "ran (median)", "ran (mean)",
             "ran (max)", "waited (median)"]


def _table(head: list[str], rows: list[list[str]]) -> list[str]:
    # strict=False twice: a row with a cell too few or too many prints short, and `stats` does
    # not fail over it.
    widths = [max(len(str(cell)) for cell in column) for column in zip(head, *rows, strict=False)]
    line = lambda cells: "  ".join(str(c).ljust(w)    # noqa: E731
                                   for c, w in zip(cells, widths, strict=False)).rstrip()
    return [line(head), *(line(row) for row in rows)]


def _github_parts(gh_report: dict) -> tuple[list[str], list[tuple[str, list[str], list]]]:
    """The GitHub section as notes and (title, head, rows) tables, for text and HTML alike."""
    notes = [f"PRs opened {gh_report['opened']} · merged {gh_report['merged']} · "
             f"open {gh_report['open']} (merges, open PRs and reviews as of now, after the "
             "window too)"
             + ("  (a GitHub read failed: these are lower bounds)" if gh_report["partial"] else "")
             + (f"  (the window may hold more than the {GITHUB_PAGES_MAX * 100} newest PRs "
                "read: these are lower bounds)" if gh_report.get("capped") else "")]
    if gh_report["authors"]:
        notes.append("by author: " + ", ".join(f"{who} {n}" for who, n in
                                               sorted(gh_report["authors"].items(),
                                                      key=lambda kv: -kv[1])))
    if gh_report["changes_requested_rounds"]:
        notes.append("change-request rounds per reviewed PR: " + ", ".join(
            f"{k}: {v}" for k, v in gh_report["changes_requested_rounds"].items()))
    tables = []
    merge = gh_report["open_to_merge"]
    rows = [[who, str(s["n"]), duration(s["median"]), duration(s["mean"]), duration(s["max"])]
            for who, s in sorted(merge.items(), key=lambda kv: (kv[0] != "all", kv[0])) if s]
    if rows:
        tables.append(("open → merge", ["author", "merged", "median", "mean", "max"], rows))
    rows = []
    for login, data in sorted(gh_report["reviewers"].items(), key=lambda kv: -kv[1]["reviews"]):
        states = data["states"]
        first = data.get("first_review")
        rows.append([login, str(data["reviews"]), str(states.get("APPROVED", 0)),
                     str(states.get("CHANGES_REQUESTED", 0)), str(states.get("COMMENTED", 0)),
                     duration(first and first["median"]), duration(first and first["mean"])])
    if rows:
        tables.append(("reviews", ["reviewer", "reviews", "approved", "changes", "commented",
                                   "first review (median)", "first review (mean)"], rows))
    return notes, tables


def text(report: dict) -> str:
    days = (report["until"] - report["since"]) / 86400
    out = [f"{report['repo']} (loop {report['loop']}) · since {_day(report['since'])} "
           f"({days:.1f} days)", ""]
    if report["turns"] is None:
        out.append("Turns: no run ledger yet")
    elif not report["turns"]:
        out.append("Turns: none in this window")
    else:
        out += ["Turns (run ledger: 'ran' is a succeeded turn's own time, 'waited' is queued "
                "until it started)", *_table(TURN_HEAD, _turn_rows(report))]
    if report.get("usage"):
        out += ["", "Tokens per seat and model (counted by the inference proxy; cost where the "
                "provider reported it, and estimated from the loop's prices: uncached input, "
                "cached input and output; 'at most' or 'at least' where some turns did not "
                "report their cache; 'subscription' is a model with no per-token bill)",
                *_table(_usage_head(report), _usage_rows(report)), *usage_totals(report)]
    if report.get("cache_turns"):
        out += ["", "Prompt cache per turn, oldest first (compare the rounds of one PR)",
                *_table(CACHE_HEAD, _cache_turn_rows(report))]
    if report.get("request_cache"):
        out += ["", REQUEST_CACHE, *report["request_cache"]]
    for kind, title in (("prompt_rev", "prompt revision"), ("model", "model"),
                        ("thinking", "thinking")):
        groups = (report.get("revisions") or {}).get(kind)
        if groups:
            rows = [[key, str(g["turns"]),
                     ", ".join(f"{n} {v}" for v, n in sorted(g["verdicts"].items())) or "-",
                     str(g["rounds"]["max"]) if g["rounds"] else "-"]
                    for key, g in groups.items()]
            out += ["", f"By {title} (verdicts posted; rounds = most turns on one PR and seat)",
                    *_table([title, "turns", "verdicts", "rounds (max)"], rows)]
    if report.get("findings_missed") is not None:
        out += ["", f"Findings marked 'missed earlier' by reviewers in this window: {report['findings_missed']}"]
    if "github" in report:
        notes, tables = _github_parts(report["github"])
        out += ["", "GitHub", *notes]
        for title, head, rows in tables:
            out += ["", title, *_table(head, rows)]
    return "\n".join(out)


def as_json(report: dict) -> str:
    return json.dumps(report, indent=2, sort_keys=True)


_CSS = """
:root{--bg:#fbfaf7;--fg:#1f2328;--muted:#656d76;--line:#d8dee4;--card:#ffffff;--accent:#0969da}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#8d96a0;
--line:#30363d;--card:#161b22;--accent:#4493f8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1000px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:1.4rem;margin:0 0 4px}h2{font-size:1.05rem;margin:28px 0 8px}
.sub{color:var(--muted);margin:0 0 20px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.card b{display:block;font-size:1.5rem;color:var(--accent)}.card span{color:var(--muted)}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:6px 10px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line)}
th:first-child,td:first-child{text-align:left}th{color:var(--muted);font-weight:600}
tr:last-child td{border-bottom:0}footer{color:var(--muted);margin-top:28px;font-size:.85rem}
"""


def _html_table(head: list[str], rows: list[list[str]]) -> str:
    cells = lambda tag, row: "".join(f"<{tag}>{html.escape(str(c))}</{tag}>" for c in row)  # noqa: E731
    body = "".join(f"<tr>{cells('td', row)}</tr>" for row in rows)
    return f'<div class="scroll"><table><tr>{cells("th", head)}</tr>{body}</table></div>'


def as_html(report: dict) -> str:
    """One self-contained page (no scripts, fonts or remote assets): publish it anywhere."""
    esc = html.escape
    turns = report.get("turns") or {}
    cards = []
    for seat in ("reviewer", "issue_fixer", "fixer"):
        ran = (turns.get(seat) or {}).get("ran")
        if ran:
            cards.append((duration(ran["median"]), f"median {seat.replace('_', ' ')} turn"))
    gh_report = report.get("github")
    if gh_report:
        cards[:0] = [(str(gh_report["opened"]), "PRs opened"), (str(gh_report["merged"]), "merged")]
        merge = gh_report["open_to_merge"].get("all")
        if merge:
            cards.append((duration(merge["median"]), "median open → merge"))
    parts = [f"<h1>{esc(report['repo'])}</h1>",
             f"<p class=\"sub\">Diaktoros activity since {esc(_day(report['since']))} · "
             f"generated {esc(_day(report['until']))}</p>"]
    if cards:
        parts.append('<div class="cards">' + "".join(
            f'<div class="card"><b>{esc(value)}</b><span>{esc(label)}</span></div>'
            for value, label in cards) + "</div>")
    parts.append("<h2>Seat turns</h2>")
    if report.get("turns") is None:
        parts.append('<p class="sub">Turns: no run ledger yet.</p>')
    elif turns:
        parts.append(_html_table(TURN_HEAD, _turn_rows(report)))
    else:
        parts.append('<p class="sub">No turns in this window.</p>')
    if report.get("usage"):
        parts.append("<h2>Tokens per seat and model</h2>")
        parts.append(_html_table(_usage_head(report), _usage_rows(report)))
        parts += [f'<p class="sub">{esc(line)}</p>' for line in usage_totals(report)]
    if report.get("cache_turns"):
        parts.append("<h2>Prompt cache per turn</h2>")
        parts.append(_html_table(CACHE_HEAD, _cache_turn_rows(report)))
    if report.get("request_cache"):
        parts.append(f"<h2>{esc(REQUEST_CACHE)}</h2>")
        parts += [f'<p class="sub">{esc(line)}</p>' for line in report["request_cache"]]
    if gh_report:
        notes, tables = _github_parts(gh_report)
        parts.append("<h2>Pull requests and reviews</h2>")
        parts += [f'<p class="sub">{esc(note)}</p>' for note in notes]
        for title, head, rows in tables:
            parts += [f"<h2>{esc(title)}</h2>", _html_table(head, rows)]
    parts.append('<footer>Generated by <a href="https://github.com/coe0718/diaktoros">'
                 "Diaktoros</a> <code>stats</code>. Totals and timings only.</footer>")
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>Diaktoros stats</title><style>{_CSS}</style></head><body><main>"
            + "".join(parts) + "</main></body></html>\n")
