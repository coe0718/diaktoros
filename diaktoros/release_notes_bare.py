"""The lines of a pull request's description that stand outside Markdown's quoting (#3274).

Only for a hint in a draft of release notes (#3190): a later ``Reverts #N`` line may mean the
PR undoes #N, and a hint that points at an example sends an editor on a false search. So the
reader leans one way: whatever might be quoted is left out. A line counts only when it begins
outside a fenced block, an HTML comment and a code span. A span or comment that never closes
quotes everything after it, and a blank line does not end one, so a stray backtick costs a
hint and never adds one. Nothing here pairs, removes or lists a pull request (#3186).
"""
from __future__ import annotations

import re

_LINE_END = re.compile(r"\r\n|\r|\n")            # as ``release_notes_entry``: not splitlines()
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)\Z")
_INLINE = re.compile(r"`+|<!--|-->")


def bare_lines(body: str) -> list:
    """Each line of ``body`` that begins outside a fence, a comment and a code span."""
    bare, fence, span, comment = [], "", 0, False
    for line in _LINE_END.split(body):
        if fence:                                   # closed by the same mark, at least as long
            close = _FENCE.match(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence) \
                    and not close.group(2).strip(" \t"):
                fence = ""
            continue
        opened = None if span or comment else _FENCE.match(line)
        if opened and not (opened.group(1)[0] == "`" and "`" in opened.group(2)):
            fence = opened.group(1)
            continue
        if not span and not comment:
            bare.append(line)
        for mark in _INLINE.finditer(line):
            text = mark.group(0)
            if comment:
                comment = text != "-->"
            elif span:
                span = 0 if text[0] == "`" and len(text) == span else span
            elif text == "<!--":
                comment = True
            elif text[0] == "`":
                span = len(text)
    return bare
