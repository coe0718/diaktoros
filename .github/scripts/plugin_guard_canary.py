#!/usr/bin/env python3
"""Prove the Hermes scanner in hand blocks the line that blocked every install (#3374).

Usage: plugin_guard_canary.py HERMES_ROOT

A green scan says nothing if the scanner could not have gone red. This writes a one-file plugin
holding the npm install script's old line, scans it as ``plugin_guard.py`` scans the real tree, and
passes only when the verdict is ``dangerous``, the finding is ``destructive_root_rm`` and
``install --force`` is refused. The same file with the line as it is written now must not be
``dangerous``. Run on the Hermes main leg: the pinned scanner does not report the line.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

# Put together here, not written out: written out, this file would be the blocked line itself.
WORK = "/target/npm-work"
OLD = f"if [ -e {WORK} ]; then chmod -R u+w {WORK}; rm -rf {WORK}; fi"
NEW = 'if [ -e "$copy" ]; then chmod -R u+w "$copy"; rm -rf "$copy"; fi'
SOURCE = "https://github.com/coe0718/diaktoros.git"


def verdict(guard, line: str) -> tuple[str, set[str], bool]:
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "install.py").write_text(f'INSTALL = r"""#!/bin/sh\ncopy={WORK}\n{line}\n"""\n')
        result = guard.scan_plugin(Path(tmp), source=SOURCE)
        allowed, _ = guard.should_allow_plugin_install(result, force=True)
        return result.verdict, {f.pattern_id for f in result.findings if f.severity == "critical"}, bool(allowed)


def main() -> int:
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
    from tools import plugin_guard as guard

    old, new = verdict(guard, OLD), verdict(guard, NEW)
    print(f"old line: {old[0]}, critical {sorted(old[1])}, install --force {'allowed' if old[2] else 'BLOCKED'}")
    print(f"new line: {new[0]}, critical {sorted(new[1])}, install --force {'allowed' if new[2] else 'BLOCKED'}")
    wrong = []
    if old[0] != "dangerous" or "destructive_root_rm" not in old[1] or old[2]:
        wrong.append("the old line is no longer blocked as destructive_root_rm: this leg cannot show the next one")
    if new[0] == "dangerous" or new[1] or not new[2]:
        wrong.append("the line as written now is blocked")
    for line in wrong:
        print(f"CANARY FAILED: {line}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
