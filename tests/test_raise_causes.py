"""An error raised while handling another names that other as its cause (#3131; review of
#3136, F1).

``raise X`` inside an ``except`` leaves the handled error as ``__context__`` only. ``raise X
from exc`` makes it ``__cause__``: what a traceback calls the direct cause, and what code reads
when it asks why (``try_target.why`` turns a cause's HTTP status into a sentence). ruff's B904
asks for a cause on every such raise; this pins which cause, and what its readers then do.

Two halves. Every raise in the source, read from its syntax: the cause is the error being
handled, or ``None`` where it is hidden on purpose. Then the raises whose cause something can
read, run: the cause is there, is the right error, and its readers say what they should.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import contextlib
import io
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import corpus, run_supervisor, trusted_fetch, try_target  # noqa: E402
from diaktoros.state import backup  # noqa: E402

SOURCE = ("diaktoros", "scripts", "tools", "dashboard")


def raises_in_handlers(tree: ast.AST):
    """``(raise, the except clause it is handling)`` for each ``raise X`` in ``tree`` that runs
    while an error is being handled. A function defined inside a handler runs later, when that
    error is no longer being handled, so its raises are not the handler's."""
    def walk(node, handler):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                walk(child, None)
            elif isinstance(child, ast.ExceptHandler):
                walk(child, child)
            else:
                if isinstance(child, ast.Raise) and child.exc is not None and handler is not None:
                    yield_.append((child, handler))
                walk(child, handler)
    yield_ = []
    walk(tree, None)
    return yield_


def wrong_cause(found: ast.Raise, handler: ast.ExceptHandler) -> str:
    """Why ``found``'s cause is not the error ``handler`` is handling, or ""."""
    cause = found.cause
    if cause is None:
        return "no cause: `from <the handled error>`, or `from None` to hide it on purpose"
    if isinstance(cause, ast.Constant) and cause.value is None:
        return ""
    if isinstance(cause, ast.Name) and cause.id == handler.name:
        return ""
    return f"its cause is not the handled error `{handler.name}`"


class EveryRaise(unittest.TestCase):
    def test_a_raise_inside_an_except_names_the_handled_error_as_its_cause(self):
        wrong, seen = [], 0
        for top in SOURCE:
            for path in sorted((ROOT / top).rglob("*.py")):
                for found, handler in raises_in_handlers(ast.parse(path.read_text())):
                    seen += 1
                    why = wrong_cause(found, handler)
                    if why:
                        wrong.append(f"{path.relative_to(ROOT)}:{found.lineno}: {why}")
        self.assertEqual(wrong, [])
        self.assertGreater(seen, 200)               # the walk found the source's raises

    def test_the_reading_tells_the_cases_apart(self):
        def said(body: str) -> list:
            return [wrong_cause(*pair) for pair in raises_in_handlers(ast.parse(body))]
        handled = "try:\n    pass\nexcept ValueError as exc:\n    "
        self.assertEqual(said(handled + "raise KeyError(1) from exc\n"), [""])
        self.assertEqual(said(handled + "raise KeyError(1) from None\n"), [""])
        self.assertIn("no cause", said(handled + "raise KeyError(1)\n")[0])
        self.assertIn("not the handled error `exc`",
                      said("other = 1\n" + handled + "raise KeyError(1) from other\n")[0])
        self.assertEqual(said(handled + "raise\n"), [])                     # the same error again
        self.assertEqual(said(handled + "def later():\n        raise KeyError(1)\n"), [])
        self.assertEqual(said("try:\n    pass\nexcept ValueError:\n    raise KeyError(1)\n"),
                         ["no cause: `from <the handled error>`, or `from None` to hide it on "
                          "purpose"])


class TarballHop(unittest.TestCase):
    """``trusted_fetch._fetch_tarball_hop``: the two refusals review of #3136 probed."""

    def refused(self, code: int) -> trusted_fetch.FetchDenied:
        answer = urllib.error.HTTPError("https://codeload.github.com/x", code, "said", {},
                                        io.BytesIO(b"body"))
        opener = mock.Mock()
        opener.open.side_effect = answer
        with mock.patch.object(trusted_fetch.urllib.request, "build_opener", return_value=opener), \
                mock.patch("diaktoros.config.host_guards.guard_network"), \
                self.assertRaises(trusted_fetch.FetchDenied) as caught:
            trusted_fetch._fetch_tarball_hop("https://codeload.github.com/acme/widgets/x", 1000)
        self.assertIs(caught.exception.__cause__, answer)
        self.assertTrue(answer.fp is None or answer.fp.closed)       # closed before it is kept
        return caught.exception

    def test_a_status_that_is_not_a_redirect_is_the_cause_with_its_code(self):
        for code in (403, 404, 500):
            refusal = self.refused(code)
            self.assertEqual((str(refusal), refusal.__cause__.code),
                             ("GitHub response unavailable", code))

    def test_a_second_redirect_is_the_cause_too(self):
        for code in (301, 302, 303, 307, 308):
            self.assertEqual(self.refused(code).__cause__.code, code)

    def test_what_the_wizards_reader_of_causes_would_say_of_them(self):
        """``try_target.why`` reads a cause's status. No face hands it a tarball refusal today
        (it is given ``try_target``'s own reads). If one did: a status it has a sentence for
        gets that sentence, and a redirect or a 500 keeps the refusal's own words."""
        self.assertEqual(try_target.why(self.refused(404)), try_target._STATUS[404])
        self.assertEqual(try_target.why(self.refused(403)), try_target._STATUS[403])
        for code in (302, 500):
            self.assertEqual(try_target.why(self.refused(code)), "GitHub response unavailable")


class Elsewhere(unittest.TestCase):
    """One raise from each kind of place the causes were added, run."""

    def test_the_ledger_commands_exit_2_because_of_the_error_they_printed(self):
        missing = pathlib.Path(tempfile.mkdtemp()) / "no-such-ledger.sqlite"
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["run_supervisor", "status", str(missing)]), \
                contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            run_supervisor.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIsInstance(caught.exception.__cause__, run_supervisor.LedgerMissing)
        self.assertIn(str(caught.exception.__cause__), err.getvalue())
        self.assertFalse(missing.exists())

    def test_an_archive_that_is_not_a_backup_names_what_reading_it_raised(self):
        archive = pathlib.Path(tempfile.mkdtemp()) / "not-a-backup.tar.gz"
        archive.write_bytes(b"not gzip at all")
        with self.assertRaises(backup.BackupError) as caught:
            backup.read_manifest(archive)
        self.assertIsInstance(caught.exception.__cause__, Exception)
        self.assertIn(type(caught.exception.__cause__).__name__, str(caught.exception))

    def test_a_corpus_file_that_cannot_be_read_names_what_reading_it_raised(self):
        path = pathlib.Path(tempfile.mkdtemp()) / "case.json"
        path.write_text("{not json")
        with self.assertRaises(corpus.CorpusError) as caught:
            corpus.load(path.parent)
        self.assertIsInstance(caught.exception.__cause__, ValueError)
        self.assertIn(str(caught.exception.__cause__), str(caught.exception))


if __name__ == "__main__":
    unittest.main()
