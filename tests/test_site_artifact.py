"""tools/site_artifact.py: the built Pages artifact serves the poster under /diaktoros/ (#3044).

The deploy and CI's site-artifact job run it on the real Jekyll build; these cases run it on
artifacts laid out by hand, one defect at a time, so each refusal is shown to bite.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import site_artifact  # noqa: E402

POSTER = ROOT / "docs" / "assets" / "diaktoros-poster.webp"
IMG = '<img src="docs/assets/diaktoros-poster.webp" width="1206" height="603" alt="Diaktoros poster: x">'


class Artifact(unittest.TestCase):
    def site(self, page: str = IMG, poster: bytes | bool | None = None) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "docs" / "assets").mkdir(parents=True)
        (root / "index.html").write_text(f"<!doctype html><figure>{page}</figure>")
        if poster is not False:
            (root / "docs" / "assets" / "diaktoros-poster.webp").write_bytes(
                POSTER.read_bytes() if poster is None else poster)
        return root

    def problems(self, root: Path) -> list[str]:
        with contextlib.redirect_stdout(io.StringIO()):
            return site_artifact.check(root)

    def test_the_launch_page_laid_over_the_docs_passes(self):
        # The repository's own page and poster, laid out as the deploy's cp lines do.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(ROOT / "docs" / "assets", root / "docs" / "assets")
        shutil.copytree(ROOT / "docs" / "site", root, dirs_exist_ok=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(site_artifact.main([str(root)]), 0)
        self.assertIn("-> /diaktoros/docs/assets/diaktoros-poster.webp: 200 image/webp 90072 bytes",
                      out.getvalue())
        self.assertIn("artifact: ok", out.getvalue())

    def test_a_poster_that_is_not_the_old_payload_fails(self):
        self.assertEqual(len(self.problems(self.site(poster=b"RIFF0000WEBPother"))), 1)

    def test_a_missing_poster_fails(self):
        self.assertRegex(" ".join(self.problems(self.site(poster=False))), "answered 404")

    def test_a_src_that_escapes_the_project_path_fails(self):
        # A root-relative src resolves to /docs/..., outside /diaktoros/: a 404 on Pages.
        page = IMG.replace('src="docs/', 'src="/docs/')
        self.assertRegex(" ".join(self.problems(self.site(page=page))), "answered 404")

    def test_a_page_without_the_poster_img_fails(self):
        self.assertRegex(" ".join(self.problems(self.site(page="<p>no poster</p>"))), "no <img>")

    def test_any_poster_script_left_fails(self):
        root = self.site(page=IMG + '<script src="poster.js"></script>')
        self.assertRegex(" ".join(self.problems(root)), "names poster.js")
        root = self.site()
        (root / "poster.js").write_text("// left behind")
        self.assertRegex(" ".join(self.problems(root)), "still holds a poster.js")

    def test_the_pin_is_the_deploy_tests(self):
        import test_site_deploy
        self.assertEqual(site_artifact.POSTER_SHA256, test_site_deploy.POSTER_SHA256)


if __name__ == "__main__":
    unittest.main()
