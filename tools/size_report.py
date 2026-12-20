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
import tarfile
import tokenize

ROOT = pathlib.Path(__file__).resolve().parents[1]
# A part, and whether a path is in it. The first that matches takes the file.
PARTS = (("production", lambda p: p.startswith("diaktoros/") and p.endswith(".py")),
         ("tests", lambda p: p.startswith("tests/") and p.endswith(".py")),
         ("tools", lambda p: p.startswith("tools/") and p.endswith(".py")),
         ("docs", lambda p: p.endswith(".md") and (p.startswith("docs/") or "/" not in p)))
KINDS = ("code", "docstring", "comment", "blank")
# A comment or docstring line that says how the code came to be, not what it must keep true:
# an issue or pull request number, a review finding, a review round (#3254).
HISTORY = re.compile(r"#\d{2,5}\b|\breview F\d|\bround \d", re.I)


def measure(source: str) -> dict:
    """One Python file's lines by kind, and how many comment and docstring lines cite history.

    A docstring is the string that opens a module, class or function, blank lines inside it
    included. A comment is a line holding only a comment; a comment after code is code. A blank
    line inside any other string is code, as the string is. A file that does not parse is all
    code, and says so in ``unparsed``."""
    lines = source.splitlines()
    out = dict.fromkeys(KINDS, 0) | {"history": 0, "unparsed": 0}
    try:
        tree = ast.parse(source)
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (SyntaxError, ValueError, tokenize.TokenError):
        return out | {"code": len(lines), "unparsed": 1}
    kind: dict = {}
    for token in tokens:                                    # strings first: docstrings win below
        if token.type == tokenize.STRING or token.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
            kind.update((n, "code") for n in range(token.start[0], token.end[0] + 1))
        elif token.type == tokenize.COMMENT and not token.line[:token.start[1]].strip():
            kind[token.start[0]] = "comment"
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) \
                and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            kind.update((n, "docstring") for n in range(body[0].lineno, body[0].end_lineno + 1))
    for number, line in enumerate(lines, 1):
        what = kind.get(number) or ("code" if line.strip() else "blank")
        out[what] += 1
        if what in ("docstring", "comment") and HISTORY.search(line):
            out["history"] += 1
    return out


def tree(ref: str | None, root: pathlib.Path = ROOT):
    """Each tracked file's path and text: at ``ref``, read from git's own store, or with no
    ref the working tree's tracked files as they are on disk."""
    if ref is None:
        names = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True,
                               capture_output=True).stdout.decode().split("\0")
        for name in filter(None, names):
            path = root / name
            if path.is_file():
                yield name, path.read_text(encoding="utf-8", errors="replace")
        return
    packed = subprocess.run(["git", "-C", str(root), "archive", "--format=tar", ref],
                            check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        for member in archive:
            if member.isfile():
                yield member.name, archive.extractfile(member).read().decode("utf-8", "replace")


def report(ref: str | None, root: pathlib.Path = ROOT) -> dict:
    """The figures for one tree: per part, files and lines; for Python the lines by kind and
    the history count; for docs, words."""
    parts = {name: {"files": 0, "lines": 0} | (
        {"words": 0} if name == "docs" else dict.fromkeys((*KINDS, "history", "unparsed"), 0))
        for name, _in in PARTS}
    for path, text in tree(ref, root):
        part = next((name for name, inside in PARTS if inside(path)), None)
        if part is None:
            continue
        figures = parts[part]
        figures["files"] += 1
        figures["lines"] += len(text.splitlines())
        if part == "docs":
            figures["words"] += len(text.split())
        else:
            for key, count in measure(text).items():
                figures[key] += count
    return {"ref": ref or "working tree", "parts": parts}


def compare(old: dict, new: dict) -> dict:
    """``new`` minus ``old`` for every figure, and whether production code went down."""
    delta = {part: {key: new["parts"][part][key] - value for key, value in figures.items()}
             for part, figures in old["parts"].items()}
    return {"old": old, "new": new, "delta": delta,
            "production_code_down": delta["production"]["code"] < 0}


def _row(name: str, figures: dict, signed: bool = False) -> str:
    def n(key: str) -> str:
        return f"{figures[key]:+,}" if signed else f"{figures[key]:,}"
    if "words" in figures:
        return f"{name:<11} files {n('files')}  lines {n('lines')}  words {n('words')}"
    return (f"{name:<11} files {n('files')}  lines {n('lines')}  code {n('code')}  "
            f"docstring {n('docstring')}  comment {n('comment')}  blank {n('blank')}  "
            f"citing history {n('history')}"
            + (f"  unparsed files {n('unparsed')}" if figures["unparsed"] else ""))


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
