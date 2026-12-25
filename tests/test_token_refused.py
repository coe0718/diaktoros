#!/usr/bin/env python3
"""#3371: a login whose token GitHub refuses (HTTP 401) holds its turns and gate events, spending
no retry and no re-drive, and they run by themselves, once each, when the token works again.

The gates run as subprocesses through the real ``failures.run`` and the real watchdog; the turns
end through the real ``_run_production`` and ``_claim_commit`` on a real ledger. GitHub is a stub
that refuses the logins named in a file, so one login's token can be dead while the read token
works, and be replaced.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import contextlib
import http.server
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from diaktoros import (broker, cli, config, explain, gh, github_app, observer, run_supervisor, seat_model,  # noqa: E402
                       token_refused, trusted_fetch, trusted_turn)
from diaktoros.gate import failures, refused  # noqa: E402
from diaktoros.run_supervisor import MAX_RETRIES, Supervisor, claims, pr_facts, turn_prompts, turns, views  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

SCRIPTS = t.ROOT / "scripts"
BODY = "Bad credentials"
DEAD = t.TMP / "dead-logins"
STUB = t.TMP / "refusing_stub.py"
# The fixture's stub behind a check of the login a call is made as.
STUB_SRC = f"""#!{sys.executable}
import json, os, pathlib, sys
dead = pathlib.Path({str(DEAD)!r})
answer = json.loads(dead.read_text()).get(os.environ.get("GH_LOGIN", "")) if dead.exists() else None
if answer:
    print(json.dumps({{"__gh_stub_response__": {{"status": answer,
                      "body": {{"message": {BODY!r}}}}}}}))
else:
    os.execv({str(t.STUB)!r}, [{str(t.STUB)!r}, *sys.argv[1:]])
"""
# A reviewer gate that writes as the seat after reading as the reader, and counts its runs.
GATE_SRC = f"""import pathlib, sys
sys.path.insert(0, {str(t.ROOT)!r})
from diaktoros import config, gh
from diaktoros.gate import failures

def main():
    with open(pathlib.Path(__file__).with_name("runs"), "a") as out:
        out.write("x")
    loop = config.load_id("widgets")
    gh.api(loop, "/repos/{t.REPO}/pulls/7")
    gh.api(loop, "/repos/{t.REPO}/statuses/{t.HEAD_A}", method="POST", body={{}}, login={t.SEAT!r})
    print("[SILENT]")

failures.run("gate_reviewer", main)
"""


def refuse(**answers: int) -> None:
    """Which logins GitHub refuses from now on, with which status; every other one works."""
    DEAD.write_text(json.dumps({name.replace("_", "-"): code for name, code in answers.items()}))


SEAT = {t.SEAT.replace("-", "_"): 401}


class Events(unittest.TestCase):
    """A gate event refused on the writer's token while the read token works."""

    @classmethod
    def setUpClass(cls):
        t.HOST = t.start_sink()
        t.DATA["host"] = t.HOST
        cls._env = dict(os.environ)

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        t.reset(prs={"7": t.pr(7, requested=t.SEAT)})
        STUB.write_text(STUB_SRC)
        STUB.chmod(0o755)
        refuse()
        os.environ.update({**t.env(), "DIAKTOROS_GH_STUB": str(STUB)})
        path = t.LOOPS_DIR / "widgets.json"
        cfg = json.loads(path.read_text())
        (t.TMP / "seat.pat").write_text("token-seat\n")
        (t.TMP / "seat.pat").chmod(0o600)
        cfg["tokens"][t.SEAT] = str(t.TMP / "seat.pat")
        path.write_text(json.dumps(cfg))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(DEAD.unlink, missing_ok=True)
        self.scripts = pathlib.Path(tmp.name)
        (self.scripts / "gate_reviewer.py").write_text(GATE_SRC)
        self.ledger = failures.Ledger(t.STATE_DIR)

    def deliver(self, **payload) -> str:
        """One event through the gate; its failure's id."""
        subprocess.run([sys.executable, str(self.scripts / "gate_reviewer.py")],
                       input=json.dumps({**t.pr_payload(7), **payload}), text=True,
                       capture_output=True, env=dict(os.environ), timeout=60)
        (key,) = [k for k, e in self.ledger.entries().items() if not e.get("resolved")]
        return key

    def runs(self) -> int:
        return len((self.scripts / "runs").read_text())

    def sweep(self) -> list[str]:
        return failures.sweep(self.ledger, "[widgets]", self.scripts, cooldown_s=0)

    def watchdog(self) -> str:
        return subprocess.run([sys.executable, str(SCRIPTS / "watchdog.py")], text=True,
                              capture_output=True, env=dict(os.environ), timeout=120).stdout

    def test_githubs_answer_is_cut_whatever_its_format(self):
        for body in ("Bad credentials", '{"message": "x", "errors": [{"a": 1}], "tail": "leak"}',
                     '{"message": "x", "errors": [{"a": "le', "<html>leak</html>", "(leak)", ""):
            with self.subTest(body=body):
                error = f"HTTP 401{' ' if body else ''}{body}"
                self.assertEqual(token_refused.without_body(f"read: {error}\nnext"),
                                 "read: HTTP 401\nnext")
                reads = [("GET", "/a", error), ("GET", "/b", "HTTP 502 down")]
                self.assertEqual(refused.told("incomplete", None, 0, reads, None, ["rev-bot"])[1],
                                 "GitHub refused rev-bot's token (HTTP 401): "
                                 "GET /a: HTTP 401; GET /b: HTTP 502 down")
                try:
                    raise gh.GitHubError(f"could not post: {error}")
                except gh.GitHubError as exc:
                    _, said, trace = refused.told("crash", exc, 2, [], None, ["rev-bot"])
                self.assertTrue(said.endswith("could not post: HTTP 401"), said)
                self.assertTrue(trace.endswith("could not post: HTTP 401\n"), trace)
        words = token_refused.words(["rev-bot"])
        self.assertEqual(token_refused.without_body(f"{words} — said"), f"{words} — said")

    def test_the_failure_names_the_login_and_never_githubs_answer(self):
        refuse(**SEAT)
        key = self.deliver()
        entry = self.ledger.entries()[key]
        self.assertEqual(entry["refused_logins"], [t.SEAT])
        self.assertIn(f"GitHub refused {t.SEAT}'s token (HTTP 401)", entry["error"])
        self.assertNotIn(BODY, json.dumps(entry))
        self.assertNotIn("token-seat", json.dumps(entry))

    def test_a_refused_event_spends_no_redrive_and_runs_once_when_the_token_works(self):
        refuse(**SEAT)
        key = self.deliver()
        for _ in range(failures.MAX_REDRIVES + 2):
            (line,) = self.sweep()
            self.assertIn(f"once GitHub accepts {t.SEAT}'s token", line)
        self.assertEqual((self.runs(), self.ledger.entries()[key]["redrives"]), (1, 0))
        self.assertIn(f"once GitHub accepts {t.SEAT}'s token",
                      explain.gate_failure_line(self.ledger.entries()[key]))
        refuse()
        self.assertIn("re-driven — completed", self.sweep()[0])
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.runs(), 2)
        self.assertTrue(self.ledger.entries()[key]["resolved"])

    def test_no_answer_about_the_token_keeps_the_event_held(self):
        refuse(**SEAT)
        key = self.deliver()
        refuse(**{t.SEAT.replace("-", "_"): 502})
        self.sweep()
        self.assertEqual((self.runs(), self.ledger.entries()[key]["redrives"]), (1, 0))

    def test_a_credential_that_cannot_be_read_holds_its_event_and_no_other(self):
        refuse(**SEAT)
        held = self.deliver()
        refuse(**{t.SEAT.replace("-", "_"): 502})
        self.deliver_other()
        seat = t.TMP / "seat.pat"
        seat.unlink()
        seat.mkdir()
        self.addCleanup(seat.rmdir)
        refuse()
        with mock.patch.dict(os.environ):
            os.environ.pop("DIAKTOROS_GH_STUB")          # the real read of the file
            line, other = self.sweep_driving()
        self.assertIn(f"once GitHub accepts {t.SEAT}'s token", line)
        self.assertIn("re-driven", other)
        entries = self.ledger.entries()
        self.assertEqual((entries[held]["resolved"], entries[held]["redrives"]), (False, 0))

    def deliver_other(self) -> None:
        subprocess.run([sys.executable, str(self.scripts / "gate_reviewer.py")],
                       input=json.dumps({**t.pr_payload(7), "action": "reopened"}), text=True,
                       capture_output=True, env=dict(os.environ), timeout=60)

    def sweep_driving(self) -> list[str]:
        with mock.patch.object(failures, "redrive", return_value="re-driven — completed") as drive:
            lines = self.sweep()
        drive.assert_called_once()
        return lines

    def test_an_outage_is_redriven_and_given_up_as_before(self):
        refuse(**{t.SEAT.replace("-", "_"): 502})
        key = self.deliver()
        self.assertEqual(self.ledger.entries()[key]["refused_logins"], [])
        for _ in range(failures.MAX_REDRIVES):
            self.assertIn("failed again", self.sweep()[0])
        self.assertIn("gave up after", self.sweep()[0])
        self.assertEqual(self.runs(), 1 + failures.MAX_REDRIVES)

    def test_a_token_refused_after_an_outage_holds_the_event_from_then_on(self):
        refuse(**{t.SEAT.replace("-", "_"): 502})
        key = self.deliver()
        refuse(**SEAT)
        self.sweep()                      # found refused by this re-drive
        self.sweep()
        self.assertEqual((self.runs(), self.ledger.entries()[key]["redrives"]), (2, 0))

    def test_a_token_refused_on_the_last_redrive_leaves_it_for_when_the_token_works(self):
        refuse(**{t.SEAT.replace("-", "_"): 502})
        key = self.deliver()
        for _ in range(failures.MAX_REDRIVES - 1):
            self.sweep()
        refuse(**SEAT)
        for _ in range(3):
            (line,) = self.sweep()
            self.assertNotIn("gave up", line)
        self.assertEqual((self.runs(), self.ledger.entries()[key]["redrives"]),
                         (1 + failures.MAX_REDRIVES, failures.MAX_REDRIVES - 1))
        refuse()
        self.assertIn("re-driven — completed", self.sweep()[0])
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.runs(), 2 + failures.MAX_REDRIVES)

    def test_a_redrive_that_records_nothing_is_counted_whatever_was_refused_before(self):
        refuse(**SEAT)
        key = self.deliver()
        refuse()
        with mock.patch.object(failures, "redrive", return_value="re-drive timed out"):
            for _ in range(failures.MAX_REDRIVES):
                self.sweep()
        self.assertEqual(self.ledger.entries()[key]["redrives"], failures.MAX_REDRIVES)
        self.assertIn("gave up after", self.sweep()[0])

    def test_the_watchdog_says_whose_token_once_and_then_runs_the_event(self):
        refuse(**SEAT)
        key = self.deliver()
        said = self.watchdog()
        self.assertIn(f"GitHub refused {t.SEAT}'s token (HTTP 401) — expired or revoked? "
                      "0 turn(s) and 1 gate event(s) wait for it", said)
        self.assertNotIn(BODY, said)
        self.assertEqual(self.ledger.entries()[key]["redrives"], 0)
        refuse()
        self.watchdog()                    # the real reviewer gate, on the stored event
        self.assertTrue(self.ledger.entries()[key]["resolved"])

    def test_the_alert_repeats_once_per_cooldown_and_leaves_the_read_token_to_its_own(self):
        refuse(**SEAT, **{t.READ_LOGIN.replace("-", "_"): 401})
        loop, watch, now = config.load_id("widgets"), {}, time.time()
        entries = {"k": {"refused_logins": [t.SEAT]}, "r": {"refused_logins": [t.READ_LOGIN]},
                   "done": {"refused_logins": [t.SEAT], "resolved": True}}
        with mock.patch("diaktoros.watch_mode.TEST", False):
            first = token_refused.sweep(loop, watch, now, 3600, entries)
            again = token_refused.sweep(loop, watch, now + 60, 3600, entries)
            later = token_refused.sweep(loop, watch, now + 3700, 3600, entries)
        self.assertEqual((len(first), again, len(later)), (1, [], 1))
        self.assertIn(t.SEAT, first[0])
        self.assertIn("1 gate event(s)", first[0])

    # -- the command ------------------------------------------------------------------------

    def give_up(self) -> str:
        """An event GitHub never delivered, given up on after an outage."""
        refuse(**{t.SEAT.replace("-", "_"): 502})
        key = self.deliver(diaktoros_recovered=True)
        for _ in range(failures.MAX_REDRIVES):
            self.sweep()
        return key

    def redrive(self, key: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(failures, "SCRIPTS_DIR", self.scripts), \
                mock.patch("diaktoros.gate.hooks_read", return_value=(self.armed, "")), \
                contextlib.redirect_stdout(out):
            code = cli.cmd_redrive(SimpleNamespace(event=key))
        return code, out.getvalue()

    armed = True

    def test_redrive_runs_a_recovered_event_the_watchdog_gave_up_on(self):
        key = self.give_up()
        for said in (self.sweep()[0], explain.gate_failure_line(self.ledger.entries()[key])):
            self.assertIn(f"`hermes dk redrive {key}`", said)
        code, said = self.redrive(key)
        self.assertEqual(code, 1)
        self.assertIn("failed again", said)
        refuse()
        ran = self.runs()
        self.assertEqual(self.redrive(key)[0], 0)
        self.assertEqual(self.runs(), ran + 1)
        code, said = self.redrive(key)
        self.assertEqual((code, self.runs()), (2, ran + 1))
        self.assertIn("already settled", said)

    def test_redrive_refuses_what_it_cannot_or_must_not_run(self):
        self.assertEqual(self.redrive("0" * 16)[0], 2)
        key = self.give_up()
        ran = self.runs()
        self.armed = False
        self.assertIn("hermes dk arm --loop widgets", self.redrive(key)[1])
        self.armed = True
        self.ledger.update(key, {"claim": {"sweep": "other", "until": time.time() + 60}})
        self.assertIn("running it now", self.redrive(key)[1])
        self.ledger.update(key, {"claim": {"sweep": "other", "until": 0}})
        with mock.patch("diaktoros.gate.pause.paused_now", return_value={"backup": True}):
            self.assertIn("nothing runs during a backup", self.redrive(key)[1])
        (self.ledger.payload_dir / f"{key}.json").unlink()
        code, said = self.redrive(key)
        self.assertEqual((code, self.runs()), (2, ran))
        self.assertIn("re-deliver it from GitHub", said)
        self.assertIn("re-deliver it from GitHub", explain.gate_failure_line(
            self.ledger.with_payload_state(key, self.ledger.entries()[key])))

    def test_a_redrive_holds_the_event_while_it_runs_and_no_longer(self):
        key = self.give_up()
        during = []
        real = failures.redrive

        def overlapping(*args):
            during.append(self.redrive(key))         # a second command, while the first runs
            return real(*args)
        with mock.patch.object(failures, "redrive", side_effect=overlapping):
            self.assertEqual(self.redrive(key)[0], 1)
        ((code, said),) = during
        self.assertEqual(code, 2)
        self.assertIn("running it now", said)
        self.assertNotIn("claim", self.ledger.entries()[key])


REPO, HEAD = "acme/widgets", "a" * 40


class Turns(unittest.TestCase):
    """A turn, and a claim's read, that a refused token stopped."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.loop = config.normalize({
            "id": "widgets", "repo": REPO, "base": "main", "cap": 3, "fixers": ["fixer"],
            "reviewers": ["rev-bot"], "read_token": "reader", "clone": str(root),
            "state_dir": str(root / "state"),
            "seats": {"reviewer": {"profile": "rev", "route": "r", "login": "rev-bot"},
                      "fixer": {"profile": "fix", "route": "f", "login": "fixer"}}})
        self.db = root / "runs.sqlite"
        self.sup = Supervisor(self.db)
        self.notices = []
        for patch in (mock.patch.object(config, "by_repo", return_value=self.loop),
                      mock.patch.object(observer, "notify", side_effect=lambda *a, **k:
                                        self.notices.append((k["identity"], k["outcome"]))),
                      mock.patch.object(self.sup, "_refresh_check"),
                      mock.patch.object(self.sup, "recover"),
                      mock.patch.object(self.sup, "_shadow_notice"),
                      mock.patch.object(claims, "release_seat")):
            patch.start()
            self.addCleanup(patch.stop)
        token_refused.answered("rev-bot", 200)
        self.addCleanup(token_refused.answered, "rev-bot", 200)

    def row(self, seat="reviewer", state="running", retries=0):
        self.sup.enqueue(f"d-{seat}", REPO, 8, HEAD, seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, owner='w', launch_intent=1, retries=? "
                        "WHERE delivery=?", (state, retries, f"d-{seat}"))
        return self.sup.get(f"d-{seat}")

    def run_turn(self, exc, *, status=401, row=None, launched=False):
        row = row or self.row()

        def body(_self, turn):
            turn.row, turn.loop, turn.launched = row, self.loop, launched
            token_refused.answered("rev-bot", status)
            raise exc
        with mock.patch.object(turns.ClaimAndLaunch, "_production_turn", body):
            self.sup._run_production(row["id"], "w")
        return self.sup.get(row["delivery"])

    REFUSED = trusted_fetch.TokenRefused(token_refused.words(["rev-bot"]))

    def assertHeld(self, got, retries=0):
        self.assertEqual((got["state"], got["retries"]), ("waiting", retries), got["error"])
        self.assertEqual(token_refused.held_login(got["error"]), "rev-bot")
        self.assertAlmostEqual(got["retry_at"], time.time() + token_refused.POLL_S, delta=30)

    def test_a_refused_turn_waits_for_its_login_however_often_it_is_tried(self):
        row = self.row(retries=MAX_RETRIES - 1)     # one more counted failure would end it
        for _ in range(MAX_RETRIES + 1):
            with ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET state='running', owner='w'")
            self.assertHeld(self.run_turn(self.REFUSED, row=row), MAX_RETRIES - 1)
        self.assertEqual({identity for identity, _ in self.notices},
                         {f"{row['id']}:held:token:rev-bot"})       # one notice, not one per poll
        self.assertIn("GitHub refused rev-bot's token (HTTP 401)", self.notices[0][1])

    def test_an_outage_still_spends_a_retry(self):
        for status in (None, 502, 403, 429):
            with self.subTest(status=status):
                got = self.run_turn(trusted_fetch.FetchDenied("GitHub response unavailable"),
                                    status=status, row=self.row())
                self.assertEqual((got["state"], got["retries"]), ("waiting", 1))
                self.assertIn("GitHub response unavailable", got["error"])

    def test_a_write_the_broker_refused_for_the_token_is_held_and_one_never_tried_is_not(self):
        tried = "agent exited without a confirmed scoped write (last refused: x)"
        self.assertHeld(self.run_turn(trusted_turn.TurnDenied(tried), launched=True))
        with ledger.connect(self.db) as con:
            con.execute("DELETE FROM runs")
        got = self.run_turn(trusted_turn.TurnUnpublished(
            "agent exited without a confirmed scoped write "
            f"({trusted_turn.NEVER_CALLED})"), launched=True, row=self.row())
        self.assertIn(trusted_turn.NEVER_CALLED, got["error"])

    def test_a_final_reason_stands_whatever_else_was_refused(self):
        got = self.run_turn(ValueError("PR head moved"))
        self.assertEqual(got["state"], "failed")
        self.assertIn("PR head moved", got["error"])

    def test_a_login_with_no_token_to_send_is_held_only_if_github_refused_it(self):
        exc = gh.GitHubError("App rev-bot could not mint a token (HTTP 401 bad JWT)")
        self.assertHeld(self.run_turn(exc))
        with ledger.connect(self.db) as con:
            con.execute("DELETE FROM runs")
        got = self.run_turn(gh.GitHubError("no token file"), status=200, row=self.row())
        self.assertEqual(got["state"], "failed")

    def test_a_final_reason_keeps_no_answer_of_githubs(self):
        got = self.run_turn(ValueError(f"read failed: HTTP 401 {BODY}"))
        self.assertEqual(got["state"], "failed")
        self.assertNotIn(BODY, got["error"])

    def test_a_turn_with_a_write_on_record_is_never_held_for_replay(self):
        with mock.patch.object(run_supervisor, "write_records", return_value="triage recorded"):
            got = self.run_turn(run_supervisor.RetryableError(
                'read failed: HTTP 401 {"message": "Bad credentials"}'))
        self.assertEqual(got["state"], "failed")
        self.assertTrue(got["error"].startswith("GitHub refused rev-bot's token (HTTP 401); "))
        self.assertNotIn(BODY, got["error"])

    def test_a_shadow_is_held_only_if_its_model_never_ran(self):
        seat = run_supervisor.SHADOW
        self.assertHeld(self.run_turn(self.REFUSED, row=self.row(seat), launched=True))
        with ledger.connect(self.db) as con:
            con.execute("DELETE FROM runs")
        got = self.run_turn(run_supervisor.RetryableError("broker read failed"),
                            row=self.row(seat), launched=True)
        self.assertEqual(got["state"], "failed")

    def test_a_refused_claim_read_spends_no_attempt_and_an_outage_does(self):
        for status, retries in ((401, 0), (502, 1)):
            with self.subTest(status=status):
                with ledger.connect(self.db) as con:
                    con.execute("DELETE FROM runs")
                row = self.row(state="pending")
                read = turns._ClaimRead(read_error="PR unreadable", since=time.time())
                token_refused.answered("rev-bot", status)
                self.sup._claim_commit(row, read)
                got = self.sup.get(row["delivery"])
                self.assertEqual((got["state"], got["retries"] or 0), ("waiting", retries))
                self.assertEqual(token_refused.held_login(got["error"]),
                                 "" if retries else "rev-bot")
                token_refused.answered("rev-bot", 200)

    def test_a_held_turn_is_explained_with_the_token_to_replace(self):
        got = self.run_turn(self.REFUSED)
        row = {**dict(got), "write": None}
        self.assertEqual(views.hold_explanation(row)["reason_code"], "token_refused")
        self.assertIn("replace rev-bot's token", views.next_step(row, "widgets"))

    def test_held_turns_are_counted_for_the_alert(self):
        self.run_turn(self.REFUSED)
        with mock.patch.object(config, "host_path", return_value=self.db):
            self.assertEqual(token_refused.waiting(self.loop, {}), {"rev-bot": (1, 0)})


class GitHub(http.server.BaseHTTPRequestHandler):
    """GitHub on loopback: an account per token, 401 for any other token, and one open PR."""
    accounts: dict[str, dict] = {}
    refused: list[str] = []

    def as_app(self, token: str, path: str) -> tuple[int, object]:
        """What GitHub answers an App's own JWT: its installation, a token for it, and itself."""
        if token != "jwt-good":
            self.refused.append(token)
            return 401, JWT_BODY
        return (201, {"token": "good-rev-app[bot]", "expires_at": "2099-01-01T00:00:00Z"}) \
            if self.command == "POST" else (200, APP if path == "/app" else {"id": 5})

    def do_GET(self):
        token = self.headers["Authorization"].split()[-1]
        account = self.accounts.get(token)
        path = self.path.split("?")[0]
        if token.startswith("jwt-"):
            return self.answer(*self.as_app(token, path))
        if account is None:
            self.refused.append(token)
        status, body = ((401, {"message": BODY}) if account is None else (200, account)
                        if path == "/user" else (200, {**account, "type": "Bot"})
                        if path == "/users/rev-app[bot]" else (200, PULL) if path == f"/repos/{REPO}/pulls/8"
                        else (200, []))
        self.answer(status, body)

    do_POST = do_GET

    def answer(self, status: int, body: object) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


APP, JWT_BODY = {"id": 7, "slug": "rev-app"}, "bad JWT: could not be decoded"
PULL = {"number": 8, "state": "open", "draft": False, "user": {"login": "fixer"}, "body": "",
        "title": "t", "labels": [], "requested_reviewers": [{"login": "rev-bot"}],
        "base": {"ref": "main", "sha": "b" * 40, "repo": {"full_name": REPO}},
        "head": {"ref": "fix-8", "sha": HEAD, "repo": {"full_name": REPO}}}


class Recovery(unittest.TestCase):
    """A queued review whose seat token is dead, then replaced (review of #3389, F4). The claim,
    the launch, the ledger and the sweep's ``recover`` are the real ones, and each login's token
    is read from its file and sent to a GitHub on loopback. Only the sandbox is faked: the turn
    does the real identity check that stages every checkout, then counts one model call."""
    REVIEWER = "rev-bot"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        GitHub.accounts = {f"good-{login}": {"login": login, "id": number}
                           for number, login in enumerate(("reader", self.REVIEWER, "fixer"), 1)}
        GitHub.refused = []
        tokens = {}
        for login in {"reader", "rev-bot", "fixer"} & {"reader", self.REVIEWER, "fixer"}:
            tokens[login] = str(self.root / f"{login}.pat")
            self.token(login, f"good-{login}")
        self.loop = config.normalize({
            "id": "widgets", "repo": REPO, "base": "main", "cap": 3, "fixers": ["fixer"],
            "reviewers": [self.REVIEWER], "read_token": "reader", "clone": str(self.root),
            "state_dir": str(self.root / "state"), "tokens": tokens, **self.apps(),
            "seats": {"reviewer": {"profile": "rev", "route": "r", "login": self.REVIEWER},
                      "fixer": {"profile": "fix", "route": "f", "login": "fixer"}}})
        env = {k: v for k, v in os.environ.items() if k != "DIAKTOROS_GH_STUB"}
        self.model_calls = 0
        inference = mock.Mock(upstream="https://x.example", provider="p", profile="rev", key="k",
                              model="m", api_mode="codex_responses", proxy_model="",
                              client_identity="", reasoning_effort="")
        for patch in (mock.patch.dict(os.environ, {**env, "HERMES_HOME": str(self.root)}, clear=True),
                      mock.patch.object(gh, "API", f"http://127.0.0.1:{server.server_port}"),
                      mock.patch.object(config, "by_repo", return_value=self.loop),
                      mock.patch.object(observer, "notify"),
                      mock.patch.object(seat_model, "load_runtime", return_value=dict.fromkeys(
                          ("source", "venv", "runtime", "rust"), "/x")),
                      mock.patch.object(seat_model, "resolve_seat", return_value=inference),
                      mock.patch.object(turn_prompts, "isolated_prompt", return_value="PROMPT"),
                      mock.patch.object(pr_facts, "pr_change", return_value=None),
                      mock.patch.object(trusted_turn, "run_turn", side_effect=self.sandbox)):
            patch.start()
            self.addCleanup(patch.stop)
        self.db = self.root / "runs.sqlite"
        (self.root / "runtime.json").write_text("{}")          # load_runtime is faked above
        (self.root / "runtime.json").chmod(0o600)
        self.sup = Supervisor(self.db, production_config=self.root / "runtime.json",
                              hermes_home=self.root)
        spawn = mock.patch.object(self.sup, "_spawn")        # the test is the worker
        spawn.start()
        self.addCleanup(spawn.stop)
        self.addCleanup(token_refused.answered, self.REVIEWER, 200)
        self.sup.submit("d", REPO, 8, HEAD, "reviewer")

    def apps(self) -> dict:
        return {}

    def credential(self, good: bool) -> None:
        """Whether the reviewer's credential file holds one GitHub accepts."""
        self.token(self.REVIEWER, f"good-{self.REVIEWER}" if good else "expired")

    def token(self, login: str, value: str) -> None:
        path = self.root / f"{login}.pat"
        path.write_text(value + "\n")
        path.chmod(0o600)

    def sandbox(self, loop, scope, on_launch=None, **kwargs) -> int:
        trusted_fetch._identity(loop, REPO, 8, scope.head, "fix-8", "reviewer")
        on_launch()
        self.model_calls += 1
        return 0

    def poll(self):
        """The next sweep, once the row's wait is over: ``recover``, then a worker."""
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET retry_at=0 WHERE state='waiting'")
        self.sup.recover()
        github_app.forget()             # each worker is a process of its own
        self.sup._run_one()
        return self.sup.get("d")

    def test_a_held_review_calls_no_model_until_the_token_works_and_then_runs_once(self):
        self.credential(False)
        self.sup._run_one()
        for polls in range(MAX_RETRIES + 2):              # past what an outage may spend
            row = self.sup.get("d")
            self.assertEqual((row["state"], row["retries"]), ("waiting", 0), row["error"])
            self.assertEqual(token_refused.held_login(row["error"]), self.REVIEWER)
            self.assertEqual((self.model_calls, len(GitHub.refused)), (0, polls + 1))
            self.sup.recover()                            # before its time: not even asked
            self.sup._run_one()
            self.assertEqual(len(GitHub.refused), polls + 1)
            self.poll()
        self.credential(True)             # replaced, and nothing else done
        row = self.poll()
        self.assertEqual((row["state"], self.model_calls), ("succeeded", 1), row["error"])
        for _ in range(3):
            self.assertEqual(self.poll()["state"], "succeeded")
        self.assertEqual(self.model_calls, 1)

    def test_a_held_review_whose_head_moved_meanwhile_never_runs(self):
        self.credential(False)
        self.sup._run_one()
        self.assertEqual(self.sup.get("d")["state"], "waiting", self.sup.get("d")["error"])
        self.credential(True)
        with mock.patch.dict(PULL, {"head": {**PULL["head"], "sha": "c" * 40}}):
            row = self.poll()
        self.assertNotIn(row["state"], ("succeeded", "waiting"), row["error"])
        self.assertEqual(self.model_calls, 0)


class AppRecovery(Recovery):
    """The same for a reviewer that is a GitHub App, whose key GitHub refuses (review of #3389,
    F3 and F5): there is no token to send, and the answer to its JWT is plain text."""
    REVIEWER = "rev-app[bot]"

    def setUp(self):
        signed = mock.patch.object(github_app, "jwt", side_effect=lambda loop, login, now=None:
                                   "jwt-" + pathlib.Path(loop["apps"][login]["key_file"]).read_text())
        signed.start()
        self.addCleanup(signed.stop)
        github_app.forget()
        self.addCleanup(github_app.forget)
        super().setUp()

    def apps(self) -> dict:
        self.credential(True)
        return {"apps": {self.REVIEWER: {"app_id": APP["id"], "key_file": str(self.root / "app.pem")}}}

    def credential(self, good: bool) -> None:
        (self.root / "app.pem").write_text("good" if good else "expired")
        (self.root / "app.pem").chmod(0o600)

    def test_githubs_answer_to_the_key_is_in_no_record_or_notice(self):
        self.credential(False)
        self.sup._run_one()
        with ledger.connect(self.db) as con:
            kept = json.dumps([list(map(str, row)) for row in con.execute("SELECT * FROM runs")])
        self.assertIn(f"GitHub refused {self.REVIEWER}'s token (HTTP 401)", kept)
        self.assertNotIn(JWT_BODY, kept + str(observer.notify.call_args_list))
        with self.assertRaises(broker.BrokerDenied) as caught:
            broker._verify_identities(self.loop, ("reader", self.REVIEWER), "both")
        self.assertEqual(str(caught.exception), f"could not mint a token for {self.REVIEWER} (HTTP 401)")

    def test_a_key_refused_while_its_last_token_still_works_is_held_too(self):
        self.assertEqual(gh.token(self.loop, self.REVIEWER), f"good-{self.REVIEWER}")
        self.credential(False)
        self.sup._run_one()
        row = self.sup.get("d")
        self.assertEqual((row["state"], row["retries"], self.model_calls), ("waiting", 0, 0), row["error"])
        self.assertEqual(token_refused.held_login(row["error"]), self.REVIEWER)
        self.credential(True)
        self.assertEqual((self.poll()["state"], self.model_calls), ("succeeded", 1))

    def key_refused_while_its_token_works(self) -> None:
        """A review held for the App's key, whose installation token GitHub still accepts."""
        self.assertEqual(gh.token(self.loop, self.REVIEWER), f"good-{self.REVIEWER}")
        self.credential(False)
        self.sup._run_one()
        self.assertEqual(self.sup.get("d")["state"], "waiting", self.sup.get("d")["error"])
        read = gh.request(self.loop, f"/repos/{REPO}/pulls/8", login=self.REVIEWER)
        self.assertEqual(read.error, "", "the token still reads, so only the key can say")

    def alerts(self, watch: dict, cooldown: float = 0, **loop) -> list[str]:
        with mock.patch.object(config, "host_path", side_effect=lambda what: self.db):
            return token_refused.sweep({**self.loop, **loop}, watch, time.time(), cooldown, {})

    def test_the_watchdog_says_a_key_is_refused_while_its_last_token_still_works(self):
        self.key_refused_while_its_token_works()
        for loop in ({}, {"read_token": self.REVIEWER}):    # a read App still reads: no other alert
            with self.subTest(loop=loop):
                watch = {}
                (line,) = self.alerts(watch, 3600, **loop)
                self.assertIn(f"GitHub refused {self.REVIEWER}'s token (HTTP 401)", line)
                self.assertIn("1 turn(s) and 0 gate event(s) wait for it", line)
                self.assertEqual(self.alerts(watch, 3600, **loop), [], "once per cooldown")
        github_app.forget()             # and with no token left, the read App's own alert says it
        self.assertEqual(self.alerts({}, read_token=self.REVIEWER), [])
        self.credential(True)
        self.assertEqual(self.alerts({}), [])

    def test_a_gate_event_waits_for_the_key_while_its_last_token_still_works(self):
        self.key_refused_while_its_token_works()
        held = failures.Ledger(self.root / "state")
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "gate_reviewer.py").write_text("")
        held.record("e1", {"gate": "gate_reviewer", "repo": REPO, "pr": 8, "head": HEAD,
                           "kind": "incomplete", "error": token_refused.words([self.REVIEWER]),
                           "redrivable": True, "refused_logins": [self.REVIEWER]}, "{}")
        with mock.patch.object(failures, "redrive", return_value="done") as run:
            for _ in range(failures.MAX_REDRIVES + 1):
                failures.sweep(held, "[widgets]", scripts, cooldown_s=0)
            self.assertEqual((run.call_count, held.entries()["e1"]["redrives"]), (0, 0))
            self.credential(True)
            failures.sweep(held, "[widgets]", scripts, cooldown_s=0)
            self.assertEqual(run.call_count, 1)

    def test_a_key_github_gave_no_answer_about_is_unknown(self):
        self.key_refused_while_its_token_works()
        for status, said in ((None, "unknown"), (500, "unknown"), (401, "refused"), (200, "accepted")):
            with self.subTest(status=status), mock.patch.object(
                    github_app, "_as_app", return_value=gh.Response(None, "x", status, {})):
                self.assertEqual(token_refused.Probe()(self.loop, self.REVIEWER), said)
        with mock.patch.object(github_app, "_as_app", side_effect=github_app.AppError("cannot sign")):
            self.assertEqual(token_refused.Probe()(self.loop, self.REVIEWER), "unknown")


class Fetch(unittest.TestCase):
    """The code export's reads: a 401 is raised by its login, anything else as an outage."""

    def ask(self, code: int):
        loop = {"repo": REPO, "read_token": "reader"}
        error = urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(BODY.encode()))
        opener = SimpleNamespace(open=mock.Mock(side_effect=error))
        raised = []
        with mock.patch.object(gh, "token", return_value="secret-token"), \
                mock.patch("diaktoros.config.host_guards.guard_network"), \
                mock.patch("urllib.request.urlopen", side_effect=error), \
                mock.patch("urllib.request.build_opener", return_value=opener):
            for read in (lambda: trusted_fetch._request(loop, "/user", "rev-bot", 100, "x"),
                         lambda: trusted_fetch._fetch_tarball(loop, REPO, "rev-bot", HEAD, 100)):
                with self.assertRaises(trusted_fetch.FetchDenied) as caught:
                    read()
                raised.append(caught.exception)
        return raised

    def test_only_a_401_names_the_login(self):
        self.addCleanup(token_refused.answered, "rev-bot", 200)
        began = time.time()
        for exc in self.ask(401):
            self.assertIsInstance(exc, trusted_fetch.TokenRefused)
            self.assertEqual(str(exc), "GitHub refused rev-bot's token (HTTP 401)")
        self.assertEqual(token_refused.since(began), ["rev-bot"])
        for exc in self.ask(502) + self.ask(403):
            self.assertEqual(str(exc), "GitHub response unavailable")
            self.assertNotIsInstance(exc, trusted_fetch.TokenRefused)

    def test_an_app_key_github_refuses_counts_as_its_login(self):
        began = time.time()
        self.addCleanup(token_refused.answered, "app[bot]", 200)
        with mock.patch.object(gh, "token_path", return_value=None), \
                mock.patch("diaktoros.github_app.is_app", return_value=True), \
                mock.patch("diaktoros.github_app.installation_token",
                           side_effect=gh.GitHubError("could not mint (HTTP 401 bad JWT)")):
            with self.assertRaises(gh.GitHubError):
                gh.token({"repo": REPO}, "app[bot]")
        self.assertEqual(token_refused.since(began), ["app[bot]"])

    def test_an_accepted_call_withdraws_the_refusal_and_an_outage_does_not(self):
        began = time.time()
        token_refused.answered("Rev-Bot", 401)
        for status in (None, 500, 503):
            token_refused.answered("rev-bot", status)
            self.assertEqual(token_refused.since(began), ["Rev-Bot"])
        token_refused.answered("rev-bot", 404)
        self.assertEqual(token_refused.since(began), [])


if __name__ == "__main__":
    unittest.main()
