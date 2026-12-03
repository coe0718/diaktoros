"""``doctor``'s runtime checks that come from the registry (``toolchains.REGISTRY``): the Go
install the runtime file records, and whether this loop's repository needs a runtime the host
does not have. Reaches the core through ``doctor`` (``from .. import doctor``), like its siblings.
"""
from __future__ import annotations

from .. import config, doctor, runtime_detect, seat_model, toolchain_hints, toolchains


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


def _fix(loop: dict, key: str, names: list[str]) -> str:
    """One missing runtime's way out: the version the repository asks for (when it says), how to
    install it on this host, how to record it, and the waiver. A suggestion: nothing is run."""
    label = toolchains.REGISTRY[key].label
    version = toolchain_hints.wanted_version(loop, key, names)
    what = f"{label} {version} (the repository asks for it)" if version else label
    return (f"{what}: {toolchain_hints.install_hint(key, version)}; then record it with "
            f"`hermes dk setup --{key} PATH`; or review it by reading instead: "
            f"`{toolchains.waive_command(loop, key)}`")


def check_needs(loop: dict, settings: dict, offline: bool = False) -> doctor.Check:
    """``toolchains:repo``: every runtime the base branch's root names is recorded or waived."""
    name, waived = "toolchains:repo", toolchains.waived(loop)
    if offline:
        return doctor.Check(name, doctor.UNKNOWN, "not probed (--offline): the repository's "
                            "root was not read")
    names, error = toolchains.repo_root(loop)
    needs = None if names is None else toolchains.needed(names)
    if needs is None:
        return doctor.Check(name, doctor.UNKNOWN,
                            f"could not read the root of {loop['repo']}@{loop.get('base')}: {error}",
                            "check the read token's Contents access, then run doctor again")
    lacking = toolchains.missing(needs, settings, loop)
    if lacking:
        labels = ", ".join(toolchains.REGISTRY[key].label for key in lacking)
        markers = ", ".join(toolchains.REGISTRY[key].markers[0] for key in lacking)
        return doctor.Check(name, doctor.MISMATCH,
                            f"{loop['repo']} needs {labels} ({markers} at its root), which this "
                            "host does not record: seats could not build or test it",
                            "; ".join(_fix(loop, key, names) for key in lacking))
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
