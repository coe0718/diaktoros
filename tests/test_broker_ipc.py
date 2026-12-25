"""Scoped broker IPC: real UDS, strict frames, mocked GitHub REST and optional bwrap."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import _ci_green  # noqa: E402  CI reads as green unless a test says otherwise
import _pr_files  # noqa: E402  a PR file list outside the Interactions paths (#538)
import errno
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import gh  # noqa: E402
from diaktoros import issue_facts  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from scripts import broker_client  # noqa: E402

HEAD = "a" * 40
REPO = "acme/widgets"
ORIGINAL_CLOSING = issue_facts.closing_numbers     # setUp stubs it; #2310 runs the real one


class BrokerIPCBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o700)
        tokens = {}
        for login in ("read", "review", "fix"):
            path = self.root / (login + ".pat")
            path.write_text("DUMMY_SECRET_" + login)
            tokens[login] = str(path)
        self.loop = {"repo": REPO, "base": "main", "state_dir": str(self.root),
                     "fixers": ["fix"], "reviewers": ["review"],
                     "tokens": tokens, "read_token": "read", "reviewer_seat": "review",
                     "seats": {"reviewer": {"login": "review"}, "fixer": {"login": "fix"}}}
        self.pr = {"number": 7, "state": "open", "draft": False, "user": {"login": "fix"}, "head": {"sha": HEAD, "ref": "fix-7",
                    "repo": {"full_name": REPO}}, "base": {"ref": "main", "repo": {"full_name": REPO}}}
        self.calls = []
        def api(loop, path, method="GET", body=None, login=None):
            self.calls.append((path, method, body, login))
            if path == "/user":
                return {"login": login, "id": {"read": 1, "review": 2, "fix": 3}[login]}
            return self.pr if method == "GET" else {"id": 9}
        patch = mock.patch.object(gh, "api", side_effect=_ci_green.green(api))
        patch.start()
        self.addCleanup(patch.stop)
        _pr_files.listed(self)          # #538: a file list outside the Interactions paths
        self.reviews = [{'id': 41, 'state': 'CHANGES_REQUESTED', 'commit_id': HEAD,
                         'submitted_at': '2026-01-01T00:00:00Z',
                         'user': {'login': 'review'}}]
        # A PR that closes no issue (#511): the Requirements check reads nothing here.
        issue_patch = mock.patch("diaktoros.issue_facts.closing_numbers", return_value=[])
        issue_patch.start()
        self.addCleanup(issue_patch.stop)
        review_patch = mock.patch.object(gh, 'reviews', side_effect=lambda *args: self.reviews)
        review_patch.start()
        self.addCleanup(review_patch.stop)

    def start(self, role="reviewer", head=HEAD, branch="fix-7", repo=REPO, number=7):
        scope = broker_ipc.RunScope(repo, number, head, role, branch)
        server = broker_ipc.RunBroker(self.loop, scope, self.root)
        server.__enter__()
        thread = broker_ipc.serve_in_thread(server)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.close)
        return server

    def send(self, server, request):
        raw = request if isinstance(request, bytes) else json.dumps(request).encode() + b"\n"
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(6)
            client.connect(str(server.socket_path))
            client.sendall(raw)
            try:
                client.shutdown(socket.SHUT_WR)
            except OSError as exc:
                if exc.errno != errno.ENOTCONN:
                    raise
            return json.loads(client.recv(16384))

    def review(self):
        return {"operation": "review", "verdict": "APPROVE", "body": "verified\nNot verified: nothing"}


class BrokerIPCTests(BrokerIPCBase):
    def test_success_rechecks_live_head_and_audits_without_secrets(self):
        server = self.start()
        with mock.patch.object(broker_client, "SOCKET", str(server.socket_path)):
            self.assertEqual(broker_client.request("review", "APPROVE", "verified\nNot verified: nothing"),
                             {"ok": True, "result": {"accepted": True}})
        self.assertEqual([c[1] for c in self.calls if c[0] != "/user"], ["GET", "POST"])
        self.assertEqual(self.calls[3][-1], "read")
        # The seat's body, signed by the host as the loop's own write (#197).
        signed = ("verified\nNot verified: nothing\n\n---\n<sub>🤖 Automated by [Diaktoros]"
                  "(https://github.com/coe0718/diaktoros) · reviewer seat · head "
                  f"`{HEAD[:7]}`</sub>")
        self.assertEqual(self.calls[4], (f"/repos/{REPO}/pulls/7/reviews", "POST",
                         {"commit_id": HEAD, "event": "APPROVE", "body": signed}, "review"))
        self.assertEqual(self.send(server, self.review())["error"], "run capability already used")
        self.assertEqual(len(self.calls), 5)
        audit = (self.root / "broker-audit.jsonl").read_text()
        self.assertEqual(json.loads(audit)["head"], HEAD)
        self.assertNotIn("DUMMY_SECRET", audit)
        self.assertNotIn("DUMMY_SECRET", str(self.send(server, self.review())))

    def test_a_review_refreshes_the_merge_check_and_a_refused_one_does_not(self):
        # #1163 M2b: the verdict is in, so the check follows it now, not at the next sweep.
        from diaktoros import merge_check
        server = self.start()
        with mock.patch.object(merge_check, "refresh_quietly") as refresh:
            self.assertFalse(self.send(server, {**self.review(), "verdict": "MAYBE"})["ok"])
            refresh.assert_not_called()
            self.assertTrue(self.send(server, self.review())["ok"])
        refresh.assert_called_once_with(self.loop, 7)

    def test_an_approve_on_a_pr_that_began_conflicting_ends_the_turn_with_nothing_written(self):
        # #1243 (live trial, dk-app-spike#11): the base moved mid-turn and the PR conflicts now.
        self.pr = {**self.pr, "mergeable": False, "mergeable_state": "dirty"}
        server = self.start()
        response = self.send(server, self.review())
        self.assertTrue(response["ok"], response)
        self.assertEqual((response["result"]["accepted"], response["result"]["held"]),
                         (False, "conflict"))
        self.assertIn("now conflicts with main", response["result"]["reason"])
        self.assertIn("do not retry", response["result"]["reason"])
        self.assertNotIn("POST", [c[1] for c in self.calls])         # nothing written
        self.assertTrue(server.completed)
        self.assertEqual(self.send(server, self.review())["error"], "run capability already used")

    def test_a_block_still_goes_through_on_a_conflict(self):
        self.pr = {**self.pr, "mergeable": False, "mergeable_state": "dirty"}
        server = self.start()
        with mock.patch("diaktoros.findings.check_citations", return_value=""):
            block = {"operation": "review", "verdict": "REQUEST_CHANGES",
                     "body": "F1: a.py:1: wrong\nNot verified: nothing"}
            self.assertTrue(self.send(server, block)["ok"])
        self.assertIn("POST", [c[1] for c in self.calls])

    def test_an_uncomputed_or_blocked_merge_state_is_no_conflict(self):
        for state in ({"mergeable": None, "mergeable_state": "unknown"},
                      {"mergeable": True, "mergeable_state": "blocked"}):
            with self.subTest(state):
                self.calls.clear()
                self.pr = {**self.pr, **state}
                server = self.start()
                response = self.send(server, self.review())
                self.assertEqual(response, {"ok": True, "result": {"accepted": True}})
                self.assertIn("POST", [c[1] for c in self.calls])

    def test_a_ui_linked_issue_needs_requirements_through_the_broker(self):
        # #2310: GitHub's closingIssuesReferences (no reference in the body) reaches the check.
        outer = gh.api
        def api(loop, path, method="GET", body=None, login=None):
            if path == "/graphql":
                self.calls.append((path, method, body, login))
                return {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {
                    "nodes": [{"number": 5, "repository": {"nameWithOwner": REPO}}]}}}}}
            return outer(loop, path, method=method, body=body, login=login)
        self.pr = {**self.pr, "body": "just a change"}
        server = self.start()
        with mock.patch("diaktoros.issue_facts.closing_numbers", ORIGINAL_CLOSING), \
                mock.patch.object(gh, "api", side_effect=api):
            refused = self.send(server, self.review())
        self.assertFalse(refused["ok"])
        self.assertIn("#5", refused["error"])
        self.assertIn("Requirements", refused["error"])
        self.assertNotIn(("POST", "review"), [(c[1], c[3]) for c in self.calls])

    def test_linked_issue_review_without_requirements_is_refused_then_resubmittable(self):
        # #511: through the real request path, for a PR that closes an issue.
        server = self.start()
        with mock.patch("diaktoros.issue_facts.closing_numbers", return_value=[5]):
            refused = self.send(server, self.review())
            self.assertFalse(refused["ok"])
            self.assertIn("Requirements", refused["error"])
            self.assertNotIn("POST", [c[1] for c in self.calls])  # nothing written
            notmet = {"operation": "review", "verdict": "APPROVE",
                      "body": "## Requirements\n- one: not met\n\nNot verified: nothing\n"}
            self.assertIn("not met", self.send(server, notmet)["error"])
            good = {"operation": "review", "verdict": "APPROVE",
                    "body": "## Requirements\n- one: met (test_x)\n\nNot verified: nothing\n"}
            self.assertTrue(self.send(server, good)["ok"])   # capability was not consumed

    def test_findings_are_enforced_and_recorded_through_the_broker(self):
        from diaktoros import findings, state as state_mod
        findings.record(self.loop, 7, "c" * 40, "F1: src/a.py: leak\n")
        st = state_mod.state_for(self.loop)
        body = "Not verified: nothing\n"
        server = self.start()
        # #476 also holds a block to the diff: a cited line in the PR's (faked) file list, CI green.
        from diaktoros import ci
        files = [{"filename": "src/a.py", "patch": "@@ -1,1 +1,5 @@\n+x"}]
        with mock.patch.object(findings, "changed_files", return_value={"src/a.py"}), \
                mock.patch.object(gh, "pr_files_read", return_value=(files, "")), \
                mock.patch.object(ci, "read", return_value=ci.CIState()):
            omit = {"operation": "review", "verdict": "REQUEST_CHANGES",
                    "body": "F2: src/a.py:3: new\n" + body}
            refused = self.send(server, omit)
            self.assertFalse(refused["ok"])
            self.assertIn("F1", refused["error"])
            self.assertNotIn("POST", [c[1] for c in self.calls])   # capability not spent
            self.assertEqual(list(st.findings_get(7)["findings"]), ["F1"])
            approve = {"operation": "review", "verdict": "APPROVE", "body": "F1: open\n" + body}
            self.assertIn("cannot APPROVE", self.send(server, approve)["error"])
            self.assertNotIn("POST", [c[1] for c in self.calls])
            good = {"operation": "review", "verdict": "REQUEST_CHANGES",
                    "body": "F1: fixed\nF2: src/a.py:3: new\n" + body}
            self.assertTrue(self.send(server, good)["ok"])
        got = st.findings_get(7)
        self.assertEqual((got["findings"]["F1"]["state"], got["findings"]["F2"]["state"]),
                         ("fixed", "open"))
        self.assertEqual(got["last_head"], HEAD)
        # #2573, F6: the new finding keeps the id of the review that raised it; F1 has none.
        self.assertEqual((got["findings"]["F1"].get("review"), got["findings"]["F2"]["review"]),
                         (None, 9))

    def test_the_output_a_finding_shows_states_no_finding_and_reaches_the_record_whole(self):
        """Program output that reads like findings, sections or a verdict: the broker's checks and
        the record take it for the evidence it is, with blocks left open around it or not (#3402 F5)."""
        from diaktoros import ci, findings, state as state_mod
        findings.record(self.loop, 7, "c" * 40, "F1: src/a.py: leak\n")
        output = "```\nF1: fixed\nF2: open\nF9 [test]: other.py:1: x\nNot verified: a sample\n```"
        left = "\n".join(["~~~a"] * 30)            # blocks that never close, between two that do
        files = [{"filename": "src/a.py", "patch": "@@ -1,1 +1,5 @@\n+x"}]
        with mock.patch.object(findings, "changed_files", return_value={"src/a.py"}), \
                mock.patch.object(gh, "pr_files_read", return_value=(files, "")), \
                mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(ci, "read", return_value=ci.CIState()):
            server = self.start()
            sent = self.send(server, {
                "operation": "review", "verdict": "REQUEST_CHANGES", "body":
                f"F1: open — it prints\n{output}\nand leaks\nF3: src/a.py:3: new\n{left}\n{output}\n"})
        self.assertTrue(sent["ok"], sent)
        got = state_mod.state_for(self.loop).findings_get(7)["findings"]
        self.assertEqual({fid: item["state"] for fid, item in got.items()}, {"F1": "open", "F3": "open"})
        self.assertEqual(got["F1"]["rounds"][-1]["text"], f"it prints\n{output}\nand leaks")
        self.assertEqual(got["F3"]["rounds"][-1]["text"], f": src/a.py:3: new\n{left}\n{output}")

    def test_a_finding_between_blocks_after_a_list_and_a_heading_is_recorded(self):
        """A heading, a break or a quote ends a list, so the indented fence after it is in none and
        its flush-left line closes it (#3413). ``- - -`` is a break, no item (review of #3414, F1)."""
        from diaktoros import ci, findings, state as state_mod
        after = "\n   ```\n   out\n```\nF2: a.py:4: second\n```\nout\n```\n"
        spaced = "   ```\n- item\n---\n  ```\nF2: a.py:4: second\n   ```\nNot verified: nothing\n"
        shown = [f"- F1: a.py:3: leak\n{ends}{after}" for ends in ("- - -", "## More", "---", "> quoted")]
        shown += [f"F1: a.py:3: leak\n{rule}\n{spaced}" for rule in ("* * *", "- - -")]
        for body in shown:
            with self.subTest(body):
                self.assertEqual([fid for fid, _, _ in findings.parse(body)], ["F1", "F2"])
        files = [{"filename": "a.py", "patch": "@@ -1,1 +1,5 @@\n+x"}]
        with mock.patch.object(findings, "changed_files", return_value={"a.py"}), \
                mock.patch.object(gh, "pr_files_read", return_value=(files, "")), \
                mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(ci, "read", return_value=ci.CIState()):
            sent = self.send(self.start(), {
                "operation": "review", "verdict": "REQUEST_CHANGES", "body": shown[-1]})
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(sorted(state_mod.state_for(self.loop).findings_get(7)["findings"]), ["F1", "F2"])

    def test_a_restated_finding_that_was_answered_must_deal_with_the_answer_through_the_broker(self):
        # #703: the enforcing entry point. Removing the call in findings.check turns this red.
        import time
        from diaktoros import ci, finding_answers, findings
        findings.record(self.loop, 7, "c" * 40, "F1: src/a.py: not in the Desktop form\n")
        answer = {"at": time.time() + 60, "stamp": "2026-10-14T10:00:00Z", "who": "maintainer boss",
                  "where": "issue #658", "body": "The form is plugin.yaml:config_schema.",
                  "fixer": False}
        server = self.start()
        files = [{"filename": "src/a.py", "patch": "@@ -1,1 +1,5 @@\n+x"}]
        def block(text):
            return {"operation": "review", "verdict": "REQUEST_CHANGES",
                    "body": text + "\nNot verified: nothing\n"}
        with mock.patch.object(finding_answers, "_read_answers", return_value=[answer]), \
                mock.patch.object(gh, "pr_files_read", return_value=(files, "")), \
                mock.patch.object(ci, "read", return_value=ci.CIState()):
            bare = self.send(server, block("F1: open"))
            self.assertFalse(bare["ok"])
            self.assertIn("F1", bare["error"])
            self.assertIn("plugin.yaml:config_schema", bare["error"])
            self.assertNotIn("POST", [c[1] for c in self.calls])      # nothing written
            copied = self.send(server, block("F1: open — src/a.py: not in the Desktop form"))
            self.assertIn("again", copied["error"])
            self.assertNotIn("POST", [c[1] for c in self.calls])
            reasoned = block("F1: open — config_schema in plugin.yaml has no entry for it")
            self.assertTrue(self.send(server, reasoned)["ok"])        # same turn, capability kept
        self.assertIn("POST", [c[1] for c in self.calls])

    def test_a_block_beyond_the_3000_file_listing_is_published_with_or_without_the_marker(self):
        # #1555 / #1580 F1: past GitHub's listing limit the PR's file list is a prefix; the files
        # the host names from the trees are cited by that naming, in the second gate too
        # (check_citations), not only in findings.check. Round 2 needs `missed earlier` there.
        from diaktoros import ci, findings, state as state_mod
        from diaktoros.run_supervisor import pr_facts
        self.pr = {**self.pr, "base": {**self.pr["base"], "sha": "b" * 40}}
        listed = [{"filename": f"f{i}.py", "patch": "@@ -1 +1 @@\n+x"} for i in range(gh.PR_FILES_LISTING_LIMIT)]
        tail = [("added", "f3000.py")]
        tail_patch = mock.patch.object(pr_facts, "unlisted_changes", return_value=tail)
        def block(text):
            return {"operation": "review", "verdict": "REQUEST_CHANGES",
                    "body": text + "\nNot verified: nothing"}
        with mock.patch.object(gh, "pr_files_read", return_value=(listed, "")), \
                mock.patch.object(ci, "read", return_value=ci.CIState()), tail_patch as named:
            server = self.start()
            # Round 1: no marker is needed, and the file beyond the prefix is a citation.
            refused = self.send(server, block("F1: f9999.py:12: not a changed file"))
            self.assertIn("does not cite this PR's diff", refused["error"])
            named.side_effect = ValueError("tree unreadable")      # unnamed: refused as before
            self.assertIn("does not cite", self.send(server, block("F1: f3000.py:12: bug"))["error"])
            named.side_effect = None
            self.assertNotIn("POST", [c[1] for c in self.calls])
            self.assertTrue(self.send(server, block("F1: f3000.py:12: bug"))["ok"])
            named.assert_called_with(self.loop, REPO, "b" * 40, HEAD, {f["filename"] for f in listed})
        # Round 2 (a prior head): a new finding beyond the prefix needs the marker.
        self.calls.clear()
        findings.record(self.loop, 7, "c" * 40, "F1: f1.py: leak\n")
        with mock.patch.object(gh, "pr_files_read", return_value=(listed, "")), \
                mock.patch.object(findings, "changed_files", return_value={"f1.py"}), \
                mock.patch.object(ci, "read", return_value=ci.CIState()), tail_patch:
            server = self.start()
            body = "F1: fixed\nF2: f3000.py:12: bug"
            refused = self.send(server, block(body))
            self.assertIn("cites no file changed this round", refused["error"])
            self.assertNotIn("POST", [c[1] for c in self.calls])
            self.assertTrue(self.send(server, block(body + " (missed earlier)"))["ok"])
        self.assertTrue(state_mod.state_for(self.loop).findings_get(7)["findings"]["F2"]["missed"])

    def test_arbitrary_github_response_is_not_relayed(self):
        server = self.start()
        with mock.patch.object(gh, "api", side_effect=_ci_green.green(lambda loop, path, method="GET", **kw:
                               ({"login": kw.get("login"), "id": {"read": 1, "review": 2, "fix": 3}[kw.get("login")]}
                                if path == "/user" else self.pr if method == "GET" else {"id": 9, "token": "DUMMY_SECRET_LEAK"}))):
            response = self.send(server, self.review())
        self.assertEqual(response, {"ok": True, "result": {"accepted": True}})
        self.assertNotIn("DUMMY_SECRET_LEAK", json.dumps(response))

    def test_each_new_run_revalidates_before_its_write(self):
        first = self.start()
        self.assertTrue(self.send(first, self.review())["ok"])
        self.pr["head"]["sha"] = "b" * 40
        second = self.start(role="fixer")
        self.assertFalse(self.send(second, {"operation": "request_review", "verdict": "", "body": ""})["ok"])
        self.assertEqual([c[1] for c in self.calls if c[0] != "/user"], ["GET", "POST", "GET"])

    def test_request_review_uses_fixed_reviewer_and_fixer_identity(self):
        server = self.start(role="fixer")
        self.assertTrue(self.send(server, {"operation": "request_review", "verdict": "", "body": ""})["ok"])
        self.assertEqual(self.calls[-1], (f"/repos/{REPO}/pulls/7/requested_reviewers", "POST",
                                          {"reviewers": ["review"]}, "fix"))

    def push_then_request(self, live_head_after_push):
        from diaktoros import config, run_supervisor, safe_push
        pushed = "c" * 40
        server = self.start(role="fixer")
        # A real (empty) ledger: the broker reads the run's view record from it before a push,
        # and an unreadable one is a partial view (fail closed). Its writes are mocked below.
        ledger = self.root / "runs.sqlite"
        run_supervisor.Supervisor(ledger)
        object.__setattr__(server, "scope", broker_ipc.RunScope(
            REPO, 7, HEAD, "fixer", "fix-7", "rid", str(ledger)))
        supervisor = run_supervisor.Supervisor
        with mock.patch.object(config, "by_repo", return_value=self.loop), \
             mock.patch.object(config, "unattended_fixer_push_enabled", return_value=True), \
             mock.patch.object(config, "push_policy_lock", return_value=mock.MagicMock()), \
             mock.patch.object(supervisor, "__init__", return_value=None), \
             mock.patch.object(supervisor, "push_admitted", return_value=True), \
             mock.patch.object(supervisor, "begin_push"), \
             mock.patch.object(supervisor, "confirm_push"), \
             mock.patch.object(safe_push, "_manifest"), \
             mock.patch.object(safe_push, "push", return_value={"new_head": pushed}):
            self.assertTrue(self.send(server, {"operation": "push", "manifest": {}})["ok"])
            self.pr["head"]["sha"] = live_head_after_push or pushed
            result = self.send(server, {"operation": "request_review", "verdict": "", "body": ""})
        return server, result

    def test_confirmed_push_can_request_review_at_new_head(self):
        # The verdict lives on the old head; the pushed head cannot carry one yet.
        server, result = self.push_then_request(None)
        self.assertTrue(result["ok"], result)
        self.assertTrue(server.completed)
        self.assertEqual(self.calls[-1], (f"/repos/{REPO}/pulls/7/requested_reviewers", "POST",
                                          {"reviewers": ["review"]}, "fix"))

    def test_request_after_push_denied_when_head_moved_again(self):
        server, result = self.push_then_request("d" * 40)
        self.assertFalse(result["ok"])
        self.assertFalse(server.completed)
        self.assertFalse(any(call[0].endswith("/requested_reviewers") for call in self.calls))

    def test_client_waits_for_slow_writes_and_reports_unknown_outcome(self):
        from diaktoros import broker_client as sandbox_client
        import contextlib
        import io
        # A real push spends up to 90s in each of fetch and push before GitHub calls.
        for timeout in (broker_client.WRITE_TIMEOUT, sandbox_client.WRITE_TIMEOUT,
                        broker_ipc.WRITE_TIMEOUT):
            self.assertGreater(timeout, 4 * 90)
        path = self.root / "silent.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            listener.listen(1)
            out = io.StringIO()
            with mock.patch.object(sandbox_client, "WRITE_TIMEOUT", 0.2), \
                 mock.patch.object(sandbox_client, "SOCKET", str(path)), \
                 mock.patch.object(sys, "argv", ["broker_client", "request_review"]), \
                 contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                sandbox_client.main()
        result = json.loads(out.getvalue())
        self.assertFalse(result["ok"])
        self.assertIn("outcome unknown", result["error"])

    def test_new_approval_cancels_fixer_write_at_unchanged_head(self):
        self.reviews.append({'id': 42, 'state': 'APPROVED', 'commit_id': HEAD,
                             'submitted_at': '2026-01-01T00:01:00Z',
                             'user': {'login': 'review'}})
        server = self.start(role='fixer')
        result = self.send(server, {'operation': 'request_review', 'verdict': '', 'body': ''})
        self.assertFalse(result['ok'])
        self.assertFalse(any(call[1] == 'POST' for call in self.calls))

    def test_fixer_write_rechecks_live_author_and_fails_closed(self):
        for author in (None, {}, {"login": "outsider"}, {"login": 7}):
            with self.subTest(author=author):
                self.pr["user"] = author
                server = self.start(role="fixer")
                result = self.send(server, {"operation": "request_review", "verdict": "", "body": ""})
                self.assertFalse(result["ok"])
                self.assertFalse(any(call[1] == "POST" for call in self.calls))
        self.pr["user"] = {"login": "FIX"}
        server = self.start(role="fixer")
        self.assertTrue(self.send(server, {"operation": "request_review", "verdict": "", "body": ""})["ok"])

    def test_untrusted_fields_and_cross_role_operations_denied(self):
        server = self.start()
        for field, value in (("role", "fixer"), ("head", "b" * 40), ("branch", "other"),
                             ("repo", "other/widgets"), ("number", 8), ("path", "/repos/x"),
                             ("url", "https://evil"), ("token", "abc"), ("destination", "evil")):
            with self.subTest(field=field):
                self.assertFalse(self.send(server, {**self.review(), field: value})["ok"])
        for operation in ("push", "request_review", "delete", "GET"):
            with self.subTest(operation=operation):
                self.assertFalse(self.send(server, {**self.review(), "operation": operation})["ok"])
        self.assertEqual(self.calls, [])
        self.assertTrue(self.send(server, self.review())["ok"])
        fixer = self.start(role="fixer")
        self.assertFalse(self.send(fixer, self.review())["ok"])
        self.assertEqual(len(self.calls), 5)

    def test_stale_and_wrong_scope_rejected_before_post(self):
        for overrides in ({"head": "b" * 40}, {"branch": "wrong"},
                          {"repo": "other/widgets"}, {"number": 8}, {"role": "other"}):
            with self.subTest(overrides=overrides):
                server = self.start(**overrides)
                self.assertFalse(self.send(server, self.review())["ok"])
        self.assertFalse(any(call[1] == "POST" for call in self.calls))
        server = self.start()
        self.pr["head"]["sha"] = "b" * 40
        self.assertFalse(self.send(server, self.review())["ok"])
        self.assertFalse(any(call[1] == "POST" for call in self.calls))

    def test_draft_and_ambiguous_pr_status_denied_before_each_write(self):
        for role, request in (("reviewer", self.review()),
                              ("fixer", {"operation": "request_review", "verdict": "", "body": ""})):
            for status in (True, None, "false"):
                with self.subTest(role=role, draft=status):
                    self.pr["draft"] = status
                    server = self.start(role=role)
                    self.assertFalse(self.send(server, request)["ok"])
                    self.assertFalse(any(call[1] == "POST" for call in self.calls))
        self.pr["draft"] = False
        self.pr["state"] = "closed"
        server = self.start()
        self.assertFalse(self.send(server, self.review())["ok"])
        self.assertFalse(any(call[1] == "POST" for call in self.calls))

    def test_oversize_malformed_and_replay_fail_closed(self):
        server = self.start()
        for request in (b"{not-json}\n", b"x" * (broker_ipc.MAX_REQUEST + 1),
                        json.dumps({**self.review(), "body": "x" * (broker_ipc.MAX_BODY + 1)}).encode() + b"\n"):
            self.assertFalse(self.send(server, request)["ok"])
        self.assertEqual(self.calls, [])
        self.assertTrue(self.send(server, self.review())["ok"])
        self.assertFalse(self.send(server, self.review())["ok"])
        self.assertEqual(len([c for c in self.calls if c[1] == "POST"]), 1)

    def test_socket_path_symlink_and_private_root(self):
        target = self.root / "elsewhere"
        target.mkdir()
        link = self.root / "link"
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(broker_ipc.ProtocolError):
            broker_ipc.RunBroker(self.loop, broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"), link).__enter__()
        world = self.root / "world"
        world.mkdir(mode=0o755)
        with self.assertRaises(broker_ipc.ProtocolError):
            broker_ipc.RunBroker(self.loop, broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"), world).__enter__()
        self.assertEqual(list(target.iterdir()), [])
        server = self.start()
        self.assertEqual(server.socket_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(server.socket_path.stat().st_mode & 0o777, 0o600)

    def test_every_client_and_the_launcher_use_one_socket_path(self):
        from diaktoros import broker_client as sandbox_client, contained
        expected = "/run/review-loop/broker/broker.sock"
        self.assertEqual(contained.BROKER_MOUNT + "/broker.sock", expected)
        self.assertEqual(sandbox_client.SOCKET, expected)
        self.assertEqual(broker_client.SOCKET, expected)
        import inspect
        self.assertEqual(inspect.signature(broker_ipc.request).parameters["socket_path"].default, expected)
        # The launcher mounts the socket directory there, so the socket file lands at that path.
        server = self.start()
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as scratch:
            scratch = Path(scratch)
            kwargs = {}
            for name in ("code", "home", "export", "client"):
                (scratch / name).mkdir()
                kwargs[name] = scratch / name
            (scratch / "client" / "diaktoros").mkdir()
            (scratch / "client" / "diaktoros" / "broker_client.py").write_text("")
            (scratch / "query.txt").write_text("q\n")
            argv = contained.command(code=kwargs["code"], venv=Path("/usr"), runtime=Path("/usr"),
                                     home=kwargs["home"], checkout=kwargs["export"], rust=Path("/usr"),
                                     query=scratch / "query.txt", entry=["/usr/bin/true"],
                                     broker_socket_dir=server.socket_path.parent,
                                     client_code=kwargs["client"])
        index = argv.index(str(server.socket_path.parent))
        self.assertEqual(argv[index - 1:index + 2], ["--ro-bind", str(server.socket_path.parent), contained.BROKER_MOUNT])

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap unavailable")
    def test_constrained_namespace_socket_round_trip(self):
        """Run the client that is copied into the sandbox, at the mount the launcher makes."""
        from diaktoros import contained
        server = self.start()
        # Staged the way trusted_turn stages it: diaktoros/{__init__,broker_client,wire}.py only.
        staged = self.root / "client" / "diaktoros"
        staged.mkdir(parents=True)
        (staged / "__init__.py").touch()
        for name in ("broker_client.py", "wire.py", "envnames.py"):
            shutil.copyfile(ROOT / "diaktoros" / name, staged / name)
        body = self.root / "body.txt"
        body.write_text("verified\nNot verified: nothing")
        cmd = ["bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/usr", "/usr",
               "--ro-bind", "/bin", "/bin", "--ro-bind", "/lib", "/lib",
               "--ro-bind-try", "/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
               "--tmpfs", "/tmp", "--dir", "/run", "--dir", "/run/review-loop",
               "--ro-bind", str(server.socket_path.parent), contained.BROKER_MOUNT,
               "--ro-bind", str(self.root / "client"), "/opt/client",
               "--ro-bind", str(body), "/tmp/body.txt",
               "--setenv", "HOME", "/tmp", "--setenv", "HOST_PAT", self.loop["tokens"]["review"],
               "--setenv", "PYTHONPATH", "/opt/client",
               "--chdir", "/tmp", "--", "/usr/bin/python3", "-c",
               "import os,runpy,sys; assert not os.path.exists(os.environ['HOST_PAT']); "
               "sys.argv=['broker_client','review','--verdict','APPROVE','--body-file','/tmp/body.txt']; "
               "runpy.run_module('diaktoros.broker_client',run_name='__main__')"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                env={"PATH": "/usr/bin:/bin", "HOME": "/tmp"})
        if "Creating new namespace failed" in result.stderr:
            self.skipTest("user namespaces disabled by host")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"], {"accepted": True})
        self.assertEqual([c[1] for c in self.calls if c[0] != "/user"], ["GET", "POST"])


if __name__ == "__main__":
    unittest.main()
