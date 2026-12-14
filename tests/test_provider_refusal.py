"""#3025: a model provider's refusal of a turn is named, and retried at most once.

On #3016 the reviewer's turn drew its provider's safety filter, and the host reported only
``turn exited with status 1`` and retried it like a crash. Here the real ``_production_finish``
ends turns on a real ledger: a refusal in the turn's output names the run's ``error`` and the
first-failure notice, is retried once, then fails with its reason and a next step; an ordinary
exit 1 keeps today's error and retries; a shadow whose verdict was recorded still succeeds.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import contextlib
import io
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from types import SimpleNamespace  # noqa: E402

from diaktoros import config, observer, provider_refusal, trusted_turn  # noqa: E402
from diaktoros.run_supervisor import MAX_RETRIES, Supervisor, claims, turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

REPO = "acme/widgets"
HEAD = "a" * 40
# Hermes's content-policy answer (agent/turn_failure_copy.py ``content_policy_copy``, "⚠️ "-led),
# as ``hermes chat -Q`` prints it: last on stdout, after the turn's tool previews (#3016). The
# previews are inline diffs prompt_toolkit prints (``_cprint``), every line CRLF-ended, behind a
# "│" gutter in the modern layout (hermes_cli/cli_modern_layout.py ``gutter_print``) and bare in
# the classic one; the answer is one ``print``, its lines LF-ended (review of #3091, F6).
PREVIEWS = "│ tests/test_x.py\r\n│ @@ -1,2 +1,3 @@\r\n│ +def test_x(): ...\r\n│\r\n"
CLASSIC = "  ┊ review diff\r\na/tests/test_x.py → b/tests/test_x.py\r\n@@ -1 +1,2 @@\r\n+x = 1\r\n"
REFUSED = ("⚠️ custom's safety filter refused this request, so the model didn't answer. That message "
           "has been left out of this conversation, so you're not stuck.\n\n"
           "Provider said: This content was flagged for possible cybersecurity risk.\n")
REASON = "safety filter: This content was flagged for possible cybersecurity risk."
# What Hermes writes last on stderr as it exits after printing its answer (cli_single_query.py,
# gateway_chat_view.py ``_print_exit_ids``), and a provider's explanation of several lines (F4).
EXITED = "\nsession_id: 20261214_101500_ab12cd\n"
MULTI = REFUSED.replace("cybersecurity risk.", "cybersecurity risk.\n\nCategory: cyber\r\n  Detail: probe")
MULTI_REASON = REASON + " Category: cyber Detail: probe"
# The copy quoted in a tool's preview (a diff of a file holding it): every line "│"-led (F5).
QUOTED = "".join(f"│ +{line}\r\n" for line in REFUSED.splitlines())
# Review of #3091, F5: refusal copy, then the turn's ordinary final answer.
ORDINARY = "ordinary final answer: could not finish\n"
# Review of #3091, F6: a provider's explanation with a "│"-led line of its own, which Hermes
# prints in its answer (LF-ended), unlike a preview's gutter line (CRLF-ended).
BOXED = REFUSED.replace("risk.\n", "risk.\n│ category: safety\n")
BOXED_REASON = REASON + " │ category: safety"


class Classify(unittest.TestCase):
    def test_a_refusal_is_hermess_answer_ending_stdout_with_the_providers_words(self):
        self.assertEqual(provider_refusal.classify(REFUSED), REASON)
        self.assertEqual(provider_refusal.classify(PREVIEWS + REFUSED), REASON)
        self.assertEqual(provider_refusal.classify(CLASSIC + PREVIEWS + REFUSED), REASON)
        self.assertEqual(provider_refusal.classify(
            REFUSED.replace("This content was flagged for possible cybersecurity risk.", "")),
            "safety filter")
        long = REFUSED.replace("This content", "x" * 300)
        self.assertLessEqual(len(provider_refusal.classify(long)), len("safety filter: ") + 120)

    def test_the_words_quoted_anywhere_but_as_the_answer_are_no_refusal(self):
        # Review of #3091, F2: a quote in a tool's output, a diff or a test is not Hermes's answer.
        for text in (
                "", None, "Traceback: boom", "Provider said: rate limited",
                "the reviewer refused this request",
                "test output: x safety filter refused this request\nTraceback: unrelated crash\n",
                REFUSED + "Traceback (most recent call last):\n  boom\n",       # answer, then more
                "│ " + REFUSED,                                              # a quoted preview line
                REFUSED.replace("⚠️ ", "quoted: "),                            # not a line's start
                REFUSED.replace("cybersecurity risk.", "cybersecurity\nrisk."),  # 2 lines, no exit line (F4)
                REFUSED.replace("\n\nProvider said:", "\nProvider said:")):  # not Hermes's framing
            with self.subTest(text=text):
                self.assertIsNone(provider_refusal.classify(text))

    def test_words_of_several_lines_count_when_hermes_exited_after_its_answer(self):
        # Review of #3091, F4: Hermes passes the provider's explanation on with its newlines.
        # Its lines are joined; they count only when stderr ends with Hermes's exit line.
        for stderr in (EXITED, "⚠️ The model declined to respond (safety refusal)." + EXITED):
            with self.subTest(stderr=stderr[:20]):
                self.assertEqual(provider_refusal.classify(PREVIEWS + MULTI, stderr), MULTI_REASON)
        self.assertEqual(provider_refusal.classify(QUOTED + PREVIEWS + MULTI, EXITED),
                         MULTI_REASON)                       # the answer, not a quote of it
        self.assertEqual(provider_refusal.classify(REFUSED, EXITED), REASON)
        long = MULTI.replace("Category", "\n".join(["y" * 50] * 6))
        self.assertLessEqual(len(provider_refusal.classify(long, EXITED)), len("safety filter: ") + 120)
        token = "ghp_" + "C" * 36                                       # GitHub-shaped, synthetic
        got = provider_refusal.classify(MULTI.replace("probe", f"\nBearer {token}"), EXITED)
        self.assertNotIn(token[:12], got)
        for stdout, stderr in (
                (MULTI, None), (MULTI, ""),
                (MULTI, "Traceback (most recent call last):\n  boom\n"),       # a crash
                (MULTI, EXITED + "Traceback (most recent call last):\n  boom\n"),
                (MULTI, "session_id: x is quoted here, then more"),
                (REFUSED + "Traceback (most recent call last):\n  boom\n",
                 "RuntimeError: boom\n")):
            with self.subTest(stdout=stdout[-20:], stderr=stderr):
                self.assertIsNone(provider_refusal.classify(stdout, stderr))

    def test_only_a_final_answer_that_begins_with_the_refusal_is_one(self):
        # Review of #3091, F5: Hermes's -Q stdout is its "│" tool previews, then its final answer;
        # refusal copy anywhere but at that answer's start is output before it or quoted in it.
        for stdout in (REFUSED + PREVIEWS + ORDINARY, PREVIEWS + REFUSED + PREVIEWS + ORDINARY,
                       REFUSED + "\n" + PREVIEWS + MULTI.replace("⚠️ ", "quoted: "),
                       QUOTED + ORDINARY, ORDINARY + REFUSED, PREVIEWS + ORDINARY + MULTI,
                       PREVIEWS + "\n" + QUOTED):
            for stderr in (EXITED, None):
                with self.subTest(stdout=stdout[:30], stderr=stderr):
                    self.assertIsNone(provider_refusal.classify(stdout, stderr))
        self.assertEqual(provider_refusal.classify(PREVIEWS + "\n" + REFUSED, EXITED), REASON)

    def test_a_line_of_the_answer_is_no_preview_whatever_it_starts_with(self):
        # Review of #3091, F6: a preview line is one prompt_toolkit printed (CRLF-ended); a line
        # of the answer that starts with "│" is still the answer. A gutter preview after the
        # answer started, or an ordinary answer with such a line, is still no refusal.
        for stdout in (BOXED, PREVIEWS + BOXED, CLASSIC + BOXED):
            with self.subTest(stdout=stdout[:30]):
                self.assertEqual(provider_refusal.classify(stdout, EXITED), BOXED_REASON)
                self.assertIsNone(provider_refusal.classify(stdout))      # several lines, no exit
        for stdout in (PREVIEWS + ORDINARY + "│ category: safety\n" + REFUSED,
                       PREVIEWS + "│ category: safety\n" + REFUSED,
                       PREVIEWS + BOXED + "│ +later preview\r\n" + ORDINARY,
                       # the limitation the module names: a "│"-led CRLF line in the words
                       PREVIEWS + REFUSED.replace("risk.\n", "risk.\r\n│ x\r\nmore\n")):
            with self.subTest(stdout=stdout[-30:]):
                self.assertIsNone(provider_refusal.classify(stdout, EXITED))

    def test_a_cut_stdout_has_an_answer_start_only_when_cut_in_the_previews(self):
        # A long turn's stdout is kept from its end (trusted_turn._kept): its first line is part
        # of a line, so the answer's start is known only when the cut fell in a preview (CRLF-ended).
        self.assertEqual(provider_refusal.classify("f a preview\r\n" + PREVIEWS + MULTI, EXITED,
                                                   cut=True), MULTI_REASON)
        for stdout in ("of an answer line\n" + MULTI, MULTI, REFUSED,
                       "│ cut preview\r\n" + ORDINARY + REFUSED):
            with self.subTest(stdout=stdout[:30]):
                self.assertIsNone(provider_refusal.classify(stdout, EXITED, cut=True))

    def test_the_providers_words_are_redacted_before_they_are_cut(self):
        # Review of #3091, F1: a credential the provider echoed never reaches the error whole.
        token = "ghp_" + "A" * 36                                       # GitHub-shaped, synthetic
        # the last: a cut before the redaction would leave 19 of its characters
        for words in (token, f"flagged: Bearer {token} in the prompt", "x" * 100 + token):
            with self.subTest(words=words[:20]):
                got = provider_refusal.classify(REFUSED.replace(
                    "This content was flagged for possible cybersecurity risk.", words))
                self.assertNotIn(token, got)
                self.assertNotIn(token[:12], got)
                self.assertIn("safety filter: ", got)


class Finish(unittest.TestCase):
    """The real ``_production_finish`` on a real ledger."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.loop = config.normalize({
            "id": "widgets", "repo": REPO, "base": "main", "cap": 3, "fixers": ["fixer"],
            "reviewers": ["reviewer"], "read_token": "reader", "clone": str(root),
            "state_dir": str(root / "state"),
            "seats": {"reviewer": {"profile": "rev", "route": "r", "login": "reviewer"},
                      "fixer": {"profile": "fix", "route": "f", "login": "fixer"}}})
        self.db = root / "runs.sqlite"
        self.sup = Supervisor(self.db)
        self.notices, self.calls, self.stderr = [], [], io.StringIO()

    def row(self, seat="reviewer", retries=0):
        self.rows = getattr(self, "rows", 0) + 1            # each row its own head: no dedupe
        delivery, head = f"d-{seat}-{self.rows}", f"{self.rows:x}".rjust(40, "a")
        self.sup.enqueue(delivery, REPO, 8, head, seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='running', owner='w', launch_intent=1, retries=? "
                        "WHERE delivery=?", (retries, delivery))
        return self.sup.get(delivery)

    def finish(self, row, *, rc=1, out="", err="", retry=True, recorded=False, observed=None):
        observed = {"stdout": out, "stderr": err} if observed is None else observed
        turn = turns._Turn(row["id"], "w", 60, rc=rc, retry=retry, row=row, loop=self.loop,
                           observed=observed)
        with mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(observer, "notify", side_effect=lambda *a, **k: (
                    self.notices.append(k["outcome"]), self.calls.append(repr((a, k))))), \
                contextlib.redirect_stderr(self.stderr), \
                mock.patch.object(self.sup, "_refresh_check"), \
                mock.patch.object(self.sup, "recover"), \
                mock.patch.object(self.sup, "_shadow_verdict_recorded", return_value=recorded), \
                mock.patch.object(claims, "release_seat"):
            self.sup._production_finish(turn)
        return self.sup.get(row["delivery"])

    def test_a_refused_turn_is_named_and_retried_once(self):
        got = self.finish(self.row(), out=PREVIEWS + REFUSED)
        self.assertEqual(got["state"], "waiting")
        self.assertEqual(got["error"], f"the model provider refused the turn ({REASON})")
        self.assertEqual(got["retries"], 1)
        self.assertEqual(len(self.notices), 1)
        self.assertIn("reviewer attempt 1 failed: the model provider refused the turn", self.notices[0])
        self.assertIn("up to 2 attempts", self.notices[0])

    def test_a_refused_retry_fails_with_the_reason_and_a_next_step(self):
        got = self.finish(self.row(retries=provider_refusal.RETRIES), out=REFUSED)
        self.assertEqual(got["state"], "failed")
        self.assertTrue(got["error"].startswith(f"the model provider refused the turn ({REASON})"))
        self.assertIn("hermes dk retry --loop widgets --pr 8 --seat reviewer", got["error"])
        self.assertIn("another model", got["error"])
        self.assertIn("the model provider refused the turn", self.notices[-1])

    def test_an_ordinary_exit_1_keeps_its_error_and_its_retries(self):
        for retries in (0, provider_refusal.RETRIES, MAX_RETRIES - 2):
            with self.subTest(retries=retries):
                got = self.finish(self.row(retries=retries), err="Traceback: boom")
                self.assertEqual(got["state"], "waiting")
                self.assertEqual(got["error"], "turn exited with status 1")
        self.assertIn(f"up to {MAX_RETRIES} attempts", self.notices[0])

    def test_an_ordinary_exit_quoting_the_refusal_keeps_its_error_and_its_retries(self):
        # Review of #3091, F2: the marker quoted in stdout, or on stderr before a crash, is an
        # ordinary failure with the usual retries, at every attempt a refusal would have ended.
        quoted = "test output: x safety filter refused this request\nTraceback: unrelated crash\n"
        for out, err in ((PREVIEWS + "│ " + REFUSED, "Traceback: boom"),
                         (quoted, ""), ("", REFUSED + "Traceback: unrelated crash\n"),
                         ("", REFUSED)):
            for retries in (0, provider_refusal.RETRIES):
                with self.subTest(out=out[:30], err=err[:30], retries=retries):
                    got = self.finish(self.row(retries=retries), out=out, err=err)
                    self.assertEqual(got["state"], "waiting")
                    self.assertEqual(got["error"], "turn exited with status 1")
                    self.assertEqual(got["retries"], retries + 1)
        self.assertIn(f"up to {MAX_RETRIES} attempts", self.notices[0])

    def test_a_credential_in_the_providers_words_reaches_no_record_whole(self):
        # Review of #3091, F1: the ledger's error and detail, every notice and the worker's
        # stderr (its log) show the provider's words redacted, the first refusal and the last.
        token = "ghp_" + "B" * 36                                       # GitHub-shaped, synthetic
        out = PREVIEWS + REFUSED.replace("This content", f"Echoed {token}: this content")
        rows = [self.finish(self.row(), out=out),
                self.finish(self.row(retries=provider_refusal.RETRIES), out=out)]
        self.assertEqual([r["state"] for r in rows], ["waiting", "failed"])
        for got in rows:
            self.assertIn("the model provider refused the turn (safety filter: Echoed [REDACTED]",
                          got["error"])
            self.assertNotIn(token, got["error"] + (got["detail"] or ""))
        self.assertEqual(len(self.calls), 2)
        for text in (*self.calls, self.stderr.getvalue()):
            self.assertNotIn(token, text)
            self.assertNotIn(token[4:20], text)

    def test_the_hosts_provider_error_after_the_answer_does_not_hide_it(self):
        # Review of #3091, F3: production observes a failed turn through ``_observe_exit``,
        # which appends the proxy's last provider error to stdout (#281). Hermes's answer is
        # still what the turn printed: a refusal is named whatever the proxy recorded, at the
        # first attempt and the last, and an ordinary crash with a provider error stays one.
        def observed(stdout, last_error):
            seen = {}
            trusted_turn._observe_exit(
                seen, SimpleNamespace(last_error=last_error),
                SimpleNamespace(returncode=1, stdout=stdout, stderr=""),
                SimpleNamespace(recorded=[]))
            return seen
        flagged = "HTTP 400: This content was flagged for possible cybersecurity risk."
        for last_error in ("", flagged, "HTTP 502: Bad Gateway (an earlier call this turn)"):
            for retries, state in ((0, "waiting"), (provider_refusal.RETRIES, "failed")):
                with self.subTest(last_error=last_error, retries=retries):
                    seen = observed(PREVIEWS + REFUSED, last_error)
                    if last_error:                      # the run's detail still keeps it (#281)
                        self.assertTrue(seen["stdout"].endswith(
                            f"[last provider error] {last_error}"))
                    got = self.finish(self.row(retries=retries), observed=seen)
                    self.assertEqual(got["state"], state)
                    self.assertTrue(got["error"].startswith(
                        f"the model provider refused the turn ({REASON})"), got["error"])
                    if last_error:
                        self.assertIn(f"[last provider error] {last_error}", got["detail"])
        for retries in (0, provider_refusal.RETRIES):
            with self.subTest(crash=True, retries=retries):
                seen = observed(PREVIEWS + "Traceback: unrelated crash\n", flagged)
                got = self.finish(self.row(retries=retries), observed=seen)
                self.assertEqual(got["state"], "waiting")
                self.assertEqual(got["error"], "turn exited with status 1")
                self.assertEqual(got["retries"], retries + 1)

    def test_a_refusal_of_several_lines_is_named_and_retried_once(self):
        # Review of #3091, F4: through ``_observe_exit`` and the real finish, a refusal whose
        # provider explanation runs to several lines is named at the first attempt and fails
        # with its reason after its retry; quoted copy followed by a crash keeps its retries.
        def observed(stdout, stderr, last_error="HTTP 400: flagged"):
            seen = {}
            trusted_turn._observe_exit(
                seen, SimpleNamespace(last_error=last_error),
                SimpleNamespace(returncode=1, stdout=stdout, stderr=stderr),
                SimpleNamespace(recorded=[]))
            return seen
        for last_error in ("", "HTTP 400: flagged"):
            for retries, state in ((0, "waiting"), (provider_refusal.RETRIES, "failed")):
                with self.subTest(last_error=last_error, retries=retries):
                    got = self.finish(self.row(retries=retries),
                                      observed=observed(PREVIEWS + MULTI, EXITED, last_error))
                    self.assertEqual(got["state"], state)
                    self.assertTrue(got["error"].startswith(
                        f"the model provider refused the turn ({MULTI_REASON})"), got["error"])
                    self.assertEqual(got["retries"], retries + (state == "waiting"))
        self.assertIn("up to 2 attempts", self.notices[0])
        crash = "Traceback (most recent call last):\n  File \"x.py\", line 1\nRuntimeError: boom\n"
        for out, err in ((PREVIEWS + MULTI, crash), (PREVIEWS + REFUSED + crash, ""),
                         (PREVIEWS + REFUSED + PREVIEWS, crash)):
            for retries in (0, provider_refusal.RETRIES):
                with self.subTest(out=out[-20:], err=err[:20], retries=retries):
                    got = self.finish(self.row(retries=retries), observed=observed(out, err))
                    self.assertEqual(got["state"], "waiting")
                    self.assertEqual(got["error"], "turn exited with status 1")
                    self.assertEqual(got["retries"], retries + 1)

    def test_refusal_copy_before_an_ordinary_final_answer_keeps_its_retries(self):
        # Review of #3091, F5, the reviewer's probe through ``_observe_exit`` and the real finish:
        # refusal copy, then an ordinary final answer, with Hermes's exit line on stderr. A
        # session_id says Hermes exited after its answer, not where the answer began, so the copy
        # is not the answer and the exit keeps today's error and retries. A refusal after previews
        # too long to keep whole is still named.
        def observed(stdout, stderr=EXITED):
            seen = {}
            trusted_turn._observe_exit(
                seen, SimpleNamespace(last_error=""),
                SimpleNamespace(returncode=1, stdout=stdout, stderr=stderr),
                SimpleNamespace(recorded=[]))
            return seen
        for out in (REFUSED + PREVIEWS + ORDINARY, PREVIEWS + MULTI + PREVIEWS + ORDINARY,
                    QUOTED + ORDINARY, PREVIEWS + ORDINARY + REFUSED):
            for retries in (0, provider_refusal.RETRIES):
                with self.subTest(out=out[:30], retries=retries):
                    got = self.finish(self.row(retries=retries), observed=observed(out))
                    self.assertEqual(got["state"], "waiting")
                    self.assertEqual(got["error"], "turn exited with status 1")
                    self.assertEqual(got["retries"], retries + 1)
        long = PREVIEWS * (40_000 // len(PREVIEWS)) + MULTI
        seen = observed(long)
        self.assertEqual(seen["detail_cut"], ["stdout"])            # only the end was kept
        got = self.finish(self.row(retries=provider_refusal.RETRIES), observed=seen)
        self.assertEqual(got["state"], "failed")
        self.assertTrue(got["error"].startswith(
            f"the model provider refused the turn ({MULTI_REASON})"), got["error"])

    def test_a_providers_line_led_like_a_preview_is_still_its_refusal(self):
        # Review of #3091, F6, the reviewer's probe through ``_observe_exit`` and the real finish:
        # a refusal whose provider explanation has "│ category: safety" as its second line, with
        # one earlier retry and Hermes's exit line, fails with the refusal's reason; the same
        # line in an ordinary answer, or a gutter preview printed after the answer, does not.
        def observed(stdout, stderr=EXITED):
            seen = {}
            trusted_turn._observe_exit(
                seen, SimpleNamespace(last_error="HTTP 400: flagged"),
                SimpleNamespace(returncode=1, stdout=stdout, stderr=stderr),
                SimpleNamespace(recorded=[]))
            return seen
        for out in (BOXED, PREVIEWS + BOXED, CLASSIC + BOXED):
            with self.subTest(out=out[:30]):
                got = self.finish(self.row(retries=provider_refusal.RETRIES), observed=observed(out))
                self.assertEqual(got["state"], "failed")
                self.assertTrue(got["error"].startswith(
                    f"the model provider refused the turn ({BOXED_REASON})"), got["error"])
        for out in (PREVIEWS + ORDINARY + "│ category: safety\n",
                    PREVIEWS + "│ category: safety\n" + REFUSED,
                    PREVIEWS + BOXED + "│ +later preview\r\n" + ORDINARY):
            for retries in (0, provider_refusal.RETRIES):
                with self.subTest(out=out[-30:], retries=retries):
                    got = self.finish(self.row(retries=retries), observed=observed(out))
                    self.assertEqual(got["state"], "waiting")
                    self.assertEqual(got["error"], "turn exited with status 1")
                    self.assertEqual(got["retries"], retries + 1)

    def test_a_kills_note_is_no_part_of_the_answer(self):
        # F3, the other note the host appends: a killed turn's last activity. ``answer``
        # leaves it out; a note that is not the stdout's end is never cut from it.
        seen = {}
        trusted_turn._observe_kill(seen, SimpleNamespace(last_activity="calling the model"),
                                   SimpleNamespace(output=REFUSED, stderr=""), "kill",
                                   "\n[last provider error] HTTP 400")
        self.assertNotEqual(seen["stdout"], REFUSED)
        self.assertEqual(provider_refusal.answer(seen), REFUSED)
        self.assertEqual(provider_refusal.classify(provider_refusal.answer(seen)), REASON)
        self.assertEqual(provider_refusal.answer({"stdout": "x", "host_note": "y"}), "x")
        self.assertEqual(provider_refusal.answer({"stdout": REFUSED}), REFUSED)

    def test_a_refusal_after_a_recorded_verdict_still_succeeds(self):
        # #1361: the shadow's verdict was written before the refusal ended the turn.
        got = self.finish(self.row(seat="shadow"), out=REFUSED, retry=False, recorded=True)
        self.assertEqual(got["state"], "succeeded")
        self.assertIn("verdict recorded, then the turn exited with status 1", got["error"])

    def test_a_turn_with_an_error_of_its_own_or_a_clean_exit_is_left_alone(self):
        turn = turns._Turn("x", "w", 60, rc=1, error="child timeout", row=self.row(),
                           loop=self.loop, observed={"stdout": REFUSED})
        provider_refusal.settle(self.sup, turn)
        self.assertEqual(turn.error, "child timeout")
        clean = turns._Turn("x", "w", 60, rc=0, row=self.row("fixer"), loop=self.loop,
                            observed={"stdout": REFUSED})
        provider_refusal.settle(self.sup, clean)
        self.assertIsNone(clean.error)


if __name__ == "__main__":
    unittest.main()
