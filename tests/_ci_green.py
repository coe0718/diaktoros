"""Green CI for tests whose GitHub fake predates the CI gate (``diaktoros.ci``).

The broker refuses an APPROVE while CI cannot be read, so a ``gh.api`` fake that knows nothing of
check runs makes every approval fail closed. ``green(fake)`` answers the two CI reads with "no
checks reported" and GitHub's closing-issue query (#2310) with "none", and hands every other
call to ``fake`` unchanged. ``tests/test_ci_gate.py`` covers the CI reads and refusals themselves.
"""
import re

_STATUS = re.compile(r"/commits/[^/]+/status(\?.*)?$")
_CLOSING = "closingIssuesReferences"


def green(fake):
    def api(loop, path, *args, **kwargs):
        method = kwargs.get("method", args[0] if args else "GET")
        if method == "GET" and "/check-runs" in path:
            return {"total_count": 0, "check_runs": []}
        if method == "GET" and _STATUS.search(path):
            return {"state": "pending", "statuses": []}
        if path == "/graphql" and _CLOSING in str((kwargs.get("body") or {}).get("query")):
            # #2310: GitHub's closing-issue list, a reader query sent as a POST: none here,
            # so a fake that counts every POST as a write still sees only the writes.
            return {"data": {"repository": {"pullRequest": {
                "closingIssuesReferences": {"nodes": []}}}}}
        return fake(loop, path, *args, **kwargs)
    return api
