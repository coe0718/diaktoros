#!/usr/bin/env python3
"""Refresh docs/site/data.json from the GitHub API.

The launch page shows this snapshot, dated, and makes no GitHub request of
its own (#3040): the visitor's browser reads data.json and nothing else, so
every count, derived value and date it shows is computed here, at build time.

The Pages deploy workflow (.github/workflows/deploy-site.yml) runs this
before publishing, on every push to main and every published release, so
the launch page's statistics (release, stars, PR/issue counts, commit
activity, last push) are read from the repository at build time instead of
typed by hand. The refreshed file goes into the deployed artifact only;
nothing is committed. Safe to run locally; on API failure the previous
snapshot is kept: the newer of the checked-in file and, given
``--previous``, the data.json the site last published.
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

OWNER = "coe0718"
REPO = "diaktoros"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data.json")
API = "https://api.github.com"
# stats/commit_activity answers an empty body (HTTP 202) while GitHub
# computes it. Ask again a few times before retaining the previous count,
# because retaining it also holds back the snapshot date (#1773).
ACTIVITY_ATTEMPTS = 4
ACTIVITY_WAIT = 5  # seconds between attempts


def api(path):
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "diaktoros-site-data"}
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(API + path, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _util():
    """The plugin's helpers (standard library only), from the checkout this runs in."""
    root = os.path.dirname(os.path.dirname(HERE))
    if root not in sys.path:
        sys.path.insert(0, root)
    from diaktoros import util
    return util


def _push_day(iso):
    """The UTC day (YYYY-MM-DD) of an ISO-8601 stamp, or None when it can't be read.

    The page shows an absolute day, never a relative time: a stored "just
    now" would stay on screen for as long as the snapshot is served (#3040).
    """
    when = _util().iso_epoch(iso)
    return None if when is None else time.strftime("%Y-%m-%d", time.gmtime(when))


def derive(data):
    """The values the page shows that are computed from others, in place: run on every
    snapshot written, the kept one too, so one with a relative ``last_activity`` is never served."""
    merged, loop = data.get("prs_merged"), data.get("loop_prs_merged")
    if isinstance(merged, int) and isinstance(loop, int) and merged:
        data["loop_share"] = "%d%%" % round(100 * loop / merged)
    if isinstance(data.get("open_issues_count"), int) and isinstance(data.get("prs_open"), int):
        data["issues_open"] = data["open_issues_count"] - data["prs_open"]
    day = _push_day(data.get("pushed_at"))
    if day:
        data["last_activity"] = day
    else:
        data.pop("last_activity", None)


def commit_activity():
    """Weekly commit activity, asking again while GitHub still computes it.

    Returns the list of weeks, or an empty list when every attempt came
    back empty (the caller then keeps the previous count and date). An
    error on the last attempt propagates to the caller.
    """
    path = "/repos/%s/%s/stats/commit_activity" % (OWNER, REPO)
    for attempt in range(ACTIVITY_ATTEMPTS):
        if attempt:
            time.sleep(ACTIVITY_WAIT)
        try:
            weeks = api(path)
        except Exception:
            if attempt == ACTIVITY_ATTEMPTS - 1:
                raise
            continue
        if weeks:
            return weeks
    return []


def _load(path):
    """A snapshot as a dict, or None when it is missing or not a JSON object."""
    try:
        with open(path) as f:
            snap = json.load(f)
    except (OSError, ValueError):
        return None
    return snap if isinstance(snap, dict) else None


def _stamp(snap, key):
    return _util().iso_epoch(snap.get(key))


def _newer(snap, than):
    """Whether ``snap`` is shown fresher than ``than``.

    Freshness is ``refreshed_at``, stamped by every successful refresh, not
    ``pushed_at``: stars, counts and releases change without a push (Vex,
    PR #2570 r2). A stamped snapshot beats an unstamped or earlier one; only
    two snapshots written before the stamp existed compare a strictly later
    ``pushed_at``.
    """
    mine, theirs = _stamp(than, "refreshed_at"), _stamp(snap, "refreshed_at")
    if theirs is not None:
        return mine is None or theirs >= mine
    if mine is not None:
        return False
    pushed, was = _stamp(snap, "pushed_at"), _stamp(than, "pushed_at")
    return pushed is not None and (was is None or pushed > was)


def base_snapshot(previous=()):
    """The snapshot a refresh starts from, and keeps when the API fails.

    The deploy refreshes into the artifact only, so the checked-in file can
    be older than what the site last published. Each ``previous`` file (the
    published data.json, and the build cache's copy of the last snapshot)
    beats it when shown fresher, so an outage keeps the newest figures
    rather than rolling them back, even when the published file cannot be
    fetched either (Vex, PR #2570 r1, r3).
    """
    best = _load(OUT) or {}
    for path in previous:
        snap = _load(path)
        if snap and _newer(snap, best):
            best = snap
    return best


def refresh(data):
    """Refresh ``data`` in place from the API; any failed read raises."""
    repo = api("/repos/%s/%s" % (OWNER, REPO))
    data["stars"] = repo["stargazers_count"]
    data["forks"] = repo["forks_count"]
    data["open_issues_count"] = repo["open_issues_count"]
    data["pushed_at"] = repo["pushed_at"]

    rel = api("/repos/%s/%s/releases/latest" % (OWNER, REPO))
    data["version"] = rel["tag_name"]
    data["version_url"] = rel["html_url"]
    data["released"] = rel["published_at"][:10]

    def count(query):
        return api("/search/issues?q=%s&per_page=1" % query)["total_count"]

    data["prs_merged"] = count("repo:%s/%s+type:pr+is:merged" % (OWNER, REPO))
    data["loop_prs_merged"] = count(
        "repo:%s/%s+type:pr+is:merged+author:drey-coe1" % (OWNER, REPO))
    data["issues_closed"] = count("repo:%s/%s+type:issue+is:closed" % (OWNER, REPO))
    data["prs_open"] = count("repo:%s/%s+type:pr+is:open" % (OWNER, REPO))

    try:
        weeks = commit_activity()
        # Still empty after every retry: a zero there would
        # overwrite a real snapshot with nothing.
        activity_ok = False
        if weeks:
            data["commits_year"] = sum(w["total"] for w in weeks)
            activity_ok = True
    except Exception:
        activity_ok = False
        pass  # endpoint computes async; keep the previous value

    # The stamp dates the whole snapshot: only advance it when the
    # commit count was actually refreshed, or a retained count would
    # wear a newer date than its own (Vex, PR #1750 rounds 2-3). A
    # retained count with no earlier date stays undated: stamping
    # it today would claim an age nobody knows. commit_activity()
    # asks the still-computing endpoint again first, so the date is
    # held back only when every attempt this run came back empty,
    # the last attempt raised (an empty HTTP 202 body fails to parse
    # as JSON in api(), so it raises rather than reading empty), or
    # the weeks it returned could not be summed (#1773, #2438).
    if activity_ok:
        data["generated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # When this snapshot was taken, whatever moved: what base_snapshot()
    # compares (Vex, PR #2570 r2). ``generated`` dates the commit count.
    data["refreshed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data.pop("error", None)


def _write(data):
    """Whole or not at all, through the repo's one publishing helper (#2159)."""
    _util().atomic_write(OUT, json.dumps(data, indent=2) + "\n", mode=0o644)


def main(argv=None):
    """``build-data.py [--previous SNAPSHOT_JSON]...``"""
    argv = list(argv or [])
    previous = argv[1::2]
    if argv[::2] != ["--previous"] * len(previous):
        print("usage: build-data.py [--previous SNAPSHOT_JSON]...", file=sys.stderr)
        return 2
    prev = base_snapshot(previous)
    derive(prev)
    # Written first, so a step killed mid-refresh (the deploy bounds it)
    # still publishes the newest snapshot rather than the checked-in one.
    _write(prev)
    # All or nothing: the refresh works on a copy, so a read that fails
    # half-way never leaves new figures beside old ones (Vex, PR #2570 r1).
    staged = dict(prev)
    try:
        refresh(staged)
        data = staged
    except Exception as exc:  # keep the previous snapshot on failure
        data = dict(prev)
        data["error"] = "%s: %s" % (type(exc).__name__, exc)
        print("warning: %s; kept previous data.json" % data["error"], file=sys.stderr)

    derive(data)
    # Curated, not API-derived.
    data["demo_pr"] = {
        "number": 530,
        "url": "https://github.com/%s/%s/pull/530" % (OWNER, REPO),
        "title": "Add fix_ci to every settings path",
    }
    _write(data)
    print(json.dumps(data, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
