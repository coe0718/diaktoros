"""What ``try`` and ``start`` may print of text that is not their own (#2857).

A review body, a branch or check name, an error from GitHub or Hermes, a path the person typed:
none of it is trusted to be safe on a terminal or free of secrets. Everything printed that is
not the command's own fixed text goes through one of these.
"""
from __future__ import annotations

import os
import re

# Printed text comes from a model and from GitHub: no escape sequence reaches the terminal.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
BAR = "  | "              # before each line of the review body, and of the sandbox's last output


def _shown(redact, text: object) -> str:
    """``text`` as it may be printed: control characters out first, then secrets.

    In that order. Redacting first would miss a secret with an escape character inside it, and
    taking the character out afterwards would print the secret whole."""
    return redact(_CONTROL.sub("", str(text)))


def _line(redact, text: object) -> str:
    """``_shown`` for text that belongs on one line: a newline in a check name, a branch or an
    error would otherwise start a line of its own, dressed as this command's output (#2908)."""
    return " ".join(_shown(redact, text).split())


def _barred(redact, text: object) -> None:
    """Print text that is several lines of someone else's (a review body, the sandbox's last
    output), each line behind the bar, so none can pass for one of this command's own.

    A line is printed exactly as it is after the bar: trailing spaces are content (two of them
    are a Markdown line break), and a blank line is the bar alone. Only blank lines before and
    after the whole text are dropped. LF is the one line break left by ``_shown``, which removes
    CR and the other control-character breaks; the two Unicode ones (U+2028, U+2029) are turned
    into LF first, so a reader that splits on them finds a bar there too (#2913)."""
    shown = _shown(redact, text).replace("\u2028", "\n").replace("\u2029", "\n")
    for line in shown.strip("\n").split("\n") if shown.strip("\n") else ():
        print(f"{BAR}{line}")


def redactor():
    """A redactor that already knows the environment's tokens, used or not."""
    from .. import selftest
    redact = selftest.Redactor()
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        redact.add(os.environ.get(name, "").strip())
    return redact
