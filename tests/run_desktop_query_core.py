#!/usr/bin/env python3
"""Required real-TanStack component lane; never rely on ambient desktop packages."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "tests/query-core"
QUERY_CORE_VERSION = "5.101.2"  # CI's HERMES_PINNED package-lock.json
EXPECTED_TESTS = 303  # 199 fixture + 13 real-TanStack + 1 withheld-ruling-head (#1355) + 2 calm-refresh + 6 cancel (#1372) + 10 dependencies (#1301) + 2 stale-409 escalate/deps wording (#2149) + 4 health probe-failure attribution (#1150, #2393 F1) + 1 audit-role names (#2293) + 2 issue-seat retry and withheld heads (#1696) + 1 mixed issue-fixer retry targets (#2397) + 1 structured CI/provider/cap holds (#674) + 4 waivers and drawer dependencies (#1301) + 1 withheld run head (#2475) + 3 brace-delimited health status (#2538) + 7 retry answer per loop (#3037) + 2 seat turns and writing state (#3043) + 1 review grant in the drawer (#2607) + 2 socket hint gap and removal (#3036) + 1 socket request counts (#3036) + 3 retry waits for discovery (#3036) + 1 seat turns render parity per window (#3035) + 4 config refused validator, banner, button and chip (#3085) + 15 Set up, the first-run wizard's guide (#2967) + 12 make the missing profile here (#3372) + 5 finish step and its boxes (#3378, #3459)
REQUIRED_REAL_TESTS = (
    *("health real TanStack fallback dedupes concurrent observers and remount; manual refresh recovers: " + reason
      for reason in ("caller", "unreachable")),
    "health real TanStack: automatic observers dedupe, switch loop, preserve freshness and recover manually",
    "health real TanStack mounted page: adapter follows selection, fallback and Retry",
    *("read Retry real REST endpoint: " + kind
      for kind in ("health", "stats", "settings", "records", "hooks", "overview")),
    "socket real TanStack: shared page and pane refresh once through REST, reconnect repairs missed changes",
    "socket real TanStack: OAuth no-op retains built-in polling",
    "socket real TanStack: disconnected retains built-in polling",
    "socket real TanStack: REST reads before and after the hint split for idle, a worker burst and a config edit",
)


def validate_tap(output: str) -> None:
    """Reject an omitted block, skips/TODOs, truncated output and count drift."""
    if re.search(r"^(?:not ok\b|ok \d+\b[^\n]*#\s*(?:SKIP|TODO)\b|Bail out!)", output, re.M | re.I):
        raise ValueError("desktop suite contains failed, skipped or TODO tests")
    passed = re.findall(r"^ok (\d+) - (.+)$", output, re.M)
    if [int(number) for number, _ in passed] != list(range(1, EXPECTED_TESTS + 1)):
        raise ValueError(f"expected exactly {EXPECTED_TESTS} executed desktop tests")
    names = [name for _, name in passed]
    for name in REQUIRED_REAL_TESTS:
        if names.count(name) != 1:
            raise ValueError(f"required real-TanStack test missing or duplicated: {name}")
    if re.findall(r"^1\.\.(\d+)$", output, re.M) != [str(EXPECTED_TESTS)]:
        raise ValueError("desktop TAP plan is missing or disagrees with executed count")
    for label, expected in {"tests": EXPECTED_TESTS, "pass": EXPECTED_TESTS, "fail": 0,
                            "cancelled": 0, "skipped": 0, "todo": 0, "suites": 0}.items():
        if re.findall(rf"^# {label} (\d+)$", output, re.M) != [str(expected)]:
            raise ValueError(f"desktop TAP summary {label} must be {expected}")


def query_core_entry() -> Path:
    installed = PACKAGE / "node_modules/@tanstack/query-core"
    manifest = json.loads((PACKAGE / "package.json").read_text())
    lock = json.loads((PACKAGE / "package-lock.json").read_text())
    versions = (manifest["dependencies"]["@tanstack/query-core"],
                lock["packages"]["node_modules/@tanstack/query-core"]["version"],
                json.loads((installed / "package.json").read_text())["version"])
    if versions != (QUERY_CORE_VERSION,) * 3:
        raise ValueError(f"query-core manifest/lock/install must all pin {QUERY_CORE_VERSION}: {versions}")
    entry = installed / "build/modern/index.js"
    if not entry.is_file():
        raise ValueError(f"missing query-core ESM entry: {entry}")
    return entry.resolve()


def main() -> int:
    try:
        entry = query_core_entry()
        env = {key: value for key, value in os.environ.items()
               if key not in {"NODE_OPTIONS", "NODE_PATH", "DIAKTOROS_PLUGIN_SOURCE", "DIAKTOROS_QUERY_CORE"}}
        env["DIAKTOROS_QUERY_CORE"] = entry.as_uri()
        result = subprocess.run(
            ["node", "--experimental-vm-modules", "--test", "--test-reporter=tap",
             str(ROOT / "tests/desktop_behavior.mjs")],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        if result.returncode:
            raise ValueError(f"desktop Node runner exited {result.returncode}")
        validate_tap(result.stdout)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print(f"desktop real-TanStack acceptance FAILED: {error}", file=sys.stderr)
        return 1
    print(f"desktop real-TanStack acceptance: {EXPECTED_TESTS} passed, 0 skipped; query-core {QUERY_CORE_VERSION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
