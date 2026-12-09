"""The broker's own command line (``broker/ipc_cli``, #2939): the frame ``ipc.request`` sends for a
ruling carries its terms, and ``--kind``/``--must`` off a ruling are refused before anything is
sent, as the sandbox client refuses them (``broker_client._ruling_terms``), and so are a ruling's
terms that ``ruling_terms.check`` refuses (#2979)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from diaktoros.broker import ipc as broker_ipc  # noqa: E402


class Frame(unittest.TestCase):
    def sent(self, operation, **kwargs) -> dict:
        """The frame ``request`` writes, read by a broker stand-in that answers ok."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path, frames = str(Path(tmp.name) / "b.sock"), []
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(path)
        server.listen(1)

        def answer():
            conn, _ = server.accept()
            with conn, conn.makefile("rb") as stream:
                frames.append(json.loads(stream.readline()))
                conn.sendall(b'{"ok":true,"result":{}}\n')
        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        self.assertEqual(broker_ipc.request(operation, socket_path=path, **kwargs),
                         {"ok": True, "result": {}})
        thread.join(10)
        return frames[0]

    def test_a_rulings_frame_carries_its_terms(self):
        terms = {"kind": "unfinished", "must": ["F7", "a test"]}
        self.assertEqual(self.sent("ruling", verdict="REJECT", body="F7 stands.", terms=terms),
                         {"operation": "ruling", "verdict": "REJECT", "body": "F7 stands.", **terms})

    def test_a_ruling_without_terms_sends_none(self):
        self.assertEqual(self.sent("ruling", verdict="ACCEPT", body="ok", terms={}),
                         {"operation": "ruling", "verdict": "ACCEPT", "body": "ok"})


class Refused(unittest.TestCase):
    def test_kind_and_must_off_a_ruling_are_refused_before_anything_is_sent(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        body = Path(tmp.name) / "review.txt"
        body.write_text("Looks fine.")
        for operation, extra in (("review", ("--verdict", "APPROVE", "--body-file", str(body))),
                                 ("request_review", ()),
                                 ("push", ("--manifest-file", str(body)))):
            for terms in (("--kind", "unfinished"), ("--must", "F7"),
                          ("--kind", ""), ("--must", "")):     # given empty, still given
                argv = ["ipc", operation, *extra, *terms]
                with self.subTest(argv=argv), mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(broker_ipc, "request") as request, \
                        contextlib.redirect_stderr(io.StringIO()) as err, \
                        self.assertRaises(SystemExit) as end:
                    broker_ipc.main()
                self.assertEqual(end.exception.code, 2)
                self.assertIn("--kind and --must are ruling options", err.getvalue())
                request.assert_not_called()

    def test_terms_the_broker_refuses_on_a_ruling_are_refused_before_anything_is_sent(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        body = Path(tmp.name) / "ruling.txt"
        body.write_text("F7 stands.")
        for terms in (("--verdict", "ACCEPT", "--kind", "unfinished"),
                      ("--verdict", "RESPEC", "--must", "F7"),
                      ("--verdict", "REJECT"),
                      ("--verdict", "REJECT", "--kind", "other"),
                      ("--verdict", "REJECT", "--kind", "disagreement", "--must", "F7"),
                      ("--verdict", "REJECT", "--kind", "unfinished"),
                      ("--verdict", "REJECT", "--kind", "unfinished", "--must", " "),
                      ("--verdict", "REJECT", "--kind", "unfinished", "--must", "x" * 401),
                      ("--verdict", "REJECT", "--kind", "unfinished", *("--must", "F7") * 11)):
            argv = ["ipc", "ruling", "--body-file", str(body), *terms]
            with self.subTest(terms=terms[:6]), mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(broker_ipc, "request") as request, \
                    contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as end:
                broker_ipc.main()
            self.assertEqual(end.exception.code, 2)
            self.assertIn("your ruling is unspent", err.getvalue())
            request.assert_not_called()

    def test_a_review_or_ruling_with_a_blank_body_is_refused_before_anything_is_sent(self):
        # #2983 (a ruling) and #2988 (a review): the broker refuses both before the capability.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        body = Path(tmp.name) / "body.txt"
        for op, verdict in (("ruling", "ACCEPT"), ("review", "APPROVE"),
                            ("review", "REQUEST_CHANGES")):
            for blank in ("", "   \n", "\t\n\n"):
                body.write_text(blank)
                argv = ["ipc", op, "--verdict", verdict, "--body-file", str(body)]
                with self.subTest(op=op, verdict=verdict, body=blank), \
                        mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(broker_ipc, "request") as request, \
                        contextlib.redirect_stderr(io.StringIO()) as err, \
                        self.assertRaises(SystemExit) as end:
                    broker_ipc.main()
                self.assertEqual(end.exception.code, 2)
                self.assertIn(f"this one is blank (your {op} is unspent)", err.getvalue())
                request.assert_not_called()

    def test_terms_the_broker_takes_are_sent(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        body = Path(tmp.name) / "ruling.txt"
        body.write_text("F7 stands.")
        for terms, sent in ((("--verdict", "ACCEPT"), {}),
                            (("--verdict", "REJECT", "--kind", "disagreement"),
                             {"kind": "disagreement"}),
                            (("--verdict", "REJECT", "--kind", "unfinished", "--must", "F7"),
                             {"kind": "unfinished", "must": ["F7"]})):
            argv = ["ipc", "ruling", "--body-file", str(body), *terms]
            with self.subTest(terms=terms), mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(broker_ipc, "request", return_value={"ok": True}) as request, \
                    contextlib.redirect_stdout(io.StringIO()):
                broker_ipc.main()
            request.assert_called_once_with("ruling", verdict=terms[1], body="F7 stands.",
                                            terms=sent)


if __name__ == "__main__":
    unittest.main()
