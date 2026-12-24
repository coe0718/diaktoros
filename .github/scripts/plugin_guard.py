#!/usr/bin/env python3
"""Run Hermes's install-time plugin scanner on this checkout, the way `hermes plugins install` does.

Usage: plugin_guard.py HERMES_TOOLS_ROOT PLUGIN_DIR [--reviewed FILE]

HERMES_TOOLS_ROOT is a hermes-agent checkout, the whole tree: on Hermes main ``tools.plugin_guard``
forwards to ``hermes_agent`` and ``hermes_cli``. A
``dangerous`` verdict fails: Hermes blocks that install and ``--force`` cannot override it.
``caution`` passes with every finding printed, because ``install --force`` accepts it, and the
findings stay visible for review rather than disappearing behind a green check.

``--reviewed FILE`` (the Hermes main leg): FILE lists, as ``{pattern_id, file, context_sha256,
offset, reason}``, each finding of severity high that has been read and is true of what the plugin does.
High is what makes a verdict ``caution``. A reason is about what the code around the line does,
so what is reviewed is that code: ``context_sha256`` is the first 16 hex digits of the SHA-256 of
the finding's context, which in a Python file is the whole top-level statement the line is in (a
function, a constant, a class entire), and in any other file the whole file. One item
is one finding, and which one it is inside its context is ``offset``: how many lines below the
context's first line it stands (0 is the first). The digest fixes every line of the context, so
an offset names one line of it and no other, two lines with the same text included, and stays
the same when the whole context moves. A scanner that stops reporting one line of a reviewed
function and starts reporting another has found something new, though nothing was edited. A second
line that trips the same rule is not on the list until it is read and added, and any edit inside
a reviewed context, the line or the condition it sits under, has to be read again. A digest and not the text, because the list is scanned too. The run fails when the
scan's high findings and the list differ, either way; when they agree, the catalog entry's
``reviewed_scan_findings`` for this tree is printed, with the lines the scan found them on.
"""
from __future__ import annotations

import ast
import functools
import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path


def context(text: str, name: str, line: int) -> tuple[str, str, int]:
    """(digest, what it covers, the line's offset in it) for the code a finding on ``line`` of
    the file ``name`` sits in: in a Python file the whole top-level statement, a class entire,
    when no other top-level statement of the file has that name and text; otherwise the whole
    file. A statement written twice cannot be told from its twin by anything of its own, and
    numbering the twins hands the first one's review to the second when the first is deleted. So
    a twin is known by everything around it: nothing in that file changes without a new look.
    Every line of a file is one place, and a statement written once keeps its digest when it
    moves with nothing in it changed."""
    lines, first, last, what = text.splitlines(), 1, None, "the whole file"
    if name.endswith(".py"):
        body = _statements(text)
        node = next((n for n in body if _first(n) <= line <= (n.end_lineno or n.lineno)), None)
        if node is not None:
            said = lines[_first(node) - 1:node.end_lineno]
            twins = sum(1 for n in body if _name(n) == _name(node) and lines[_first(n) - 1:n.end_lineno] == said)
            if twins == 1:
                first, last, what = _first(node), node.end_lineno, _name(node)
            else:
                what = f"the whole file ({_name(node)} is written {twins} times in it)"
    covered = "\n".join([what.split(" (")[0], *lines[first - 1:last]])
    return (hashlib.sha256(covered.encode("utf-8")).hexdigest()[:16],
            f"{what}, lines {first}-{last or len(lines)}", line - first)


def _name(node) -> str:
    return getattr(node, "name", type(node).__name__)


@functools.lru_cache(maxsize=8)
def _statements(text: str) -> list:
    try:
        return ast.parse(text).body
    except (SyntaxError, ValueError):
        return []


def _first(node) -> int:
    return min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", ()))])


def reviewed_check(findings, listed: list[dict], plugin: Path) -> tuple[list[str], str]:
    """(what differs, the catalog block) for the high findings against the reviewed list. A
    finding is known by its rule, its file, its context's digest and its place in that context,
    each as many times as found."""
    def around(file: str, line: int) -> tuple[str, str, int]:
        try:
            return context((plugin / file).read_text(encoding="utf-8", errors="replace"), file, line)
        except OSError:
            return "", "unreadable", -1
    high = sorted((f.pattern_id, str(f.file), *around(str(f.file), int(f.line)), int(f.line))
                  for f in findings if f.severity == "high")
    left = [(item["pattern_id"], item["file"], item["context_sha256"], item["offset"], item["reason"])
            for item in listed]
    wrong, lines = [], {}
    for pid, file, sha, what, offset, line in high:
        match = next((item for item in left if item[:4] == (pid, file, sha, offset)), None)
        if match is None:
            wrong.append(f"not reviewed: {pid} in {file}, line {line} "
                         f"(context_sha256 {sha}: {what}; offset {offset})")
            continue
        left.remove(match)
        lines.setdefault((pid, file, match[4]), []).append(line)
    wrong += [f"reviewed but no longer found: {pid} in {file} (context_sha256 {sha}, offset {offset})"
              for pid, file, sha, offset, _ in left]
    block = "reviewed_scan_findings:\n" + "".join(
        f"  - pattern_id: {pid}\n    file: {file}\n    lines: {json.dumps(sorted(set(found)))}\n"
        f"    reason: {json.dumps(reason)}\n" for (pid, file, reason), found in sorted(lines.items()))
    return wrong, block


def main() -> int:
    args = sys.argv[1:]
    reviewed = None
    if "--reviewed" in args:
        at = args.index("--reviewed")
        reviewed = json.loads(Path(args[at + 1]).read_text(encoding="utf-8"))
        del args[at:at + 2]
    hermes, plugin = Path(args[0]).resolve(), Path(args[1]).resolve()
    sys.path.insert(0, str(hermes))
    from tools.plugin_guard import (PLUGIN_SCANNER_VERSION, format_scan_report, scan_plugin,
                                    should_allow_plugin_install)

    result = scan_plugin(plugin, source="https://github.com/coe0718/diaktoros.git")
    counts = Counter(f.severity for f in result.findings)
    allowed, reason = should_allow_plugin_install(result, force=True)
    print(format_scan_report(result))
    summary = (f"Hermes plugin guard ({PLUGIN_SCANNER_VERSION}): **{result.verdict}** — "
               + ", ".join(f"{counts[s]} {s}" for s in ("critical", "high", "medium", "low") if counts[s])
               + f"\n\n`install --force`: {'allowed' if allowed else 'BLOCKED'} ({reason})\n")
    wrong: list[str] = []
    if reviewed is not None:
        wrong, block = reviewed_check(result.findings, reviewed, plugin)
        summary += ("\nHigh findings differ from the reviewed list:\n" + "".join(f"- {w}\n" for w in wrong)
                    if wrong else "\nEvery high finding is on the reviewed list. For the catalog entry "
                                  f"at this commit:\n\n```yaml\n{block}```\n")
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(summary)
    return 0 if allowed and not wrong else 1


if __name__ == "__main__":
    sys.exit(main())
