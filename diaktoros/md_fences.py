"""List items and fenced code in a review's Requirements section, read as Markdown renders them
(reviews on #2573). ``issue_facts`` reads the section's items from what ``unfenced`` leaves.

A list line (``- x``, ``* x``, ``1. x``): its indent, its marker and the spaces after it say where
the item's content starts (``item_col``). A requirement item is a top-level one: a line indented
into an open item is a nested note (evidence), a line with no marker is prose, and a marker line
four or more columns past its container's content column is indented code (``code_line``).

A fence (three or more backticks or tildes) opens fenced code only up to three columns past the
content column of the list item it sits in (0 outside a list): more is indented code, or text
(eighth review). It runs to a closing fence of its character at least as long, at most three
columns past that column, to a line that dedents out of its item, or to the end. An HTML comment
opening a line there is blanked the same way, through its ``-->`` (tenth, eleventh reviews).
``visible`` drops a comment inside a line, and an inline tag but not its text (an attribute is
not shown: twenty-first); one left open hides the lines after it to its ``-->`` or the next
blank line, item, fence or comment line (twelfth), and its words if it never closes. A ``<!--``
in a code span is text (thirteenth); inline comments and code spans are read over a paragraph,
so a span may cross lines (fourteenth), and an escaped backtick opens none (fifteenth). A marker
line that cannot interrupt a paragraph is its text (``interrupts``: ``2. text`` under an item's
text, second F14), as is a line that only looks like a fence or comment opener (sixteenth).
Raw HTML is outside the subset a review's Requirements section is read in (#2636): every HTML
block but a comment (``html_end``, as CommonMark lists them: ``<pre>``, ``<div>``, ``<ul>``, a lone
tag) and every inline tag outside a code span is kept as ``RAW``, never parsed, so ``issue_facts``
refuses an APPROVE that holds any and a reader never has to know what HTML shows. A block's lines
are ``RAW`` through its closing tag, or to the next blank line; so is a comment's closing line
that holds anything after its ``-->`` (``tail``). A lone tag cannot interrupt a paragraph, so
there it is the paragraph's inline tag. Indented code is blanked, as fenced code is: neither its
statuses nor its HTML are read (#2642 F2).
"""
from __future__ import annotations

import functools
import re

RAW = "\x00"            # raw HTML, kept in place of what it holds: refused on an APPROVE
_ATTR = r"""(?:\s+[A-Za-z_:][\w.:-]*(?:\s*=\s*(?:[^\s"'=<>`]+|'[^']*'|"[^"]*"))?)"""
# A comment's start or end, or a tag (an attribute may run across lines, as in HTML).
TAG = re.compile(rf"<!--|-->|<[A-Za-z][A-Za-z0-9-]*{_ATTR}*\s*/?>|</[A-Za-z][A-Za-z0-9-]*\s*>")

ITEM = re.compile(r"^([ \t]*)([-*+]|\d{1,9}[.)])(?:([ \t]+)\S|[ \t]*$)")
# A heading, a thematic break (``- - -`` too: no list item) or a quote: each ends the list and the
# paragraph before it (#3413), and the first two are a whole block, so no text runs on from them.
BREAK = re.compile(r"^[ \t]*(?:#{1,6}(?:[ \t]|$)|>|([-*_])[ \t]*(?:\1[ \t]*){2,}$)")
# A link's definition, ``[a]: /url 'title'``, or the start of one that the next line may finish.
DEFINITION = re.compile(r"""\s*\[(?:[^\[\]\\]|\\(?:.|\Z))+(?:\Z|\]:\s*(?:\Z
    |(?:<(?:[^<>\n\\]|\\.)*>|(?!<)(?:[^\s\\]|\\(?:[^ \n]|(?=[ \n]|\Z)))+)                       # /url
    (?:\s+(?:"(?:[^"\\]|\\(?:.|\Z))*(?:"|\Z)|'(?:[^'\\]|\\(?:.|\Z))*(?:'|\Z)                  # 'title'
             |\((?:[^)\\]|\\(?:.|\Z))*(?:\)|\Z)))?[ \t]*(?:\n|\Z)))""", re.ASCII | re.DOTALL | re.VERBOSE)
FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_BLOCK_TAGS = ("address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|"
               "dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|"
               "frameset|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|"
               "nav|noframes|ol|optgroup|option|p|param|search|section|summary|table|tbody|td|"
               "tfoot|th|thead|title|tr|track|ul")
# An inline token: a backslash escape (ASCII punctuation), a backtick run, a comment, a tag, or
# CommonMark's other inline raw HTML: CDATA, a declaration or a processing instruction (#2642 F4).
INLINE = re.compile(r"\\[!-/:-@\[-`{-~]|`+|<!\[CDATA\[[\s\S]*?\]\]>|<![A-Za-z][^>]*>|<\?[\s\S]*?\?>|"
                    + TAG.pattern.replace("-->|", "", 1))
# CommonMark's HTML block kinds: what opens one, and what ends it (None: the next blank line).
HTML = [(re.compile(start, re.I), end and re.compile(end, re.I)) for start, end in (
    (r"<(?:script|pre|style|textarea)(?:\s|>|$)", r"</(?:script|pre|style|textarea)>"),
    (r"<!--", r"-->"), (r"<\?", r"\?>"), (r"<![A-Za-z]", r">"), (r"<!\[CDATA\[", r"\]\]>"),
    (rf"</?(?:{_BLOCK_TAGS})(?:\s|/?>|$)", None),
    (rf"(?:<[A-Za-z][A-Za-z0-9-]*{_ATTR}*\s*/?>|</[A-Za-z][A-Za-z0-9-]*\s*>)\s*$", None))]


def width(text: str) -> int:
    return len(text.expandtabs(4))


def indent(line: str) -> int:
    return width(line[:len(line) - len(line.lstrip())])


def item_col(found) -> int:
    """The column an item's content starts at: past its marker and the spaces after it (a tab in
    the gap reaches the next stop from the marker's real column: fifth review); a gap past four
    columns is one space, the rest indented code."""
    start = width(found.group(1)) + len(found.group(2))
    gap = width(found.group(1) + found.group(2) + (found.group(3) or " ")) - start
    return start + (gap if gap <= 4 else 1)


def code_line(found, at: int, cols: list[int]) -> bool:
    """Whether a list-marker line at column ``at`` is indented code (or text), not an item: four
    or more columns past the content column of the deepest open item it sits in, 0 outside a list
    (ninth review on #2573: ``    - command --help`` after prose read as an unmarked item)."""
    return bool(found) and at - max((c for c in cols if c <= at), default=0) >= 4


def rule_of(line: str, at: int, cols: list[int]):
    """The match of a line at column ``at`` that ends the open list and the paragraph before it
    (``BREAK``), or None; four or more columns past its item's content it is code or text."""
    return None if at - max((c for c in cols if c <= at), default=0) > 3 else BREAK.match(line)


def item_of(line: str, at: int, cols: list[int]):
    """The match of a line at column ``at`` that is a list item, or None: ``- - -`` is a thematic
    break (review of #3414, F1), and a marker too deep is code (``code_line``)."""
    found = ITEM.match(line)
    return None if code_line(found, at, cols) or rule_of(line, at, cols) else found


def kind(found) -> str:
    """A list marker's kind: its bullet, or an ordered marker's ``.`` or ``)``."""
    return found.group(2) if found.group(2) in "-*+" else found.group(2)[-1]


def interrupts(found, at: int, cols: list[int], kinds: list[str]) -> bool:
    """Whether a list-marker line ends the paragraph before it, as Markdown reads it: an item of
    a list already open does, and so does the first item of a new list, unless it is empty or
    numbered other than 1, which is the paragraph's text (second review of F14 on #2573)."""
    deeper = [k for c, k in zip(cols, kinds, strict=True) if at < c]   # outermost: the list it is in
    if deeper and deeper[0] == kind(found):
        return True
    return found.group(3) is not None and (kind(found) in "-*+" or int(found.group(2)[:-1]) == 1)


def html_end(text: str, para: list) -> tuple | None:
    """Whether ``text`` (a line, its indent stripped) opens an HTML block, and if so ``(end,)``:
    what ends it, or None for the next blank line. A lone tag cannot interrupt a paragraph."""
    for kind_at, (start, end) in enumerate(HTML):
        if start.match(text) and not (para and kind_at == len(HTML) - 1):
            return (end,)
    return None


def tail(line: str, shut) -> bool:
    """Whether a comment block's closing line (``shut``: its ``-->``) holds more after it than
    space or another comment: CommonMark keeps that whole line in the block, so what follows the
    comment is raw HTML, ``<ul>`` and all (#2642 F1)."""
    return bool(shut) and bool(visible(line[shut.end():]).strip())


def visible(text: str) -> str:
    """``text``, one paragraph's lines joined by newlines, without its inline HTML comments
    (twelfth review on #2573), and each inline tag ``RAW`` (#2636); each line break they held is
    kept, so the lines still line up.
    A code span is text, so a ``<!--`` inside one opens nothing (thirteenth review), and it may
    run across lines (fourteenth); an unmatched backtick run is text. A backslash escapes the
    character after it: an escaped backtick opens no span, an escaped ``<`` no comment (fifteenth).
    A comment that never closes hides the rest of the paragraph."""
    out, at = [], 0
    while (token := INLINE.search(text, at)) is not None:
        start, stop = token.span()
        if token.group() == "<!--":                     # ``<!-->`` closes at once
            end = text.find("-->", start + 2)
            out.append(text[at:start])
            at = len(text) if end < 0 else end + 3
            out.append("\n" * text.count("\n", start, at))
            continue
        if token.group()[0] == "<":                     # a tag: raw HTML, never read
            out.append(text[at:start] + RAW + "\n" * token.group().count("\n"))
            at = stop
            continue
        if token.group()[0] == "`":                     # a code span: kept as it is
            close = re.compile(rf"(?<![`]){token.group()}(?![`])").search(text, stop)
            stop = close.end() if close else stop
        out.append(text[at:stop])
        at = stop
    return "".join(out) + text[at:]


def fence_of(text: str):
    """The match of a line that opens a fence, or None. A backtick fence with a backtick after it is
    text (sixteenth review)."""
    found = FENCE.match(text)
    return None if found and found.group(1)[0] == "`" and "`" in found.group(2) else found


def shut_by(line: str, end):
    """What ends an HTML block on its opening line (``end``: its closing pattern), or None."""
    return end and end.search(line, line.index("<!--") + 2 if line.lstrip().startswith("<!--") else 0)


def _closing(lines: list[str]):
    """``closes(at, block)``: whether the block opened at line ``at``, outside a list, is closed
    there or on a later line: a fence (its ``FENCE`` match) or an HTML block (``html_end``'s; one
    with no closing tag ends at a blank line or with the text)."""
    @functools.cache
    def last(char, size, end) -> int:              # the last line that closes such a block
        for at in range(len(lines) - 1, -1, -1):
            if end is not None:
                if end.search(lines[at]):
                    return at
            elif (found := FENCE.match(lines[at])) and found.group(1)[0] == char \
                    and len(found.group(1)) >= size and indent(lines[at]) <= 3 \
                    and not found.group(2).strip():
                return at
        return -1

    def closes(at: int, block) -> bool:
        if isinstance(block, re.Match):
            return last(block.group(1)[0], len(block.group(1)), None) > at
        end = block[0]
        return end is None or bool(shut_by(lines[at], end)) or last("", 0, end) > at
    return closes


def unfenced(lines: list[str], blocks: bool = False) -> list[str]:
    """``lines`` with each fenced code block (its fences too) and HTML comment blanked: code or
    hidden text, not items, statuses or headings (seventh review on #2573: a ``diff`` given as
    evidence read as unmarked items), and every other HTML block ``RAW`` (#2636). The lines left
    are read for inline comments and tags a paragraph at a time (``visible``): one runs to a blank
    line, item, fence, comment line or dedent.

    With ``blocks``, for a reader of the blocks alone (``findings``): the lines left keep their
    inline HTML, a fence may open on a list marker's line, and the opening line of a block that
    never closes (``_closing``; one in a list ends with its item) is text."""
    out, fence, cols, kinds, html, para = [], None, [], [], None, []
    closes = _closing(lines) if blocks else None

    def flush():                          # the paragraph so far, read inline as one text
        if not blocks:
            out[len(out) - len(para):] = visible("\n".join(para)).split("\n") if para else []
        para.clear()
    for line in lines:
        at, ended = indent(line), False
        if html is not None and line.strip() and at < html[0]:
            html, ended = None, True               # its list item ended, and the block with it
        elif html is not None and (html[1] is not None or line.strip()):
            col, end, comment = html               # inside an HTML block, through its end
            shut = end.search(line) if end is not None else None
            html = None if shut else html
            out.append(RAW if not comment or tail(line, shut) else "")
            continue
        html = None                                # a blank line ends one with no closing tag
        if fence is not None:
            char, size, col = fence
            if line.strip() and at < col:
                fence, ended = None, True          # its list item ended, and the block with it
            else:
                found = FENCE.match(line)
                if found and at - col <= 3 and found.group(1)[0] == char \
                        and len(found.group(1)) >= size and not found.group(2).strip():
                    fence = None
                out.append("")
                continue
        if not line.strip():
            flush()
            out.append(line)
            continue
        item, rule = item_of(line, at, cols), rule_of(line, at, cols)
        found, opener = fence_of(line), html_end(line.lstrip(), para)
        # A fence or comment line too deep for its item is text: it ends nothing (sixteenth review).
        base = max((c for c in cols if c <= at), default=0)
        deep = at - base > 3
        found, opener = (None, None) if deep else (found, opener)
        if closes and base == 0:
            found = found if found and closes(len(out), found) else None
            opener = opener if opener and closes(len(out), opener) else None
        if deep and not para and not item:        # indented code: blanked, as fenced code is
            out.append("")
            continue
        if item and para and not interrupts(item, at, cols, kinds):   # the paragraph's text
            item, line = None, " " * max(at, cols[-1] if cols else 0) + line.lstrip()
        # Text goes on lazily only from an open paragraph: a blank line, a heading or a block
        # that closed leaves none.
        if item or found or opener or ended or rule or not para:
            while cols and at < cols[-1]:
                cols.pop()
                kinds.pop()
        if item or found or opener or ended or rule:   # a new block: its own paragraph
            flush()
        col = cols[-1] if cols else 0
        if opener:                                 # a comment is hidden; other HTML is RAW
            end, comment = opener[0], line.lstrip().startswith("<!--")
            shut = shut_by(line, end)
            html = None if shut else (col, end, comment)
            out.append(RAW if not comment or tail(line, shut) else "")
            continue
        if found:
            fence = (found.group(1)[0], len(found.group(1)), col)
            out.append("")
            continue
        if item:
            cols.append(item_col(item))
            kinds.append(kind(item))
            found = fence_of(line[item.end(2):]) if blocks else None
            if found:                              # it opens on the marker's line
                fence = (found.group(1)[0], len(found.group(1)), cols[-1])
                out.append("")
                continue
        out.append(line)
        para.append(line)
        if rule and not line.lstrip().startswith(">"):
            flush()
    flush()
    return out


def runs_on(quote: list[str]) -> bool:
    """Whether a line of text after ``quote``, a block quote's lines, is lazily the quote's own
    (review of #3434): only when a paragraph is open there, so not after an empty line, a heading,
    a break, code, HTML, an empty item or a link's definition (#3443: one that starts its paragraph).
    A doubtful one is not (lines of unlike depth, a deep last line), so its reader counts the line."""
    marks = [re.match(r"[ \t]*(?:> {0,3}(?=>))*> ?", line).group() for line in quote]
    if RAW in "".join(quote) or len({mark.count(">") for mark in marks}) > 1:
        return False
    inner = [line[len(mark):] for line, mark in zip(quote, marks, strict=True)]
    for left in (unfenced(inner), unfenced(inner, blocks=True)):   # a fence closed, or not
        para: list[str] = []                       # the last paragraph, its item's marker off
        for line in left:
            if para and (RAW in para[-1] or indent(para[-1]) > 3 or not para[-1].strip(" \t=-")
                         or BREAK.match(para[-1])):
                para = []                          # that line was a block of its own, or may be
            while found := ITEM.match(line):
                para, line = [], line[found.end(2):]
            para.append(line)
        last, text = para[-1], "\n".join(para)
        while found := DEFINITION.match(text):
            text = text[found.end():]
        if not text.strip() or "]:" in text.split("[", 1)[0]:   # or a definition's second half
            return False
        if RAW in last or indent(last) > 3 or not last.strip(" \t=-") or BREAK.match(last) or fence_of(last) \
                or html_end(last.lstrip(), []):
            return False
    return True
