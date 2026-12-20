"""For tests that fake the sandbox launcher and are not about which cargo a seat runs.

The host fetches crates only with the cargo and rustc a seat's sandbox confirms it runs
(``deps.seat_tools``, #2841). A test that replaces ``contained.run`` with a fake gives that
question no answer, so with a toolchain recorded nothing would be fetched. ``patch()`` answers
it the way an ordinary host does: the seat runs the recorded toolchain's own pair, and with
none recorded it has none. The probe itself is tested in ``test_deps`` (faked and in real
bubblewrap).
"""
from pathlib import Path
from unittest import mock


def patch():
    from diaktoros import deps

    def answer(venv, runtime, node=None, go=None, rust=None):
        return deps.rust.Tools(Path(rust) / "bin" / "cargo", Path(rust) / "bin" / "rustc") if rust else None
    return mock.patch.object(deps, "seat_tools", side_effect=answer)
