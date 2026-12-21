"""The lines of a pull request's description that Markdown cannot be quoting (#3274).

Only for a hint in a draft of release notes (#3190): a later ``Reverts #N`` line may mean the
PR undoes #N, and a hint that points at an example sends an editor on a false search. A reader
that follows Markdown's quoting across lines was fooled twice in review (#3270 F3), so this one
carries nothing from line to line. It stops at the first line after which a later line might be
quoted, and every line from there on is left out:

- a run of three backticks or tildes anywhere (a fence, or what might be one);
- a code span or an HTML comment that the line opens and does not close;
- any other HTML tag, which may begin a block of raw HTML.

A line in a block quote's paragraph, which a quote can take in without its ``>``, is left out
too, a quote inside a list item included. So the hint is lost on any description that might quote it, and never added by one.
Nothing here pairs, removes or lists a pull request (#3186).
"""
from __future__ import annotations

import re

_LINE_END = re.compile(r"\r\n|\r|\n")            # as ``release_notes_entry``: not splitlines()
_FENCE_LIKE = re.compile(r"`{3,}|~{3,}")
# A quote's ``>`` may stand after list markers, at any indent: ``- > a`` is a quote in a list
# item, and a line under it can be taken in without its markers (#3278).
_QUOTE = re.compile(r"[ \t]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*>")
# Outside a span and a comment a backslash escapes the next character, so an escaped backtick
# opens nothing; inside either, a backslash is only itself.
_OPEN = re.compile(r"\\[\s\S]|`+|<!--|<[A-Za-z/!?]")
_QUOTED = re.compile(r"`+|-->")


def bare_lines(body: str) -> list:
    """Each line of ``body`` up to the first that may start quoting, outside a quote."""
    bare, quote = [], False
    for line in _LINE_END.split(body):
        quote = bool(_QUOTE.match(line)) or (quote and bool(line.strip(" \t")))
        if not quote:
            bare.append(line)
        if _FENCE_LIKE.search(line) or not _closes(line):
            break
    return bare


def _closes(line: str) -> bool:
    """Whether ``line``, read from outside any quoting, ends outside it and opens no HTML."""
    span, comment, at = 0, False, 0
    while mark := (_QUOTED if span or comment else _OPEN).search(line, at):
        text, at = mark.group(0), mark.end()
        if comment:
            comment = text != "-->"
        elif span:
            span = 0 if text[0] == "`" and len(text) == span else span
        elif text == "<!--":
            comment = True
        elif text[0] == "`":
            span = len(text)
        elif text[0] == "<":
            return False
    return not span and not comment
