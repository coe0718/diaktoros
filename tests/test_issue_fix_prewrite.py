"""An issue fix's push refused before it began (#1655): its cause is kept, it is announced
``failed`` rather than ``fixed``, and one refused on a read GitHub may answer later (a rate
limit, a 5xx) is withdrawn and retried, while any other refusal stays denied.

Driven through ``RunBroker._dispatch`` with the real ``safe_push.open_branch``: only GitHub's
answers, the Git push and the audit are stubbed.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import base64
import hashlib
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from diaktoros import broker, gh, observer, run_supervisor, safe_push, trusted_turn  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from test_issue_fix import BASE, REPO, Base, issue  # noqa: E402

RATE_LIMIT = "HTTP 403: API rate limit exceeded for user ID 3."
NEW = "e" * 40


class Refused(Base):
    def setUp(self):
        super().setUp()
        self.sup, self.run_id = self.fix_row()
        self.user_error = ""            # what GitHub answers GET /user with, when not ""
        self.branch = (None, "HTTP 404 Not Found")      # the fix branch is absent
        self.reauthorized = "fix"       # or the exception before_push's re-authorization raises
        self.notices = []
        self.pushed = []

        def api(loop, path, method="GET", body=None, login=None):
            if path == "/user" and self.user_error:
                gh._LAST.error = self.user_error
                return None
            gh._LAST.error = ""
            if path == "/user":
                return {"login": "fix", "id": 3}
            return issue()

        def authorize(loop, **kw):
            self.authorized = getattr(self, "authorized", 0) + 1
            if self.authorized > 1 and isinstance(self.reauthorized, Exception):
                raise self.reauthorized
            return "fix"

        def cas(loop, repo, branch, base, files, message, login, identity, *, before_push, **kw):
            before_push(NEW)
            self.pushed.append(branch)
        for target, name, value in (
                (gh, "api", mock.Mock(side_effect=api)),
                (gh, "fetch", mock.Mock(side_effect=lambda *a, **k: self.branch)),
                (broker, "authorize_issue_fix", mock.Mock(side_effect=authorize)),
                (broker, "open_issue_pr", mock.Mock(return_value=40)),
                (broker, "request_issue_pr_review", mock.Mock()),
                (safe_push, "_git_cas", mock.Mock(side_effect=cas)),
                (safe_push, "_audit", mock.Mock()),
                (safe_push, "_confirm_ref", mock.Mock(return_value=NEW)),
                (observer, "notify", mock.Mock(
                    side_effect=lambda *a, **k: self.notices.append((a[2], k["outcome"]))))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        mock.patch("diaktoros.config.by_repo", side_effect=lambda r: self.loop).start()
        self.addCleanup(mock.patch.stopall)
        scope = broker_ipc.RunScope(REPO, 12, BASE, "issue_fixer", "diaktoros/issue-12",
                                    self.run_id, str(self.db))
        self.server = broker_ipc.RunBroker(self.loop, scope, self.root)

    def open_pr(self):
        data = b"fixed\n"
        manifest = {"base_head": BASE, "message": "Fix the typo",
                    "files": [{"path": "README.md", "content_b64": base64.b64encode(data).decode(),
                               "sha256": hashlib.sha256(data).hexdigest()}]}
        with self.assertRaises(broker.BrokerDenied) as denied:
            self.server._dispatch(json.dumps({"operation": "open_pr", "manifest": manifest,
                                              "title": "Fix the README typo",
                                              "body": "Fixed."}).encode())
        return str(denied.exception)

    def write_records(self):
        with ledger.connect(self.db, row_factory=sqlite3.Row) as con:
            return run_supervisor.write_records(con, self.run_id)

    def assert_retried(self, cause):
        """Withdrawn: no record, nothing announced by the broker, and the turn fails retryable
        with the cause."""
        self.assertIsNone(self.sup.issue_fix_result(self.run_id))
        self.assertIsNone(self.write_records())
        self.assertFalse(self.server.completed)
        self.assertIn(cause, self.server.retry_reason)
        self.assertEqual(self.notices, [])
        self.assertEqual(self.pushed, [])

    def assert_denied(self, cause):
        """Denied for good: recorded with its cause, announced ``failed``, never retried."""
        fix = self.sup.issue_fix_result(self.run_id)
        self.assertEqual(fix["state"], "denied")
        self.assertIn(cause, fix["error"])
        self.assertEqual(self.write_records(), "issue fix recorded")
        self.assertEqual(self.server.retry_reason, "")
        (event, outcome), = self.notices
        self.assertEqual(event, "failed")
        self.assertIn(cause, outcome)
        self.assertEqual(self.pushed, [])


class Transient(Refused):
    def test_a_rate_limited_identity_read_keeps_its_cause_and_is_retried(self):
        self.user_error = RATE_LIMIT
        said = self.open_pr()
        self.assertIn("HTTP 403: API rate limit exceeded", said)
        self.assert_retried("HTTP 403: API rate limit exceeded")

    def test_a_failed_reauthorization_before_the_push_is_not_called_unconfirmed(self):
        # #1530's own path: the read failed inside before_push, so nothing was pushed.
        self.reauthorized = broker.BrokerUnchecked(
            "token principal cannot be verified (" + RATE_LIMIT + ")")
        safe_push._git_cas.side_effect = lambda *a, before_push, **k: before_push(NEW)
        said = self.open_pr()
        self.assertNotIn("not confirmed", said)
        self.assert_retried("token principal cannot be verified (HTTP 403: API rate limit")

    def test_a_server_error_reading_the_branch_is_retried(self):
        self.branch = (None, "HTTP 502: Bad Gateway")
        self.open_pr()
        self.assert_retried("could not check whether the fix branch exists (HTTP 502")

    def test_a_retried_run_records_its_next_attempt(self):
        self.user_error = RATE_LIMIT
        self.open_pr()
        self.sup.record_issue_fix(self.run_id, REPO, 12, BASE, "pr", "diaktoros/issue-12")
        self.assertEqual(self.sup.issue_fix_result(self.run_id)["state"], "recorded")


class Deterministic(Refused):
    def test_an_existing_branch_is_denied_announced_failed_and_not_retried(self):
        self.branch = ({"ref": "refs/heads/diaktoros/issue-12", "object": {"sha": "a" * 40}}, "")
        self.open_pr()
        self.assert_denied("diaktoros/issue-12 already exists")

    def test_an_identity_read_github_answered_with_a_404_is_not_retried(self):
        self.user_error = "HTTP 404: Not Found"
        self.open_pr()
        self.assert_denied("GitHub read request failed (HTTP 404: Not Found)")

    def test_a_policy_denial_keeps_its_own_text(self):
        self.reauthorized = broker.BrokerDenied("no longer eligible: the 'agent-fix' label")
        safe_push._git_cas.side_effect = lambda *a, before_push, **k: before_push(NEW)
        self.open_pr()
        self.assert_denied("no longer eligible: the 'agent-fix' label")


class Withdraw(Refused):
    def test_only_a_record_still_waiting_for_its_push_is_withdrawn(self):
        self.sup.record_issue_fix(self.run_id, REPO, 12, BASE, "pr", "diaktoros/issue-12")
        self.sup.issue_fix_status(self.run_id, "pushed", new_head=NEW)
        with self.assertRaises(ValueError):
            self.sup.withdraw_issue_fix(self.run_id)
        self.assertEqual(self.sup.issue_fix_result(self.run_id)["state"], "pushed")


class Turn(unittest.TestCase):
    def test_a_withdrawn_write_fails_the_turn_retryable_however_the_agent_exited(self):
        for rc in (0, 1):
            with self.subTest(rc=rc):
                server = SimpleNamespace(completed=False, requests=1,
                                         retry_reason="issue fix not pushed: HTTP 403")
                with self.assertRaises(run_supervisor.RetryableError) as raised:
                    trusted_turn._require_published(SimpleNamespace(returncode=rc), server)
                self.assertTrue(run_supervisor.retryable(raised.exception))
                self.assertIn("HTTP 403", str(raised.exception))

    def test_a_denied_write_still_fails_the_turn_as_before(self):
        server = SimpleNamespace(completed=False, requests=1, retry_reason="")
        with self.assertRaises(trusted_turn.TurnDenied):
            trusted_turn._require_published(SimpleNamespace(returncode=0), server)


if __name__ == "__main__":
    unittest.main()
