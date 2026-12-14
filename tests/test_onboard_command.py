"""#1599 (part 2 of #677): ``hermes dk onboard`` shows the onboarding record and the next command.

Driven through ``cmd_onboard`` (the parser's own dispatch). The record is written with
``onboarding.record``; the seat resolution, the PR head and the hook state are patched, so no test
reaches GitHub or a model. The command must write nothing and never call ``arm`` or ``fixer-push``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_reader_identity import _Loop  # noqa: E402
from diaktoros import config, gh, onboarding, seat_model  # noqa: E402
from diaktoros.cli import checks as cli_checks, identity_command  # noqa: E402

# A plan whose hook listing itself failed: what a reader that can't list hooks gets (#2124).
UNLISTED_PLAN = {"state": "unknown", "reason": "Hook state could not be verified.",
                 onboarding.UNLISTED: True}

HEAD = "a" * 40
_REAL = {"_live_head": onboarding._live_head, "_hook_state": onboarding._hook_state}
STAGES = onboarding.STAGES


class Onboard(_Loop):
    def setUp(self):
        super().setUp()
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        self.loop = config.load_id("widgets")
        self.runtime = self.root / "runtime.json"
        self.runtime.write_text(json.dumps(
            {"source": "/s", "venv": "/v", "runtime": "/r", "rust": "/c"}))
        self.head, self.hooks, self.model = HEAD, "armed", "model-a"
        # Every real default the command reads: the runtime file, the seats, GitHub.
        for target, value in (
                (config, ("host_path", lambda key, base=None: self.runtime)),
                (seat_model, ("resolve_seat", self._resolve)),
                (onboarding, ("_live_head", lambda loop, number: self.head)),
                (onboarding, ("_hook_state", lambda loop: self.hooks))):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _resolve(self, loop, seat, settings, resolver=None):
        return seat_model.SeatInference(seat, "p", "profile", "prov", self.model,
                                        "https://api.example/v1/chat/completions", "k" * 12)

    def record(self, stage, status="passed", **kw):
        if stage == "live_turn":
            kw.setdefault("pr", (12, self.head))
        return onboarding.record(self.loop, stage, status, f"hermes dk {stage}",
                                 f"{stage} summary", runtime_file=self.runtime,
                                 hook_state=lambda loop: self.hooks, **kw)

    def onboard(self, *extra):
        rc, out = self.run_cli(["onboard", "--loop", "widgets", *extra])
        self.assertEqual(rc, 0, out)
        return out

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size)
                for p in sorted(self.home.rglob("*")) if p.is_file()}

    def next_line(self, out):
        return next(line for line in out.splitlines() if line.startswith("next:"))

    def test_a_fresh_install_shows_identities_next_and_the_rest_not_attempted(self):
        out = self.onboard()
        for stage in STAGES:
            self.assertRegex(out, rf"{stage}\s+not_attempted")
        self.assertIn("hermes dk selftest --loop widgets --no-model", self.next_line(out))
        self.assertIn("identities stage", self.next_line(out))
        self.assertIn("live read", self.next_line(out))

    def test_partial_progress_names_the_first_stage_that_is_not_passed(self):
        self.record("identities")
        self.record("loop")
        out = self.onboard()
        self.assertRegex(out, r"identities\s+passed")
        self.assertRegex(out, r"model\s+not_attempted")
        line = self.next_line(out)
        self.assertEqual(line.split("(")[0].strip(), "next: hermes dk selftest --loop widgets")
        self.assertIn("model-spending", line)
        self.assertIn("recorded ", out)
        self.assertIn("by `hermes dk identities`", out)
        self.assertIn("identities summary", out)

    def test_a_failed_stage_is_next_and_the_live_turn_and_hook_stages_are_labelled(self):
        for stage in ("identities", "loop", "model"):
            self.record(stage)
        line = self.next_line(self.onboard("--pr", "7"))
        self.assertIn("selftest --loop widgets --pr 7 --live-turn", line)
        self.assertIn("live turn", line)
        self.record("live_turn")
        line = self.next_line(self.onboard())
        self.assertIn("hermes dk arm --loop widgets", line)
        self.assertIn("hook write", line)

    def test_a_stale_stage_is_shown_stale_with_the_fingerprint_that_changed(self):
        for stage in STAGES:
            self.record(stage)
        self.assertIn("next: nothing", self.next_line(self.onboard()))
        self.model = "model-b"
        out = self.onboard()
        self.assertRegex(out, r"identities\s+passed")
        self.assertRegex(out, r"model\s+stale")
        self.assertRegex(out, r"live_turn\s+stale")
        self.assertRegex(out, r"armed\s+stale")
        self.assertIn("model fingerprint changed (a seat's model, endpoint or key)", out)
        self.assertIn("model is stale, and this was shown against it", out)
        self.assertIn("hermes dk selftest --loop widgets", self.next_line(out))
        self.assertIn("model-spending", self.next_line(out))
        self.head = "b" * 40
        self.model = "model-a"
        self.assertRegex(self.onboard(), r"live_turn\s+stale")
        self.assertIn("live_turn fingerprint changed (the PR's head", self.onboard())

    def test_an_unresolved_seat_never_reads_passed(self):
        self.record("model")
        with patch.object(seat_model, "resolve_seat",
                          side_effect=seat_model.SeatModelError("profile unreadable")):
            out = self.onboard()
        self.assertRegex(out, r"model\s+stale")
        self.assertIn("seat model unresolved", out)

    def test_it_writes_no_file_and_never_arms_pushes_or_writes_to_github(self):
        for stage in STAGES:
            self.record(stage)
        before = self.snapshot()
        methods = []

        def request(loop, path, method="GET", *a, **kw):
            methods.append(method)
            raise AssertionError("onboard reached GitHub")
        refuse = AssertionError("onboard must not run this")
        with patch.object(gh, "request", request), \
                patch.object(cli_checks, "cmd_arm", side_effect=refuse), \
                patch.object(cli_checks.arm_action, "perform", side_effect=refuse), \
                patch.object(identity_command, "cmd_fixer_push", side_effect=refuse), \
                patch.object(config, "_write_loop", side_effect=refuse, create=True):
            out = self.onboard()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(methods, [])
        self.assertIn("unattended fixer pushes: off", out)
        self.assertIn("fixer-push --loop widgets --enable --acknowledge-pr-race", out)

    def real(self):
        """The real GitHub-reading defaults setUp replaced (the transport boundary)."""
        for name in ("_live_head", "_hook_state"):
            patcher = patch.object(onboarding, name, _REAL[name])
            patcher.start()
            self.addCleanup(patcher.stop)

    def transport(self, loop):
        """Fake GitHub under the real ``gh`` / ``github_app`` code: only ``urlopen`` is replaced.
        Returns ``(sent, violations)``: every (method, path) sent, and those that are a write to
        ``/repos/...`` (a minted installation token, a POST to ``/app/...``, is authentication)."""
        import io
        import time as time_mod
        from urllib.parse import urlsplit
        from diaktoros import github_app, route_intent
        from diaktoros.doctor import hook_checks
        hooks = [{"id": i, "active": True, "events": ["pull_request"],
                  "config": {"url": hook_checks.seat_hook_url(loop, name), "content_type": "json"}}
                 for i, name in enumerate(sorted(set(
                     name for role, name in route_intent.routes_of(loop).items()
                     if role in config.hook_roles(loop))), 1)]
        answers = {"/repos/acme/widgets/installation": {"id": 5},
                   "/app/installations/5/access_tokens": {
                       "token": "tok", "expires_at": time_mod.strftime(
                           "%Y-%m-%dT%H:%M:%SZ", time_mod.gmtime(time_mod.time() + 3600))},
                   "/repos/acme/widgets/pulls/12": {"head": {"sha": self.head}},
                   "/repos/acme/widgets/hooks?per_page=100": hooks}
        sent, violations = [], []

        class Response(io.BytesIO):
            status, headers = 200, {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(req, timeout=None):
            parts = urlsplit(req.full_url)
            path = parts.path + (f"?{parts.query}" if parts.query else "")
            sent.append((req.get_method(), path))
            if req.get_method() != "GET" and path.startswith("/repos/"):
                violations.append(sent[-1])
            if path not in answers or (req.get_method() != "GET" and "access_tokens" not in path):
                raise OSError(f"fake GitHub: no answer for {req.get_method()} {path}")
            return Response(json.dumps(answers[path]).encode())
        github_app.forget()
        self.addCleanup(github_app.forget)
        for patcher in (patch.object(github_app, "jwt", lambda *a, **k: "jwt"),
                        patch("urllib.request.urlopen", side_effect=urlopen),
                        patch("diaktoros.config.host_guards.guard_network")):
            patcher.start()
            self.addCleanup(patcher.stop)
        return sent, violations

    def onboard_over_the_transport(self, loop):
        """Record every stage against ``loop``, then run ``onboard`` with the real GitHub readers."""
        self.loop = loop
        for stage in STAGES:
            self.record(stage)
        sent, violations = self.transport(loop)
        self.real()
        with patch.object(config, "load_id", return_value=loop):
            out = self.onboard()
        return out, sent, violations

    def app_reader(self):
        # A readable key file: an unreadable credential never reads current (#1714), and the
        # stages after it would then be stale without reading GitHub. ``jwt`` is stubbed.
        (self.root / "k.pem").write_text("app-key-for-the-stubbed-jwt")
        return dict(self.loop, read_token="reader-app",
                    apps={"reader-app": {"app_id": 7, "key_file": str(self.root / "k.pem")}})

    def test_a_confirmed_arm_the_reader_cannot_see_is_named_not_re_armed(self):
        """#2124: after `arm --admin-token`, a reader that can't list hooks never confirms the
        recorded arm, and onboard used to name `arm` again on every read. It now says the arm was
        confirmed and by whom, and that onboard cannot verify it as the reader."""
        for stage in STAGES:
            self.record(stage, **({"confirmed_as": "admin-human"} if stage == "armed" else {}))
        self.hooks = UNLISTED_PLAN
        out = self.onboard()
        self.assertRegex(out, r"armed\s+confirmed, unverified")
        self.assertIn("note: arm was confirmed as admin-human at ", out)
        self.assertIn("onboard cannot verify it as the reader, which can't list the hooks", out)
        line = self.next_line(out)
        self.assertNotIn("hermes dk arm", line)
        self.assertIn("next: nothing to run: arm was confirmed as admin-human", line)

    def test_unseen_hooks_still_name_arm_when_no_arm_was_confirmed(self):
        for stage in STAGES[:-1]:
            self.record(stage)
        self.hooks = UNLISTED_PLAN
        out = self.onboard()
        self.assertRegex(out, r"armed\s+not_attempted")
        self.assertIn("hermes dk arm --loop widgets", self.next_line(out))
        # An arm recorded but not confirmed (failed, with the hooks readable then) is no
        # confirmation either, once the reader can no longer see them.
        self.hooks = "armed"
        self.record("armed", status="failed", confirmed_as="admin-human")
        self.hooks = UNLISTED_PLAN
        out = self.onboard()
        self.assertNotIn("unverified", out)
        self.assertIn("hermes dk arm --loop widgets", self.next_line(out))

    def test_hooks_the_reader_sees_missing_or_mixed_still_name_arm(self):
        for stage in STAGES:
            self.record(stage, **({"confirmed_as": "admin-human"} if stage == "armed" else {}))
        for read in ({"state": "unknown", "reason": "Required loop hooks are missing."},
                     # #2124 review F2: plan's shared reason without the failed-listing mark is
                     # an empty or malformed listing the reader did see, never "unverified"
                     {"state": "unknown", "reason": "Hook state could not be verified."},
                     {"state": "unknown", "reason": "Loop hooks are mixed or not correctly wired; "
                                                    "inspect them first."},
                     "unknown", "paused"):
            with self.subTest(read=read):
                self.hooks = read
                out = self.onboard()
                self.assertRegex(out, r"armed\s+stale")
                self.assertNotIn("unverified", out)
                self.assertIn("hermes dk arm --loop widgets", self.next_line(out))
        self.hooks = {"state": "armed", "reason": "All loop hooks are armed."}
        out = self.onboard()
        self.assertRegex(out, r"armed\s+passed")
        self.assertIn("next: nothing", self.next_line(out))

    def test_an_earlier_stale_stage_outranks_an_unverified_arm(self):
        for stage in STAGES:
            self.record(stage, **({"confirmed_as": "admin-human"} if stage == "armed" else {}))
        self.hooks = UNLISTED_PLAN
        self.model = "model-b"
        out = self.onboard()
        self.assertRegex(out, r"armed\s+stale")
        self.assertIn("hermes dk selftest --loop widgets", self.next_line(out))

    def test_a_pat_reader_reads_the_pr_and_the_hooks_with_gets_only(self):
        out, sent, violations = self.onboard_over_the_transport(self.loop)
        self.assertIn(("GET", "/repos/acme/widgets/pulls/12"), sent)
        self.assertIn(("GET", "/repos/acme/widgets/hooks?per_page=100"), sent)
        self.assertEqual(violations, [])
        self.assertEqual({method for method, _ in sent}, {"GET"})
        self.assertRegex(out, r"live_turn\s+passed")
        self.assertRegex(out, r"armed\s+passed")

    def test_an_app_reader_still_reads_the_pr_and_the_hooks(self):
        """F4: an App reader's installation-token mint (a POST to /app/...) is authentication; the
        reads that follow work, and onboard writes nothing to /repos/..."""
        out, sent, violations = self.onboard_over_the_transport(self.app_reader())
        self.assertIn(("POST", "/app/installations/5/access_tokens"), sent)
        self.assertIn(("GET", "/repos/acme/widgets/pulls/12"), sent)
        self.assertIn(("GET", "/repos/acme/widgets/hooks?per_page=100"), sent)
        self.assertEqual(violations, [])
        self.assertRegex(out, r"live_turn\s+passed")
        self.assertRegex(out, r"armed\s+passed")
        self.assertIn("next: nothing", self.next_line(out))

    def test_the_docs_name_the_app_token_post_and_claim_no_repository_write(self):
        """The onboard docs must not say "GET only" / "nothing on GitHub": an App reader's token
        POST (asserted above) is authentication, so the claim is no repository write."""
        text = (Path(__file__).resolve().parent.parent / "docs" / "commands.md").read_text()
        section = text.split("### onboard\n", 1)[1].split("<!-- flags:onboard -->", 1)[0]
        flat = " ".join(section.split())
        self.assertIn("POST /app/installations/{id}/access_tokens", flat)
        self.assertIn("no repository write", flat)
        self.assertNotIn("GET only", flat)
        self.assertNotIn("nothing on GitHub", flat)

    def test_the_transport_test_catches_a_repository_write(self):
        """F5: the recorder is not vacuous: an onboard that wrote to /repos/... would turn it red."""
        def writes(loop, number):
            gh.fetch(loop, f"/repos/{loop['repo']}/pulls/{number}", method="PATCH",
                     body={"state": "closed"}, login=loop.get("read_token"))
            return self.head
        for loop in (self.loop, self.app_reader()):
            self.loop = loop
            for stage in STAGES:
                self.record(stage)
            sent, violations = self.transport(loop)
            self.real()
            with patch.object(config, "load_id", return_value=loop), \
                    patch.object(onboarding, "_live_head", writes):
                self.onboard()
            self.assertEqual(violations, [("PATCH", "/repos/acme/widgets/pulls/12")])

    def test_a_corrupt_app_ingress_pause_flag_never_reads_armed(self):
        """F2: an unreadable pause flag is unknown, so a recorded `armed` goes stale."""
        from diaktoros import app_ingress, state as state_mod
        loop = dict(self.loop, ingress="app-webhook", ingress_app="reader-acct")
        flag = state_mod.state_for(loop).dir / app_ingress.FILE
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(json.dumps({"paused": False}))
        self.real()
        entry = onboarding.record(loop, "armed", "passed", "dk arm", "ok",
                                  runtime_file=self.runtime)
        self.assertEqual(entry["status"], "passed")
        for bad in ("{not json", json.dumps({"paused": "no"}), "{}", json.dumps({"other": 1}),
                    json.dumps({"paused": None}), "[]"):
            flag.write_text(bad)
            with patch.object(config, "load_id", return_value=loop):
                self.assertRegex(self.onboard(), r"armed\s+stale")
        entry = onboarding.record(loop, "armed", "passed", "dk arm", "ok",
                                  runtime_file=self.runtime)
        self.assertEqual((entry["status"], entry["fingerprint"]), ("failed", ""))

    def test_it_reports_unattended_fixer_pushes_on(self):
        loop = dict(self.loop, unattended_fixer_push=True)
        with patch.object(config, "load_id", return_value=loop):
            self.assertIn("unattended fixer pushes: on", self.onboard())

    def test_it_has_no_run_flag_and_an_unknown_loop_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_cli(["onboard", "--loop", "widgets", "--run"])
        rc, out = self.run_cli(["onboard", "--loop", "nope"])
        self.assertEqual(rc, 2, out)
        self.assertIn("cannot show onboarding", out)


if __name__ == "__main__":
    unittest.main()
