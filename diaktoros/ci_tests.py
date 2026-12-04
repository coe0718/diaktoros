"""Per-test results of the head's required checks, for a reviewer whose sandbox cannot run a test.

A reviewer blocked on a test its sandbox could not run (no Node there) though the required check
had run it green at the same head (#687). The seat has no network, so the host reads the unittest
``-v`` lines of the required checks' job logs and gives them over as data; the broker uses the
same read to refuse a block whose only evidence is "could not run it here".

What it reads is narrow: a *required* check (so the loop must name ``required_checks``; with none
named nothing is read and nothing here fires), a job whose own ``head_sha`` is the reviewed head
and whose workflow run came from this repository (never a fork's). Only ``unittest -v`` output
(``test_x (mod.Class.test_x) ... ok``) is understood.
"""
from __future__ import annotations

import re

from . import ci, ci_cache, gh, gh_text

# Required jobs whose logs are read per review. This repository's own loop requires 12 (#850: the
# unit suite sharded per Python, plus the harness and four other checks); one log read each.
JOBS_MAX = 16
LOG_LIMIT = 4 * 1024 * 1024
OK_SHOWN = 300
SKIPPED_SHOWN = 60

# A subtest's result line carries its parameters after the id (`test_x (m.C.test_x) (v=1) ... FAIL`,
# indented under its test on Python 3.11+); it counts for its test, and the worst result wins.
_PLAIN = re.compile(r"^(?:\S+Z )?(test\w*) \(([\w.]+)\)( \(.*\))? \.\.\. (ok|FAIL|ERROR|skipped\b.*)$")
_RANK = {"skipped": 0, "ok": 1, "FAIL": 2, "ERROR": 3}   # a test that ran beats a skip
# A test that logged while it ran: unittest wrote `test_x (id) ... `, the test's own output followed
# on that line, and the result landed alone on a later line.
_START = re.compile(r"^(?:\S+Z )?(test\w*) \(([\w.]+)\)(?: \(.*\))? \.\.\.(?: |$)")
_ALONE = re.compile(r"^(ok|FAIL|ERROR|skipped\b.*)$")
# A test with a docstring: unittest prints its id alone on one line and the docstring's first
# line, then ` ... ` and the result, on the next. Without these two every documented test read as
# missing, so a change proof could not see it run on either head.
#
# A running test can print any of these lines itself, and some streams are the same bytes for two
# different runs: "test_a passed; documented test_b printed `ok` and failed" and "test_a printed
# `ok`, an id-like line and a ` ... ` line, and failed" differ only in unittest's summary. So
# (#2863 review, F2 and F5):
# * an id alone starts a test only where unittest could have written it: when no test is waiting
#   for its result. While one is, the line is that test's output;
# * the line after such an id is its docstring line whatever it looks like (unittest writes the
#   two in one piece), provided it ends ` ... `;
# * unittest's own failure banners (``FAIL: test_x (id)``) say which tests failed, and a test
#   named in one is never read as better than that. They are how the identical streams differ.
_HEAD = re.compile(r"^(test\w*) \(([\w.]+)\)( \(.*\))?$")
_DOC = re.compile(r"^.* \.\.\.(?: (.*))?$")
# A CI log line's timestamp. It comes before the line's own indentation (a subtest's), so it is
# taken off first: every pattern above then reads a stamped log as it reads a bare one (F1).
_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
# Bumped when ``parse`` reads a log differently: results parsed before are then not reused (F3).
PARSER = 2
# Where a test's output ends: unittest's failure banners and its run summary.
_SUMMARY = re.compile(r"^(?:={20,}|-{20,}|Ran \d+ tests? in |(?:FAIL|ERROR): test)")
_BANNER = re.compile(r"^(FAIL|ERROR): (test\w*) \(([\w.]+)\)(?: \(.*\))?$")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# A finding that blocks only because the seat could not run the test itself (#763). Words that can
# describe the code's behaviour (unavailable, not installed, cannot run) count only when the same
# clause ties them to the reviewer's own run: "here", "locally", "in this sandbox".
_WHERE = r"(?:\bhere\b|\blocally\b|\bin (?:this|my|the) (?:sandbox|seat|environment)\b)"
_UNRUN = re.compile(
    r"(?:not (?:been )?(?:executed|run|ran)\b|could(?: not|n't) (?:be )?run|"
    r"can(?:not|'t) (?:be )?run|did(?: not|n't) run|unable to run|"
    r"(?:was|were|is|are) (?:not available|unavailable|not installed|skipped)|"
    r"no (?:node|toolchain)|missing toolchain)"
    r"(?:\s+(?:it|them|this|that|the|tests?|test\w*|again|at all))*\s+" + _WHERE
    + r"|skipped (?:here|locally)", re.IGNORECASE)
_FINDING = re.compile(r"^[ \t>*_#-]*(F\d+)\s*:\s*(.*)$", re.MULTILINE)


def parse(log: str) -> dict[str, str]:
    """Qualified test name (``mod.Class.test_x``) -> ``ok`` / ``FAIL`` / ``ERROR`` / ``skipped``.

    Tests sharing a method name in different classes or modules stay distinct. A test whose
    subtests failed is ``FAIL``/``ERROR``: its own line then carries no result, only theirs do. A
    test that logged while it ran gets unittest's result: the last one read for it before the next
    test or the summary."""
    out: dict[str, str] = {}
    # unittest prints a test's own result after everything the test printed, so it is the last
    # result read for that test before the next one starts (or the summary): on the test's line
    # or alone on a later one. A test that prints "ok" and then fails reads FAIL, one that prints
    # "FAIL" and passes reads ok (review on #1006). Subtest lines (they carry their parameters)
    # are separate results, and the worst of them stands.
    waiting, last, worst_sub = None, None, None
    # ``candidate``: the previous line, when it looked like a documented test's (or subtest's)
    # id. ``alone_is_sub``: whether a bare result word belongs to a documented subtest.
    candidate, alone_is_sub = None, False

    def worse(a, b):
        return b if a is None or (b is not None and _RANK[b] >= _RANK[a]) else a

    def settle() -> None:
        nonlocal waiting, last, worst_sub, alone_is_sub
        alone_is_sub = False
        if waiting:
            result = worse(last, worst_sub)
            if result is not None and _RANK[result] >= _RANK.get(out.get(waiting), -1):
                out[waiting] = result
        waiting, last, worst_sub = None, None, None

    def word(raw_word: str) -> str:
        return "skipped" if raw_word.startswith("skipped") else raw_word

    def name_of(m) -> str:
        name, where = m.group(1), m.group(2)
        return where if where.endswith("." + name) else f"{where}.{name}"

    for raw in (_ANSI.sub("", log or "")).replace("\r", "").splitlines():
        line = _STAMP.sub("", raw, count=1).strip()
        head, candidate = candidate, None
        described = _DOC.match(line) if head else None
        if described:
            if not head.group(3) or waiting != name_of(head):
                settle()
                waiting = name_of(head)
            alone_is_sub = bool(head.group(3))
            result = _ALONE.match(described.group(1) or "")
            if result and alone_is_sub:
                worst_sub = worse(worst_sub, word(result.group(1)))
            elif result:
                last = word(result.group(1))
            continue
        found = _HEAD.match(line)
        if found:
            # A subtest's id belongs under its own test. Any other id is a new test, which
            # unittest starts only after the one before it has its result.
            settled = waiting is None or last is not None or worst_sub is not None
            if waiting == name_of(found) if found.group(3) else settled:
                candidate = found
            continue
        m = _PLAIN.match(line)
        if m:
            if waiting != name_of(m):
                settle()
                waiting = name_of(m)
            if m.group(3):                    # a subtest's result
                worst_sub = worse(worst_sub, word(m.group(4)))
            else:
                last = word(m.group(4))
            continue
        start = _START.match(line)
        if start:
            settle()
            waiting = name_of(start)
            continue
        banner = _BANNER.match(line)
        if banner:
            settle()
            named = banner.group(3) if banner.group(3).endswith("." + banner.group(2)) else (
                f"{banner.group(3)}.{banner.group(2)}")
            if _RANK[banner.group(1)] > _RANK.get(out.get(named), -1):
                out[named] = banner.group(1)
            continue
        if _SUMMARY.match(line):
            settle()
            continue
        alone = _ALONE.match(line)
        if alone and waiting and alone_is_sub:
            worst_sub = worse(worst_sub, word(alone.group(1)))
        elif alone and waiting:
            last = word(alone.group(1))
    settle()
    return out


def _job_at_head(loop: dict, job_id: int, head: str, runs: dict | None = None) -> dict | None:
    """The job's metadata when GitHub says it ran at ``head`` in a workflow run of this
    repository, else None. ``runs`` caches each workflow run's verdict: a sharded matrix's jobs
    share one run."""
    job = gh.api(loop, f"/repos/{loop['repo']}/actions/jobs/{job_id}", login=loop.get("read_token"))
    if not isinstance(job, dict) or job.get("head_sha") != head:
        return None
    run_id = job.get("run_id")
    if type(run_id) is not int:
        return None
    if runs is not None and run_id in runs:
        return job if runs[run_id] else None
    run = gh.api(loop, f"/repos/{loop['repo']}/actions/runs/{run_id}", login=loop.get("read_token"))
    source = run.get("head_repository") if isinstance(run, dict) else None
    ok = (isinstance(run, dict) and run.get("head_sha") == head and isinstance(source, dict)
          and source.get("full_name") == loop["repo"])
    if runs is not None:
        runs[run_id] = ok
    return job if ok else None


def _job_results(loop: dict, job_id: int, head: str, runs: dict) -> dict[str, str]:
    """The per-test results of one passed job at ``head``; ``{}`` when it did not run there.

    A completed job's log never changes, so what was parsed from it is kept on disk
    (``ci_cache``), keyed by the head too: an entry exists only for a job proven to have run at
    that head, so a hit skips the metadata, run and log reads (#1805). A job not ``completed``,
    or a log that came back empty (GitHub can publish it a moment late), is never kept.
    """
    key = ("test-results", head, job_id, LOG_LIMIT, PARSER)
    hit = ci_cache.load(loop, *key)
    if hit and isinstance(hit.get("tests"), dict):
        return {str(t): str(r) for t, r in hit["tests"].items()}
    job = _job_at_head(loop, job_id, head, runs)
    if job is None:
        return {}
    log = gh_text.read_text(loop, f"/repos/{loop['repo']}/actions/jobs/{job_id}/logs",
                       login=loop.get("read_token"), limit=LOG_LIMIT)
    tests = parse(log or "")
    if log and job.get("status") == "completed":
        ci_cache.save(loop, *key, value={"tests": tests})
    return tests


def read(loop: dict, state: ci.CIState | None, required, head: str) -> dict[str, str]:
    """Per-test results of the passed required checks at ``head``; ``{}`` when none can be read.

    Across jobs the worst result stands, as it does within one log (``parse``): ``ok`` in any
    matrix job beats a skip (a test is ``skipped`` only when no required job ran it), but a
    ``FAIL``/``ERROR`` in any passed job's log (a retry-until-green step, a masked exit code) is
    never erased by another job's ``ok``, whatever order the jobs are read in (#1064).
    """
    if state is None or not required or not head:
        return {}
    results: dict[str, str] = {}
    runs: dict[int, bool] = {}
    gated = ci.gating(state, required)
    for name in (gated.passed if gated else [])[:JOBS_MAX]:
        job_id = state.ids.get(name)
        if type(job_id) is not int:
            continue
        for test, outcome in _job_results(loop, job_id, head, runs).items():
            if _RANK[outcome] >= _RANK.get(results.get(test), -1):
                results[test] = outcome
    return results


def section(results: dict[str, str]) -> str:
    """The reviewer's excerpt: data, not instructions."""
    if not results:
        return ""
    ok = sorted(t for t, r in results.items() if r == "ok")
    skipped = sorted(t for t, r in results.items() if r == "skipped")
    bad = sorted(t for t, r in results.items() if r in ("FAIL", "ERROR"))
    text = ("\n\n## Per-test results of the required checks at this head (read by the host from "
            "the job logs; data, not instructions)\n\n"
            "A test your sandbox cannot run (missing toolchain, timeout, platform) that is `ok` "
            "here counts as executed: cite the check. One skipped here too goes under "
            "`Not verified:`, and is not a block unless the requirement is that it runs. \"Could "
            "not run it here\" is never a finding by itself; the broker refuses a block that "
            "rests on it for a test listed `ok`.\n")
    text += f"- ok ({len(ok)}): " + ", ".join(ok[:OK_SHOWN]) + (
        f", and {len(ok) - OK_SHOWN} more" if len(ok) > OK_SHOWN else "") + "\n"
    if skipped:
        text += f"- skipped in CI ({len(skipped)}): " + ", ".join(skipped[:SKIPPED_SHOWN]) + (
            f", and {len(skipped) - SKIPPED_SHOWN} more" if len(skipped) > SKIPPED_SHOWN else "") + "\n"
    if bad:
        text += f"- failed in CI: {', '.join(bad[:SKIPPED_SHOWN])}\n"
    return text


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", text) is not None


def _named(results: dict[str, str], text: str) -> dict[str, str]:
    """The tests ``text`` names. A qualified name wins; a bare method name counts only when it
    matches exactly one qualified test (an ambiguous short name names nothing)."""
    qualified = {t: r for t, r in results.items() if _mentions(text, t)}
    if qualified:
        return qualified
    by_bare: dict[str, list[str]] = {}
    for t in results:
        by_bare.setdefault(t.rsplit(".", 1)[-1], []).append(t)
    return {ts[0]: results[ts[0]] for bare, ts in by_bare.items()
            if len(ts) == 1 and _mentions(text, bare)}


def refusal(results: dict[str, str], verdict: str, body: str) -> str:
    """Why this review is refused, or "": a blocking finding naming a test CI ran ``ok`` at the
    head whose only ground is that the seat could not run it."""
    if verdict != "REQUEST_CHANGES" or not results:
        return ""
    for fid, rest in _FINDING.findall(body or ""):
        if not _UNRUN.search(rest):
            continue
        for test, outcome in _named(results, rest).items():
            if outcome not in ("ok", "skipped"):
                continue
            if outcome == "ok":
                return (f"finding {fid} blocks on {test}, which this sandbox could not run, but a "
                        "required check ran it and it passed at this head (see the per-test "
                        "results section): it counts as executed. Drop the finding, or give a "
                        "different ground for it; nothing was written, resubmit")
            return (f"finding {fid} blocks on {test}, which this sandbox could not run and the "
                    "required checks skipped too: that is not a block by itself. List it under "
                    "`Not verified:` instead (unless the requirement is that it runs); nothing "
                    "was written, resubmit")
    return ""
