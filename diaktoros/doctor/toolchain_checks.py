"""``doctor``'s runtime checks that come from the registry (``toolchains.REGISTRY``): the Go
install the runtime file records, and whether this loop's repository needs a runtime the host
does not have. Reaches the core through ``doctor`` (``from .. import doctor``), like its siblings.
"""
from __future__ import annotations

from .. import config, doctor, runtime_detect, seat_model, toolchains


def _settings() -> dict | None:
    """The runtime file as the worker reads it, or ``None``: ``runtime:file`` already said why."""
    path = config.host_path("runtime")
    try:
        if not path.is_file() or path.is_symlink():
            return None
        return seat_model.load_runtime(path)
    except (OSError, ValueError):
        return None


def check_go(settings: dict) -> doctor.Check:
    """``runtime:go``: optional, so none recorded is a reported skip; a recorded one that would
    not start a seat (no ``bin/go``, or a home or credential directory) is a mismatch."""
    root = runtime_detect.recorded_go(settings)
    if root is None:
        return doctor.Check("runtime:go", doctor.SKIPPED,
                            "skipped: no Go install recorded; none is mounted at /opt/go",
                            "only if you review Go: `hermes dk setup --go PATH`")
    why = runtime_detect.problems(settings).get(runtime_detect.GO_KEY)
    if why:
        return doctor.Check("runtime:go", doctor.MISMATCH, why,
                            "point go at the Go install root (it holds bin/go): "
                            "`hermes dk setup --go PATH`, or `--go \"\"` for none")
    return doctor.Check("runtime:go", doctor.VERIFIED, f"go = {root}, mounted at /opt/go")


def check_needs(loop: dict, settings: dict, offline: bool = False) -> doctor.Check:
    """``toolchains:repo``: every runtime the base branch's root names is recorded or waived."""
    name, waived = "toolchains:repo", toolchains.waived(loop)
    if offline:
        return doctor.Check(name, doctor.UNKNOWN, "not probed (--offline): the repository's "
                            "root was not read")
    needs, error = toolchains.repo_needs(loop)
    if needs is None:
        return doctor.Check(name, doctor.UNKNOWN,
                            f"could not read the root of {loop['repo']}@{loop.get('base')}: {error}",
                            "check the read token's Contents access, then run doctor again")
    lacking = toolchains.missing(needs, settings, loop)
    if lacking:
        labels = ", ".join(toolchains.REGISTRY[key].label for key in lacking)
        fixes = "; ".join(f"`hermes dk setup --{key} PATH`, or `{toolchains.waive_command(loop, key)}`"
                          for key in lacking)
        markers = ", ".join(toolchains.REGISTRY[key].markers[0] for key in lacking)
        return doctor.Check(name, doctor.MISMATCH,
                            f"{loop['repo']} needs {labels} ({markers} at its root), which this "
                            "host does not record: seats could not build or test it",
                            f"install it and record it ({fixes} to review by reading instead)")
    if not needs:
        return doctor.Check(name, doctor.VERIFIED, "the repository's root names no runtime "
                            f"the registry knows ({', '.join(toolchains.REGISTRY)})")
    told = [f"{key} (waived: reviewed by reading)" if key not in toolchains.recorded(settings)
            else key for key in needs]
    stale = [key for key in waived if key not in needs]
    return doctor.Check(name, doctor.VERIFIED, "needs " + ", ".join(told)
                        + (f"; waived but not needed: {', '.join(stale)}" if stale else ""))


def check(loop: dict, offline: bool = False) -> list[doctor.Check]:
    settings = _settings()
    if settings is None:
        return []
    return [check_go(settings), check_needs(loop, settings, offline)]
