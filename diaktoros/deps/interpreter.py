"""Which Python a seat's sandbox runs (#3202): the one its wheels must fit.

Asked inside the sandbox, as ``seat_rust`` asks about cargo: only there is the answer true. The
probe runs the ``python3`` the seat's PATH finds, isolated from the checkout and the seat's own
code, and prints its version, processor and glibc, and whether it has what the seat's install
uses: ``venv``, and the pip that comes with Python for ``ensurepip``.
"""
from __future__ import annotations

from pathlib import Path
import re

from ..seat_rust import ask
from .markers import Target

# ``pip``: the wheel of pip that this Python carries. A distribution keeps it in a directory of
# its own, which ``WHEEL_PKG_DIR`` names. The install script has these lines too.
PIP_WHEEL = """\
import ensurepip, glob, os, sysconfig
places = (sysconfig.get_config_var("WHEEL_PKG_DIR"),
          os.path.join(os.path.dirname(ensurepip.__file__), "_bundled"))
pip = [found for place in places if place for found in glob.glob(os.path.join(place, "pip-*.whl"))][0]
"""
_PROBE = """\
import os, platform, sys, sysconfig
try:
    libc = os.confstr("CS_GNU_LIBC_VERSION") or "none"
except (ValueError, OSError):
    libc = "none"
try:
    import venv
""" + "".join(f"    {line}\n" for line in PIP_WHEEL.splitlines()) + """\
    pip = "pip"
except Exception:
    pip = "no-pip"
print("dk-python", platform.python_implementation(), platform.python_version(),
      "free" if sysconfig.get_config_var("Py_GIL_DISABLED") else "gil",
      platform.machine(), pip, libc)
"""
_ANSWER = re.compile(r"dk-python (?P<kind>[A-Za-z]{1,20}) (?P<python>3\.[0-9]{1,3}\.[0-9]{1,3})[^ ]*"
                     r" (?P<gil>gil|free) (?P<machine>[A-Za-z0-9_]{1,20}) (?P<pip>pip|no-pip)"
                     r" (?:glibc (?P<major>[0-9]{1,3})\.(?P<minor>[0-9]{1,3})[^ ]*|none)", re.ASCII)

NO_ANSWER = ("the host's question to a sandbox mounted like this one (which Python runs here) got no "
             "answer, so it fetched no packages rather than guess")
NOT_CPYTHON = "this sandbox's Python is not a standard CPython 3, the only kind wheels are chosen for"
NO_PIP = ("this sandbox's Python has no venv module, or no pip of its own (ensurepip), so nothing "
          "could be installed")


def seat_python(venv: Path, runtime: Path, node: Path | None = None, go: Path | None = None,
                rust: Path | None = None) -> Target | str:
    """The ``Target`` a seat's ``python3`` is, or why wheels can't be chosen for it. Never
    raises."""
    try:
        done = ask(["python3", "-I", "-c", _PROBE], venv, runtime, node, go, rust)
    except Exception:
        return NO_ANSWER
    lines = (done.stdout or "").splitlines()
    found = _ANSWER.fullmatch(lines[-1]) if done.returncode == 0 and lines else None
    if found is None:
        return NO_ANSWER
    if found["kind"] != "CPython" or found["gil"] == "free":
        return NOT_CPYTHON
    if found["pip"] == "no-pip":
        return NO_PIP
    glibc = (int(found["major"]), int(found["minor"])) if found["major"] else None
    return Target(found["python"], found["machine"], glibc)
