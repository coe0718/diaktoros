"""#2795: the fixer's status of each finding, ``request_review --findings "F1=fixed,..."``.

The client's flag and the shared rule (``wire``), then the real RunBroker on a real Unix socket
(``test_fixer_answers``' harness: GitHub an in-memory fake, the push a stub): the broker refuses a
status it cannot take before the request is spent, lists the statuses at the end of the answers
comment, and keeps them for the PR (``finding_status``).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import dataclasses
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_answers as base  # noqa: E402
from diaktoros import broker_client, finding_status, wire  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402

HEAD, NEW_HEAD = base.HEAD, base.NEW_HEAD
OPEN = {"F1": {"state": "open", "head": HEAD}, "F2": {"state": "open", "head": HEAD},
        "F3": {"state": "fixed", "head": HEAD}}
LINE = ("**Fixer's status of each finding** (host-checked against the open findings): "
        "F1 fixed · F2 not fixed")


class Rule(unittest.TestCase):
    def test_the_flag_reads_as_a_status_map(self):
        self.assertEqual(wire.finding_statuses(" f1=Fixed, F2 = not-fixed,F10=disputed"),
                         {"F1": "fixed", "F2": "not-fixed", "F10": "disputed"})

    def test_a_malformed_flag_is_refused_by_what_is_wrong(self):
        for text, says in (("F1=done", "must be one of fixed, not-fixed, disputed"),
                           ("F01=fixed", "is not a finding id like F1"),
                           ("F1=fixed,F1=not-fixed", "F1 is given twice"),
                           ("F1", "write each finding as F<n>=<status>"),
                           ("", "write each finding as F<n>=<status>"),
                           ("F٣=fixed", "is not a finding id like F1"),
                           (",".join(f"F{n}=fixed" for n in range(1, 66)), "at most 64")):
            with self.subTest(text=text[:20]), self.assertRaises(ValueError) as caught:
                wire.finding_statuses(text)
            self.assertIn(says, str(caught.exception))

    def test_the_wire_value_must_be_a_non_empty_map(self):
        for value in ({}, [], "F1=fixed", {"F1": "open"}, {1: "fixed"}):
            with self.subTest(value=value):
                self.assertNotEqual(wire.finding_status_error(value), "")


class Client(unittest.TestCase):
    def run_client(self, *argv):
        """``broker_client.main`` with ``argv``: ``(exit code, what call() was sent)``."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        answers = Path(tmp.name) / "answers.md"
        answers.write_text(base.ANSWERS)
        argv = [a.replace("ANSWERS", str(answers)) for a in argv]
        sent = []
        with mock.patch.object(sys, "argv", ["broker_client", *argv]), \
                mock.patch.object(broker_client, "call",
                                  side_effect=lambda op, **kw: sent.append((op, kw)) or
                                  {"ok": True}), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                broker_client.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        self.err = err.getvalue()
        return code, sent

    def test_the_statuses_are_sent_with_the_answers(self):
        code, sent = self.run_client("request_review", "--answers-file", "ANSWERS",
                                     "--findings", "F1=fixed,F2=not-fixed")
        self.assertEqual(code, 0)
        [(op, kw)] = sent
        self.assertEqual((op, kw["findings"], kw["body"]),
                         ("request_review", {"F1": "fixed", "F2": "not-fixed"}, base.ANSWERS))

    def test_the_flag_is_refused_before_anything_is_sent(self):
        for argv, says in ((("request_review", "--findings", "F1=fixed"), "needs --answers-file"),
                           (("request_review", "--answers-file", "ANSWERS", "--decline",
                             "size-limit", "--findings", "F1=fixed"), "is not a --decline"),
                           (("push", "--findings", "F1=fixed"), "is a request_review option"),
                           (("request_review", "--answers-file", "ANSWERS", "--findings",
                             "F1=maybe"), "--findings: F1: the status must be one of")):
            with self.subTest(argv=argv):
                code, sent = self.run_client(*argv)
                self.assertEqual((code, sent), (2, []))
                self.assertIn(says, self.err)

    def test_a_request_without_the_flag_sends_no_findings_field(self):
        payloads = []

        class Conn:
            def __init__(self, *a): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def settimeout(self, _t): pass
            def connect(self, _p): pass
            def sendall(self, frame): payloads.append(json.loads(frame))
            def recv(self, _n): return b'{"ok": true}\n'

        with mock.patch.object(broker_client.socket, "socket", Conn):
            broker_client.call("request_review", body="a", socket_path="s")
            broker_client.call("request_review", body="a", socket_path="s",
                               findings={"F1": "fixed"})
            broker_client.call("review", verdict="APPROVE", body="a", socket_path="s",
                               findings={"F1": "fixed"})
        self.assertEqual([sorted(p) for p in payloads],
                         [["body", "operation", "verdict"],
                          ["body", "findings", "operation", "verdict"],
                          ["body", "operation", "verdict"]])


class Open:
    """F1 and F2 open at the head, F3 fixed (``State.findings_put``)."""

    def setUp(self):
        super().setUp()
        self.st = state_mod.state_for(self.loop)
        self.st.findings_put(7, {"findings": dict(OPEN), "last_head": HEAD})

    def request(self, server, findings=None, body=base.ANSWERS, **extra):
        payload = {"operation": "request_review", "body": body, **extra}
        if findings is not None:
            payload["findings"] = findings
        return self.send(server, payload)


class Broker(Open, base.Base):
    def pushed_and_requested(self, findings):
        with self.serving() as server:
            self.assertTrue(self.send(server, {"operation": "push",
                                               "manifest": base.manifest()})["ok"])
            return self.request(server, findings)

    def test_the_statuses_are_listed_on_the_comment_and_kept_for_the_head(self):
        result = self.pushed_and_requested({"F2": "not-fixed", "F1": "fixed"})
        self.assertTrue(result["ok"], result)
        comment = self.fake.posts()[0][1]["body"]
        self.assertIn(base.ANSWERS.strip() + "\n\n" + LINE + "\n", comment)
        self.assertEqual(finding_status.read(self.st, 7),
                         (NEW_HEAD, {"F1": "fixed", "F2": "not-fixed"}))
        self.assertEqual(finding_status.not_fixed(self.st, 7), ["F2"])
        [row] = self.ledger()
        self.assertEqual(row["body"], base.ANSWERS)        # the ledger keeps the fixer's own text

    def test_a_status_the_broker_cannot_take_is_refused_unspent(self):
        cases = (({"F3": "fixed"}, "names F3, which is not a finding open at this head "
                                   "(open: F1, F2)"),
                 ({"F9": "fixed", "F1": "fixed"}, "names F9"),
                 ({"F1": "open"}, "the status must be one of"),
                 ({}, "must name at least one finding"),
                 ("F1=fixed", "must name at least one finding"),
                 (["F1"], "must name at least one finding"))
        with self.serving() as server:
            self.assertTrue(self.send(server, {"operation": "push",
                                               "manifest": base.manifest()})["ok"])
            for findings, says in cases:
                with self.subTest(findings=findings):
                    result = self.request(server, findings)
                    self.assertFalse(result["ok"])
                    self.assertIn(says, result["error"])
                    self.assertIn("nothing was written, resubmit", result["error"])
            self.assertEqual(self.fake.posts(), [])
            self.assertTrue(self.request(server, {"F1": "fixed"})["ok"])   # still unspent
        self.assertEqual(finding_status.read(self.st, 7), (NEW_HEAD, {"F1": "fixed"}))

    def test_statuses_ride_on_answers_only(self):
        with self.serving() as server:
            self.send(server, {"operation": "push", "manifest": base.manifest()})
            result = self.request(server, {"F1": "fixed"}, body="")
            self.assertFalse(result["ok"])
            self.assertIn("--findings rides on your answers", result["error"])
            self.assertEqual(self.fake.posts(), [])

    def test_answers_without_statuses_clear_the_prs(self):
        finding_status.record(self.st, 7, HEAD, {"F1": "not-fixed"})
        self.assertTrue(self.pushed_and_requested(None)["ok"])
        self.assertEqual(finding_status.read(self.st, 7), (NEW_HEAD, {}))
        self.assertNotIn("Fixer's status", self.fake.posts()[0][1]["body"])

    def test_only_a_request_review_carries_the_field(self):
        for request in ({"operation": "review", "verdict": "APPROVE", "body": "x",
                         "findings": {"F1": "fixed"}},
                        {"operation": "ruling", "verdict": "ACCEPT", "body": "x",
                         "findings": {"F1": "fixed"}},
                        {"operation": "request_review", "verdict": "", "body": "x",
                         "findings": {"F1": "fixed"}, "extra": 1}):
            with self.subTest(op=request["operation"]), \
                    self.assertRaises(broker_ipc.ProtocolError) as caught:
                broker_ipc.RunBroker._review_fields(request, json.dumps(request).encode())
            self.assertIn("unsupported request fields", str(caught.exception))


class CIFix(Open, base.Base):
    def setUp(self):
        super().setUp()
        self.scope = dataclasses.replace(self.scope, ci_fix=True, merge=None)

    def test_a_decline_takes_no_statuses_and_leaves_the_prs_as_they_were(self):
        finding_status.record(self.st, 7, HEAD, {"F1": "not-fixed"})
        with mock.patch("diaktoros.observer.notify"), self.serving() as server:
            refused = self.request(server, {"F1": "fixed"}, verdict="DECLINE:not-this-pr")
            self.assertFalse(refused["ok"])
            self.assertIn("never on a --decline", refused["error"])
            self.assertTrue(self.request(server, verdict="DECLINE:not-this-pr")["ok"])
        self.assertEqual(finding_status.read(self.st, 7), (HEAD, {"F1": "not-fixed"}))


if __name__ == "__main__":
    unittest.main()
