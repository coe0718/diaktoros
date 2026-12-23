"""`hermes dk selftest`: checklist output, exit codes, redaction and the no-write broker.

GitHub, the model provider and bubblewrap are all mocked; nothing here needs a network.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import _ci_green  # noqa: E402  CI reads as green unless a test says otherwise
import _pr_files  # noqa: E402  a PR file list outside the Interactions paths (#538)
import _seat_runs_recorded  # noqa: E402  the faked sandbox runs the recorded toolchain (#2841)
import argparse
import ast
import functools
import hashlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import (broker, cli, contained, doctor, gh,  # noqa: E402
                         inference_proxy, review_receipt, selftest, selftest_inference,
                         trusted_fetch, trusted_turn)
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros import deps  # noqa: E402
from diaktoros.deps import fetch as deps_fetch, npm_prefetch, wheels  # noqa: E402
from diaktoros.deps.markers import Target  # noqa: E402
from diaktoros.doctor import cron_checks, hook_checks  # noqa: E402

HEAD = "c" * 40
SECRETS = {"reader": "READER-SECRET-0a1b2c3d", "reviewer": "ghp_" + "R" * 36,
           "fixer": "FIXER-SECRET-9z8y7x6w"}
MODEL_KEY = "MODEL-KEY-SECRET-5566"


class Fixture:
    def __init__(self, root: pathlib.Path):
        self.root = root
        self.home = root / "hermes"
        self.home.mkdir()
        tokens = {}
        for login, secret in SECRETS.items():
            path = root / f"{login}.pat"
            path.write_text(secret + "\n")
            path.chmod(0o600)
            tokens[login] = str(path)
        self.loop = {"id": "demo", "repo": "acme/widgets", "base": "main", "cap": 3,
                     "state_dir": str(root / "state"), "tokens": tokens, "read_token": "reader",
                     "reviewer_seat": "reviewer", "fixers": ["fixer"], "reviewers": ["reviewer"],
                     "seats": {"reviewer": {"login": "reviewer"}, "fixer": {"login": "fixer"}}}
        source = root / "hermes-agent"
        (source / ".git").mkdir(parents=True)
        (source / "run_agent.py").write_text("")
        runtime = root / "python"
        (runtime / "bin").mkdir(parents=True)
        (runtime / "bin/python3").write_text("")
        venv = root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin/python").symlink_to(runtime / "bin/python3")
        (venv / "bin/hermes").write_text("")
        rust = root / "rust"
        (rust / "bin").mkdir(parents=True)
        (rust / "bin/cargo").write_text("")
        key = root / "model.key"
        key.write_text(MODEL_KEY)
        key.chmod(0o600)
        self.settings = {"source": str(source), "venv": str(venv), "runtime": str(runtime),
                         "rust": str(rust), "key_file": str(key), "model": "tiny-model",
                         "upstream": "https://models.example/v1/chat/completions"}
        self.runtime_file = self.home / "diaktoros-runtime.json"
        self.write_runtime()
        self.pr = {"number": 7, "state": "open", "draft": False, "user": {"login": "fixer"},
                   "head": {"sha": HEAD, "ref": "fix-7", "repo": {"full_name": "acme/widgets"}},
                   "base": {"ref": "main", "sha": "d" * 40, "repo": {"full_name": "acme/widgets"}}}
        self.ids = {"reader": 1, "reviewer": 2, "fixer": 3}
        self.calls = []
        self.graphql_reads = []   # (path, body) of each GraphQL query, a read (``calls`` has the rest)
        self.probe = {"readable": [], "network": False, "dns": False, "cargo": True,
                      "hermes": True, "env": []}
        self.sandbox_paths = []

    def write_runtime(self, **changes):
        self.runtime_file.write_text(json.dumps({**self.settings, **changes}))
        self.runtime_file.chmod(0o600)

    def fetch(self, loop, path, method="GET", body=None, login=None):
        if selftest._graphql_read(path, method, body):     # #2310: the PR's closing issues
            self.graphql_reads.append((path, body))
            return {"data": {"repository": {"pullRequest": {
                "closingIssuesReferences": {"nodes": []}}}}}, ""
        self.calls.append((method, path, login))
        if method != "GET":
            raise AssertionError("selftest attempted a GitHub write")
        if path == "/user":
            return {"login": login, "id": self.ids[login]}, ""
        if path == "/repos/acme/widgets":
            return {"full_name": "acme/widgets"}, ""
        if path == "/repos/acme/widgets/pulls/7":
            return self.pr, ""
        if path.startswith("/repos/acme/widgets/pulls/7/reviews"):
            return [], ""
        if path == "/repos/acme/widgets/pulls/7/files?per_page=100":
            return [{"filename": "src/lib.rs", "status": "modified", "additions": 1,
                     "deletions": 1, "patch": "@@ -1 +1 @@\n-old\n+new"}], ""
        return None, "HTTP 404"

    def contained_run(self, **kwargs):
        if "cargo metadata" in kwargs["entry"][-1]:     # step 5's build check: resolves
            return subprocess.CompletedProcess([], 0, "", "")
        self.sandbox_paths = json.loads(kwargs["entry"][-1])
        return subprocess.CompletedProcess([], 0, json.dumps(self.probe) + "\n", "")


def _ok(name):
    return doctor.Check(name, doctor.VERIFIED, "fine")


class SelftestBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.fx = Fixture(pathlib.Path(temp.name))
        env = {k: v for k, v in os.environ.items() if k != "DIAKTOROS_GH_STUB"}
        # The operator's real home stays out (#2617): node_report reads ~/.hermes/node there.
        env["HERMES_HOME"], env["HERMES_REAL_HOME"] = str(self.fx.home), str(self.fx.root)
        patches = [
            mock.patch.object(sys, "platform", "linux"),  # This fixture emulates bubblewrap.
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(gh, "fetch", side_effect=self.fx.fetch),
            mock.patch.object(selftest.shutil, "which", return_value="/usr/bin/bwrap"),
            mock.patch.object(selftest.subprocess, "run",
                              return_value=subprocess.CompletedProcess([], 0, "", "")),
            mock.patch.object(trusted_turn, "_safe_code_snapshot",
                              side_effect=lambda source, dest: dest.mkdir()),
            mock.patch.object(contained, "run", side_effect=self.fx.contained_run),
            _seat_runs_recorded.patch(),
            mock.patch.object(trusted_fetch, "stage", side_effect=self.stage),
            mock.patch.object(inference_proxy._NoRedirectConnection, "post", autospec=True,
                              side_effect=self.model_post),
            mock.patch.object(cron_checks, "check_shim", return_value=_ok("cron:shim")),
            mock.patch.object(cron_checks, "check_cron_job", return_value=_ok("cron:job")),
            mock.patch.object(hook_checks, "check_gateway", return_value=_ok("gateway")),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.model_status = 200
        self.model_reply = "OK"
        self.model_message_extra = {}
        self.model_body_extra = {}
        self.model_keys = []
        self.head_files = {}

    def stage(self, loop, **kw):
        """The exact-head export, faked: ``head_files`` is the PR head's tree."""
        repo = kw["sandbox_root"] / "repo"
        repo.mkdir(parents=True)
        for name, text in self.head_files.items():
            (repo / name).write_text(text)
        return repo

    def model_post(self, endpoint, body, headers):
        key = headers.get("Authorization", "").removeprefix("Bearer ")
        self.model_keys.append(key)
        payload = json.loads(body)
        self.assertEqual(payload["model"], "tiny-model")
        message = {"content": self.model_reply, **self.model_message_extra}
        return (self.model_status, "application/json",
                json.dumps({"choices": [{"message": message}], **self.model_body_extra}).encode())

    def run_selftest(self, **kwargs):
        out = io.StringIO()
        rc = selftest.run(self.fx.loop, out=out, **kwargs)
        return rc, out.getvalue()

    def assert_no_secrets(self, text):
        for secret in (*SECRETS.values(), MODEL_KEY):
            self.assertNotIn(secret, text)

    def assert_reads_only(self):
        self.assertTrue(self.fx.calls)
        self.assertEqual({method for method, _, _ in self.fx.calls}, {"GET"})


class DoctorStateBridge(unittest.TestCase):
    def test_every_doctor_state_maps_to_a_selftest_state(self):
        from diaktoros import doctor
        states = {value for name, value in vars(doctor).items()
                  if name.isupper() and isinstance(value, str) and value in doctor.MARKS}
        self.assertEqual(states, set(doctor.MARKS))
        self.assertEqual(set(selftest._DOCTOR), states)
        self.assertEqual(selftest._DOCTOR[doctor.SKIPPED], selftest.SKIP)


class ChecklistTests(SelftestBase):
    def test_all_green_exits_zero_with_checkmarks(self):
        rc, text = self.run_selftest(pr=7)
        self.assertEqual(rc, 0, text)
        self.assertNotIn("❌", text)
        for name in ("runtime:file", "bwrap:userns", "sandbox:secrets", "model:completion",
                     "github:distinct", "broker:reviewer", "ledger", "cron:job"):
            self.assertRegex(text, rf"✅ {name}\b")
        self.assertIn("would post as reviewer (nothing posted)", text)
        self.assertEqual(self.model_keys, [MODEL_KEY])  # the key reached only the upstream call
        self.assert_no_secrets(text)
        self.assert_reads_only()
        # The sandbox probe was asked about the dummy secret and every configured secret path.
        for path in (self.fx.settings["key_file"], str(self.fx.runtime_file),
                     *self.fx.loop["tokens"].values()):
            self.assertIn(path, self.fx.sandbox_paths)
        self.assertTrue(any("dummy-host-secret" in p for p in self.fx.sandbox_paths))

    def test_sandbox_step_runs_the_probe_program_not_the_model_prompt(self):
        # Regression: a second module-level ``_PROBE`` (the model prompt) once shadowed the
        # sandbox probe program, so bwrap ran "Reply with the single word OK." as Python and
        # every live selftest failed at sandbox:start with ``SyntaxError: invalid syntax``.
        entries = []

        def capture(**kwargs):
            entries.append(kwargs["entry"])
            return self.fx.contained_run(**kwargs)

        with mock.patch.object(contained, "run", side_effect=capture):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 0, text)
        [entry] = [e for e in entries if e[:2] == ["/opt/venv/bin/python", "-c"]]
        program = entry[2]
        compile(program, "probe", "exec")          # a SyntaxError here is the original bug
        body = selftest_inference.probe_body("chat_completions")
        prompt = json.loads(body)["messages"][0]["content"]
        self.assertNotEqual(program.strip(), prompt.strip())
        self.assertNotIn(prompt, program)
        self.assertIn("json.dumps", program)        # it answers with the facts JSON step 2 parses

    def test_no_model_skips_the_completion(self):
        rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 0, text)
        self.assertIn("model:completion", text)
        self.assertIn("--no-model", text)
        self.assertEqual(self.model_keys, [])

    def test_runtime_not_private_fails_with_chmod_fix_and_skips_dependents(self):
        self.fx.runtime_file.chmod(0o644)
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:file .*mode 644")
        self.assertIn(f"fix: chmod 600 {self.fx.runtime_file}", text)
        self.assertRegex(text, r"sandbox:containment\s+needs a usable runtime")
        self.assertIn("fix these before enabling turns: runtime:file", text)

    def test_missing_runtime_and_bad_upstream(self):
        self.fx.runtime_file.unlink()
        rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertIn("❌ runtime:file", text)
        self.assertIn("chmod 600", text)
        self.fx.write_runtime(upstream="http://models.example/v1/chat/completions")
        rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:upstream .*'http'")
        self.fx.write_runtime(extra="x")
        rc, text = self.run_selftest(model=False)
        self.assertIn("unexpected extra", text)

    def test_key_file_readable_by_others_fails(self):
        pathlib.Path(self.fx.settings["key_file"]).chmod(0o640)
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:key_file .*mode 640")
        self.assert_no_secrets(text)

    def test_key_file_mode_000_fails_instead_of_crashing(self):
        pathlib.Path(self.fx.settings["key_file"]).chmod(0o000)
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:key_file .*mode 000")
        self.assertIn(f"fix: chmod 600 {self.fx.settings['key_file']}", text)
        self.assert_no_secrets(text)

    def test_key_file_in_unreadable_directory_fails_instead_of_crashing(self):
        keys = pathlib.Path(self.fx.root) / "keys"
        keys.mkdir()
        key = keys / "model.key"
        key.write_text(MODEL_KEY)
        key.chmod(0o600)
        self.fx.write_runtime(key_file=str(key))
        keys.chmod(0o000)
        self.addCleanup(keys.chmod, 0o700)
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:key_file .*model\.key")
        self.assertIn(f"fix: chmod 700 {keys}", text)
        self.assert_no_secrets(text)

    def test_runtime_file_in_unreadable_directory_fails_instead_of_crashing(self):
        self.fx.home.chmod(0o000)
        self.addCleanup(self.fx.home.chmod, 0o700)
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:file .*cannot open")
        self.assertIn(f"fix: chmod 700 {self.fx.home}", text)

    def test_non_utf8_key_file_fails_instead_of_crashing(self):
        key = pathlib.Path(self.fx.settings["key_file"])
        key.write_bytes(b"\xff\xfe\x80key\n")
        key.chmod(0o600)
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:key_file .*not UTF-8")
        self.assertIn("fix: rewrite the key file as text", text)
        self.assertIn(str(key), text)

    def test_production_reader_refuses_non_utf8_key_file_cleanly(self):
        from diaktoros import seat_model
        key = pathlib.Path(self.fx.settings["key_file"])
        key.write_bytes(b"\xff\xfe\x80key\n")
        key.chmod(0o600)
        with self.assertRaisesRegex(seat_model.SeatModelError, "not UTF-8"):
            seat_model._read_key_file(str(key), "seat")

    def test_multi_line_key_file_fails_like_the_production_reader(self):
        key = pathlib.Path(self.fx.settings["key_file"])
        for body in (MODEL_KEY + "\nsecond-line\n", MODEL_KEY + "\r\nsecond-line"):
            key.write_text(body)
            key.chmod(0o600)
            rc, text = self.run_selftest()
            self.assertEqual(rc, 1)
            self.assertRegex(text, r"❌ runtime:key_file .*more than one line")
            self.assertNotRegex(text, r"✅ runtime:key_file")
            self.assert_no_secrets(text)

    def test_key_file_read_error_fails_instead_of_crashing(self):
        key = pathlib.Path(self.fx.settings["key_file"])
        real = pathlib.Path.read_text

        def read_text(path, *a, **kw):
            if path == key:
                raise PermissionError(13, "denied")
            return real(path, *a, **kw)

        with mock.patch.object(pathlib.Path, "read_text", read_text):
            rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:key_file .*PermissionError")
        self.assertIn(f"fix: chmod 600 {key}", text)

    def test_runtime_file_mode_000_names_the_mode_not_bad_json(self):
        self.fx.runtime_file.chmod(0o000)
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ runtime:file .*mode 000")
        self.assertNotIn("not valid JSON", text)
        self.assertIn(f"fix: chmod 600 {self.fx.runtime_file}", text)

    def test_userns_refused_is_actionable(self):
        refused = subprocess.CompletedProcess([], 1, "", "bwrap: No permissions to creating new namespace")
        with mock.patch.object(selftest.subprocess, "run", return_value=refused):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertIn("❌ bwrap:userns", text)
        self.assertIn("unprivileged_userns", text)

    def test_bwrap_only_on_operator_path_fails_and_names_launch_path(self):
        def which(cmd, mode=os.F_OK | os.X_OK, path=None):
            # Present on the operator's PATH (path=None), absent from the launcher's.
            return "/usr/local/bin/bwrap" if path is None else None
        with mock.patch.object(selftest.shutil, "which", side_effect=which):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertIn("❌ bwrap:installed", text)
        self.assertIn(contained.LAUNCH_PATH, text)
        self.assertNotIn("bwrap:userns", text)

    def test_bwrap_probe_uses_launch_path_and_the_binary_found_there(self):
        def which(cmd, mode=os.F_OK | os.X_OK, path=None):
            return "/usr/sbin/bwrap" if path == contained.LAUNCH_PATH else None
        with mock.patch.object(selftest.shutil, "which", side_effect=which), \
                mock.patch.object(selftest.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            self.run_selftest(model=False)
        probe = run.call_args_list[0]
        self.assertEqual(probe.args[0][0], "/usr/sbin/bwrap")
        self.assertEqual(probe.kwargs["env"], {"PATH": contained.LAUNCH_PATH})

    def test_sandbox_reading_a_host_secret_fails(self):
        self.fx.probe["readable"] = [self.fx.settings["key_file"]]
        self.fx.probe["network"] = True
        rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ sandbox:secrets .*model.key")
        self.assertIn("❌ sandbox:network", text)
        self.assert_no_secrets(text)

    def test_model_rejection_names_the_key_file(self):
        self.model_status = 401
        rc, text = self.run_selftest()
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ model:completion .*HTTP 401")
        self.assertIn("was rejected", text)
        self.assert_no_secrets(text)

    def test_empty_model_reply_warns_with_reason(self):
        self.model_reply = ""
        rc, text = self.run_selftest()
        self.assertEqual(rc, 0)  # a WARN is not a failure
        self.assertRegex(text, r"model:completion .*reply is empty")
        self.assertRegex(text, r"model:completion [^\n]*\n\s+fix: the endpoint answers")
        self.assertIn("16-token limit", text)
        self.assertNotRegex(text, r"✅ model:completion")

    def test_reasoning_only_reply_passes_the_completion_check(self):
        self.model_reply = ""
        for name, message, body in (
                ("reasoning_content", {"reasoning_content": "The user wants OK"}, {}),
                ("reasoning", {"reasoning": "The user wants OK"}, {}),
                ("usage tokens", {}, {"usage": {"completion_tokens": 16, "completion_tokens_details":
                                                {"reasoning_tokens": 16}}})):
            with self.subTest(name):
                self.model_message_extra, self.model_body_extra = message, body
                rc, text = self.run_selftest()
                self.assertEqual(rc, 0)
                self.assertRegex(text, r"✅ model:completion .*reply was reasoning only")
                self.assertNotIn("reply is empty", text)

    def test_empty_reply_with_blank_reasoning_still_warns(self):
        self.model_reply = ""
        self.model_message_extra = {"reasoning_content": "  ", "reasoning": None}
        self.model_body_extra = {"usage": {"completion_tokens_details": {"reasoning_tokens": 0}}}
        rc, text = self.run_selftest()
        self.assertEqual(rc, 0)
        self.assertRegex(text, r"model:completion .*reply is empty")
        self.assertNotRegex(text, r"✅ model:completion")

    def test_empty_reply_reason_names_the_cap_actually_sent(self):
        for mode in ("chat_completions", "anthropic_messages"):
            body = json.loads(selftest_inference.probe_body(mode))
            self.assertEqual(body["max_tokens"], 16)
            self.assertIn("16-token limit", selftest_inference.empty_reply_reason(mode))
        body = json.loads(selftest_inference.probe_body("codex_responses"))
        self.assertNotIn("max_output_tokens", body)
        self.assertNotIn("16", selftest_inference.empty_reply_reason("codex_responses"))

    def test_shared_principal_and_wrong_login_fail(self):
        self.fx.ids["fixer"] = 2
        rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ github:distinct .*reviewer \+ fixer")

    def test_github_error_echoing_a_token_is_redacted(self):
        original = self.fx.fetch

        def leaky(loop, path, method="GET", body=None, login=None):
            if path == "/user" and login == "reviewer":
                return None, f"HTTP 401 bad credentials {SECRETS['reviewer']} {SECRETS['reader']}"
            return original(loop, path, method, body, login)
        with mock.patch.object(gh, "fetch", side_effect=leaky):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertIn("❌ github:reviewer", text)
        self.assertIn("[REDACTED]", text)
        self.assert_no_secrets(text)

    def test_denied_authorization_names_the_reason(self):
        self.fx.pr["draft"] = True
        rc, text = self.run_selftest(pr=7, model=False)
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ broker:reviewer .*draft")
        self.assertIn("open and not a draft", text)
        self.assert_reads_only()

    def test_identity_denials_point_at_the_identities_step(self):
        """#1497: the two identity denials from broker._verify_identities get their own hint
        through the selftest run, not the generic one."""
        original = self.fx.fetch

        def stranger(loop, path, method="GET", body=None, login=None):
            if path == "/user" and login == "reviewer":
                return {"login": "someone-else", "id": 2}, ""
            return original(loop, path, method, body, login)
        cases = {"same principal": (2, original), "principal cannot be verified": (3, stranger)}
        for denial, (fixer_id, fetch) in cases.items():
            with self.subTest(denial), mock.patch.object(gh, "fetch", side_effect=fetch):
                self.fx.ids["fixer"] = fixer_id
                rc, text = self.run_selftest(pr=7, model=False)
                self.assertEqual(rc, 1)
                line = text.split("❌ broker:reviewer", 1)[1].splitlines()
                self.assertIn(denial, line[0])
                self.assertIn("fix: see the identities step", line[1])

    def test_github_writes_are_refused_during_the_selftest(self):
        with selftest.github_read_only():
            with self.assertRaises(selftest.WriteBlocked):
                gh.api(self.fx.loop, "/repos/acme/widgets/pulls/7/reviews", method="POST",
                       body={"event": "APPROVE"}, login="reviewer")
            with self.assertRaises(selftest.WriteBlocked):
                broker.perform(self.fx.loop, repo="acme/widgets", number=7, head=HEAD,
                               role="reviewer", branch="fix-7", operation="review",
                               verdict="APPROVE", body="ok")
        self.assertNotIn("POST", {method for method, _, _ in self.fx.calls})
        self.assertIs(gh.fetch.side_effect.__self__, self.fx)  # original restored

    def test_graphql_reads_pass_and_graphql_writes_are_refused(self):
        # #2310: the closing issues are read by a GraphQL query, which GitHub takes as a POST.
        from diaktoros import issue_facts
        read = {"query": issue_facts._CLOSING_QUERY % issue_facts.REFERENCED_MAX,
                "variables": {"owner": "acme", "name": "widgets", "number": 7}}
        writes = {"mutation": {"query": "mutation{addComment(input:{}){clientMutationId}}"},
                  "anonymous": {"query": "{viewer{login}} mutation{x}"},
                  "named query hiding a mutation": {"query": "query q{a} mutation m{b}"},
                  "extra key": {**read, "operationName": "x"},
                  "not a dict": "query{viewer{login}}"}
        with selftest.github_read_only():
            gh.api(self.fx.loop, "/graphql", method="POST", body=read, login="reviewer")
            for name, body in writes.items():
                with self.subTest(name), self.assertRaises(selftest.WriteBlocked):
                    gh.api(self.fx.loop, "/graphql", method="POST", body=body, login="reviewer")
            with self.assertRaises(selftest.WriteBlocked):
                gh.api(self.fx.loop, "/repos/acme/widgets/issues/7/comments", method="POST",
                       body=read, login="reviewer")
        self.assertEqual([path for path, _ in self.fx.graphql_reads], ["/graphql"])
        self.assertNotIn("POST", {method for method, _, _ in self.fx.calls})

    def test_stub_environment_is_a_failure(self):
        with mock.patch.dict(os.environ, {"DIAKTOROS_GH_STUB": "/bin/true"}):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1)
        self.assertIn("❌ github:stub", text)


GIT_LOCK = ('[[package]]\nname = "x"\nversion = "1.0.0"\n'
            'source = "git+https://evil.example/x#abc"\n')
PATH_ONLY_LOCK = '[[package]]\nname = "tiny"\nversion = "0.1.0"\n'


class SourceSnapshotTests(SelftestBase):
    def test_the_snapshot_line_names_a_submodule_it_left_out(self):
        """#800: a gitlink in the Hermes checkout is skipped, and selftest says so."""
        with mock.patch.object(trusted_turn, "_safe_code_snapshot",
                               side_effect=lambda source, dest: dest.mkdir() or ["vendor/sub"]):
            rc, text = self.run_selftest(pr=7)
        self.assertEqual(rc, 0, text)
        (line,) = [line for line in text.splitlines() if "committed source snapshot" in line]
        self.assertIn("1 submodule(s) not exported", line)
        self.assertIn("vendor/sub", line)


class BuildCheckTests(SelftestBase):
    """Step 5 (cont.): whether the seat can build the PR head (issue #51)."""

    def sandbox(self, rc):
        self.sandbox_calls = []

        def run(**kwargs):
            if "cargo metadata" not in " ".join(kwargs["entry"]):
                return self.fx.contained_run(**kwargs)
            self.sandbox_calls.append(kwargs)
            return subprocess.CompletedProcess([], rc, "", "" if rc == 0 else
                                               "error: no matching package named `x` found")
        return mock.patch.object(contained, "run", side_effect=run)

    def test_not_a_rust_head_skips(self):
        rc, text = self.run_selftest(pr=7)
        self.assertEqual(rc, 0, text)
        self.assertIn("build:deps", text)
        self.assertIn("nothing to prefetch", text)

    def test_prefetched_head_that_resolves_offline_passes(self):
        self.head_files = {"Cargo.toml": "[package]\n", "Cargo.lock": PATH_ONLY_LOCK}
        with self.sandbox(0):
            rc, text = self.run_selftest(pr=7)
        self.assertEqual(rc, 0, text)
        self.assertRegex(text, r"✅ build:rust:fetch\b")
        self.assertRegex(text, r"✅ build:rust\b.*the seat can build")
        [call] = self.sandbox_calls
        self.assertEqual(list(call["dependency_caches"]), ["rust"])
        self.assertIn("--offline", call["entry"][-1])
        self.assert_reads_only()

    def test_an_npm_head_is_installed_as_the_seat_is_told_to(self):
        # #3200: the seat's own command, with the npm cache alone; a failure is a warning.
        self.head_files = {"package.json": "{}", "package-lock.json": json.dumps(
            {"lockfileVersion": 3, "packages": {"": {}}})}
        calls = []

        def run(rc, **kwargs):
            if not kwargs["entry"][-1].startswith(contained.NPM_MOUNT):
                return self.fx.contained_run(**kwargs)
            calls.append(kwargs)
            return subprocess.CompletedProcess([], rc, "", "npm error code EUSAGE\nnpm error A "
                                               "complete log of this run can be found in: /tmp/x")
        for rc, said in ((0, r"✅ build:npm\b.*the seat can install"),
                         (1, r"build:npm\b.*rc=1\): npm error code EUSAGE")):
            with self.subTest(rc=rc), \
                    mock.patch.object(npm_prefetch, "_has_npm", return_value=True), \
                    mock.patch.object(contained, "run", side_effect=functools.partial(run, rc)):
                status, text = self.run_selftest(pr=7)
                self.assertEqual(status, 0, text)
                self.assertRegex(text, r"✅ build:npm:fetch\b")
                self.assertRegex(text, said)
                self.assertEqual(list(calls[-1]["dependency_caches"]), ["npm"])
                self.assertRegex(calls[-1]["entry"][-1], r"/heads/[0-9a-f]{32}/install$")

    def test_a_python_head_is_installed_as_the_seat_is_told_to(self):
        # #3202: as for npm; the sandbox is asked which Python it runs, and PyPI for the files.
        self.head_files = {"requirements.txt": "a==1.0\n"}
        body = b"a wheel"
        found = wheels.File("a-1.0-py3-none-any.whl", f"https://{wheels.FILES}/a",
                            hashlib.sha256(body).hexdigest(), None, len(body))

        def fetched(_url, _integrity, directory, name, **_kwargs):
            (directory / name).write_bytes(body)
        calls = []

        def run(rc, **kwargs):
            if not kwargs["entry"][-1].startswith(contained.PYTHON_MOUNT):
                return self.fx.contained_run(**kwargs)
            calls.append(kwargs)
            return subprocess.CompletedProcess([], rc, "", "ERROR: a is not a valid wheel\n")
        for rc, said in ((0, r"✅ build:python\b.*the seat can install"),
                         (1, r"build:python\b.*rc=1\): ERROR: a is not a valid wheel")):
            with self.subTest(rc=rc), \
                    mock.patch.object(deps, "seat_python", return_value=Target("3.12.7")), \
                    mock.patch.object(wheels, "release_files", return_value=(found,)), \
                    mock.patch.object(deps_fetch, "fetch", side_effect=fetched), \
                    mock.patch.object(contained, "run", side_effect=functools.partial(run, rc)):
                status, text = self.run_selftest(pr=7)
                self.assertEqual(status, 0, text)
                self.assertRegex(text, r"✅ build:python:fetch\b")
                self.assertRegex(text, said)
                self.assertEqual(list(calls[-1]["dependency_caches"]), ["python"])
                self.assertRegex(calls[-1]["entry"][-1], r"/heads/[0-9a-f]{32}/install$")

    def test_prefetched_but_unresolvable_offline_fails(self):
        self.head_files = {"Cargo.toml": "[package]\n", "Cargo.lock": PATH_ONLY_LOCK}
        with self.sandbox(101):
            rc, text = self.run_selftest(pr=7)
        self.assertEqual(rc, 1)
        self.assertRegex(text, r"❌ build:rust\b")

    def test_refused_prefetch_warns_and_the_seat_cannot_build(self):
        self.head_files = {"Cargo.toml": "[package]\n", "Cargo.lock": GIT_LOCK}
        with self.sandbox(101):
            rc, text = self.run_selftest(pr=7)
        self.assertEqual(rc, 0, text)                 # turns still run; the seat is told
        self.assertIn("build:rust:fetch", text)
        self.assertIn("non-crates.io", text)
        self.assertRegex(text, r"⚠️ +build:rust\b.*cannot build")
        self.assertEqual(self.sandbox_calls[0]["dependency_caches"], {})


class LiveTurnTests(SelftestBase):
    def agent(self, verdict="REQUEST_CHANGES", body=None, extra=None):
        body = body if body is not None else f"F1: src/lib.rs:1: needs a test.\nNot verified: nothing\nleaked? {SECRETS['fixer']}"

        def run(**kwargs):
            if "broker_socket_dir" not in kwargs:        # step 2's probe
                return self.fx.contained_run(**kwargs)
            sock = str(pathlib.Path(kwargs["broker_socket_dir"]) / "broker.sock")
            self.query_text = pathlib.Path(kwargs["query"]).read_text()
            self.caches = kwargs.get("dependency_caches")
            self.staged_diff = (pathlib.Path(kwargs["review_dir"]) / "pr.diff").read_text()
            if extra:
                self.extra_answer = self.raw_request(sock, extra)
            self.answer = broker_ipc.request("review", verdict=verdict, body=body, socket_path=sock)
            return subprocess.CompletedProcess([], 0, "agent done", "")
        return run

    @staticmethod
    def raw_request(sock, payload):
        import socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(sock)
            conn.sendall(json.dumps(payload).encode() + b"\n")
            return json.loads(broker_ipc._read_line(conn, broker_ipc.MAX_REQUEST))

    def live(self, agent):
        with mock.patch.object(contained, "run", side_effect=agent), \
             mock.patch.object(broker, "perform", side_effect=AssertionError("perform called")), \
             mock.patch.object(review_receipt, "submit", side_effect=AssertionError("submit called")):
            return self.run_selftest(pr=7, live_turn=True, timeout=30)

    def test_live_turn_prints_the_would_be_review_and_posts_nothing(self):
        rc, text = self.live(self.agent())
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.answer, {"ok": True, "result": {"accepted": True}})
        self.assertIn("the agent would submit REQUEST_CHANGES (authorized); NOT posted", text)
        self.assertIn("│ F1: src/lib.rs:1: needs a test.", text)
        self.assertIn("✅ turn:reviewer", text)
        # The live turn stages the same bounded diff the production worker does (#50).
        self.assertIn("+++ b/src/lib.rs\n@@ -1 +1 @@\n-old\n+new", self.staged_diff)
        self.assert_no_secrets(text)                     # even inside the model's body
        self.assert_reads_only()
        self.assertFalse((pathlib.Path(self.fx.loop["state_dir"]) / "broker-audit.jsonl").exists())

    def test_live_turn_held_for_a_person_passes_and_holds_nothing(self):
        # A human_paths head (#478): the would-be APPROVE is left to a person. That is the loop
        # working, not a denial, and a no-write run sets no hold.
        def turn(loop, scope, **kwargs):
            kwargs["observed"]["submissions"] = [{"verdict": "APPROVE", "body": "ok",
                                                  "authorized": False, "denial": "",
                                                  "held": "it touches .github/ci.yml"}]
            return 0
        with mock.patch.object(trusted_turn, "run_turn", side_effect=turn):
            rc, text = self.run_selftest(pr=7, live_turn=True, timeout=30)
        self.assertEqual(rc, 0, text)
        self.assertIn("would submit APPROVE (held for a person: it touches .github/ci.yml)", text)
        self.assertIn("✅ turn:reviewer", text)

    def test_live_turn_denied_verdict_fails(self):
        self.fx.pr["draft"] = True
        rc, text = self.live(self.agent())
        self.assertEqual(rc, 1)
        self.assertIn("turn:reviewer", text)
        self.assert_reads_only()

    def test_sandbox_cannot_switch_the_broker_mode(self):
        rc, text = self.live(self.agent(extra={"operation": "review", "verdict": "APPROVE",
                                               "body": "x", "no_write": False}))
        self.assertEqual(self.extra_answer, {"ok": False, "error": "unsupported request fields"})
        self.assertEqual(rc, 0, text)
        self.assert_reads_only()

    def test_unbuildable_head_tells_the_reviewer_to_judge_by_reading(self):
        self.head_files = {"Cargo.toml": "[package]\n", "Cargo.lock": GIT_LOCK}
        rc, text = self.live(self.agent())
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.caches, {})
        self.assertIn("Rust: dependencies are NOT available in this sandbox", self.query_text)
        self.assertIn("not by itself a reason to request changes", self.query_text)
        # The host note sits ahead of the PR records a PR author can shape, and just above "This
        # round" (#1649), so what comes before it stays the same in every round.
        note, this_round = (self.query_text.index(s) for s in (
            "Build environment (host-checked", "## This round"))
        self.assertNotIn("\n## ", self.query_text[note:this_round])   # the note, nothing else
        self.assertLess(this_round, self.query_text.index("## The change under review"))
        self.assertNotIn("Build environment (host-checked", self.query_text[:note])
        self.assertEqual(self.query_text.count("Build environment (host-checked"), 1)

    def test_buildable_head_mounts_the_cache(self):
        self.head_files = {"Cargo.toml": "[package]\n", "Cargo.lock": PATH_ONLY_LOCK}
        rc, text = self.live(self.agent())
        self.assertEqual(rc, 0, text)
        self.assertEqual(list(self.caches), ["rust"])
        self.assertIn("dependencies are available offline", self.query_text)

    def test_cli_requires_pr_for_live_turn(self):
        args = argparse.Namespace(loop="demo", pr=None, no_model=False, live_turn=True, timeout=120)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.cmd_selftest(args), 2)
        self.assertIn("--pr", out.getvalue())
        args = argparse.Namespace(loop="demo", pr=7, no_model=True, live_turn=True, timeout=120)
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(cli.cmd_selftest(args), 2)


class NoWriteBrokerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp" if os.access("/tmp", os.W_OK) else None)
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.root.chmod(0o700)
        self.fx = Fixture(self.root)
        self.scope = broker_ipc.RunScope("acme/widgets", 7, HEAD, "reviewer", "fix-7")
        self.api_calls = []

        def api(loop, path, method="GET", body=None, login=None):
            self.api_calls.append((method, path))
            if method != "GET":
                raise AssertionError("POST attempted")
            return self.fx.fetch(loop, path, method, body, login)[0]
        patch = mock.patch.object(gh, "api", side_effect=_ci_green.green(api))
        patch.start()
        self.addCleanup(patch.stop)
        _pr_files.listed(self)          # #538: a file list outside the Interactions paths

    def serve(self, **kwargs):
        server = broker_ipc.RunBroker(self.fx.loop, self.scope, self.root, **kwargs)
        server.__enter__()
        self.addCleanup(server.close)
        broker_ipc.serve_in_thread(server)
        return server

    def test_no_write_records_and_never_posts(self):
        server = self.serve(require_receipt=True, no_write=True)
        with mock.patch.object(broker, "perform", side_effect=AssertionError), \
             mock.patch.object(review_receipt, "submit", side_effect=AssertionError):
            answer = broker_ipc.request("review", verdict="APPROVE", body="LGTM\nNot verified: nothing",
                                        socket_path=str(server.socket_path))
            again = broker_ipc.request("review", verdict="APPROVE", body="LGTM\nNot verified: nothing",
                                       socket_path=str(server.socket_path))
        self.assertTrue(answer["ok"])
        self.assertEqual(again, {"ok": False, "error": "run capability already used"})
        self.assertEqual(server.recorded[0]["verdict"], "APPROVE")
        self.assertTrue(server.recorded[0]["authorized"])
        self.assertTrue(server.completed)
        self.assertEqual({m for m, _ in self.api_calls}, {"GET"})
        self.assertFalse((self.root / "state" / "broker-audit.jsonl").exists())

    def test_no_write_refuses_other_operations(self):
        server = self.serve(no_write=True)
        for operation in ("request_review", "ruling"):
            answer = broker_ipc.request(operation, verdict="", body="",
                                        socket_path=str(server.socket_path))
            self.assertEqual(answer, {"ok": False, "error": "operation out of scope"})
        answer = broker_ipc.request("push", manifest={}, socket_path=str(server.socket_path))
        self.assertEqual(answer, {"ok": False, "error": "operation out of scope"})
        self.assertEqual(server.recorded, [])

    def test_flag_is_host_only(self):
        server = self.serve()
        self.assertFalse(server.no_write)
        with self.assertRaises(AttributeError):
            server.no_write = True
        # The socket protocol has no field for it: the client cannot send one ...
        import inspect
        self.assertNotIn("no_write", inspect.signature(broker_ipc.request).parameters)
        # ... and a hand-built request carrying it is refused before any GitHub call.
        with mock.patch.object(broker, "perform", side_effect=AssertionError):
            answer = LiveTurnTests.raw_request(str(server.socket_path),
                                               {"operation": "review", "verdict": "APPROVE",
                                                "body": "x", "no_write": True})
        self.assertEqual(answer, {"ok": False, "error": "unsupported request fields"})
        self.assertEqual(self.api_calls, [])
        for role in ("fixer", "adjudicator"):
            with self.assertRaises(ValueError):
                broker_ipc.RunBroker(self.fx.loop, self.scope.__class__(
                    "acme/widgets", 7, HEAD, role, "fix-7"), self.root, no_write=True)
        with self.assertRaises(ValueError):
            broker_ipc.RunBroker(self.fx.loop, self.scope, self.root, no_write="yes")

    def test_run_turn_rejects_no_write_for_other_roles(self):
        scope = broker_ipc.RunScope("acme/widgets", 7, HEAD, "fixer", "fix-7")
        with self.assertRaises(trusted_turn.TurnDenied):
            trusted_turn.run_turn(self.fx.loop, scope, source=self.root, venv=self.root,
                                  runtime=self.root, rust=self.root, upstream="https://x/v1/chat/completions",
                                  key="k", model="m", prompt="p", no_write=True)


class GitHubWriteWordingTests(SelftestBase):
    """Reads only unless --ping is set; --ping is named as the write (#810)."""

    def header(self, **kwargs):
        with mock.patch.object(selftest, "check_hook_signatures"):
            rc, text = self.run_selftest(model=False, **kwargs)
        return text.splitlines()[0]

    def test_header_says_nothing_is_posted_without_ping(self):
        line = self.header()
        self.assertIn("reads only, nothing is posted", line)
        self.assertNotIn("--ping", line)

    def test_header_names_ping_as_the_write_when_set(self):
        line = self.header(ping=True)
        self.assertIn("--ping", line)
        self.assertNotIn("nothing is posted", line)

    def test_cli_help_and_docstring_do_not_claim_never_writes(self):
        captured = {}

        class Ctx:
            def register_cli_command(self, name, help_text, setup, description=""):
                captured["setup"] = setup
        cli.register_cli(Ctx())
        parser = argparse.ArgumentParser()
        captured["setup"](parser)
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        help_text = next(a.help for a in sub._choices_actions if a.dest == "selftest")
        self.assertNotIn("never writes", help_text)
        self.assertIn("--ping", help_text)
        for text in (cli.cmd_selftest.__doc__, selftest.__doc__):
            self.assertNotIn("never writes to GitHub", text)
            self.assertIn("--ping", text)
        self.assertNotIn("**no step writes to GitHub**", selftest.__doc__)


class RegistrationTests(unittest.TestCase):
    def test_selftest_subcommand_is_registered(self):
        captured = {}

        class Ctx:
            def register_cli_command(self, name, help_text, setup, description=""):
                captured["setup"] = setup
        cli.register_cli(Ctx())
        parser = argparse.ArgumentParser()
        captured["setup"](parser)
        args = parser.parse_args(["selftest", "--loop", "demo", "--pr", "7", "--live-turn"])
        self.assertIs(args.func.__wrapped__, cli.cmd_selftest)
        # No selftest-only default: None means "the loop's reviewer turn budget" (#49).
        self.assertEqual((args.pr, args.live_turn, args.no_model, args.timeout), (7, True, False, None))
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            parser.parse_args(["selftest"])  # --loop is required



class _FakeProbeInference:
    host, profile, origin, key = "models.example", "vex", "profile", "k"
    model, upstream, proxy_model = "m", "https://models.example/v1", "m"

    def __init__(self, mode):
        self.api_mode = mode

    def describe(self):
        return f"fake model [{self.api_mode}]"

    def credential_provider(self):
        return None


class ProbeReasoningReply(unittest.TestCase):
    """``model:completion`` over both wires: reasoning-only passes, truly empty warns."""

    CASES = {
        "chat_completions": {
            "reasoning_content": {"choices": [{"message": {"content": "", "reasoning_content": "hm"}}]},
            "usage": {"choices": [{"message": {"content": None}}],
                      "usage": {"completion_tokens_details": {"reasoning_tokens": 16}}},
            "empty": {"choices": [{"message": {"content": ""}}],
                      "usage": {"completion_tokens": 0}},
        },
        "anthropic_messages": {
            "thinking": {"content": [{"type": "thinking", "thinking": "hm"}]},
            "usage": {"content": [], "usage": {"output_tokens": 16, "reasoning_tokens": 16}},
            "empty": {"content": [], "usage": {"output_tokens": 0}},
        },
    }

    def probe(self, mode, payload):
        class Conn:
            def __init__(self, *a):
                pass

            def request(self, *a, **kw):
                pass

            def getresponse(self):
                return mock.Mock(status=200, read=lambda n: json.dumps(payload).encode(),
                                 getheader=lambda *a: "application/json")

            def close(self):
                pass

        capability = mock.MagicMock()
        capability.__enter__.return_value = mock.Mock(socket_path="/x", contract=mock.Mock(local_path="/p"))
        out = io.StringIO()
        report = selftest.Report(out)
        with mock.patch.object(inference_proxy, "InferenceCapability", return_value=capability), \
                mock.patch.object(inference_proxy, "_UnixHTTP", Conn):
            selftest_inference._one_completion(report, "reviewer", _FakeProbeInference(mode))
        return report.results[-1], out.getvalue()

    def test_reasoning_only_replies_pass_and_empty_ones_warn(self):
        for mode, cases in self.CASES.items():
            for kind, payload in cases.items():
                with self.subTest(mode=mode, kind=kind):
                    (_, _, status, detail, _), _ = self.probe(mode, payload)
                    if kind == "empty":
                        self.assertEqual(status, selftest.WARN)
                        self.assertIn("reply is empty", detail)
                    else:
                        self.assertEqual(status, selftest.PASS)
                        self.assertIn("reasoning only", detail)

    def test_streamed_reasoning_only_replies_pass(self):
        chat = ('data: {"choices": [{"delta": {"reasoning_content": "hm"}}]}\n\ndata: [DONE]\n\n')
        messages = ('event: content_block_start\ndata: {"type": "content_block_start", '
                    '"content_block": {"type": "thinking"}}\n\n'
                    'event: message_stop\ndata: {"type": "message_stop"}\n\n')
        for mode, stream in (("chat_completions", chat), ("anthropic_messages", messages)):
            with self.subTest(mode):
                self.assertEqual(
                    selftest_inference.probe_reply(mode, "text/event-stream", stream.encode()),
                    ("", True))

    @staticmethod
    def sse(*events):
        return "".join(f"event: {e.get('type', 'chunk')}\ndata: {json.dumps(e)}\n\n"
                       for e in events).encode()

    def test_each_streamed_and_codex_reasoning_form_passes_and_its_empty_twin_does_not(self):
        stop = {"type": "message_stop"}
        done = {"type": "response.completed", "response": {"status": "completed"}}
        chunk = {"choices": [{"delta": {"content": ""}}]}
        cases = {
            # name: (mode, content type, body with reasoning, same shape without reasoning)
            "chat stream usage": (
                "chat_completions", "text/event-stream",
                self.sse(chunk, {"choices": [], "usage": {"completion_tokens_details": {"reasoning_tokens": 9}}}),
                self.sse(chunk, {"choices": [], "usage": {"completion_tokens_details": {"reasoning_tokens": 0}}})),
            "anthropic stream usage": (
                "anthropic_messages", "text/event-stream",
                self.sse({"type": "message_delta", "usage": {"output_tokens_details": {"reasoning_tokens": 9}}}, stop),
                self.sse({"type": "message_delta", "usage": {"output_tokens": 0}}, stop)),
            "anthropic thinking_delta": (
                "anthropic_messages", "text/event-stream",
                self.sse({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hm"}}, stop),
                self.sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": ""}}, stop)),
            "anthropic redacted_thinking block": (
                "anthropic_messages", "application/json",
                json.dumps({"content": [{"type": "redacted_thinking", "data": "x"}]}).encode(),
                json.dumps({"content": [{"type": "tool_use"}]}).encode()),
            "codex stream reasoning delta": (
                "codex_responses", "text/event-stream",
                self.sse({"type": "response.reasoning_summary_text.delta", "delta": "hm"}, done),
                self.sse({"type": "response.reasoning_summary_text.delta", "delta": " "}, done)),
            "codex stream usage": (
                "codex_responses", "text/event-stream",
                self.sse({"type": "response.completed", "response": {"usage": {
                    "output_tokens_details": {"reasoning_tokens": 9}}}}),
                self.sse({"type": "response.completed", "response": {"usage": {
                    "output_tokens_details": {"reasoning_tokens": 0}}}})),
            "codex json reasoning item": (
                "codex_responses", "application/json",
                json.dumps({"output": [{"type": "reasoning", "summary": []}]}).encode(),
                json.dumps({"output": []}).encode()),
        }
        for name, (mode, label, reasoning, plain) in cases.items():
            with self.subTest(name):
                self.assertEqual(selftest_inference.probe_reply(mode, label, reasoning), ("", True))
                self.assertEqual(selftest_inference.probe_reply(mode, label, plain), ("", False))

    def test_a_streamed_reasoning_only_reply_passes_through_the_completion_check(self):
        stream = self.sse({"type": "content_block_delta",
                           "delta": {"type": "thinking_delta", "thinking": "hm"}},
                          {"type": "message_stop"})
        plain = self.sse({"type": "message_stop"})

        class Conn:
            body = stream

            def __init__(self, *a):
                pass

            def request(self, *a, **kw):
                pass

            def getresponse(self):
                return mock.Mock(status=200, read=lambda n: Conn.body,
                                 getheader=lambda *a: "text/event-stream")

            def close(self):
                pass

        capability = mock.MagicMock()
        capability.__enter__.return_value = mock.Mock(socket_path="/x", contract=mock.Mock(local_path="/p"))
        for body, want, text in ((stream, selftest.PASS, "reasoning only"),
                                 (plain, selftest.WARN, "reply is empty")):
            Conn.body = body
            report = selftest.Report(io.StringIO())
            with mock.patch.object(inference_proxy, "InferenceCapability", return_value=capability), \
                    mock.patch.object(inference_proxy, "_UnixHTTP", Conn):
                selftest_inference._one_completion(report, "reviewer",
                                                   _FakeProbeInference("anthropic_messages"))
            self.assertEqual(report.results[-1][2], want)
            self.assertIn(text, report.results[-1][3])


class ProbeAnswer(unittest.TestCase):
    def test_a_codex_stream_labelled_json_is_still_an_answer(self):
        from diaktoros import selftest_inference as st
        events = [{'type': 'response.output_text.delta', 'delta': 'OK'},
                  {'type': 'response.completed', 'response': {'status': 'completed'}}]
        stream = ''.join('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n'
                         for e in events).encode()
        for label in ('application/json', '', 'text/event-stream'):
            with self.subTest(label=label):
                self.assertEqual(st.probe_answer('codex_responses', label, stream), 'OK')
        # Plain JSON is still read as JSON, and junk is still not an answer.
        body = json.dumps({'output': [{'type': 'message', 'content': [{'text': 'OK'}]}]}).encode()
        self.assertEqual(st.probe_answer('codex_responses', 'application/json', body), 'OK')
        self.assertIsNone(st.probe_answer('codex_responses', 'application/json', b'<html>'))


def _top_level_names(path: pathlib.Path, imports: bool = False) -> set[str]:
    """Module-level defs, classes and assignment targets (#2532); with ``imports``, what imports bind (#2705)."""
    names = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(n.id for target in targets for n in ast.walk(target)
                         if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
        elif imports and isinstance(node, (ast.Import, ast.ImportFrom)):
            core = isinstance(node, ast.ImportFrom) and (node.level, node.module) in {(1, "selftest"), (0, "diaktoros.selftest")}
            names.update(n.split(".")[0] for a in node.names for n in {a.asname or a.name, *[a.name] * core})
    return names


INFERENCE_CORE = ROOT / "diaktoros" / "selftest.py"     # tests/test_selftest_guards.py swaps these
INFERENCE_OWN = ROOT / "diaktoros" / "selftest_inference.py"


class InferenceStepModule(unittest.TestCase):
    def test_the_inference_step_lives_only_in_its_module(self):
        # Step 3 left selftest.py for selftest_inference.py at selftest's size limit. One home
        # each, so a caller or a patch on the old selftest.<name> fails loudly instead of
        # missing the code.
        own = _top_level_names(ROOT / "diaktoros" / "selftest_inference.py")
        for name in ("check_seats", "check_model", "probe_reply", "_one_completion"):
            self.assertIn(name, own)
        self.assertIs(selftest.selftest_inference, selftest_inference)
        self.assertEqual(sorted(name for name in own if hasattr(selftest, name)), [])

    def test_the_inference_step_reads_the_selftest_core_through_selftest(self):
        # So a patch of a core name on selftest (Report, PASS…) reaches step 3 too: nothing of
        # the core is defined again, or imported by name, in selftest_inference (both import json).
        core = _top_level_names(INFERENCE_CORE)
        own = _top_level_names(INFERENCE_OWN, imports=True)
        self.assertIn("Report", core)
        self.assertIn("PASS", core)
        self.assertEqual(sorted(core & own), [])


if __name__ == "__main__":
    unittest.main()


class ClaudeConfigDirProbe(unittest.TestCase):
    def test_configured_claude_dirs_are_host_secret_paths(self):
        env = {"CLAUDE_CONFIG_DIR": "/cfg/a", "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": "/cfg/b"}
        with mock.patch.dict(os.environ, env):
            paths = selftest.host_secret_paths({"id": "x"}, {}, pathlib.Path("/rt.json"))
        self.assertIn("/cfg/a", paths)
        self.assertIn("/cfg/b", paths)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            os.environ.pop("CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR", None)
            self.assertNotIn("/cfg/a", selftest.host_secret_paths({"id": "x"}, {}, pathlib.Path("/rt.json")))


class OnboardingRecordTests(SelftestBase):
    """#1617: selftest records its stages in the onboarding record, through ``selftest.run``."""

    def stored(self):
        from diaktoros import onboarding
        return onboarding._load(self.fx.loop)

    def live_turn_passes(self, report, loop, settings, pr, timeout, reviewer=None):
        report.add("live-turn", "turn:reviewer", selftest.PASS, "isolated turn submitted COMMENT")

    def profile_seats(self, profile, seat, settings):
        """Seats that resolve from their profile (a legacy fallback is a WARN, never a pass)."""
        from diaktoros import seat_model
        return seat_model.SeatInference(seat, profile, "profile", "prov", "tiny-model",
                                        self.fx.settings["upstream"], MODEL_KEY)

    def test_a_full_run_records_identities_loop_and_model(self):
        rc, text = self.run_selftest(pr=7, resolver=self.profile_seats)
        self.assertEqual(rc, 0, text)
        stored = self.stored()
        for stage in ("identities", "loop", "model"):
            self.assertEqual(stored[stage]["status"], "passed", (stage, stored))
        self.assertNotIn("live_turn", stored)         # no live turn ran
        self.assertNotIn("armed", stored)             # selftest never owns the hooks
        self.assert_no_secrets(json.dumps(stored))

    def test_no_model_records_model_skipped_never_passed(self):
        rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 0, text)
        stored = self.stored()
        self.assertEqual(stored["model"]["status"], "skipped", stored)
        self.assertEqual(stored["identities"]["status"], "passed")
        self.assertEqual(stored["loop"]["status"], "passed")

    def test_a_failing_check_records_its_stage_failed(self):
        self.fx.ids["fixer"] = self.fx.ids["reviewer"]        # one principal behind two seats
        rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1, text)
        self.assertEqual(self.stored()["identities"]["status"], "failed")

    def test_a_live_turn_on_a_pr_records_live_turn_with_its_head(self):
        with mock.patch.object(selftest, "run_live_turn", side_effect=self.live_turn_passes):
            rc, text = self.run_selftest(pr=7, live_turn=True, timeout=30)
        self.assertEqual(rc, 0, text)
        entry = self.stored()["live_turn"]
        self.assertEqual(entry["status"], "passed", entry)
        self.assertEqual(entry["pr"], 7)

    def test_a_skipped_live_turn_records_nothing_for_live_turn(self):
        def skipped(report, *args, **kwargs):
            report.add("live-turn", "turn:reviewer", selftest.SKIP, "no usable runtime")
        with mock.patch.object(selftest, "run_live_turn", side_effect=skipped):
            self.run_selftest(pr=7, live_turn=True, timeout=30)
        self.assertNotIn("live_turn", self.stored())

    def test_an_unreadable_pr_records_no_live_turn(self):
        self.fx.pr = None
        with mock.patch.object(selftest, "run_live_turn", side_effect=self.live_turn_passes):
            self.run_selftest(pr=7, live_turn=True, timeout=30)
        self.assertNotIn("live_turn", self.stored())

    def test_a_failed_record_write_leaves_the_result_and_says_so(self):
        _, clean = self.run_selftest(pr=7)
        from diaktoros import onboarding
        with mock.patch.object(onboarding, "record", side_effect=OSError("disk full")):
            rc, text = self.run_selftest(pr=7)
        self.assertEqual(rc, 0, text)
        self.assertIn("the identities stage could not be recorded", text)
        self.assertIn("disk full", text)
        self.assertIn("✅ the isolated path is ready", text)

    def test_a_token_rotated_during_the_run_is_not_recorded_as_checked(self):
        # #1714 review F1: identities are checked, then the PAT changes before the record is
        # written. The pass belongs to the old token: never current for the new one.
        from diaktoros import onboarding
        real = selftest.check_identities
        token = pathlib.Path(self.fx.loop["tokens"]["reviewer"])

        def check_then_rotate(report, loop):
            real(report, loop)
            token.write_text("ghp_" + "N" * 36 + "\n")
        with mock.patch.object(selftest, "check_identities", side_effect=check_then_rotate):
            rc, text = self.run_selftest(model=False)
        # #1714 review F3: the checks passed for the old token, so the run itself fails.
        self.assertEqual(rc, 1, text)
        self.assertIn("inputs:changed", text)
        self.assertIn("changed while the checks ran: identities", text)
        self.assertNotIn("the isolated path is ready", text)
        stored = self.stored()
        self.assertEqual(stored["identities"]["status"], "failed", stored)
        self.assertEqual(stored["identities"]["fingerprint"], "")
        rows = onboarding.read(self.fx.loop, runtime_file=self.fx.runtime_file)
        self.assertNotEqual(rows["identities"], "passed")
        self.assertEqual(stored["loop"]["status"], "passed")   # its inputs did not change

    def test_a_token_rotated_during_selftest_stops_setup_before_arming(self):
        # #1714 review F3: setup's check step runs the real selftest (doctor stubbed); a PAT
        # rotated after the identity check must stop setup before it can arm.
        from diaktoros.cli import setup_command
        real = selftest.check_identities
        token = pathlib.Path(self.fx.loop["tokens"]["reviewer"])

        def check_then_rotate(report, loop):
            real(report, loop)
            token.write_text("ghp_" + "S" * 36 + "\n")

        def verb(name, *argv):
            return self.run_selftest(model=False)[0] if name == "selftest" else 0
        out = io.StringIO()
        with mock.patch.object(selftest, "check_identities", side_effect=check_then_rotate), \
                mock.patch.object(setup_command, "_verb", side_effect=verb), \
                mock.patch.object(setup_command.config, "load_id", return_value=self.fx.loop), \
                mock.patch("sys.stdout", out):
            stop = setup_command._setup_checks(self.fx.loop["repo"], self.fx.loop["id"],
                                               scheduled=True, runtime_ok=True)
        self.assertEqual(stop, 1, out.getvalue())
        self.assertIn("setup stopped before arming", out.getvalue())

    def test_a_failed_host_check_of_step_6_keeps_the_loop_stage_from_passed(self):
        # #1718: setup skips `selftest --no-model` while identities, loop and model are
        # current, so a FAIL in the watchdog's cron job, its shim, the state directory or the
        # observer route must keep the loop stage from `passed`, or the next setup exits 0.
        for name in ("cron:job", "cron:shim", "state_dir", "observer"):
            with self.subTest(name=name):
                def broken(report, loop, *args, failing=name, **kwargs):
                    report.add("ledger", "ledger", selftest.PASS, "ok", "")
                    report.add("ledger", failing, selftest.FAIL, "broken", "")
                with mock.patch.object(selftest, "check_ledger", side_effect=broken):
                    rc, text = self.run_selftest(model=False)
                self.assertEqual(rc, 1, text)
                entry = self.stored()["loop"]
                self.assertEqual(entry["status"], "failed", entry)
                self.assertEqual(entry["checks"][name], "fail")

    def test_a_failed_seat_check_under_no_model_keeps_the_model_stage_from_skipped(self):
        # #2588 F2: --no-model asks for model `skipped`, but check_seats still runs; a seat that
        # failed to resolve only during that check (a transient error) must store model failed.
        from diaktoros import selftest_inference

        def broken(report, loop, settings, resolver=None):
            report.add("runtime", "seat:fixer", selftest.FAIL, "transient", "")
            return {}
        with mock.patch.object(selftest_inference, "check_seats", side_effect=broken):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1, text)
        entry = self.stored()["model"]
        self.assertEqual(entry["status"], "failed", entry)
        self.assertEqual(entry["checks"]["seat:fixer"], "fail")

    def test_a_failed_hook_signature_keeps_the_loop_stage_from_passed(self):
        # #1714 review F2: the recheck a changed host triggers fails on the hook signature; the
        # next setup must not read the loop stage as covered.
        def bad_signature(report, loop, **kwargs):
            report.add("hooks", "hooks:signature", selftest.FAIL, "no repo hook posts here", "")
        with mock.patch.object(selftest, "check_hook_signatures", side_effect=bad_signature):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1, text)
        entry = self.stored()["loop"]
        self.assertEqual(entry["status"], "failed", entry)
        self.assertEqual(entry["checks"]["hooks:signature"], "fail")
        self.assertEqual(self.stored()["identities"]["status"], "passed")

    def test_a_failed_record_write_keeps_a_failing_exit_code(self):
        self.fx.ids["fixer"] = self.fx.ids["reviewer"]
        from diaktoros import onboarding
        with mock.patch.object(onboarding, "record", side_effect=ValueError("boom")):
            rc, text = self.run_selftest(model=False)
        self.assertEqual(rc, 1, text)
        self.assertIn("could not be recorded", text)

    def test_the_loop_file_and_fixer_push_setting_are_untouched(self):
        from diaktoros import config
        before = json.dumps(self.fx.loop, sort_keys=True)
        enabled = config.unattended_fixer_push_enabled(self.fx.loop)
        self.run_selftest(pr=7)
        self.assertEqual(json.dumps(self.fx.loop, sort_keys=True), before)
        self.assertEqual(config.unattended_fixer_push_enabled(self.fx.loop), enabled)

    def test_a_failed_prompt_is_not_a_live_turn_and_keeps_an_earlier_entry(self):
        # run_live_turn reports turn:prompt FAIL and returns before any turn starts (#1621 F1).
        from diaktoros import onboarding
        from diaktoros.run_supervisor import pr_facts
        onboarding.record(self.fx.loop, "live_turn", onboarding.PASSED, "earlier", "earlier run",
                          checks=[("turn:reviewer", "pass")], pr=(7, "e" * 40),
                          runtime_file=self.fx.runtime_file, secrets=[MODEL_KEY])
        earlier = self.stored()["live_turn"]
        with mock.patch.object(pr_facts, "pr_change", side_effect=RuntimeError("no diff")):
            rc, text = self.run_selftest(pr=7, live_turn=True, timeout=30)
        self.assertIn("turn:prompt", text)
        entry = self.stored()["live_turn"]      # other stages may invalidate it; it is not rewritten
        self.assertEqual((entry["command"], entry["summary"], entry["at"]),
                         (earlier["command"], earlier["summary"], earlier["at"]))
        onboarding.path(self.fx.loop).unlink()                 # and with no earlier entry
        with mock.patch.object(pr_facts, "pr_change", side_effect=RuntimeError("no diff")):
            self.run_selftest(pr=7, live_turn=True, timeout=30)
        self.assertNotIn("live_turn", self.stored())
        self.assertIn("identities", self.stored())             # the rest was still recorded

    def test_fixer_push_setting_survives_a_recording_selftest_on_disk(self):
        import shutil
        from diaktoros import config
        for value in (True, False):
            with self.subTest(unattended_fixer_push=value):
                cfg = pathlib.Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
                self.addCleanup(shutil.rmtree, cfg, True)
                loop = {**self.fx.loop, "unattended_fixer_push": value}
                file = cfg / "demo.json"
                file.write_text(json.dumps(loop, sort_keys=True))
                before = file.read_bytes()
                out = io.StringIO()
                with mock.patch.dict(os.environ, {"DIAKTOROS_CONFIG_DIR": str(cfg)}):
                    selftest.run(loop, pr=7, out=out)
                self.assertIn("identities", self.stored(), out.getvalue())   # it really recorded
                self.assertEqual(file.read_bytes(), before)
                self.assertIs(json.loads(file.read_text())["unattended_fixer_push"], value)
                self.assertIs(config.unattended_fixer_push_enabled(loop), value)
                self.assertNotIn("unattended_fixer_push", json.dumps(self.stored()))
