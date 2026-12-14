"""Every same-page link in ``docs/`` names a heading that is there (#3075).

#3067 replaced ``## Installed-mode checks`` in docs/development.md with a new subsection, and
the Contents entry ``(#installed-mode-checks)`` went on pointing at nothing. Headings are
turned into anchors the way GitHub does it: lower case, punctuation other than ``-`` and ``_``
dropped, spaces as ``-``, and a repeated heading numbered ``-1``, ``-2``. Code blocks are not
read, so a ``#`` comment in one is no heading.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import re
import unittest

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs"


def anchors(body: str) -> set[str]:
    seen: dict[str, int] = {}
    out = set()
    for match in re.finditer(r"^#{1,6} +(.+?) *$", body, re.M):
        slug = re.sub(r"[^\w\- ]", "", match.group(1).strip().lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(slug if n == 0 else f"{slug}-{n}")
    return out


class SamePageLinks(unittest.TestCase):
    def test_every_same_page_link_names_a_heading(self):
        missing = []
        for path in sorted(DOCS.rglob("*.md")):
            body = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
            known = anchors(body)
            missing += [f"{path.relative_to(DOCS)}: #{name}"
                        for name in re.findall(r"\]\(#([^)\s]+)\)", body) if name not in known]
        self.assertEqual(missing, [])

    def test_the_slug_matches_githubs(self):
        self.assertEqual(anchors("## File and function sizes (#1349)\n## Lint\n## Lint\n"),
                         {"file-and-function-sizes-1349", "lint", "lint-1"})


if __name__ == "__main__":
    unittest.main()
