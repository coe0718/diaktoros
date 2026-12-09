"""#2793: a REJECT says whether the work is unfinished (with what the next round must do) or a
disagreement about it. ``ruling_terms.check`` is the one rule; the sandbox client refuses what
the broker would before anything is sent, and an older ledger gains the columns.

The broker's own refusal (before the ruling is spent) and the comment and notice are tested on
the real broker in ``test_adjudicator_isolated``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from diaktoros import broker_client, ruling_terms
from diaktoros.run_supervisor import Supervisor

MUST = ["F7: bound the retry in src/x.py:12", "a test that fails without F7"]


class Check(unittest.TestCase):
    def test_a_well_formed_ruling_comes_back_as_the_ledger_stores_it(self):
        for verdict, kind, must, want in (
                ("ACCEPT", None, None, (None, None)),
                ("RESPEC", None, None, (None, None)),
                ("REJECT", "disagreement", None, ("disagreement", None)),
                ("REJECT", "unfinished", MUST, ("unfinished", MUST)),
                ("REJECT", "unfinished", ["  F1:\n fix   it "], ("unfinished", ["F1: fix it"])),
                ("REJECT", "unfinished", ["x" * ruling_terms.ITEM_MAX] * ruling_terms.MUST_MAX,
                 ("unfinished", ["x" * ruling_terms.ITEM_MAX] * ruling_terms.MUST_MAX))):
            with self.subTest(verdict=verdict, kind=kind, must=must and must[:1]):
                self.assertEqual(ruling_terms.check(verdict, kind, must), want)

    def test_a_malformed_one_says_what_to_fix(self):
        for verdict, kind, must, says in (
                ("ACCEPT", "unfinished", None, "only a REJECT"),
                ("RESPEC", None, MUST, "only a REJECT"),
                ("ACCEPT", None, [], "only a REJECT"),
                ("REJECT", None, None, "needs --kind"),
                ("REJECT", "incomplete", MUST, "needs --kind"),
                ("REJECT", "disagreement", MUST, "takes none"),
                ("REJECT", "disagreement", [], "takes none"),
                ("REJECT", "unfinished", None, "1 to 10"),
                ("REJECT", "unfinished", [], "1 to 10"),
                ("REJECT", "unfinished", "F7", "1 to 10"),
                ("REJECT", "unfinished", ["F7", " \n"], "none empty"),
                ("REJECT", "unfinished", ["F7", 3], "none empty"),
                ("REJECT", "unfinished", ["x"] * (ruling_terms.MUST_MAX + 1), "1 to 10"),
                ("REJECT", "unfinished", ["x" * (ruling_terms.ITEM_MAX + 1)], "at most")):
            with self.subTest(verdict=verdict, kind=kind, must=str(must)[:20]):
                with self.assertRaises(ValueError) as caught:
                    ruling_terms.check(verdict, kind, must)
                self.assertIn(says, str(caught.exception))

    def test_the_comment_and_the_notice_say_the_kind(self):
        self.assertEqual(ruling_terms.comment_text("unfinished", MUST),
                         "**Unfinished work.** The next round must:\n\n1. " + MUST[0]
                         + "\n2. " + MUST[1])
        self.assertIn("disagreement about the work", ruling_terms.comment_text("disagreement", None))
        self.assertEqual(ruling_terms.comment_text(None, None), "")
        for row, clause in (({"kind": "unfinished", "must": json.dumps(MUST)}, " (unfinished: 2 items)"),
                            ({"kind": "unfinished", "must": json.dumps(MUST[:1])}, " (unfinished: 1 item)"),
                            ({"kind": "disagreement", "must": None}, " (a disagreement)"),
                            ({"kind": None, "must": None}, ""), ({}, "")):
            with self.subTest(row=row):
                self.assertEqual(ruling_terms.notice_clause(row), clause)
        # The notice carries facts only, never an item's text.
        self.assertNotIn("F7", ruling_terms.notice_clause({"kind": "unfinished",
                                                           "must": json.dumps(MUST)}))
        for raw in (None, "", "not json", '{"a": 1}', '["a", 2]'):
            with self.subTest(raw=raw):
                self.assertEqual(ruling_terms.loaded({"must": raw}),
                                 ["a"] if raw == '["a", 2]' else [])


class Prompt(unittest.TestCase):
    def test_the_adjudicator_is_asked_for_a_rejects_kind_and_list(self):
        from diaktoros import prompts
        for words in ("--kind unfinished", "--must", "--kind disagreement",
                      "is not spent, so fix it and submit again"):
            with self.subTest(words):
                self.assertIn(words, " ".join(prompts.ISOLATED_ADJUDICATOR.split()))


class Client(unittest.TestCase):
    """The sandbox's ``broker_client ruling`` (standalone: its own copy of the limits)."""

    def run_client(self, *argv):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "ruling.txt"
        path.write_text("Not finished: F7 stands.")
        argv = [str(path) if a == "BODY" else a for a in argv]
        sent = []
        with mock.patch.object(sys, "argv", ["broker_client", *argv]), \
                mock.patch.object(broker_client, "call",
                                  side_effect=lambda op, **kw: sent.append((op, kw)) or
                                  {"ok": True}), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                broker_client.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, sent

    def test_the_limits_are_the_brokers(self):
        self.assertEqual(broker_client.RULING_KINDS, ruling_terms.KINDS)
        self.assertEqual(broker_client.MUST_MAX, ruling_terms.MUST_MAX)
        self.assertEqual(broker_client.MUST_ITEM_MAX, ruling_terms.ITEM_MAX)

    def test_a_rejects_kind_and_list_are_sent(self):
        code, [(op, kw)] = self.run_client("ruling", "--verdict", "REJECT", "--body-file", "BODY",
                                           "--kind", "unfinished", "--must", MUST[0],
                                           "--must", MUST[1])
        self.assertEqual((code, op, kw["kind"], kw["must"]), (0, "ruling", "unfinished", MUST))
        code, [(op, kw)] = self.run_client("ruling", "--verdict", "ACCEPT", "--body-file", "BODY")
        self.assertEqual((code, kw["kind"], kw["must"]), (0, "", []))

    def test_terms_the_broker_would_refuse_are_refused_before_sending(self):
        base = ("ruling", "--body-file", "BODY")
        for extra in (("--verdict", "REJECT"),
                      ("--verdict", "REJECT", "--must", "F7"),
                      ("--verdict", "REJECT", "--kind", "unfinished"),
                      ("--verdict", "REJECT", "--kind", "unfinished",
                       *[a for _ in range(ruling_terms.MUST_MAX + 1) for a in ("--must", "x")]),
                      ("--verdict", "REJECT", "--kind", "disagreement", "--must", "F7"),
                      ("--verdict", "REJECT", "--kind", "later", "--must", "F7"),
                      ("--verdict", "ACCEPT", "--kind", "unfinished"),
                      ("--verdict", "RESPEC", "--must", "F7"),
                      # #2935: an item the broker would refuse.
                      ("--verdict", "REJECT", "--kind", "unfinished", "--must", "F7",
                       "--must", " \n "),
                      ("--verdict", "REJECT", "--kind", "unfinished",
                       "--must", "x" * (ruling_terms.ITEM_MAX + 1))):
            with self.subTest(extra=extra):
                self.assertEqual(self.run_client(*base, *extra), (2, []))
        self.assertEqual(self.run_client("review", "--verdict", "APPROVE", "--body-file", "BODY",
                                         "--kind", "unfinished"), (2, []))

    def test_a_blank_body_is_refused_before_sending(self):
        # #2983 and #2988: the broker refuses a ruling or review whose body is blank; the client
        # does first.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        blank = Path(tmp.name) / "blank.txt"
        blank.write_text("  \n\t\n")
        for op, verdict in (("ruling", "ACCEPT"), ("review", "APPROVE")):
            with self.subTest(op=op):
                self.assertEqual(self.run_client(op, "--verdict", verdict, "--body-file",
                                                 str(blank)), (2, []))

    def test_an_item_at_the_bound_once_its_whitespace_collapses_is_sent(self):
        # The broker measures an item with its whitespace collapsed; so does the client (#2935).
        item = "x" * (ruling_terms.ITEM_MAX - 2) + "\n   y"
        code, [(op, kw)] = self.run_client("ruling", "--verdict", "REJECT", "--body-file", "BODY",
                                           "--kind", "unfinished", "--must", item)
        self.assertEqual((code, kw["must"]), (0, [item]))
        self.assertEqual(ruling_terms.check("REJECT", "unfinished", [item])[1],
                         ["x" * (ruling_terms.ITEM_MAX - 2) + " y"])

    def test_the_payload_carries_them_only_on_a_ruling(self):
        frames = []

        class Conn:
            def __init__(self, *a): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def settimeout(self, t): pass
            def connect(self, path): pass
            def sendall(self, frame): frames.append(json.loads(frame))
            def recv(self, n): return b'{"ok":true,"result":{"accepted":true}}\n'

        with mock.patch.object(broker_client.socket, "socket", Conn):
            broker_client.call("ruling", verdict="REJECT", body="b", kind="unfinished",
                               must=MUST, socket_path="/x")
            broker_client.call("ruling", verdict="ACCEPT", body="b", socket_path="/x")
            broker_client.call("review", verdict="APPROVE", body="b", kind="unfinished",
                               must=MUST, socket_path="/x")
        self.assertEqual(frames, [
            {"operation": "ruling", "verdict": "REJECT", "body": "b", "kind": "unfinished",
             "must": MUST},
            {"operation": "ruling", "verdict": "ACCEPT", "body": "b"},
            {"operation": "review", "verdict": "APPROVE", "body": "b"}])


class BrokerCli(unittest.TestCase):
    def test_the_brokers_own_command_line_passes_them_on(self):
        from diaktoros.broker import ipc as broker_ipc
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        body = Path(tmp.name) / "ruling.txt"
        body.write_text("F7 stands.")
        # A REJECT with no terms is refused before sending (#2979), so the empty case is an ACCEPT.
        for verdict, extra, terms in (("REJECT", ("--kind", "unfinished", "--must", "F7",
                                                  "--must", "a test"),
                                       {"kind": "unfinished", "must": ["F7", "a test"]}),
                                      ("ACCEPT", (), {})):
            with self.subTest(extra=extra), \
                    mock.patch.object(sys, "argv", ["ipc", "ruling", "--verdict", verdict,
                                                    "--body-file", str(body), *extra]), \
                    mock.patch.object(broker_ipc, "request",
                                      return_value={"ok": True, "result": {}}) as request, \
                    contextlib.redirect_stdout(io.StringIO()):
                broker_ipc.main()
                self.assertEqual(request.call_args.kwargs["terms"], terms)


class Ledger(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "runs.sqlite3"
        Supervisor(self.db)

    def test_an_older_ledger_gains_the_columns_and_its_rulings_read_without_terms(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            for column in ("kind", "must"):
                con.execute(f"ALTER TABLE rulings DROP COLUMN {column}")
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated) VALUES('r1','o/r',7,'h','breach:3','REJECT','b',1,1)")
        sup = Supervisor(self.db)                                  # the migration under test
        [row] = sup.rulings(run_id="r1")
        self.assertEqual((row["kind"], row["must"]), (None, None))
        self.assertEqual((ruling_terms.loaded(row), ruling_terms.notice_clause(row)), ([], ""))


if __name__ == "__main__":
    unittest.main()
