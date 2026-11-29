"""#2697: a stream exactly the margin window's size is whole, and keeps its first word.

``output_detail`` redacts ``DETAIL_MARGIN`` times what it stores of each stream, then drops the
first word of a window something cut (#2176). It read "cut" from the raw stream being at least
the window's size, so a stream of exactly that size, which nothing cut, lost its first word once
redaction collapsed the window below the stored size. A window is now cut when ``tail``'s own
window cut it, or when the capture that handed it over says it cut it (the production turn's
``_kept`` and the fixture's ``_file_tail`` report their cut out of band, never in the text, so a
stream that prints ``DETAIL_CUT`` itself is whole). So a stream ``strip()`` or the non-printable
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


def detail_of(name: str, value, cut: tuple = ()) -> str:
    """The stored detail of ``value`` as stream ``name``, without its ``name: `` label."""
    out = run_supervisor.output_detail(value if name == "stdout" else "",
                                       value if name == "stderr" else "", cut=cut)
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
        """What the production capture and the fixture's file tail hand ``output_detail``, as
        ``(text, cut)``: ``cut`` is the streams the capture says it cut."""
        with tempfile.TemporaryFile() as handle:
            handle.write(value.encode())
            kept = trusted_turn._kept(value, name, cut := [])
            text, file_cut = run_supervisor._file_tail(handle, self.window(name))
            return {"production": (kept, tuple(cut)),
                    "fixture": (text, (name,) if file_cut else ())}

    def test_each_capture_reports_only_its_own_cut(self):
        for name in STREAMS:
            for size, kept in ((self.window(name) - 1, True), (self.window(name), True),
                               (self.window(name) + 1, False), (3 * self.window(name), False)):
                for kind, (value, cut) in self.captures(name, stream(size)).items():
                    with self.subTest(stream=name, size=size, capture=kind):
                        raw = value.encode() if isinstance(value, str) else value
                        self.assertEqual(cut, () if kept else (name,))
                        self.assertFalse(raw.startswith(CUT.encode()))      # never in band
                        detail = detail_of(name, value, cut)
                        self.assertEqual(detail.startswith("keep [REDACTED] "), kept, detail[:40])
                        self.assertEqual(detail.startswith(CUT + " [REDACTED] "), not kept)

    def test_a_cut_stream_of_whitespace_is_left_out_as_before(self):
        for name in STREAMS:
            for kind, (value, cut) in self.captures(name, " \n" * self.window(name)).items():
                with self.subTest(stream=name, capture=kind):
                    self.assertEqual(cut, (name,))
                    self.assertIsNone(run_supervisor.output_detail(value, "", cut=("stdout",)))
                    self.assertIsNone(run_supervisor.output_detail("", value, cut=("stderr",)))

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

    def test_an_uncut_stream_that_prints_the_mark_keeps_all_of_it(self):
        # The mark is never read from the text (#2804 review F1): a short stream that starts
        # with it, or is only it, is stored as printed, through both captures too.
        for name in STREAMS:
            for value in (CUT + "error details follow", CUT):
                with self.subTest(stream=name, value=value):
                    self.assertEqual(detail_of(name, value), value)
                    for kind, (text, cut) in self.captures(name, value).items():
                        with self.subTest(capture=kind):
                            self.assertEqual(cut, ())
                            self.assertEqual(detail_of(name, text, cut), value)

    def test_a_cut_stream_that_prints_the_mark_still_drops_its_edge(self):
        # The cut-edge protection (#2176) does not hang on the text either: a capture's window
        # that starts with a printed mark and a token's prefix-less tail drops them both.
        frag = "A1b2C3d4" * 4
        for name in STREAMS:
            window = CUT + frag + " " + UNIT * (self.window(name) // len(UNIT) + 1)
            window = window[:self.window(name) - 3] + "end"
            for kind, (text, cut) in self.captures(name, "ghp_" + "Z" * 50 + window).items():
                with self.subTest(stream=name, capture=kind):
                    self.assertEqual(cut, (name,))
                    detail = detail_of(name, text, cut)
                    self.assertNotIn(frag[:8], detail)
                    self.assertTrue(detail.startswith(CUT + " [REDACTED]"), detail[:40])


if __name__ == "__main__":
    unittest.main()
