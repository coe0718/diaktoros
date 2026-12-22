"""``selftest``'s offline installs: the command a seat is told to run for a head's npm or Python
packages, in a sandbox mounted as a turn's is (#3200, #3202). Split out of ``selftest`` (the
file-size ratchet)."""
from __future__ import annotations

from pathlib import Path

# (ecosystem, what it installs, what may be the PR's own fault, what to check on the host)
_INSTALLS = (
    ("npm", "npm packages: offline, with no install scripts,",
     "a package.json out of step with package-lock.json is the PR's own; for anything else, check "
     "the Node path (`hermes dk setup --node PATH`)"),
    ("python", "Python packages: offline, wheels only,",
     "read pip's error: a package whose files are not what its name says is the PR's own choice; "
     "for anything else, check the Python environment (`hermes dk setup --venv PATH`)"))


def check(report, step: str, results: list, scratch: dict, checkout: Path, settings: dict) -> None:
    """``build:npm`` and ``build:python``. A failure is a warning: the pull request's own files
    can be the cause."""
    from . import contained, deps
    from .selftest import PASS, WARN, _mounts
    for ecosystem, what, fix in _INSTALLS:
        served = next((r for r in results if r.ecosystem == ecosystem and r.ready), None)
        if served is None:
            continue
        query = scratch["home"].parent / f"{ecosystem}-query.txt"
        query.write_text("selftest\n")
        mount = contained.DEPENDENCY_MOUNTS[ecosystem][1]
        try:
            ran = contained.run(**scratch, checkout=checkout, query=query, **_mounts(settings),
                                entry=["/bin/sh", f"{mount}/{served.install}"],
                                dependency_caches=deps.caches([served]), timeout=180)
            rc, errors = ran.returncode, ran.stderr
        except Exception as exc:
            rc, errors = None, f"{type(exc).__name__}: {exc}"
        if rc == 0:
            report.add(step, f"build:{ecosystem}", PASS,
                       f"the seat can install this head's {what} inside the sandbox")
            continue
        said = [line for line in errors.splitlines() if line.strip()
                and "complete log of this run" not in line] or ["no output"]
        report.add(step, f"build:{ecosystem}", WARN, "the packages were served, but the offline "
                   f"install fails (rc={rc}): {said[0][:200]}", fix)
