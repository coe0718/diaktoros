"""Green CI for tests whose GitHub fake predates the CI gate (``diaktoros.ci``).

The broker refuses an APPROVE while CI cannot be read, so a ``gh.api`` fake that knows nothing of
check runs makes every approval fail closed. ``green(fake)`` answers the two CI reads with "no
checks reported" and GitHub's closing-issue query (#2310) with "none", and hands every other
call to ``fake`` unchanged. ``tests/test_ci_gate.py`` covers the CI reads and refusals themselves.
"""
import re

_STATUS = re.compile(r"/commits/[^/]+/status(\?.*)?$")
_CLOSING = "closingIssuesReferences"


def closing_query(path, body) -> bool:
    """True for GitHub's closing-issue query (#2310): a reader query sent as a POST, so a fake
    that counts every POST as a write must answer it first."""
    return path == "/graphql" and _CLOSING in str((body or {}).get("query"))


def no_closing_issues() -> dict:
    """The closing-issue query's answer when the PR closes no issue."""
    return {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}


def green(fake):
    def api(loop, path, *args, **kwargs):
        method = kwargs.get("method", args[0] if args else "GET")
        if method == "GET" and "/check-runs" in path:
            return {"total_count": 0, "check_runs": []}
        if method == "GET" and _STATUS.search(path):
            return {"state": "pending", "statuses": []}
        if closing_query(path, kwargs.get("body")):
            # None here, so a fake that counts every POST as a write still sees only the writes.
            return no_closing_issues()
        return fake(loop, path, *args, **kwargs)
    return api
