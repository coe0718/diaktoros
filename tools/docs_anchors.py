"""Read GitHub Markdown the way the docs anchor check needs it (#3075, #3087, #3088).

``prose`` drops code blocks, ``anchors`` turns headings into GitHub's anchor slugs, and ``links``
lists the same-page link targets outside inline code. tests/test_docs_anchors.py checks every doc
in ``docs/`` with them. They live outside ``tests/`` so a fix to them is proven against the base's
own copy: the change proof applies a PR's test paths to the base, helpers included.
"""
from __future__ import annotations

import re

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INDENTED = re.compile(r"^(?: {4}|\t)")
LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?: |$)")
CODE_SPAN = re.compile(r"(`+)(?![`]).*?(?<![`])\1(?![`])")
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
