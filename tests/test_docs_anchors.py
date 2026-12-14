"""Every same-page link in ``docs/`` names a heading that is there (#3075).

#3067 replaced ``## Installed-mode checks`` in docs/development.md with a new subsection, and
the Contents entry ``(#installed-mode-checks)`` went on pointing at nothing. Headings are
turned into anchors the way GitHub does it: lower case, punctuation other than ``-`` and ``_``
dropped, spaces as ``-``, and a repeated heading numbered ``-1``, ``-2``. Fenced code blocks
(backticks or tildes, three or more, #3087) are not read, so a ``#`` comment or an example link in
one is neither a heading nor a link.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import re
import unittest

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs"


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def prose(text: str) -> str:
    """``text`` without its fenced code blocks: a fence closes on the same character, at least as long."""
    kept, fence = [], None
    for line in text.splitlines():
        match = FENCE.match(line)
        if fence is None and match:
            fence = match.group(1)
        elif fence is not None and match and match.group(1)[0] == fence[0] and \
                len(match.group(1)) >= len(fence) and not line.strip().strip(fence[0]):
            fence = None
        elif fence is None:
            kept.append(line)
    return "\n".join(kept)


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
            body = prose(path.read_text(encoding="utf-8"))
            known = anchors(body)
            missing += [f"{path.relative_to(DOCS)}: #{name}"
                        for name in re.findall(r"\]\(#([^)\s]+)\)", body) if name not in known]
        self.assertEqual(missing, [])

    def test_the_slug_matches_githubs(self):
        self.assertEqual(anchors("## File and function sizes (#1349)\n## Lint\n## Lint\n"),
                         {"file-and-function-sizes-1349", "lint", "lint-1"})

    def test_fenced_code_is_neither_heading_nor_link(self):
        # #3087: tilde fences too, and a longer fence holds a shorter one.
        ghost = prose("~~~markdown\n# Ghost\n~~~\n[bad](#ghost)\n")
        self.assertEqual(anchors(ghost), set())
        self.assertIn("(#ghost)", ghost)
        example = prose("~~~markdown\n[example](#not-a-real-heading)\n~~~\n")
        self.assertNotIn("not-a-real-heading", example)
        nested = prose("````\n```\n# Inner\n```\n````\n# Outer\n")
        self.assertEqual(anchors(nested), {"outer"})
        mixed = prose("~~~\n```\n# Still code\n~~~\n# After\n")
        self.assertEqual(anchors(mixed), {"after"})


if __name__ == "__main__":
    unittest.main()
