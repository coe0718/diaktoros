"""Find a recursive delete of a path written out from the root (#3374).

Hermes's install scan calls such a line critical, outside a few temporary folders, and a critical
finding blocks ``hermes plugins install`` with no way past it, ``--force`` included. The scan reads
text, so this does too: ``found`` gives the lines of a text that hold one, in any spelling a shell
takes as written (flags apart or together, short or long, quoted or escaped words, a
redirection beside a word or apart, a continued line), and ``scan`` reads files. It is stricter than Hermes's rule on purpose: no folder is
excused. A command put together when it runs is not text, and is not read.
tests/test_no_root_delete.py holds every tracked file to it. The rule lives outside ``tests/``
so a fix to it is proven against the base's own copy: the change proof applies a PR's test
paths to the base.
"""
from __future__ import annotations

import re
from pathlib import Path

NAME = "r" + "m"       # the command, never written beside its flags here: this file is scanned too
QUOTING = re.compile(r"""["'\\]""")
START = re.compile(rf"(?<![A-Za-z0-9_.-]){NAME}(?=[ \t])")
# A redirection may be written against a word or apart from it (``-rf>/dev/null /path`` is two
# words and a redirection), so its operator is read as a space wherever it stands. The file it
# names is then a word like any other: a rooted file redirected to counts as a rooted operand,
# which is stricter than a shell and has no state to get wrong. Only the streams are let be.
DUPLICATE = re.compile(r"[<>]&|&[<>]|>\|")        # 2>&1, <&3, &>file, >|file: no separator in these
REDIRECT = re.compile(r"[<>]+")
END = re.compile(r"[;|&]")                         # the next command starts here
STREAMS = re.compile(r"/dev/(?:null|stdin|stdout|stderr|fd/\d+|tty)")
RECURSIVE = re.compile(r"-[A-Za-z]*[rR][A-Za-z]*|--recursive")
ROOTED = re.compile(r"/(?!/$)")                 # from the root; a bare // is not a path


def words(rest: str) -> list[str]:
    """The words after the command's name in ``rest``, up to a separator or a comment:
    redirection operators taken out, the streams left out."""
    out = []
    for word in REDIRECT.sub(" ", DUPLICATE.sub(" ", rest)).split():
        if word.startswith("#"):
            break
        end = END.search(word)
        out.append(word[:end.start()] if end else word)
        if end:
            break
    return [word for word in out if word and not STREAMS.fullmatch(word)]


def found(text: str) -> list[str]:
    """The lines holding the command with a recursive flag and an operand written from the root."""
    hits = []
    for line in text.replace("\\\n", " ").splitlines():
        # Quotes and backslashes change what a shell is given, not what the words are.
        plain = QUOTING.sub("", line)
        for start in START.finditer(plain):
            given = words(plain[start.end():])
            if any(RECURSIVE.fullmatch(w) for w in given) and any(ROOTED.match(w) for w in given):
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
