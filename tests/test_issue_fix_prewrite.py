"""An issue fix's push refused before it began (#1655): its cause is kept, it is announced
``failed`` rather than ``fixed``, and one refused on a read GitHub may answer later (a rate
limit, a 5xx) is withdrawn and retried, while any other refusal stays denied.

Driven through ``RunBroker._dispatch`` with the real ``safe_push.open_branch`` and the real
``issue_prs.authorize_issue_fix`` (its identity, issue and dependency reads), before the push and
again inside ``before_push``: only GitHub's answers, the Git push and the audit are stubbed.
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

from diaktoros import broker, gh, github_app, observer, run_supervisor, safe_push, trusted_turn  # noqa: E402
from diaktoros.broker import issue_prs  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from test_issue_fix import BASE, REPO, Base, issue  # noqa: E402

# GitHub's failed answers as ``gh.fetch`` words them.
RATE_LIMIT = 'HTTP 403 {"message":"API rate limit exceeded for user ID 3.","documentation_url":"x"}'
NOT_FOUND = 'HTTP 404 {"message":"Not Found","documentation_url":"x"}'
BAD_GATEWAY = 'HTTP 502 {"message":"Bad Gateway"}'
TOO_MANY = 'HTTP 429 {"message":"Too Many Requests"}'
BAD_CREDENTIALS = 'HTTP 401 {"message":"Bad credentials","documentation_url":"x"}'
INVALID = 'HTTP 422 {"message":"Validation Failed","documentation_url":"x"}'
NEW = "e" * 40


class Refused(Base):
    def setUp(self):
        super().setUp()
        self.sup, self.run_id = self.fix_row()
        # GitHub's failed answer to a read, by path ("" answers it); ``at_push`` replaces it
        # just before the push, for the re-authorization inside ``before_push`` (#1530's path).
        self.errors, self.at_push = {}, None
        self.issue = issue()
        self.prerequisite = issue(number=5, labels=())        # open: not done
        self.branch = (None, NOT_FOUND)                 # the fix branch is absent
        self.notices = []
        self.pushed = []
        ids = {"read": 1, "review": 2, "fix": 3}

        def api(loop, path, method="GET", body=None, login=None):
            gh._LAST.error = self.errors.get(path, "")
            if gh._LAST.error:
                return None
            if path == "/user":
                return {"login": login, "id": ids[login]}
            return self.prerequisite if path.endswith("/issues/5") else self.issue

        def cas(loop, repo, branch, base, files, message, login, identity, *, before_push, **kw):
            if self.at_push is not None:
                self.errors = self.at_push
            before_push(NEW)
            self.pushed.append(branch)
        for target, name, value in (
                (gh, "api", mock.Mock(side_effect=api)),
                (gh, "fetch", mock.Mock(side_effect=lambda *a, **k: self.branch)),
                (issue_prs, "open_issue_pr", mock.Mock(return_value=40)),
                (issue_prs, "request_issue_pr_review", mock.Mock()),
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

    def open_pr(self, refused=broker.BrokerDenied):
        data = b"fixed\n"
        manifest = {"base_head": BASE, "message": "Fix the typo",
                    "files": [{"path": "README.md", "content_b64": base64.b64encode(data).decode(),
                               "sha256": hashlib.sha256(data).hexdigest()}]}
        request = json.dumps({"operation": "open_pr", "manifest": manifest,
                              "title": "Fix the README typo", "body": "Fixed."}).encode()
        if refused is None:
            return self.server._dispatch(request)
        with self.assertRaises(refused) as denied:
            self.server._dispatch(request)
        return str(denied.exception)

    def write_records(self):
        with ledger.connect(self.db, row_factory=sqlite3.Row) as con:
            return run_supervisor.write_records(con, self.run_id)

    def mint_fails(self, error):
        """The fixer's App installation token cannot be minted: ``_mint``'s own words."""
        real = gh.token

        def token(loop, login=None):
            if login == "fix":
                raise github_app.AppError(f"App fix could not mint a token for {REPO} ({error})")
            return real(loop, login)
        patch = mock.patch.object(gh, "token", side_effect=token)
        patch.start()
        self.addCleanup(patch.stop)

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


ISSUE = f"/repos/{REPO}/issues/12"


class Transient(Refused):
    def test_failed_git_fetch_withdraws_issue_fix_for_retry(self):
        def failed_fetch(*args, **kwargs):
            git = safe_push._Isolated(self.root, {}, "file")
            git.run("--git-dir", "/nonexistent/objects.git", "fetch", "/nonexistent/remote")

        safe_push._git_cas.side_effect = failed_fetch
        self.open_pr()
        self.assert_retried("isolated Git transport rejected operation")

    def test_a_rate_limited_identity_read_keeps_its_cause_and_is_retried(self):
        self.errors = {"/user": RATE_LIMIT}
        said = self.open_pr()
        self.assertIn("token principal cannot be verified (HTTP 403: API rate limit exceeded", said)
        self.assert_retried("token principal cannot be verified (HTTP 403: API rate limit")

    def test_a_rate_limited_reauthorization_before_the_push_is_not_called_unconfirmed(self):
        # #1530's own path: the read failed inside before_push, so nothing was pushed.
        for path, cause in (("/user", "token principal cannot be verified (HTTP 403: API rate"),
                            (ISSUE, "issue unreadable (GitHub read failed: HTTP 403: API rate")):
            with self.subTest(path):
                self.setUp()
                self.at_push = {path: RATE_LIMIT}
                said = self.open_pr()
                self.assertNotIn("not confirmed", said)
                self.assert_retried(cause)

    def test_a_prerequisite_that_could_not_be_read_is_retried(self):
        state_mod.state_for(self.loop).issue_dep_add(12, 5, {"by": "operator"})
        self.errors = {f"/repos/{REPO}/issues/5": BAD_GATEWAY}
        self.open_pr()
        self.assert_retried("issue #12 waiting for #5 (#5 could not be read (HTTP 502: Bad Gateway))")

    def test_no_answer_a_5xx_or_a_429_is_retried(self):
        for error in (TOO_MANY, BAD_GATEWAY, "timed out"):
            with self.subTest(error=error):
                self.setUp()
                self.errors = {"/user": error}
                self.open_pr()
                self.assert_retried("token principal cannot be verified")

    def test_an_app_token_github_could_not_mint_for_now_is_retried_with_its_answer(self):
        self.mint_fails(RATE_LIMIT)
        self.open_pr()
        self.assert_retried("could not mint a token for fix (HTTP 403: API rate limit exceeded")

    def test_a_server_error_reading_the_branch_is_retried(self):
        self.branch = (None, BAD_GATEWAY)
        self.open_pr()
        self.assert_retried("could not check whether the fix branch exists (HTTP 502: Bad Gateway)")

    def test_a_retried_run_records_its_next_attempt(self):
        self.errors = {"/user": RATE_LIMIT}
        self.open_pr()
        self.sup.record_issue_fix(self.run_id, REPO, 12, BASE, "pr", "diaktoros/issue-12")
        self.assertEqual(self.sup.issue_fix_result(self.run_id)["state"], "recorded")


class Deterministic(Refused):
    def test_an_existing_branch_is_denied_announced_failed_and_not_retried(self):
        self.branch = ({"ref": "refs/heads/diaktoros/issue-12", "object": {"sha": "a" * 40}}, "")
        self.open_pr()
        self.assert_denied("diaktoros/issue-12 already exists")

    def test_a_read_github_answered_with_a_404_is_not_retried(self):
        for when, path, cause in (
                ("before", "/user", "token principal cannot be verified (HTTP 404: Not Found)"),
                ("at push", "/user", "token principal cannot be verified (HTTP 404: Not Found)"),
                ("at push", ISSUE, "issue unreadable (GitHub read failed: HTTP 404: Not Found)")):
            with self.subTest(when=when, path=path):
                self.setUp()
                if when == "before":
                    self.errors = {path: NOT_FOUND}
                else:
                    self.at_push = {path: NOT_FOUND}
                self.open_pr()
                self.assert_denied(cause)

    def test_a_rejected_credential_or_a_refused_request_is_not_retried(self):
        for error, cause in ((BAD_CREDENTIALS, "HTTP 401: Bad credentials"),
                             (INVALID, "HTTP 422: Validation Failed"),
                             ('HTTP 403 {"message":"Forbidden"}', "HTTP 403: Forbidden")):
            with self.subTest(cause):
                self.setUp()
                self.errors = {"/user": error}
                self.open_pr()
                self.assert_denied(f"token principal cannot be verified ({cause})")

    def test_an_app_token_github_refused_to_mint_is_denied_with_its_answer(self):
        self.mint_fails(NOT_FOUND)
        self.open_pr()
        self.assert_denied("could not mint a token for fix (HTTP 404: Not Found)")

    def test_a_prerequisite_github_answered_with_a_404_is_denied(self):
        state_mod.state_for(self.loop).issue_dep_add(12, 5, {"by": "operator"})
        self.errors = {f"/repos/{REPO}/issues/5": NOT_FOUND}
        self.open_pr()
        self.assert_denied("waiting for #5 (#5 could not be read (HTTP 404: Not Found))")

    def test_an_unmet_prerequisite_is_denied(self):
        state_mod.state_for(self.loop).issue_dep_add(12, 5, {"by": "operator"})
        self.open_pr()
        self.assert_denied("issue #12 waiting for #5 (#5 is still open)")

    def test_a_policy_denial_keeps_its_own_text(self):
        def unlabel(*a, before_push, **k):
            self.issue = issue(labels=())
            before_push(NEW)
        safe_push._git_cas.side_effect = unlabel
        self.open_pr()
        self.assert_denied("no longer eligible: the 'agent-fix' label")


class FirstRead(Refused):
    """The plan-first check's own read of the issue, before anything is recorded (#1655)."""

    def test_a_rate_limited_read_retries_the_turn_and_leaves_its_write_unspent(self):
        self.errors = {ISSUE: RATE_LIMIT}
        said = self.open_pr(broker_ipc.ProtocolError)
        self.assertIn("your one write is unspent", said)
        self.assertFalse(self.server._used)
        self.assertIsNone(self.sup.issue_fix_result(self.run_id))
        with self.assertRaises(run_supervisor.RetryableError) as raised:      # a clean exit too
            trusted_turn._require_published(SimpleNamespace(returncode=0), self.server)
        self.assertIn("issue unreadable (GitHub read failed: HTTP 403: API rate limit",
                      str(raised.exception))

    def test_a_404_still_fails_the_turn_and_names_it_however_the_agent_exited(self):
        # Not retried: a non-zero exit, otherwise retried as the model failing, would only meet
        # the same 404 again.
        self.errors = {ISSUE: NOT_FOUND}
        self.open_pr(broker_ipc.ProtocolError)
        self.assertEqual(self.server.retry_reason, "")
        for rc, said in ((0, "agent exited without"), (1, "agent exited with status 1 without")):
            with self.subTest(rc=rc), self.assertRaises(trusted_turn.TurnDenied) as denied:
                trusted_turn._require_published(SimpleNamespace(returncode=rc), self.server)
            self.assertIn(said, str(denied.exception))
            self.assertIn("issue unreadable (GitHub read failed: HTTP 404: Not Found)",
                          str(denied.exception))
            self.assertFalse(run_supervisor.retryable(denied.exception))

    def test_a_later_request_refused_for_good_is_not_retried_on_the_earlier_cause(self):
        # The latest refusal decides: a rate limit, then a 404, fails the turn on the 404.
        self.errors = {ISSUE: RATE_LIMIT}
        self.open_pr(broker_ipc.ProtocolError)
        self.errors = {ISSUE: NOT_FOUND}
        self.assertIn("HTTP 404: Not Found", self.open_pr(broker_ipc.ProtocolError))
        self.assertEqual(self.server.retry_reason, "")
        with self.assertRaises(trusted_turn.TurnDenied) as denied:
            trusted_turn._require_published(SimpleNamespace(returncode=0), self.server)
        self.assertIn("HTTP 404: Not Found", str(denied.exception))
        self.assertNotIn("rate limit", str(denied.exception))

    def test_a_later_request_that_gets_past_it_is_not_retried(self):
        self.errors = {ISSUE: RATE_LIMIT}
        self.open_pr(broker_ipc.ProtocolError)
        self.errors = {}
        self.assertEqual(self.open_pr(None), {"accepted": True})
        self.assertEqual((self.server.retry_reason, self.server.refusal), ("", ""))
        trusted_turn._require_published(SimpleNamespace(returncode=0), self.server)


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
        server = SimpleNamespace(completed=False, requests=1, retry_reason="", refusal="")
        with self.assertRaises(trusted_turn.TurnDenied):
            trusted_turn._require_published(SimpleNamespace(returncode=0), server)
        # With no refusal on record, a non-zero exit is returned as before (retried as the
        # model failing).
        self.assertIsNone(trusted_turn._require_published(SimpleNamespace(returncode=1), server))


if __name__ == "__main__":
    unittest.main()
