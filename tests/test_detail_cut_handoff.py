"""#2697 / #2804 review F1: the production turn hands its capture's cut to ``runs.detail``.

The capture (``trusted_turn._kept``) reports which streams it cut in ``observed['detail_cut']``,
apart from their text, and the turn's completion passes that to ``output_detail``. So a cut
window drops its edge, and a stream that prints ``DETAIL_CUT`` itself, uncut, is stored whole.
Driven through the real production turn's completion with a fake sandbox.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import run_supervisor  # noqa: E402
import test_pacing as tp  # noqa: E402

CUT = run_supervisor.DETAIL_CUT


def failing(cut=None, **streams):
    """A fake turn that exits 1 with these streams observed, and ``cut`` if given."""
    def run(_loop, scope, observed=None, **kw):
        observed.update(streams, **({} if cut is None else {"detail_cut": cut}))
        return 1
    return run


class CutHandoff(tp.ProductionBase):
    def detail(self, **how) -> str:
        return self.run_production(failing(**how))["detail"]

    def test_a_cut_the_capture_reports_drops_the_edge(self):
        for name in ("stdout", "stderr"):
            with self.subTest(stream=name):
                detail = self.detail(cut=[name], **{name: "A1b2C3d4 rest of it"})
                self.assertIn(f"{name}: {CUT} rest of it", detail)
                self.assertNotIn("A1b2C3d4", detail)

    def test_an_uncut_stream_that_prints_the_mark_is_stored_whole(self):
        for name in ("stdout", "stderr"):
            for cut in (None, []):
                with self.subTest(stream=name, cut=cut):
                    detail = self.detail(cut=cut, **{name: CUT + "error details follow"})
                    self.assertIn(f"{name}: {CUT}error details follow", detail)


if __name__ == "__main__":
    unittest.main()
