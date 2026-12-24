#!/usr/bin/env python3
"""Run Hermes's install-time plugin scanner on this checkout, the way `hermes plugins install` does.

Usage: plugin_guard.py HERMES_TOOLS_ROOT PLUGIN_DIR [--reviewed FILE]

HERMES_TOOLS_ROOT is a hermes-agent checkout, the whole tree: on Hermes main ``tools.plugin_guard``
forwards to ``hermes_agent`` and ``hermes_cli``. A
``dangerous`` verdict fails: Hermes blocks that install and ``--force`` cannot override it.
``caution`` passes with every finding printed, because ``install --force`` accepts it, and the
findings stay visible for review rather than disappearing behind a green check.

``--reviewed FILE`` (the Hermes main leg): FILE lists, as ``{pattern_id, file, reason}``, each
finding of severity high that has been read and is true of what the plugin does. High is what
makes a verdict ``caution``. The run fails when the scan's high findings and the list differ,
either way: a new one is fixed or added with its reason on the change that brings it, and one
that is gone leaves the list. When they agree, the catalog entry's ``reviewed_scan_findings``
for this tree is printed, with the lines the scan found them on.
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from pathlib import Path


def reviewed_check(findings, listed: list[dict]) -> tuple[list[str], str]:
    """(what differs, the catalog block) for the high findings against the reviewed list."""
    high: dict[tuple[str, str], list[int]] = {}
    for f in findings:
        if f.severity == "high":
            high.setdefault((f.pattern_id, str(f.file)), []).append(int(f.line))
    known = {(item["pattern_id"], item["file"]): item["reason"] for item in listed}
    wrong = [f"not reviewed: {pid} in {file} (line {', '.join(map(str, sorted(set(lines))))})"
             for (pid, file), lines in sorted(high.items()) if (pid, file) not in known]
    wrong += [f"reviewed but no longer found: {pid} in {file}"
              for pid, file in sorted(known) if (pid, file) not in high]
    block = "reviewed_scan_findings:\n" + "".join(
        f"  - pattern_id: {pid}\n    file: {file}\n    lines: {json.dumps(sorted(set(lines)))}\n"
        f"    reason: {json.dumps(known[pid, file])}\n"
        for (pid, file), lines in sorted(high.items()) if (pid, file) in known)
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
        wrong, block = reviewed_check(result.findings, reviewed)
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
