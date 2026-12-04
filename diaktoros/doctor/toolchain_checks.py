"""``doctor``'s runtime checks that come from the registry (``toolchains.REGISTRY``): the Go
install the runtime file records, and whether this loop's repository needs a runtime the host
does not have. Reaches the core through ``doctor`` (``from .. import doctor``), like its siblings.
"""
from __future__ import annotations

from pathlib import Path

from .. import config, doctor, go_runtime, seat_model, toolchain_hints, toolchains


def _settings() -> dict | None:
    """The runtime file as the worker reads it, or ``None``: ``runtime:file`` already said why."""
    path = config.host_path("runtime")
    try:
        if not path.is_file() or path.is_symlink():
            return None
        return seat_model.load_runtime(path)
    except (OSError, ValueError):
        return None


_GO_FIX = ("point go at the real Go install root (it holds bin/go): "
           '`hermes dk setup --go PATH`, or `--go ""` for none')


def check_go(settings: dict) -> doctor.Check:
    """``runtime:go``: optional, so none recorded is a reported skip. A recorded one is verified
    only by building a standard-library program in a seat's sandbox (``go_runtime.seat_version``,
    #2851); a root that must not be mounted, or that a seat cannot run or build with, is a mismatch. With no sandbox to
    ask it is undecided: never verified on the host's word."""
    value = settings.get(go_runtime.KEY)
    if not value:
        return doctor.Check("runtime:go", doctor.SKIPPED,
                            "skipped: no Go install recorded; none is mounted at /opt/go",
                            "only if you review Go: `hermes dk setup --go PATH`")
    why = go_runtime.problem(value)
    if why:
        return doctor.Check("runtime:go", doctor.MISMATCH, why, _GO_FIX)
    version, why = go_runtime.seat_version(settings)
    if why.startswith(go_runtime.NOT_STARTED):
        # No sandbox, no answer: undecided, not verified and not this root's fault. The sandbox's
        # own checks say why it did not start.
        return doctor.Check("runtime:go", doctor.UNKNOWN, f"go = {value}: {why}",
                            "fix the sandbox (see the bwrap checks), then run doctor again")
    if why:
        return doctor.Check("runtime:go", doctor.MISMATCH, why, _GO_FIX)
    return doctor.Check("runtime:go", doctor.VERIFIED,
                        f"go = {go_runtime.canonical(value)} ({version}, built a standard-"
                        "library program in a seat's sandbox at /opt/go)")


def check_rust_seat(settings: dict) -> doctor.Check | None:
    """``runtime:rust:seat``: a recorded toolchain is the one a seat runs (#2841). /opt/venv/bin
    is ahead of /opt/rust/bin on a seat's PATH, so a cargo or rustc in the Hermes venv shadows
    the recorded one. The host fetches with whatever the seat runs, so that is a warning the
    operator almost certainly wants, not a fault. A recorded toolchain that does not run in a
    seat is a mismatch; a question that got no answer is a warning, never a pass. ``None``
    when no usable toolchain is recorded (``runtime:rust`` has that line)."""
    from .. import runtime_detect, seat_rust
    name, rust = "runtime:rust:seat", runtime_detect.recorded_rust(settings)
    if rust is None or not (rust / "bin" / "cargo").is_file():
        return None
    mine = seat_rust.Tools(rust / "bin" / "cargo", rust / "bin" / "rustc")
    seen = seat_rust.seat_tools(Path(settings.get("venv") or "/usr"),
                                Path(settings.get("runtime") or "/usr"),
                                runtime_detect.recorded_node(settings),
                                runtime_detect.recorded_go(settings), rust=rust)
    if seen == mine:
        return doctor.Check(name, doctor.VERIFIED, "a seat's PATH finds the recorded "
                            f"toolchain's cargo and rustc ({rust}, asked in a seat's sandbox)")
    if seen is None:
        return doctor.Check(name, doctor.MISMATCH, f"the recorded toolchain ({rust}) does not "
                            "run in a seat's sandbox: its PATH finds no cargo and rustc that "
                            "both run, so the host fetches no crates for a Rust head",
                            "point rust at a toolchain whose bin/cargo and bin/rustc run: "
                            "`hermes dk setup --rust PATH`")
    if seen is seat_rust.NO_ANSWER:
        return doctor.Check(name, doctor.UNKNOWN, "a seat's sandbox did not answer which cargo "
                            "and rustc it runs, so the recorded toolchain is not confirmed; "
                            "while that is so the host fetches no crates for a Rust head",
                            "fix the sandbox (see the bwrap checks), then run doctor again")
    fix = ("remove the cargo and rustc ahead of it on a seat's PATH (the Hermes venv's bin), or "
           "record the toolchain you mean seats to use: `hermes dk setup --rust PATH`")
    if seen is seat_rust.UNCONFIRMED:
        return doctor.Check(name, doctor.UNKNOWN, f"the recorded toolchain ({rust}) is shadowed: "
                            "a seat's PATH finds a cargo or rustc the host cannot identify, so "
                            "the host fetches no crates for a Rust head", fix)
    return doctor.Check(name, doctor.UNKNOWN, f"the recorded toolchain ({rust}) is shadowed: a "
                        f"seat runs cargo = {seen.cargo} and rustc = {seen.rustc}, and the host "
                        "fetches crates with that pair, not the recorded one", fix)


def _fix(loop: dict, key: str, names: list[str]) -> str:
    """One missing runtime's way out: the version the repository names and where (when it says),
    how to install it on this host and how to record it. A suggestion: nothing is run. The waiver is one
    command for all of them (``toolchains.waive_command``, #2847)."""
    label = toolchains.REGISTRY[key].label
    version, where = toolchain_hints.wanted_version(loop, key, names)
    what = f"{label} {version} ({where})" if version else label
    return (f"{what}: {toolchain_hints.install_hint(key, version)}; then record it with "
            f"`hermes dk setup --{key} PATH`")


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
                            "; ".join(_fix(loop, key, names) for key in lacking)
                            + ". Or review by reading instead, keeping this loop's other "
                            f"waivers: `{toolchains.waive_command(loop, lacking)}`")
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
    found = [check_rust_seat(settings), check_go(settings), check_needs(loop, settings, offline)]
    return [check for check in found if check is not None]
