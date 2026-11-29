"""#2697: a stream exactly the margin window's size is whole, and keeps its first word.

``output_detail`` redacts ``DETAIL_MARGIN`` times what it stores of each stream, then drops the
first word of a window something cut (#2176). It read "cut" from the raw stream being at least
the window's size, so a stream of exactly that size, which nothing cut, lost its first word once
redaction collapsed the window below the stored size. A window is now cut when it starts
``DETAIL_CUT``: ``tail``'s own mark, or the capture's (the production turn's ``_kept`` and the
fixture's ``_file_tail`` mark their own cut). So a stream ``strip()`` or the non-printable
replacement shrinks into the window is whole too, and one decoding grows past it is cut.
Driven through the real ``output_detail``, ``tail`` and both captures, on stdout and stderr.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import run_supervisor, trusted_turn  # noqa: E402

CUT = run_supervisor.DETAIL_CUT
UNIT = "ghp_" + "Z" * 300 + " "        # 305 bytes, "[REDACTED] " (11) once redacted
STREAMS = {"stdout": run_supervisor.DETAIL_STDOUT_BYTES, "stderr": run_supervisor.DETAIL_STDERR_BYTES}


def stream(size: int, head: str = "keep ", end: str = "") -> str:
    """``head``, then tokens that collapse on redaction, ``size`` bytes in all with ``end``."""
    body = head + UNIT * (size // len(UNIT) + 1)
    return body[:size - len(end.encode())] + end


def detail_of(name: str, value) -> str:
    """The stored detail of ``value`` as stream ``name``, without its ``name: `` label."""
    out = run_supervisor.output_detail(value if name == "stdout" else "",
                                       value if name == "stderr" else "")
    return out.removeprefix(f"{name}: ")


class WindowBoundary(unittest.TestCase):
    def window(self, name: str) -> int:
        return run_supervisor.DETAIL_MARGIN * STREAMS[name]

    def test_a_stream_at_or_under_the_window_keeps_its_first_word(self):
        for name in STREAMS:
            for size in (self.window(name), self.window(name) - 1):
                for value in (stream(size), stream(size).encode()):
                    with self.subTest(stream=name, size=size, kind=type(value).__name__):
                        self.assertEqual(len(stream(size).encode()), size)
                        self.assertTrue(detail_of(name, value).startswith("keep [REDACTED] "),
                                        detail_of(name, value)[:40])

    def test_one_byte_over_the_window_drops_the_word_tail_cut(self):
        # ``tail`` cuts the ``k``: what is left of the word is the edge, dropped with its mark.
        for name in STREAMS:
            size = self.window(name) + 1
            for value in (stream(size), stream(size).encode()):
                with self.subTest(stream=name, kind=type(value).__name__):
                    detail = detail_of(name, value)
                    self.assertTrue(detail.startswith(CUT + " [REDACTED] "), detail[:40])
                    self.assertNotIn("eep", detail)

    def captures(self, name: str, value: str) -> dict:
        """What the production capture and the fixture's file tail hand ``output_detail``."""
        with tempfile.TemporaryFile() as handle:
            handle.write(value.encode())
            return {"production": trusted_turn._kept(value, name),
                    "fixture": run_supervisor._file_tail(handle, self.window(name))}

    def test_each_capture_marks_only_its_own_cut(self):
        for name in STREAMS:
            for size, kept in ((self.window(name) - 1, True), (self.window(name), True),
                               (self.window(name) + 1, False), (3 * self.window(name), False)):
                for kind, value in self.captures(name, stream(size)).items():
                    with self.subTest(stream=name, size=size, capture=kind):
                        raw = value.encode() if isinstance(value, str) else value
                        self.assertEqual(raw.startswith(CUT.encode()), not kept)
                        detail = detail_of(name, value)
                        self.assertEqual(detail.startswith("keep [REDACTED] "), kept, detail[:40])
                        self.assertEqual(detail.startswith(CUT + " [REDACTED] "), not kept)

    def test_a_cut_stream_of_whitespace_is_left_out_as_before(self):
        for name in STREAMS:
            for kind, value in self.captures(name, " \n" * self.window(name)).items():
                with self.subTest(stream=name, capture=kind):
                    self.assertTrue((value.encode() if isinstance(value, str) else value)
                                    .startswith(CUT.encode()))
                    self.assertIsNone(run_supervisor.output_detail(value, ""))
                    self.assertIsNone(run_supervisor.output_detail("", value))

    def test_a_stream_strip_shrinks_into_the_window_is_whole(self):
        # One byte over in raw length, but its trailing newline is stripped: nothing was cut.
        for name in STREAMS:
            value = stream(self.window(name) + 1, end="\n")
            with self.subTest(stream=name):
                self.assertTrue(detail_of(name, value).startswith("keep [REDACTED] "))

    def test_a_stream_the_printable_replacement_shrinks_into_the_window_is_whole(self):
        # Each zero-width space (3 bytes) is kept as "?" (1 byte): the window holds it all.
        for name in STREAMS:
            value = stream(self.window(name) + 40, end="​" * 20 + " done")
            with self.subTest(stream=name):
                self.assertGreater(len(value.encode()), self.window(name))
                detail = detail_of(name, value)
                self.assertTrue(detail.startswith("keep [REDACTED] "), detail[:40])
                self.assertTrue(detail.endswith("?" * 20 + " done"), detail[-40:])

    def test_a_stream_decoding_grows_past_the_window_is_cut(self):
        # A window-sized stream of bytes whose invalid byte decodes to U+FFFD (3 bytes) is cut
        # by ``tail``: its first word is a cut edge, dropped, never kept as a fragment.
        for name in STREAMS:
            value = b"\xff" + stream(self.window(name) - 1, head="kept ").encode()
            with self.subTest(stream=name):
                self.assertEqual(len(value), self.window(name))
                detail = detail_of(name, value)
                self.assertTrue(detail.startswith(CUT + " [REDACTED] "), detail[:40])
                self.assertNotIn("ept", detail)

    def test_a_stream_that_starts_with_the_mark_reads_as_cut(self):
        # The mark is in band: a stream may print it itself. It then loses its first word, the
        # safe way round: a stream cannot take the mark off a cut, which always comes first.
        self.assertEqual(detail_of("stdout", stream(100, head=CUT + "word ")), CUT + " [REDACTED]")


if __name__ == "__main__":
    unittest.main()
