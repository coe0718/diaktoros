"""#219: a seat out of its usage window waits for the reset instead of failing.

Subscription seats (Codex, a Claude subscription, other OAuth providers) share the operator's plan.
Before this, a 429 was an ordinary non-zero exit: four backed-off retries over about half an hour,
then ``failed``, against a window that reopens hours later. Now the proxy reads when the window
reopens, the worker holds the account until then without spending a retry, a new turn for that
account is not launched into the closed window, and ``seats.<seat>.daily_turns`` can cap a day.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import http.server
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import (config, gate, gh, pacing, run_supervisor,  # noqa: E402
                         seat_model, trusted_turn)
from diaktoros.run_supervisor import views
from diaktoros.run_supervisor import turn_prompts  # noqa: E402
from diaktoros.run_supervisor import pr_facts  # noqa: E402
from diaktoros.inference_proxy import PATH, InferenceCapability, _UnixHTTP  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402

HEAD = "a" * 40
NOW = 1_000_000.0


class ParseReset(unittest.TestCase):
    def test_every_way_a_provider_says_when(self):
        cases = {
            "Retry-After seconds": ({"Retry-After": "120"}, b"", 120),
            "OpenAI duration": ({"x-ratelimit-reset-requests": "6m0s"}, b"", 360),
            "Anthropic RFC 3339": ({"anthropic-ratelimit-requests-reset": "1970-01-12T13:50:00Z"},
                                   b"", 200),
            "Anthropic epoch": ({"anthropic-ratelimit-unified-reset": str(int(NOW + 3600))}, b"", 3600),
            "Codex body": ({}, b'{"error": {"type": "usage_limit_reached", "resets_in_seconds": 5400}}',
                           5400),
            "Codex body, absolute": ({}, json.dumps({"error": {"resets_at": NOW + 900}}).encode(), 900),
            "Codex header": ({"x-codex-primary-reset-after-seconds": "90"}, b"", 90),
            "Retry-After is the server's own answer":
                ({"Retry-After": "60", "x-ratelimit-reset-tokens": "10m"}, b"", 60),
        }
        for name, (headers, body, want) in cases.items():
            with self.subTest(name):
                self.assertAlmostEqual(pacing.parse_reset(headers, body, NOW) - NOW, want, delta=1)

    def test_the_hold_is_the_full_windows_not_the_latest_one(self):
        # Live, 2026-10-10: Codex's 5-hour window was full (resets in 47 m) and its weekly one had
        # 84% left (resets in 6 days); the reviewer was held until the weekly reset.
        five_h, week = 47 * 60, 6 * 24 * 3600
        codex = {"x-codex-primary-used-percent": "100", "x-codex-primary-reset-after-seconds": str(five_h),
                 "x-codex-secondary-used-percent": "16", "x-codex-secondary-reset-after-seconds": str(week)}
        cases = {
            "the full 5-hour window": (codex, b"", five_h),
            "the full weekly window": ({**codex, "x-codex-primary-used-percent": "40",
                                        "x-codex-secondary-used-percent": "100"}, b"", week),
            "the body names the limit it hit": (codex, json.dumps({"error": {
                "type": "usage_limit_reached", "resets_in_seconds": 1234}}).encode(), 1234),
            "no usage given: the earliest reset": ({"x-codex-primary-reset-after-seconds": str(five_h),
                                                    "x-codex-secondary-reset-after-seconds": str(week)},
                                                   b"", five_h),
            "Anthropic: the window with nothing remaining": (
                {"anthropic-ratelimit-tokens-remaining": "0",
                 "anthropic-ratelimit-tokens-reset": str(int(NOW + 7200)),
                 "anthropic-ratelimit-requests-remaining": "40",
                 "anthropic-ratelimit-requests-reset": str(int(NOW + 60))}, b"", 7200),
            "OpenAI: the window with nothing remaining": (
                {"x-ratelimit-remaining-requests": "12", "x-ratelimit-reset-requests": "20s",
                 "x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "9m"}, b"", 540),
        }
        for name, (headers, body, want) in cases.items():
            with self.subTest(name):
                self.assertAlmostEqual(pacing.parse_reset(headers, body, NOW) - NOW, want, delta=1)

    def test_nothing_usable_is_none_and_a_far_future_is_capped(self):
        for headers, body in (({}, b""), ({"content-type": "application/json"}, b'{"error": "x"}'),
                              ({"Retry-After": "0"}, b""), ({"Retry-After": "soon"}, b""),
                              ({}, b"not json")):
            with self.subTest(headers=headers, body=body):
                self.assertIsNone(pacing.parse_reset(headers, body, NOW))
        far = pacing.parse_reset({"Retry-After": str(30 * 24 * 3600)}, b"", NOW)
        self.assertEqual(far, NOW + pacing.MAX_WAIT_S)


class Store(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patcher = mock.patch.dict(os.environ, {"HERMES_HOME": temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_hold_lasts_until_its_time_and_the_later_hold_wins(self):
        key = pacing.account_key("openai-codex", "https://chatgpt.com/x", "critic")
        self.assertIsNone(pacing.held(key))
        pacing.hold(key, time.time() + 600, "first")
        pacing.hold(key, time.time() + 60, "earlier, ignored")
        until, reason = pacing.held(key)
        self.assertAlmostEqual(until - time.time(), 600, delta=5)
        self.assertEqual(reason, "first")
        self.assertIsNone(pacing.held(key, now=time.time() + 601))
        self.assertIsNone(pacing.held(pacing.account_key("openai-codex", "https://chatgpt.com/x",
                                                         "coder")), "another profile's window")

    def test_turns_are_counted_per_loop_seat_and_day(self):
        self.assertEqual(pacing.turns_today("w", "reviewer"), 0)
        self.assertEqual(pacing.count_turn("w", "reviewer"), 1)
        self.assertEqual(pacing.count_turn("w", "reviewer"), 2)
        self.assertEqual(pacing.turns_today("w", "fixer"), 0)
        self.assertEqual(pacing.turns_today("other", "reviewer"), 0)
        self.assertEqual(pacing.turns_today("w", "reviewer", now=time.time() + 2 * 86400), 0)
        midnight = pacing.next_midnight()
        self.assertTrue(time.time() < midnight <= time.time() + 86400 + 3600)

    def test_an_unreadable_file_is_no_hold_never_a_stop(self):
        pacing.path().parent.mkdir(parents=True, exist_ok=True)
        for text in ("{not json",                          # torn
                     "[" * 10000 + "]" * 10000,            # nested too deep to parse
                     '{"holds":[1]}', '{"holds":"x"}',     # a section in another shape
                     '{"turns":[1],"tokens":"x"}',
                     '{"unavailable":[1],"provider_failures":"x"}'):
            with self.subTest(text[:24]):
                pacing.path().write_text(text)
                self.assertIsNone(pacing.held("k"))
                self.assertEqual(pacing.turns_today("w", "reviewer"), 0)
                self.assertEqual(pacing.tokens_today("w", "reviewer"), 0)
                self.assertFalse(pacing.clear_unavailable("k"))
                pacing.hold("k", time.time() + 60, "r")    # and it recovers on the next write
                self.assertIsNotNone(pacing.held("k"))
                pacing.clear_holds({"k"})


class ClosedAccountLines(unittest.TestCase):
    """#2220: the lines ``hold_line`` writes for a closed account, and no other, match both
    readers: ``account_hold`` (status, explain, the held notice) and ``clear_hold``'s SQL."""

    def sql_matches(self, error: str) -> bool:
        like = pacing.closed_account_like()
        with closing(sqlite3.connect(":memory:")) as con:
            return con.execute("SELECT 1 WHERE " + " OR ".join("? LIKE ?" for _ in like),
                               [x for pattern in like for x in (error, pattern)]).fetchone() is not None

    def test_every_closed_account_line_matches_both_readers_and_a_cap_matches_neither(self):
        until = time.time() + 600
        closed = [pacing.hold_line("fixer", "openai-codex", until),
                  pacing.hold_line("reviewer", "anthropic", until, "openai-codex answered 429"),
                  pacing.hold_line("fixer", "deepseek", until,
                                   f"{pacing.UNAVAILABLE} (3 turns in a row: HTTP 400: x)")]
        for line in closed:
            with self.subTest(line=line):
                self.assertTrue(run_supervisor.account_hold(line))
                self.assertTrue(self.sql_matches(line))
        for line in ("held: fixer daily turn cap (3) reached — resumes 00:00",
                     "held: fixer daily token budget (9) reached — resumes 00:00",
                     "held: waiting for CI: 2 checks pending", "turn exited with status 1"):
            with self.subTest(line=line):
                self.assertFalse(run_supervisor.account_hold(line))
                self.assertFalse(self.sql_matches(line))


class ProxyReadsTheReset(unittest.TestCase):
    def serve(self, status, headers, body):
        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}{PATH}"

    def call(self, upstream, calls=1):
        with tempfile.TemporaryDirectory() as d:
            with InferenceCapability(pathlib.Path(d) / "cap", upstream, "KEY", model="m",
                                     quota=1) as cap:
                answers = []
                for _ in range(calls):
                    conn = _UnixHTTP(str(cap.socket_path))
                    conn.request("POST", PATH, body=b'{"messages": []}')
                    response = conn.getresponse()
                    answers.append((response.status, response.read()))
                    conn.close()
                return cap.rate_limited_until, answers

    def test_a_provider_429_records_its_reset_and_is_relayed_unchanged(self):
        body = b'{"error": {"type": "usage_limit_reached", "resets_in_seconds": 5400}}'
        until, answers = self.call(self.serve(429, {"Retry-After": "60"}, body))
        self.assertAlmostEqual(until - time.time(), 5400, delta=10)
        self.assertEqual(answers, [(429, body)])

    def test_a_bare_429_is_not_guessed_into_a_window_and_success_records_nothing(self):
        # No reset named: an ordinary failure, left to the ordinary backoff (often a per-minute
        # limit, which 2m covers better than any guessed window).
        until, answers = self.call(self.serve(429, {}, b'{"error": "slow down"}'))
        self.assertIsNone(until)
        self.assertEqual(answers[0][0], 429)
        until, _ = self.call(self.serve(200, {}, b'{"ok": true}'))
        self.assertIsNone(until)

    def test_the_proxys_own_quota_refusal_is_not_the_providers_window(self):
        until, answers = self.call(self.serve(200, {}, b'{"ok": true}'), calls=2)
        self.assertEqual([status for status, _ in answers], [200, 429])
        self.assertIsNone(until)


class ProductionBase(unittest.TestCase):
    """The real ``_run_production``, its turn faked, as test_turn_budget drives it. No tests of
    its own, so test_provider_breaker can build on it without running these twice."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = pathlib.Path(temp.name)
        runtime = self.home / "diaktoros-runtime.json"
        runtime.write_text(json.dumps({"source": "/x", "venv": "/x", "runtime": "/x", "rust": "/x"}))
        runtime.chmod(0o600)
        patch = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home),
                                             "DIAKTOROS_CONFIG_DIR": str(self.home / "none")})
        patch.start()
        self.addCleanup(patch.stop)
        self.raw = {"id": "widgets", "repo": "acme/widgets", "fixers": ["fixer"],
                    "reviewers": ["reviewer"], "read_token": "reader",
                    "seats": {"reviewer": {"profile": "rev", "route": "r"},
                              "fixer": {"profile": "fix", "route": "f"}},
                    "state_dir": str(self.home / "state"), "unattended_fixer_push": True}
        self.loop = config.normalize(self.raw)
        self.inference = mock.Mock(upstream="https://chatgpt.com/backend-api/codex/responses",
                                   provider="openai-codex", profile="fix", key="k", model="m",
                                   api_mode="codex_responses", proxy_model="", client_identity="")
        self.account = pacing.account_key("openai-codex", self.inference.upstream, "fix")
        self.turns = 0

    def run_production(self, run_turn, loop=None, seat="fixer", author="fixer", launches=True,
                       before_launch=None):
        """``launches=False``: ``run_turn`` fails before it reaches the sandbox (it never calls
        ``on_launch``), as a staging or prefetch failure does. ``before_launch`` runs just
        before the launch hook: what another worker does while this turn stages."""
        loop = loop or self.loop
        with mock.patch.object(Supervisor, "_spawn"), \
                mock.patch.object(config, "by_repo", return_value=loop):
            gate.enqueue_isolated(loop, seat, 8, HEAD)
        sup = Supervisor(self.home / "state" / "diaktoros-runs.sqlite",
                         production_config=self.home / "diaktoros-runtime.json",
                         hermes_home=self.home)
        row = sup.get(f"acme/widgets:8:{HEAD}:{seat}")
        with closing(sqlite3.connect(sup.db)) as con, con:
            con.execute("UPDATE runs SET state='launching', owner='w', launch_intent=1, "
                        "generation=COALESCE(NULLIF(generation, ''), 'g1') WHERE id=?",
                        (row["id"],))

        def counted(*args, **kwargs):
            self.turns += 1
            if before_launch is not None:
                before_launch()
            if launches:
                kwargs["on_launch"]()           # the sandbox starts: the turn is counted
            return run_turn(*args, **kwargs)
        pr = {"number": 8, "head": {"sha": HEAD, "ref": "fix-8"}, "user": {"login": author}}
        with mock.patch.object(config, "by_repo", return_value=loop), \
                mock.patch.object(seat_model, "load_runtime", return_value={
                    "source": "/x", "venv": "/x", "runtime": "/x", "rust": "/x"}), \
                mock.patch.object(seat_model, "resolve_seat", return_value=self.inference), \
                mock.patch.object(gh, "api", return_value=pr), \
                mock.patch.object(gh, "reviews", return_value=[]), \
                mock.patch.object(gh, "review_state", return_value="CHANGES_REQUESTED"), \
                mock.patch("diaktoros.gate.latest_effective_review_at_head", return_value={}), \
                mock.patch.object(turn_prompts, "isolated_prompt", return_value="PROMPT"), \
                mock.patch.object(pr_facts, "pr_change", return_value=None), \
                mock.patch.object(trusted_turn, "run_turn", side_effect=counted), \
                mock.patch.object(sup, "recover"):
            sup._run_production(row["id"], "w")
        return sup.get(f"acme/widgets:8:{HEAD}:{seat}")


class ProductionWorker(ProductionBase):
    def test_a_429d_turn_waits_for_the_reset_without_spending_a_retry(self):
        reset = time.time() + 3600

        def rate_limited(_loop, scope, observed=None, **kw):
            observed.update(rate_limited_until=reset)
            return 1
        row = self.run_production(rate_limited)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 0))
        self.assertAlmostEqual(row["retry_at"], reset, delta=2)
        self.assertTrue(row["error"].startswith("held: fixer usage window (openai-codex) — resumes "))
        self.assertIn("no retry spent", views.next_step(row))
        self.assertIsNotNone(pacing.held(self.account), "the account is held for the next turn")

    def test_a_429d_turn_that_wrote_is_not_paced(self):
        """Pacing is only for a run that wrote nothing: with a write-ahead record present the
        run takes the existing path, and is never parked for a relaunch into a second write."""
        reset = time.time() + 3600

        def wrote_then_limited(_loop, scope, observed=None, **kw):
            with closing(sqlite3.connect(self.home / "state" / "diaktoros-runs.sqlite")) as con, con:
                rid = con.execute("SELECT id FROM runs").fetchone()[0]
                con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,"
                            "created,updated) VALUES(?,?,?,?,?,?,?,?,?)",
                            (rid, "acme/widgets", 8, HEAD, "fix",
                             "fix-8", "pushing", time.time(), time.time()))
            observed.update(rate_limited_until=reset)
            return 1
        row = self.run_production(wrote_then_limited)
        self.assertEqual(self.turns, 1)
        self.assertNotEqual(row["state"], "waiting")
        self.assertIsNone(row["retry_at"])
        self.assertEqual(row["state"], "failed")

    EMPTY = ("Review loop bounded DirectSDK wire didn't answer after 3 attempts — it looks "
             "temporarily unavailable\nProvider said: Provider returned an empty stream with no "
             "finish_reason")

    def unavailable(self, _loop, scope, observed=None, **kw):
        observed.update(stdout=self.EMPTY, stderr="")
        return 1

    def test_a_provider_unavailable_turn_holds_the_account_without_spending_a_retry(self):
        row = self.run_production(self.unavailable)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 0))
        self.assertAlmostEqual(row["retry_at"] - time.time(), pacing.UNAVAILABLE_BASE_S, delta=5)
        self.assertTrue(row["error"].startswith("held: fixer provider unavailable ("), row["error"])
        self.assertIn("resumes", row["error"])
        self.assertIn("no retry spent", views.next_step(row))
        until, reason = pacing.held(self.account)
        self.assertAlmostEqual(until, row["retry_at"], delta=2)
        self.assertTrue(reason.startswith("provider unavailable ("))

    def test_other_queued_turns_on_that_account_wait_without_launching_or_spending(self):
        self.run_production(self.unavailable)
        row = self.run_production(lambda *a, **k: self.fail("launched into an unavailable provider"),
                                  seat="reviewer", author="reviewer")
        self.assertEqual((row["state"], row["retries"]), ("waiting", 0))
        self.assertTrue(row["error"].startswith("held: reviewer provider unavailable ("), row["error"])
        self.assertEqual(self.turns, 1, "only the first turn ever reached the sandbox")

    def test_a_repeat_after_the_hold_lapses_holds_longer_and_is_capped(self):
        at, windows = time.time(), []
        for _ in range(5):
            until = pacing.hold_unavailable(self.account, "x", now=at)
            windows.append(until - at)
            at = until + 1                                        # the next strike: it lapsed
        self.assertEqual(windows, [900, 1800, 3600, pacing.UNAVAILABLE_MAX_S, pacing.UNAVAILABLE_MAX_S])
        # A failure while the hold is live (a turn launched before it) is no new strike.
        self.assertEqual(pacing.hold_unavailable(self.account, "x", now=at + 5),
                         pacing.hold_unavailable(self.account, "x", now=at + 6))

    def test_a_turn_that_succeeds_clears_the_unavailable_hold_and_its_strikes(self):
        pacing.hold_unavailable(self.account, "x", now=time.time() - 3600)     # lapsed, strike kept
        pacing.hold_unavailable(self.account, "x", now=time.time() - 3000)     # lapsed too
        self.assertIsNone(pacing.held(self.account))
        row = self.run_production(lambda *a, **k: 0)
        self.assertEqual(self.turns, 1)
        self.assertNotEqual(row["state"], "waiting")
        self.assertNotIn(self.account, json.loads(pacing.path().read_text()).get("unavailable", {}))
        self.assertAlmostEqual(pacing.hold_unavailable(self.account, "x") - time.time(),
                               pacing.UNAVAILABLE_BASE_S, delta=5)       # back to the first window

    def test_a_success_clears_a_live_unavailable_hold_but_not_a_429s(self):
        pacing.hold_unavailable(self.account, "x")
        self.assertTrue(pacing.clear_unavailable(self.account))
        self.assertIsNone(pacing.held(self.account))
        pacing.hold_unavailable(self.account, "x", now=time.time() - 3600)
        pacing.hold(self.account, time.time() + 3600, "openai-codex answered 429")
        pacing.clear_unavailable(self.account)
        self.assertEqual(pacing.held(self.account)[1], "openai-codex answered 429")

    def test_a_shorter_429_hold_survives_clearing_an_overlapping_unavailable_hold(self):
        now = time.time()
        pacing.hold_unavailable(self.account, "x", now=now)                # ends in 15 min
        pacing.hold(self.account, now + 300, "openai-codex answered 429")  # ends sooner
        self.assertTrue(pacing.held(self.account)[1].startswith("provider unavailable"))
        self.assertTrue(pacing.clear_unavailable(self.account))
        until, reason = pacing.held(self.account)
        self.assertAlmostEqual(until, now + 300, delta=2)
        self.assertEqual(reason, "openai-codex answered 429")

    def test_an_outage_during_a_shorter_429_hold_is_its_own_strike_and_hold(self):
        now = time.time()
        pacing.hold(self.account, now + 60, "openai-codex answered 429")
        until = pacing.hold_unavailable(self.account, "x", now=now)
        self.assertAlmostEqual(until, now + pacing.UNAVAILABLE_BASE_S, delta=2)
        self.assertTrue(pacing.held(self.account, now=now + 61)[1].startswith("provider unavailable"))
        self.assertEqual(json.loads(pacing.path().read_text())["unavailable"][self.account]["count"], 1)
        # The 429's own deadline is not lost when a success clears the outage.
        self.assertTrue(pacing.clear_unavailable(self.account))
        self.assertEqual(pacing.held(self.account)[1], "openai-codex answered 429")

    def test_an_outage_during_a_longer_429_hold_keeps_the_429_and_counts_a_strike(self):
        now = time.time()
        pacing.hold(self.account, now + 7200, "openai-codex answered 429")
        self.assertAlmostEqual(pacing.hold_unavailable(self.account, "x", now=now), now + 7200, delta=2)
        self.assertEqual(pacing.held(self.account)[1], "openai-codex answered 429")
        self.assertEqual(json.loads(pacing.path().read_text())["unavailable"][self.account]["count"], 1)

    def test_concurrent_outages_behind_a_longer_429_are_one_strike(self):
        now = time.time()
        pacing.hold(self.account, now + 7200, "openai-codex answered 429")
        for offset in range(4):                       # four turns already in flight, a second apart
            until = pacing.hold_unavailable(self.account, "x", now=now + offset)
            self.assertAlmostEqual(until, now + 7200, delta=2)
        self.assertEqual(json.loads(pacing.path().read_text())["unavailable"][self.account]["count"], 1)
        self.assertEqual(pacing.held(self.account, now=now + 5)[1], "openai-codex answered 429")
        # Once the outage window has passed, a failure is a new strike (and still no shorter hold).
        pacing.hold_unavailable(self.account, "x", now=now + pacing.UNAVAILABLE_BASE_S + 1)
        self.assertEqual(json.loads(pacing.path().read_text())["unavailable"][self.account]["count"], 2)

    def test_a_turn_failing_unavailable_during_a_shorter_429_holds_the_account_longer(self):
        def outage_after_a_429(_loop, scope, observed=None, **kw):
            # Launched before the 429 landed: another turn's 429 (reset in a minute) arrives mid-run.
            pacing.hold(self.account, time.time() + 60, "openai-codex answered 429")
            return self.unavailable(_loop, scope, observed=observed, **kw)
        row = self.run_production(outage_after_a_429)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 0))
        self.assertAlmostEqual(row["retry_at"] - time.time(), pacing.UNAVAILABLE_BASE_S, delta=5)
        self.assertTrue(row["error"].startswith("held: fixer provider unavailable ("), row["error"])
        self.assertTrue(pacing.held(self.account, now=time.time() + 120)[1].startswith("provider unavailable"))

    def _only_signature(self, stdout="", stderr=""):
        def run(_loop, scope, observed=None, **kw):
            observed.update(stdout=stdout, stderr=stderr)
            return 1
        row = self.run_production(run)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 0), row)
        self.assertIn("provider unavailable (", row["error"])
        self.assertIsNotNone(pacing.held(self.account))

    def test_the_empty_stream_signature_alone_holds_the_account(self):
        self._only_signature(stdout="Provider returned an empty stream with no finish_reason")

    def test_the_wire_didnt_answer_signature_alone_holds_the_account(self):
        self._only_signature(stderr="DirectSDK wire didn't answer after 3 attempts")

    def test_an_ordinary_failure_without_the_signature_is_not_a_hold(self):
        def other(_loop, scope, observed=None, **kw):
            observed.update(stdout="Traceback: boom", stderr="")
            return 1
        row = self.run_production(other)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 1))
        self.assertIsNone(pacing.held(self.account))

    def test_status_says_provider_unavailable_and_when_it_resumes(self):
        from diaktoros.cli import operations
        until = pacing.hold_unavailable(self.account, "empty stream with no finish_reason")
        loop = config.normalize({**self.raw, "seats": {"reviewer": {"profile": "rev", "route": "r"},
                                                        "fixer": {"profile": "fix", "route": "f"}}})
        line = [ln for ln in operations._pacing_lines(loop) if ln.startswith("held:")][0]
        self.assertIn("provider unavailable (empty stream with no finish_reason)", line)
        self.assertIn(f"resumes {pacing.when(until)}", line)

    def test_a_closed_window_is_not_launched_into(self):
        pacing.hold(self.account, time.time() + 1800, "earlier 429")
        row = self.run_production(lambda *a, **k: self.fail("launched into a closed window"))
        self.assertEqual((row["state"], row["retries"], self.turns), ("waiting", 0, 0))
        self.assertAlmostEqual(row["retry_at"] - time.time(), 1800, delta=5)

    def test_the_daily_cap_holds_until_midnight(self):
        raw = {**self.raw, "seats": {**self.raw["seats"],
                                     "fixer": {**self.raw["seats"]["fixer"], "daily_turns": 1}}}
        loop = config.normalize(raw)
        pacing.count_turn("widgets", "fixer")                  # today's one turn is spent
        row = self.run_production(lambda *a, **k: self.fail("launched past the daily cap"), loop)
        self.assertEqual((row["state"], row["retries"], self.turns), ("waiting", 0, 0))
        self.assertAlmostEqual(row["retry_at"], pacing.next_midnight(), delta=2)
        self.assertIn("daily turn cap (1) reached", row["error"])

    def token_loop(self, budget):
        return config.normalize({**self.raw, "seats": {
            **self.raw["seats"], "fixer": {**self.raw["seats"]["fixer"], "daily_tokens": budget}}})

    def test_a_turn_records_its_tokens_and_spends_the_budget(self):
        # #480: the proxy's counts reach the ledger columns and today's per-seat spend.
        def spends(_loop, scope, observed=None, **kw):
            observed.update(tokens_in=700, tokens_out=300, cost=0.25)
            return 0
        row = self.run_production(spends, self.token_loop(5000))
        self.assertEqual((row["tokens_in"], row["tokens_out"], row["cost"]), (700, 300, 0.25))
        self.assertEqual(pacing.tokens_today("widgets", "fixer"), 1000)

    def test_a_spent_token_budget_holds_the_next_turn_until_midnight(self):
        pacing.count_tokens("widgets", "fixer", 1000)          # today's budget is spent
        row = self.run_production(lambda *a, **k: self.fail("launched past the token budget"),
                                  self.token_loop(1000))
        self.assertEqual((row["state"], row["retries"], self.turns), ("waiting", 0, 0))
        self.assertAlmostEqual(row["retry_at"], pacing.next_midnight(), delta=2)
        self.assertIn("daily token budget (1000) reached", row["error"])
        self.assertIn("daily_tokens", run_supervisor.hold_remedy("fixer", row["error"]))

    def explained(self) -> dict:
        """The held row as status, explain and the Desktop read it: ``hold_explanation`` of the
        read-only ledger view (#674)."""
        rows = views.read_only_view(self.home / "state" / "diaktoros-runs.sqlite", "acme/widgets", 8)
        self.assertEqual(len(rows), 1)
        return views.hold_explanation(rows[0])

    def test_production_closed_window_names_its_reset(self):
        # #674: each pacing writer's real hold names its reason and its next eligible time.
        pacing.hold(self.account, time.time() + 1800, "earlier 429")
        row = self.run_production(lambda *a, **k: self.fail("launched into a closed window"))
        result = self.explained()
        self.assertEqual((result["reason_code"], result["waiting_for"], result["automatic_resume"]),
                         ("provider_window", "provider_window_reset", "after_recorded_time"))
        self.assertEqual(result["next_eligible_start"], row["retry_at"])

    def test_production_daily_caps_name_midnight(self):
        raw = {**self.raw, "seats": {**self.raw["seats"],
                                     "fixer": {**self.raw["seats"]["fixer"], "daily_turns": 1}}}
        pacing.count_turn("widgets", "fixer")
        row = self.run_production(lambda *a, **k: self.fail("launched past the daily cap"),
                                  config.normalize(raw))
        result = self.explained()
        self.assertEqual((result["reason_code"], result["waiting_for"], result["automatic_resume"]),
                         ("daily_cap", "daily_cap_reset", "after_recorded_time"))
        self.assertEqual(result["next_eligible_start"], row["retry_at"])
        self.assertAlmostEqual(result["next_eligible_start"], pacing.next_midnight(), delta=2)

    def test_production_token_budget_names_midnight(self):
        pacing.count_tokens("widgets", "fixer", 1000)
        row = self.run_production(lambda *a, **k: self.fail("launched past the token budget"),
                                  self.token_loop(1000))
        result = self.explained()
        self.assertEqual(result["reason_code"], "daily_cap")
        self.assertEqual(result["next_eligible_start"], row["retry_at"])

    def test_production_provider_unavailable_names_the_window_end(self):
        row = self.run_production(self.unavailable)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 0), row)
        result = self.explained()
        self.assertEqual(result["reason_code"], "provider_window")
        self.assertEqual(result["next_eligible_start"], row["retry_at"])

    def test_a_renamed_loop_at_its_token_cap_stays_held(self):
        # #764: the spend made under the old id must follow the rename into the cap check.
        pacing.count_tokens("old-widgets", "fixer", 1000)
        self.assertGreater(pacing.rename_loop("old-widgets", "widgets"), 0)
        row = self.run_production(lambda *a, **k: self.fail("launched past the token budget"),
                                  self.token_loop(1000))
        self.assertEqual((row["state"], row["retries"], self.turns), ("waiting", 0, 0))
        self.assertIn("daily token budget (1000) reached", row["error"])

    def test_an_unspent_token_budget_lets_the_turn_run(self):
        pacing.count_tokens("widgets", "fixer", 999)
        self.run_production(lambda *a, **k: 0, self.token_loop(1000))
        self.assertEqual(self.turns, 1)

    def review_only_loop(self, daily=1):
        return config.normalize({**self.raw, "review_only": ["owner-human"],
                                 "review_only_daily": daily})

    def test_review_only_daily_holds_the_next_review_only_turn(self):
        loop = self.review_only_loop()
        pacing.count_turn("widgets", pacing.REVIEW_ONLY_SEAT)      # today's one turn is spent
        row = self.run_production(lambda *a, **k: self.fail("launched past the cap"), loop,
                                  seat="reviewer", author="owner-human")
        self.assertEqual((row["state"], row["retries"], self.turns), ("waiting", 0, 0))
        self.assertAlmostEqual(row["retry_at"], pacing.next_midnight(), delta=2)
        self.assertIn("review-only daily turn cap (1) reached", row["error"])

    def test_review_only_daily_counts_review_only_turns_and_leaves_a_fixer_pr_alone(self):
        loop = self.review_only_loop()
        pacing.count_turn("widgets", pacing.REVIEW_ONLY_SEAT)
        self.run_production(lambda *a, **k: 1, loop, seat="reviewer", author="fixer")
        self.assertEqual(self.turns, 1, "a fixer PR's review is not held by the review-only cap")
        self.assertEqual(pacing.turns_today("widgets", pacing.REVIEW_ONLY_SEAT), 1)
        loop = self.review_only_loop(daily=5)
        self.run_production(lambda *a, **k: 1, loop, seat="reviewer", author="owner-human")
        self.assertEqual(pacing.turns_today("widgets", pacing.REVIEW_ONLY_SEAT), 2)

    def reviewer_loop(self, turns, daily, tokens=None):
        reviewer = {**self.raw["seats"]["reviewer"], "daily_turns": turns}
        if tokens:
            reviewer["daily_tokens"] = tokens
        return config.normalize({**self.raw, "review_only": ["owner-human"],
                                 "review_only_daily": daily,
                                 "seats": {**self.raw["seats"], "reviewer": reviewer}})

    def test_review_only_turn_is_counted_once_and_leaves_the_fixer_pr_allowance(self):
        loop = self.reviewer_loop(1, 5)
        self.run_production(lambda *a, **k: 0, loop, seat="reviewer", author="owner-human")
        self.assertEqual((pacing.turns_today("widgets", pacing.REVIEW_ONLY_SEAT),
                          pacing.turns_today("widgets", "reviewer")), (1, 0))
        self.run_production(lambda *a, **k: 0, loop, seat="reviewer", author="fixer")
        self.assertEqual(self.turns, 2, "the fixer PR's review was held by a review-only turn")

    def test_a_spent_general_cap_does_not_block_review_only_turns(self):
        loop = self.reviewer_loop(1, 5)
        pacing.count_turn("widgets", "reviewer")
        self.run_production(lambda *a, **k: 0, loop, seat="reviewer", author="owner-human")
        self.assertEqual(self.turns, 1)
        row = self.run_production(lambda *a, **k: self.fail("past the general cap"), loop,
                                  seat="reviewer", author="fixer")
        self.assertIn("reviewer daily turn cap (1) reached", row["error"])

    def test_without_review_only_daily_review_only_turns_share_the_general_cap(self):
        loop = self.reviewer_loop(1, None)
        self.run_production(lambda *a, **k: 0, loop, seat="reviewer", author="owner-human")
        self.assertEqual(pacing.turns_today("widgets", "reviewer"), 1)
        row = self.run_production(lambda *a, **k: self.fail("past the cap"), loop,
                                  seat="reviewer", author="owner-human")
        self.assertIn("reviewer daily turn cap (1) reached", row["error"])

    def test_the_token_budget_stays_shared_with_review_only_turns(self):
        pacing.count_tokens("widgets", "reviewer", 100)
        row = self.run_production(lambda *a, **k: self.fail("past the budget"),
                                  self.reviewer_loop(5, 5, tokens=100),
                                  seat="reviewer", author="owner-human")
        self.assertIn("daily token budget (100) reached", row["error"])

    def test_an_ordinary_failure_still_backs_off_and_counts(self):
        row = self.run_production(lambda *a, **k: 1)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 1))
        self.assertAlmostEqual(row["retry_at"] - time.time(), run_supervisor.backoff(1), delta=5)
        self.assertIsNone(pacing.held(self.account))
        self.assertEqual(pacing.turns_today("widgets", "fixer"), 1, "a launched turn is counted")

    def test_a_turn_that_fails_before_its_sandbox_starts_is_not_counted(self):
        # #1378: staging, the base check and the prefetch run inside run_turn.
        def staging_fails(*a, **k):
            raise trusted_turn.TurnDenied("base check failed")
        row = self.run_production(staging_fails, launches=False)
        self.assertEqual(self.turns, 1)
        self.assertEqual(pacing.turns_today("widgets", "fixer"), 0)
        self.assertNotEqual(row["state"], "done")

    def test_a_review_only_turn_that_fails_before_its_sandbox_starts_is_not_counted(self):
        def staging_fails(*a, **k):
            raise trusted_turn.TurnDenied("base check failed")
        self.run_production(staging_fails, self.review_only_loop(5), seat="reviewer",
                            author="owner-human", launches=False)
        self.assertEqual(pacing.turns_today("widgets", pacing.REVIEW_ONLY_SEAT), 0)
        self.assertEqual(pacing.turns_today("widgets", "reviewer"), 0)

    def test_a_launched_turn_that_fails_is_counted_once_in_its_own_pool(self):
        self.run_production(lambda *a, **k: 1, self.review_only_loop(5), seat="reviewer",
                            author="owner-human")
        self.assertEqual((pacing.turns_today("widgets", pacing.REVIEW_ONLY_SEAT),
                          pacing.turns_today("widgets", "reviewer")), (1, 0))

    def capped_loop(self, cap=1):
        raw = {**self.raw, "seats": {**self.raw["seats"],
                                     "fixer": {**self.raw["seats"]["fixer"], "daily_turns": cap}}}
        return config.normalize(raw)

    def test_a_turn_admitted_alongside_another_does_not_take_the_last_slot_twice(self):
        # #1378 review: both turns passed the cap check before staging ended; the other worker
        # launched first and took the last slot. This one must not launch past the cap.
        launched = []
        row = self.run_production(
            lambda *a, **k: launched.append(1) or 0, self.capped_loop(1),
            before_launch=lambda: pacing.count_turn("widgets", "fixer"))
        self.assertEqual(launched, [], "launched past the daily cap")
        self.assertEqual(pacing.turns_today("widgets", "fixer"), 1)
        self.assertEqual((row["state"], row["retries"]), ("waiting", 0))
        self.assertAlmostEqual(row["retry_at"], pacing.next_midnight(), delta=2)
        self.assertIn("fixer daily turn cap (1) reached", row["error"])

    def test_the_last_slot_is_still_taken_by_a_turn_that_launches(self):
        launched = []
        self.run_production(lambda *a, **k: launched.append(1) or 0, self.capped_loop(1))
        self.assertEqual((launched, pacing.turns_today("widgets", "fixer")), ([1], 1))

    def test_a_review_only_turn_does_not_take_the_last_review_only_slot_twice(self):
        launched = []
        row = self.run_production(
            lambda *a, **k: launched.append(1) or 0, self.review_only_loop(1), seat="reviewer",
            author="owner-human",
            before_launch=lambda: pacing.count_turn("widgets", pacing.REVIEW_ONLY_SEAT))
        self.assertEqual((launched, pacing.turns_today("widgets", pacing.REVIEW_ONLY_SEAT)),
                         ([], 1))
        self.assertIn("review-only daily turn cap (1) reached", row["error"])

    def test_concurrent_counts_never_pass_the_cap(self):
        results = []

        def take():
            try:
                pacing.count_turn("widgets", "fixer", cap=2)
                results.append("counted")
            except pacing.CapReached:
                results.append("refused")
        threads = [threading.Thread(target=take) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((results.count("counted"), results.count("refused")), (2, 4))
        self.assertEqual(pacing.turns_today("widgets", "fixer"), 2)


class SeatView(unittest.TestCase):
    """#650: the live usage-window read the status line and the Desktop page share."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Its own HERMES_HOME: pacing keeps one host file, and a hold written by one test must
        # not still be live in the next (`Store` isolates the same way).
        patcher = mock.patch.dict(os.environ, {"HERMES_HOME": temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.loop = {"id": "w", "repo": "acme/widgets",
                     "seats": {"reviewer": {"profile": "vex"}, "fixer": {"profile": "drey"}},
                     "adjudicator": {"profile": "default"},
                     "read_token": "coe0718"}

    def test_todays_counts_and_caps_per_seat(self):
        pacing.count_turn("w", "reviewer")
        pacing.count_tokens("w", "reviewer", 1200)
        view = pacing.seats({**self.loop, "seats": {"reviewer": {"profile": "vex", "daily_turns": 4},
                                                    "fixer": {"profile": "drey"}}})
        self.assertEqual(view["seats"]["reviewer"], {"turns": 1, "turns_cap": 4,
                                                     "tokens": 1200, "tokens_cap": None})
        self.assertEqual(view["seats"]["fixer"]["turns"], 0)

    def test_a_hold_is_live_only_for_this_loops_seat_profiles(self):
        now = time.time()
        pacing.hold("openai-codex|chatgpt.com|vex", now + 600, "openai answered 429")
        pacing.hold("openai-codex|chatgpt.com|someone-else", now + 600, "not this loop")
        pacing.hold("claude|api|drey", now - 600, "already reopened")
        view = pacing.seats(self.loop, now=now)
        self.assertEqual([hold["profile"] for hold in view["holds"]], ["vex"])
        self.assertEqual(view["holds"][0]["provider"], "openai-codex")
        self.assertEqual(view["holds"][0]["reason"], "openai answered 429")

    def test_a_triage_seats_closed_window_is_shown(self):
        now = time.time()
        pacing.hold("openai-codex|chatgpt.com|arbiter", now + 600, "openai answered 429")
        loop = {**self.loop, "triage": {"route": "t", "profile": "arbiter"}}
        view = pacing.seats(loop, now=now)
        self.assertEqual([hold["profile"] for hold in view["holds"]], ["arbiter"])
        # A loop with no triage configured does not claim that profile's window.
        self.assertEqual(pacing.seats(self.loop, now=now)["holds"], [])

    def test_an_adjudicators_closed_window_is_shown_when_it_has_a_route(self):
        """#3670: a routed adjudicator with no profile named runs as ``default``."""
        now = time.time()
        pacing.hold("openai-codex|chatgpt.com|default", now + 600, "openai answered 429")
        pacing.hold("openai-codex|chatgpt.com|arbiter", now + 600, "openai answered 429")
        for block, shown in (({"route": "w-breach"}, ["default"]),
                             ({"route": "w-breach", "profile": "arbiter"}, ["arbiter"]),
                             ({"profile": "default"}, []),       # no route: no adjudicator
                             ({}, [])):
            with self.subTest(adjudicator=block):
                view = pacing.seats({**self.loop, "adjudicator": block}, now=now)
                self.assertEqual([hold["profile"] for hold in view["holds"]], shown)
        # The profile is another seat's too: its window is this loop's with or without the route.
        shared = {**self.loop, "adjudicator": {},
                  "seats": {**self.loop["seats"], "reviewer": {"profile": "default"}}}
        for block in ({}, {"route": "w-breach"}):
            with self.subTest(shared=block):
                view = pacing.seats({**shared, "adjudicator": block}, now=now)
                self.assertEqual([hold["profile"] for hold in view["holds"]], ["default"])

    def test_a_shadow_seats_closed_window_is_shown(self):
        now = time.time()
        pacing.hold("openai-codex|chatgpt.com|shade", now + 600, "openai answered 429")
        loop = {**self.loop, "shadow": {"profile": "shade"}}
        view = pacing.seats(loop, now=now)
        self.assertEqual([hold["profile"] for hold in view["holds"]], ["shade"])
        # A loop with shadow off does not claim that profile's window.
        self.assertEqual(pacing.seats(self.loop, now=now)["holds"], [])

    def test_a_reopened_window_is_gone_even_though_a_run_still_names_it(self):
        now = time.time()
        pacing.hold("openai-codex|chatgpt.com|vex", now - 1, "openai answered 429")
        self.assertEqual(pacing.seats(self.loop, now=now)["holds"], [])
        self.assertIsNone(pacing.held("openai-codex|chatgpt.com|vex", now))

    def test_the_shadow_seats_spend_appears_only_with_shadow_on(self):
        # #1070: `status` and the Desktop page read the shadow seat's day from this view.
        pacing.count_tokens("w", "shadow", 700)
        self.assertNotIn("shadow", pacing.seats(self.loop)["seats"])
        loop = {**self.loop, "shadow": {"profile": "shade"},
                "seats": {**self.loop["seats"], "shadow": {"daily_tokens": 9000}}}
        self.assertEqual(pacing.seats(loop)["seats"]["shadow"],
                         {"turns": 0, "turns_cap": None, "tokens": 700, "tokens_cap": 9000})

    def test_review_only_appears_only_where_the_loop_has_those_authors(self):
        with mock.patch.object(config, "review_only", return_value=set()):
            self.assertNotIn(pacing.REVIEW_ONLY_SEAT, pacing.seats(self.loop)["seats"])
        with mock.patch.object(config, "review_only", return_value={"tuck-coe"}), \
             mock.patch.object(config, "review_only_daily", return_value=25):
            view = pacing.seats(self.loop)
        self.assertEqual(view["seats"][pacing.REVIEW_ONLY_SEAT], {"turns": 0, "turns_cap": 25,
                                                                  "tokens": 0, "tokens_cap": None})


class Config(unittest.TestCase):
    def raw(self, **fixer):
        return {"id": "w", "repo": "a/b", "fixers": ["f"], "reviewers": ["r"], "read_token": "x",
                "seats": {"reviewer": {"profile": "p", "route": "r"},
                          "fixer": {"profile": "q", "route": "f", **fixer}}}

    def test_daily_turns_is_a_bounded_whole_number(self):
        self.assertEqual(config.seat_daily_turns(config.normalize(self.raw(daily_turns=5)), "fixer"), 5)
        self.assertIsNone(config.seat_daily_turns(config.normalize(self.raw()), "fixer"))
        for bad in (0, -1, True, "5", 1.5, config.DAILY_TURNS_MAX + 1):
            with self.subTest(value=bad), self.assertRaises(config.ConfigError):
                config.normalize(self.raw(daily_turns=bad))


if __name__ == "__main__":
    unittest.main()
