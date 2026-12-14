"""CI's ``browser`` job (#3064): run the browser suite and pass only a run that checked the site.

``python tools/browser_gate.py [START]`` runs ``python -m unittest discover -s START -v``
(``tests/browser`` by default), prints its output, and exits 1 with a ``::error::`` line unless
the run ended ``OK`` with at least one test and no skip, expected failure or unexpected success.
A run of zero tests (a renamed file, a discovery change) or all skips (Playwright missing) would
otherwise read as green, and the job is the reviewer's only evidence the site works.
"""
from __future__ import annotations

import re
import subprocess
import sys

START = "tests/browser"


def refusal(code: int, output: str) -> str:
    """Why this run of the suite is not a pass, or "" when it is."""
    ran = re.search(r"^Ran (\d+) tests? in ", output, re.M)
    if not ran:
        return "no unittest summary: the browser suite did not run to its end"
    if int(ran[1]) == 0:
        return "the browser suite ran 0 tests: discovery found nothing to check"
    if code:
        return f"the browser suite failed (exit {code})"
    if re.search(r"\.\.\. skipped|skipped=\d+", output):
        return "a browser test was skipped; this job exists to run them"
    if re.search(r"expected failures=\d+|unexpected successes=\d+", output):
        return ("an expected failure or unexpected success: name a known defect in "
                "KNOWN_DEFECTS instead (tests/browser/test_site_browser.py)")
    if not re.search(r"^OK\b", output, re.M):
        return "the browser suite did not end OK"
    return ""


def main(argv: list[str] | None = None) -> int:
    start = (sys.argv[1:] if argv is None else argv) or [START]
    run = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", start[0], "-v"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    sys.stdout.write(run.stdout)
    why = refusal(run.returncode, run.stdout)
    if why:
        print(f"::error::{why}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
