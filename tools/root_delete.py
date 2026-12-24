"""Find a recursive delete of a path written out from the root (#3374).

Hermes's install scan calls such a line critical, outside a few temporary folders, and a critical
finding blocks ``hermes plugins install`` with no way past it, ``--force`` included. The scan reads
text, so this does too: ``found`` gives the lines of a text that hold one, in any spelling a shell
takes as written (flags apart or together, short or long, quoted or escaped words, a continued
line), and ``scan`` reads files. It is stricter than Hermes's rule on purpose: no folder is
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
# A redirection is not a word of the command, and neither is the file it names; the command's
# words go on after it (``-rf 2>/dev/null /path`` is one command).
REDIRECT = re.compile(r"(?:\d*|&)(?:>>|>\||>&|<&|<<<|<>|>|<)(.*)")
END = re.compile(r";|\|(?!&)|(?<![<>])&(?![>&])|&&")       # the next command starts here
RECURSIVE = re.compile(r"-[A-Za-z]*[rR][A-Za-z]*|--recursive")
ROOTED = re.compile(r"/(?!/$)")                 # from the root; a bare // is not a path


def words(rest: str) -> list[str]:
    """The command's own words in ``rest``, the text after its name: up to a separator or a
    comment, with redirections and the files they name left out."""
    out, skip = [], False
    for word in rest.split():
        if word.startswith("#"):
            break
        redirect = REDIRECT.fullmatch(word)
        if redirect:
            target = redirect.group(1)
            if END.search(target.replace(">|", "")):
                break
            skip = not target                    # ``2> file``: the next word is the file
            continue
        if skip:
            skip = False
            if END.search(word):
                break
            continue
        end = END.search(word)
        if end:
            out.append(word[:end.start()])
            break
        out.append(word)
    return [word for word in out if word]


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
