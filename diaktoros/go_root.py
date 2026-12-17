"""Which real directory may be bound into a seat as a Go root (``go_runtime.problem``).

The root is bound whole and read-only at ``/opt/go``, so the question is what else that directory
holds. Three rounds of review found a directory a list of forbidden places did not name: an alias
to a home, the filesystem root, a profile inside the Hermes home (#2837 review, F1, F9, F10). So
there are two tests, and a root must pass both:

* **It is a Go distribution** (``not_a_distribution``): its top level has a ``VERSION`` file
  naming a go release, as every Go distribution's does. A home, a profile directory or ``/`` with
  a ``bin/go`` in it is not one. This is the test that does not depend on naming every place a
  secret can live.
* **It is nowhere a seat must not see** (``unsafe``): not the filesystem root; not a directory
  that is or contains a home, the Hermes home or a system directory; and not anything *inside* a
  credential-bearing store (the Hermes home, ``~/.ssh``, ``~/.config`` and the like). No
  exemptions: Node's helper lets ``/`` and ``/usr`` through, and Go must not inherit that.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# Directories that hold what a seat must never be handed, whoever's they are: a Go root may not
# be one of them or contain one. The operator's own homes are added (``runtime_detect._homes``).
_SENSITIVE = ("/root", "/home", "/Users", "/etc", "/var", "/run", "/proc", "/sys", "/dev")
# Credential-bearing stores under a home: nothing inside one may be a Go root either. (Node's
# list also names containers such as ``.local`` and ``.cache``: those are refused as themselves,
# but a version manager's install deep inside one is its own directory, not the container.)
_STORES = (".hermes", ".ssh", ".gnupg", ".aws", ".config", ".kube", ".docker", ".netrc")
_RELEASE = re.compile(rb"go\d[\w.+-]{0,60}\Z")


def _within(path: Path, store: Path) -> bool:
    return path == store or store in path.parents


def unsafe(root: Path) -> str:
    """Why the real directory ``root`` must never be bound into a seat; ``""`` when it may be."""
    from . import runtime_detect
    if root == Path(root.anchor):
        return f"{root} is the filesystem root: mounting it would hand a seat the whole host"
    if root.parent in (Path("/home"), Path("/Users")):
        return f"{root} is a home directory (someone's, if not the operator's), never a Go root"
    homes = {home for raw in runtime_detect._homes() for home in (raw, raw.resolve())}
    hermes = os.environ.get("HERMES_HOME")       # profiles, keys and state live here
    stores = {Path(hermes), Path(hermes).resolve()} if hermes else set()
    if hermes:                                   # a named profile's: the root holds the others
        from .config.hermes_layout import root_of
        stores |= {root_of(Path(hermes)), root_of(Path(hermes)).resolve()}
    stores |= {home / name for home in homes for name in _STORES}
    for store in sorted(stores):
        if _within(root, store):
            return (f"{root} is inside {store}, which holds credentials; a Go root is never "
                    "inside a credential store")
    for held in sorted({*homes, *stores, *(Path(name) for name in _SENSITIVE)}):
        if root == held or root in held.parents:
            return (f"{root} is or contains {held}, which a seat must never be handed; a Go "
                    "root is the Go install's own directory")
    for home in homes:
        if any(root == home / store for store in runtime_detect._NODE_UNSAFE_UNDER_HOME):
            return f"{root} is a credential or state store in a home directory, never a Go root"
    return ""


def not_a_distribution(root: Path) -> str:
    """``""`` when ``root`` is a Go distribution's top level: a regular, non-link ``VERSION``
    file whose first line names a go release (``go1.23.4``). Otherwise why not."""
    try:
        fd = os.open(root / "VERSION", os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return (f"{root} is not a Go distribution: it has no VERSION file at its top. Record "
                "the Go install's own root (the directory `go env GOROOT` prints)")
    try:
        with os.fdopen(fd, "rb") as handle:
            import stat
            regular = stat.S_ISREG(os.fstat(handle.fileno()).st_mode)
            first = handle.read(256).split(b"\n", 1)[0].strip() if regular else b""
    except OSError:
        first = b""
    if not _RELEASE.match(first):
        return f"{root}/VERSION does not name a go release, so {root} is not a Go distribution"
    return ""


def binary_problem(root: Path) -> str:
    """``""`` when ``root/bin/go`` is a real, executable file in a real ``bin``: the root is
    mounted under another name, where a link out of it, or back to its host path, dangles."""
    directory, binary = root / "bin", root / "bin" / "go"
    if directory.is_symlink() or binary.is_symlink():
        return (f"{binary} is reached through a link; the root is mounted at /opt/go, where a "
                "link out of it (or back to its host path) dangles. Record the real install root")
    if not binary.is_file():
        return f"{binary} does not exist"
    if not os.access(binary, os.X_OK):
        return f"{binary} is not executable"
    return ""
