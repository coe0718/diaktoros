"""Find a line that has a recursive delete and a path written out from the root (#3374).

Hermes's install scan calls a recursive delete of such a path critical, outside a few temporary
folders, and a critical finding blocks ``hermes plugins install`` with no way past it,
``--force`` included. The scan reads text, so this does too.

It does not read a line as a shell would. Five review rounds of doing that each found one more
spelling (flags apart, quoted words, a redirection with or without a space, before or after the
name). So the rule is the plainest one that needs no parsing: a line is a hit when the
command's name stands as a word on it, and after the name, anywhere to the end of the line,
there is a recursive flag and a path that starts at the root. What joins them is not looked at:
not quotes, separators, redirections, comments or brackets. Nothing is excused, ``/dev/null``
included. That is far stricter than Hermes or a shell (``-rf dist 2>/dev/null`` is a hit, and so
is a second command on the same line that names ``/etc``), and nothing in this repository needs
it to be looser: name the path once in a variable, or put the other command on its own line.

Two things it does not see, because they are not on the line as text: a command put together
when it runs (a variable holding the flag or the path, ``eval``, an alias), and a command split
over lines without a backslash. Hermes's scan is the check that decides, and CI runs it on
every change. tests/test_no_root_delete.py holds every tracked file to this rule; the rule
lives outside ``tests/`` so a fix to it is proven against the base's own copy.
"""
from __future__ import annotations

import re
from pathlib import Path

NAME = "r" + "m"       # the command, never written beside its flags here: this file is scanned too
QUOTING = re.compile(r"""["'\\]""")
WORD = r"A-Za-z0-9_.-"
START = re.compile(rf"(?<![{WORD}]){NAME}(?![{WORD}])")
# A flag: a dash that starts a word, then letters with an r among them, or the long spelling,
# which may be cut short (--recurs, --r): it is the command's only long option that begins with r.
RECURSIVE = re.compile(rf"(?<![{WORD}])(?:-[A-Za-z]*[rR][A-Za-z]*|--r[a-z]*)(?![{WORD}])")
# A path from the root: a slash that does not carry on a name, a variable, a glob or another
# slash (a/b, a path under a variable or a command substitution, ~/b and */b are not from the
# root). However many slashes it begins with: //srv is the root too.
ROOTED = re.compile(r"(?<![A-Za-z0-9_.~*?)}\]/])/")


def found(text: str) -> list[str]:
    """The lines with the command's name and, after it, a recursive flag and a rooted path."""
    hits = []
    for line in re.sub(r"\\\r?\n", " ", text).splitlines():
        plain = QUOTING.sub("", line)           # quotes and backslashes are not part of a word
        for start in START.finditer(plain):
            rest = plain[start.end():]
            if RECURSIVE.search(rest) and ROOTED.search(rest):
                hits.append(line.strip())
                break
    return hits


def tracked(root: Path) -> list[str]:
    """The files git tracks under ``root``; every file under it where there is no repository
    (an exported tree), so the check is the same check there."""
    import subprocess
    try:
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True, text=True)
        return [name for name in listed.stdout.split("\0") if name]
    except (OSError, subprocess.CalledProcessError):
        return sorted(path.relative_to(root).as_posix() for path in root.rglob("*")
                      if path.is_file() and ".git" not in path.relative_to(root).parts
                      and "__pycache__" not in path.parts)


def scan(root: Path, names) -> dict[str, list[str]]:
    """{name: lines} for each named file under ``root`` that is text. No file is left out."""
    hits = {}
    for name in names:
        path = root / name
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        lines = found(data.decode("utf-8", errors="replace"))
        if lines:
            hits[name] = lines
    return hits
