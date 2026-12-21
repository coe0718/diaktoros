#!/usr/bin/env python3
"""How big the repository is, measured the same way at any commit (#3261).

A release is judged on production code lines (#3252, #3258), and that number depends on how it
is counted: a third of the production lines are docstrings, comments and blank lines. This
reads a tree, from the working directory or from a git ref without checking it out, and says
for each part how many lines are code, docstring, comment and blank, and how many of the
comment and docstring lines cite history (#3254). ``--compare`` gives the change between two
refs, production code first.

    python3 tools/size_report.py                      # the working tree
    python3 tools/size_report.py --at v0.8.0          # a tag
    python3 tools/size_report.py --compare v0.8.0     # the tag against the working tree
    python3 tools/size_report.py --compare v0.8.0 v0.9.0 --json

Read-only: no network, no writes, nothing imported from the package it measures.
"""
from __future__ import annotations

import argparse
import ast
import io
import json
import pathlib
import re
import subprocess
import sys
import tokenize

ROOT = pathlib.Path(__file__).resolve().parents[1]
# A part, and whether a path is in it: every tracked file under it, whatever its type. The
# first that matches takes the file.
PARTS = (("production", lambda p: p.startswith("diaktoros/")),
         ("tests", lambda p: p.startswith("tests/")),
         ("tools", lambda p: p.startswith("tools/")),
         ("docs", lambda p: p.startswith("docs/") or ("/" not in p and p.endswith(".md"))))
KINDS = ("code", "docstring", "comment", "blank")
# A part's figures. ``lines`` is every text file's lines: the four kinds, which are Python's,
# and ``other``, the lines of text files that are not Python (C, shell, JSON, Markdown).
# ``binary`` files (a NUL byte in them) are counted as files and have no lines.
FIGURES = ("files", "lines", *KINDS, "other", "history", "words", "binary", "unparsed")
_NOT_CODE = {tokenize.STRING, tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
             tokenize.DEDENT, tokenize.ENDMARKER}
# A comment or docstring line that says how the code came to be, not what it must keep true:
# an issue or pull request number, a review finding, a review round (#3254).
HISTORY = re.compile(r"#\d{2,5}\b|\breview F\d|\bround \d", re.I)


def measure(source: str) -> dict:
    """One Python file's lines by kind, and how many comment and docstring lines cite history.

    A docstring is the string that opens a module, class or function, blank lines inside it
    included. A comment is a line holding only a comment; a comment after code is code. A blank
    line inside any other string is code, as the string is. Code wins a line it shares: in
    ``def f(): 'doc'; return 1`` the line is code, so adding a docstring to a line of code
    never reads as code removed. A file that does not parse is all code, and says so in
    ``unparsed``."""
    lines = source.splitlines()
    out = dict.fromkeys(KINDS, 0) | {"history": 0, "unparsed": 0}
    try:
        tree = ast.parse(source)
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (SyntaxError, ValueError, tokenize.TokenError):
        return out | {"code": len(lines), "unparsed": 1}
    kind: dict = {}
    codeful = {token.start[0] for token in tokens if token.type not in _NOT_CODE}
    quoted: set = set()                                     # the lines a string covers
    for token in tokens:                                    # strings first: docstrings win below
        if token.type == tokenize.STRING or token.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
            kind.update((n, "code") for n in range(token.start[0], token.end[0] + 1))
            quoted.update(range(token.start[0], token.end[0] + 1))
        elif token.type == tokenize.COMMENT and not token.line[:token.start[1]].strip():
            kind[token.start[0]] = "comment"
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) \
                and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            # Only the lines its strings cover: a docstring written as several strings in
            # brackets has comment and blank lines between them, which stay what they are.
            kind.update((n, "docstring") for n in range(body[0].lineno, body[0].end_lineno + 1)
                        if n in quoted and n not in codeful)
    for number, line in enumerate(lines, 1):
        what = kind.get(number) or ("code" if line.strip() else "blank")
        out[what] += 1
        if what in ("docstring", "comment") and HISTORY.search(line):
            out["history"] += 1
    return out


def tree(ref: str | None, root: pathlib.Path = ROOT):
    """Each tracked file's path and bytes: at ``ref``, the blobs of its tree as git stores
    them, or with no ref the working tree's tracked files as they are on disk.

    Never ``git archive``: that is an export, which leaves out what ``export-ignore`` names and
    rewrites ``export-subst`` files, so the same content measured smaller at a ref than on disk
    (#3267 review F1). Symbolic links and submodules are not files to count."""
    def git(*args, **kwargs) -> bytes:
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                              **kwargs).stdout
    if ref is None:
        for name in filter(None, git("ls-files", "-z").decode().split("\0")):
            path = root / name
            if path.is_file() and not path.is_symlink():
                yield name, path.read_bytes()
        return
    blobs = []
    for entry in filter(None, git("ls-tree", "-r", "-z", ref).decode().split("\0")):
        (mode, kind, sha), name = entry.split("\t", 1)[0].split(" "), entry.split("\t", 1)[1]
        if kind == "blob" and mode != "120000":
            blobs.append((sha, name))
    packed = io.BytesIO(git("cat-file", "--batch", input="".join(
        f"{sha}\n" for sha, _name in blobs).encode()))
    for _sha, name in blobs:
        size = int(packed.readline().split()[2])
        yield name, packed.read(size)
        packed.read(1)                                      # the newline after each blob


def report(ref: str | None, root: pathlib.Path = ROOT) -> dict:
    """The figures for one tree, per part (``FIGURES``): for Python the lines by kind and the
    history count, for Markdown the words, for any other text its lines."""
    parts = {name: dict.fromkeys(FIGURES, 0) for name, _in in PARTS}
    for path, data in tree(ref, root):
        part = next((name for name, inside in PARTS if inside(path)), None)
        if part is None:
            continue
        figures = parts[part]
        figures["files"] += 1
        if b"\0" in data:
            figures["binary"] += 1
            continue
        text = data.decode("utf-8", errors="replace")
        figures["lines"] += len(text.splitlines())
        if path.endswith(".py"):
            for key, count in measure(text).items():
                figures[key] += count
        else:
            figures["other"] += len(text.splitlines())
            if path.endswith(".md"):
                figures["words"] += len(text.split())
    return {"ref": ref or "working tree", "parts": parts}


def compare(old: dict, new: dict) -> dict:
    """``new`` minus ``old`` for every figure, and whether production code went down."""
    delta = {part: {key: new["parts"][part][key] - value for key, value in figures.items()}
             for part, figures in old["parts"].items()}
    return {"old": old, "new": new, "delta": delta,
            "production_code_down": delta["production"]["code"] < 0}


def _row(name: str, figures: dict, signed: bool = False) -> str:
    """One part's figures, every one of them for every part: a Python file under docs/ has
    code, and Markdown under the package has words."""
    def n(key: str) -> str:
        return f"{figures[key]:+,}" if signed else f"{figures[key]:,}"
    labels = {"other": "not Python", "history": "citing history", "binary": "binary files",
              "unparsed": "unparsed files"}
    return f"{name:<11} " + "  ".join(f"{labels.get(key, key)} {n(key)}" for key in FIGURES)


def text_of(result: dict) -> str:
    if "delta" not in result:
        return "\n".join([f"Size of {result['ref']}", *(
            _row(name, figures) for name, figures in result["parts"].items())]) + "\n"
    old, new = (result[side]["parts"]["production"]["code"] for side in ("old", "new"))
    return "\n".join([
        f"Size: {result['old']['ref']} -> {result['new']['ref']}",
        f"Production code: {old:,} -> {new:,} ({new - old:+,}): "
        + ("went down." if result["production_code_down"] else "did not go down."),
        *(_row(name, figures, signed=True) for name, figures in result["delta"].items())]) + "\n"


def main(argv: list | None = None, root: pathlib.Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--at", metavar="REF", help="measure this git ref, not the working tree")
    parser.add_argument("--compare", nargs="+", metavar="REF",
                        help="OLD [NEW]: the change from OLD to NEW (default: the working tree)")
    parser.add_argument("--json", action="store_true", help="print the figures as JSON")
    args = parser.parse_args(argv)
    if args.compare and (len(args.compare) > 2 or args.at):
        parser.error("--compare takes OLD and at most NEW, and not --at")
    try:
        result = (compare(report(args.compare[0], root), report((args.compare + [None])[1], root))
                  if args.compare else report(args.at, root))
    except subprocess.CalledProcessError as exc:
        print(f"git could not read that: {exc.stderr.decode(errors='replace').strip()}",
              file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(result, indent=2) + "\n" if args.json else text_of(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
