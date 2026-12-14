"""Every same-page link in ``docs/`` names a heading that is there (#3075).

#3067 replaced ``## Installed-mode checks`` in docs/development.md with a new subsection, and
the Contents entry ``(#installed-mode-checks)`` went on pointing at nothing. Headings are
turned into anchors the way GitHub does it: lower case, punctuation other than ``-`` and ``_``
dropped, spaces as ``-``, and a repeated heading numbered ``-1``, ``-2``. Fenced code blocks
(backticks or tildes, three or more, #3087), indented code blocks and inline code spans are not
read, so a ``#`` comment or an example link in one is neither a heading nor a link. A link may
carry a title, ``[text](#anchor "title")`` (#3088).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import re
import unittest

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs"


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INDENTED = re.compile(r"^(?: {4}|\t)")
LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?: |$)")
CODE_SPAN = re.compile(r"(`+)(?!`).*?(?<!`)\1(?!`)")
LINK = re.compile(r"\]\(#([^)\s]+)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)")


def prose(text: str) -> str:
    """``text`` without its code blocks: fenced (closed by the same character, at least as long)
    and indented (at the start or after a blank line, outside a list)."""
    kept, fence, indented, last = [], None, False, ""
    for line in text.splitlines():
        match = FENCE.match(line)
        if fence is not None:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) \
                    and not line.strip().strip(fence[0]):
                fence = None
            continue
        if indented and (INDENTED.match(line) or not line.strip()):
            continue
        indented = False
        if INDENTED.match(line) and (not kept or not kept[-1].strip()) and not in_list(last):
            indented = True
            continue
        if match:
            fence = match.group(1)
            continue
        kept.append(line)
        if line.strip():
            last = line
    return "\n".join(kept)


def links(body: str) -> list[str]:
    """Same-page link targets in ``body``, skipping inline code spans (a heading keeps its code
    text in its anchor, so only links drop them)."""
    return [name for line in body.splitlines() for name in LINK.findall(CODE_SPAN.sub("", line))]


def in_list(line: str) -> bool:
    """Whether the paragraph that ``line`` ends is a list item or its continuation."""
    return bool(LIST_ITEM.match(line) or INDENTED.match(line))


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
                        for name in links(body) if name not in known]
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

    def test_inline_and_indented_code_are_not_links(self):
        inline = prose("Use `[example](#placeholder)` in a sample, or ``a `[x](#y)` b``.\n")
        self.assertEqual(links(inline), [])
        indented = prose("Example:\n\n    [example](#placeholder)\n    # Ghost\n\nAfter [real](#r)\n")
        self.assertEqual((links(indented), anchors(indented)), (["r"], set()))
        first = prose("    [example](#placeholder)\n    # Ghost\n")  # #3089: at the very start
        self.assertEqual((links(first), anchors(first)), ([], set()))
        listed = prose("- item\n\n    continued [see](#kept)\n")
        self.assertEqual(links(listed), ["kept"])

    def test_a_link_with_a_title_is_checked(self):
        # #3088: GitHub allows a title after the destination.
        body = '# Real\n[a](#missing "t") [b](#real \'t\') [c](#gone (t))\n'
        self.assertEqual([n for n in links(prose(body)) if n not in anchors(body)],
                         ["missing", "gone"])


if __name__ == "__main__":
    unittest.main()
