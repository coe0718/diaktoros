"""Rust: prefetch a staged head's crates.io dependencies (issue #51).

Trust decision (see docs/security.md, "Dependency prefetch"): the host never runs cargo
against the PR's own manifests. Everything the PR controls — ``Cargo.toml``, ``build.rs``,
``.cargo/config.toml``, ``rust-toolchain.toml``, ``[patch]`` and git dependencies — stays out of
the host process. The host only *reads* ``Cargo.lock`` as data (``tomllib``), accepts nothing but
crates.io packages named and versioned by strict patterns, and writes its own synthetic manifest
pinning exactly those ``name = version`` pairs. ``cargo fetch`` on that manifest downloads and
unpacks crates from crates.io and compiles or executes nothing from them. It runs from a private
empty directory outside any user config, with an environment built from scratch (no token, no
proxy or credential variables, a throwaway ``HOME``), the configured toolchain's own ``cargo`` and
``rustc`` (never a rustup proxy that would honour a toolchain override), a timeout and a bounded
output capture.

The byte cap (``common.cache_cap``) is enforced while cargo runs: the cache's disk usage is
measured every ``common.POLL`` seconds and the fetch is killed the moment it passes the cap, then
everything that fetch added is removed. When a cache outgrew the cap across many PRs, the fetch is
retried once into a new generation beside it (``generations``), so one PR is never blamed for what
earlier PRs left behind, and a turn that was given the old one still mounts it.

Deliberate boundary: a git dependency, or a package from any registry other than crates.io, is never
fetched — the host fetches nothing it cannot name, and such a source is a URL the PR chose. The seat
is told so, and that it is not a defect of the PR. A planned opt-in for public GitHub sources
(anonymous, pinned) is issue #114.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os
import re
import tempfile
import time
from . import common
from .generations import Generations
from .. import seat_rust
from ..seat_rust import NO_ANSWER, UNCONFIRMED, Tools

CRATES_IO = frozenset({"registry+https://github.com/rust-lang/crates.io-index",
                       "sparse+https://index.crates.io/"})
# The hosts an anonymous sparse crates.io fetch contacts: the index, and the download host that
# the index's own config.json names ("dl": "https://static.crates.io/crates"). Under the test
# guard these are the only hosts any test may reach, and only through ``_fetch`` (guard_registry).
CRATES_IO_HOSTS = frozenset({"index.crates.io", "static.crates.io"})
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})"
                      r"(-[0-9A-Za-z.-]{1,64})?(\+[0-9A-Za-z.-]{1,64})?\Z")
MAX_LOCKFILE = 4 * 1024 * 1024
MAX_PACKAGES = 4000
# Before #3358 the one in use was ``cargo``, renamed ``cargo.retired-<time>`` when it was full.
CACHES = Generations("cargo", before="cargo", retired=r"cargo\.retired-[0-9]+")


def _has_crates(cache: Path) -> bool:
    """Whether a cache holds any downloaded or unpacked crate (anything a retry would not)."""
    for kind in ("cache", "src"):
        base = cache / "registry" / kind
        if base.is_dir() and any(any(index.iterdir()) for index in base.iterdir()
                                 if index.is_dir() and not index.is_symlink()):
            return True
    return False

def _rust_unavailable(reason: str, **more) -> common.Prefetch:
    return common.Prefetch("rust", common.UNAVAILABLE, reason, **more)


def _rust_ready(reason: str, cache: Path, **more) -> common.Prefetch:
    return common.Prefetch("rust", common.READY, reason, cache, **more)


class SourceRefused(ValueError):
    """The lockfile names a source the host will not contact: the deliberate boundary."""


def locked_crates(lockfile: Path) -> list[tuple[str, str]]:
    """The crates.io ``(name, version)`` pairs a ``Cargo.lock`` pins; refuse anything else.

    Path/workspace packages (no ``source``) are skipped: they are the repository itself. A git
    source or any other registry is refused, because fetching it means the host contacting a
    URL the PR chose.
    """
    import tomllib
    try:
        document = tomllib.loads(common._read_regular(lockfile, MAX_LOCKFILE).decode("utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError("Cargo.lock is unreadable or not valid TOML") from exc
    packages = document.get("package", [])
    if not isinstance(packages, list) or len(packages) > MAX_PACKAGES:
        raise ValueError(f"Cargo.lock lists more than {MAX_PACKAGES} packages or is malformed")
    crates: set[tuple[str, str]] = set()
    git = other = 0
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError("Cargo.lock has a malformed package entry")
        source = package.get("source")
        if source is None:
            continue
        if source not in CRATES_IO:
            # Counted, never named: a crate name or URL is PR-chosen text, and this reason is
            # written into the seat's host note and the run ledger.
            if isinstance(source, str) and source.startswith("git+"):
                git += 1
            else:
                other += 1
            continue
        name, version = package.get("name"), package.get("version")
        if not (isinstance(name, str) and _NAME.match(name) and isinstance(version, str)
                and _VERSION.match(version)):
            raise ValueError("Cargo.lock has a package name or version outside the accepted form")
        crates.add((name, version))
    if git or other:
        what = [f"{git} git dependenc{'y' if git == 1 else 'ies'}"] if git else []
        if other:
            what.append(f"{other} package{'' if other == 1 else 's'} from a registry other than "
                        "crates.io")
        raise SourceRefused(f"Cargo.lock pins {' and '.join(what)} (non-crates.io sources the "
                            "host does not fetch)")
    return sorted(crates)


def synthetic_manifest(crates: list[tuple[str, str]]) -> str:
    """A throwaway package depending on exactly each locked crate at its exact version."""
    lines = ['[package]', 'name = "review-loop-prefetch"', 'version = "0.0.0"',
             'edition = "2021"', 'publish = false', '', '[dependencies]']
    for index, (name, version) in enumerate(crates):
        lines.append(f'd{index} = {{ package = "{name}", version = "={version}", '
                     'default-features = false }')
    return "\n".join(lines) + "\n"


def cargo_env(home: Path, cache: Path, rustc: Path, cargo: Path) -> dict:
    """The fetch's whole environment, built from scratch: nothing the PR or the host set leaks in."""
    return {"PATH": "/usr/bin:/bin", "HOME": str(home), "CARGO_HOME": str(cache),
            "RUSTC": str(rustc), "CARGO": str(cargo), "CARGO_TERM_COLOR": "never",
            "CARGO_TERM_PROGRESS_WHEN": "never", "CARGO_NET_RETRY": "2",
            "CARGO_HTTP_TIMEOUT": "60", "CARGO_REGISTRIES_CRATES_IO_PROTOCOL": "sparse",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}


_CARGO_ENV_KEYS = frozenset(cargo_env(Path("/"), Path("/"), Path("/"), Path("/")))


_CARGO_REDIRECT_TABLES = frozenset({"source", "registries", "patch", "replace"})
_DEPENDENCY_TABLES = frozenset({"dependencies", "dev-dependencies", "build-dependencies"})


def _manifest_redirects(manifest: str) -> bool:
    """True if the *parsed* manifest could redirect cargo: a ``source``/``registries``/``patch``/
    ``replace`` table, or a ``registry``/``registry-index`` key anywhere but as a crate name
    (a key of a dependencies table). Decided on the TOML document, so quoting, dotted keys and
    string contents cannot change the answer. A manifest that does not parse is refused."""
    import tomllib
    try:
        document = tomllib.loads(manifest)
    except (tomllib.TOMLDecodeError, ValueError):
        return True
    if not _CARGO_REDIRECT_TABLES.isdisjoint(document):
        return True

    def walk(node, crate_names=False) -> bool:
        if isinstance(node, list):
            return any(walk(item) for item in node)
        if not isinstance(node, dict):
            return False
        for key, value in node.items():
            if crate_names:
                if walk(value):
                    return True
            elif key in ("registry", "registry-index") or walk(value, key in _DEPENDENCY_TABLES):
                return True
        return False
    return walk(document)


def guard_registry(env: dict, work: Path, cache: Path, manifest: str, locked: bytes) -> None:
    """Under the test guard, refuse a fetch that could reach anything but crates.io's own hosts.

    The prefetch is the one network path the test guard allows: an anonymous, credential-free
    fetch from ``CRATES_IO_HOSTS``. cargo is a subprocess, so this checks its effective registry
    configuration before it runs, not its sockets: the environment is exactly ``cargo_env`` (no
    proxy, no other registry, no source replacement) with the sparse crates.io index; no cargo
    config file can apply (the package's ancestors, ``CARGO_HOME``, the scratch ``HOME``); the
    parsed manifest names no registry, source, patch or replace; and every lockfile source is crates.io.
    Outside the guard it does nothing: production already builds exactly this configuration.
    """
    from ..config.host_guards import _ARMED, RealNetworkError, test_guard_active
    if not test_guard_active():
        return
    why = []
    proxies = sorted(name for name in env if "proxy" in name.lower())
    if proxies:
        why.append(f"a proxy is configured ({', '.join(proxies)})")
    extra = sorted(set(env) - _CARGO_ENV_KEYS - set(proxies))
    if extra:
        why.append(f"the environment sets {', '.join(extra)} (another registry or a source "
                   "replacement)")
    if env.get("CARGO_REGISTRIES_CRATES_IO_PROTOCOL") != "sparse":
        why.append("crates.io must be read through its sparse index (index.crates.io)")
    configs = [str(path) for base in (work, *work.parents)
               for path in (base / ".cargo/config.toml", base / ".cargo/config") if path.exists()]
    configs += [str(path) for path in (cache / "config.toml", cache / "config",
                                       Path(env.get("HOME", "/nonexistent")) / ".cargo/config.toml")
                if path.exists()]
    if configs:
        why.append(f"a cargo config file could redirect it ({', '.join(configs)})")
    if _manifest_redirects(manifest):
        why.append("the manifest names a registry, source, patch or replace table")
    sources = set(re.findall(r'^source = "([^"]*)"', locked.decode("utf-8", "replace"), re.M))
    if sources - CRATES_IO:
        why.append(f"the lockfile names other sources ({', '.join(sorted(sources - CRATES_IO))})")
    if why:
        raise RealNetworkError(
            f"{_ARMED}. Otherwise: the only network fetch allowed under the test guard is an "
            f"anonymous crates.io fetch ({', '.join(sorted(CRATES_IO_HOSTS))}), and this one "
            f"could go elsewhere: {'; '.join(why)}")


def _cached(cache: Path, crates: list[tuple[str, str]]) -> list[str]:
    """Locked crates with no downloaded ``.crate`` in the crates.io cache."""
    have: set[str] = set()
    registry = cache / "registry" / "cache"
    if registry.is_dir():
        for index in registry.iterdir():
            if index.name.startswith("index.crates.io-") and index.is_dir():
                have.update(entry.name for entry in index.iterdir())
    return [f"{name} {version}" for name, version in crates
            if f"{name}-{version}.crate" not in have]


def _fetch(cache: Path, crates: list[tuple[str, str]], locked: bytes, cargo: Path,
           rustc: Path, deadline: float, cap: int, timeout: float) -> common.Prefetch | str:
    """One ``cargo fetch`` into ``cache``: a READY/UNAVAILABLE outcome, or ``STOPPED`` at the cap.

    A fetch stopped at the cap or the deadline leaves nothing behind: whatever it added to the
    cache is removed before this returns.
    """
    before = common._paths(cache)
    if common._usage(cache) > cap:
        return common.STOPPED
    with tempfile.TemporaryDirectory(prefix="rl-prefetch-") as tmp:
        work, home = Path(tmp) / "pkg", Path(tmp) / "home"
        (work / "src").mkdir(parents=True)
        home.mkdir()
        (work / "src" / "lib.rs").write_text("")
        manifest = synthetic_manifest(crates)
        (work / "Cargo.toml").write_text(manifest)
        # Seed the resolver with the PR's lockfile *as data*: it keeps each locked version even if
        # it was yanked since. Cargo re-derives the root; this file never reaches the sandbox.
        (work / "Cargo.lock").write_bytes(locked)
        env = cargo_env(home, cache, rustc, cargo)
        # Under the test guard, the one allowed network path — and only to crates.io's hosts.
        guard_registry(env, work, cache, manifest, locked)
        try:
            rc, tail = common.bounded_run([str(cargo), "fetch"], env=env, cwd=work,
                                          timeout=max(deadline - time.monotonic(), 0.1),
                                          stop=lambda: common._usage(cache) > cap)
        except OSError as exc:
            return _rust_unavailable(f"cargo could not start ({type(exc).__name__})")
    # The last check catches what landed after the final poll (a fetch that ended over the cap).
    if rc is common.STOPPED or (rc is not None and common._usage(cache) > cap):
        common._discard_new(cache, before)
        return common.STOPPED
    if rc is None:
        common._discard_new(cache, before)
        return _rust_unavailable(f"the host fetch timed out after {int(timeout)}s", detail=tail)
    missing = _cached(cache, crates)
    if rc != 0 or missing:
        what = f"{len(missing)} of {len(crates)} crates missing" if missing else f"rc={rc}"
        return _rust_unavailable(f"the host fetch from crates.io failed ({what})", detail=tail)
    return _rust_ready(f"{len(crates)} crates.io crates from Cargo.lock", cache)


def _over(cap: int, why: str = "") -> common.Prefetch:
    return _rust_unavailable(f"the host crate cache would exceed {common.human_bytes(cap)} "
                             f"(host limit {common.CAP_ENV}){why}")


def prefetch_rust(checkout: Path, cache_parent: Path | None, rust: "Path | Tools | None",
                  timeout: float = common.FETCH_TIMEOUT,
                  cap: int | None = None) -> common.Prefetch | None:
    """Fetch a staged Rust head's crates.io dependencies into the newest generation under
    ``cache_parent``.

    ``None`` when the head is not a Rust project. Never raises for a PR-controlled reason: an
    unusable lockfile, a refused source, a failed fetch or one past the byte cap (``cap``, default
    ``cache_cap()``) is an ``UNAVAILABLE`` outcome with a plain reason. A READY outcome carries a
    shared hold on the cache it names; the caller ``release``s it after the sandbox exits.
    ``timeout`` bounds the whole call, including waiting for another prefetch of this repository.
    """
    deadline = time.monotonic() + timeout
    checkout = Path(checkout)
    lockfile, manifest = checkout / "Cargo.lock", checkout / "Cargo.toml"
    if not lockfile.exists() and not manifest.exists():
        return None
    if not rust:
        return _rust_unavailable(_NO_FETCH.get(rust, NO_TOOLCHAIN))
    if not lockfile.is_file() or lockfile.is_symlink():
        return _rust_unavailable("the head has no Cargo.lock at its root, so there is "
                                 "nothing pinned the host could fetch")
    try:
        crates = locked_crates(lockfile)
        locked = common._read_regular(lockfile, MAX_LOCKFILE)
    except SourceRefused as exc:
        return _rust_unavailable(str(exc), boundary=True)
    except (OSError, ValueError) as exc:
        return _rust_unavailable(str(exc) if isinstance(exc, ValueError)
                                 else "Cargo.lock is unreadable")
    if cache_parent is None:
        return _rust_unavailable("the host dependency cache is unusable (it must be "
                                 "a private 0700 directory under the loop's state_dir)")
    cap = common.cache_cap() if cap is None else cap
    cargo, rustc = _tools(rust)
    if crates and not (cargo.is_file() and rustc.is_file()):
        return _rust_unavailable("the configured Rust toolchain has no cargo/rustc")
    parent = Path(cache_parent)
    lock = common._lock(parent / common.FETCH_LOCK, deadline)
    if lock is None:
        return _rust_unavailable("another prefetch for this repository did not finish "
                                 f"within {int(timeout)}s")
    try:
        return _locked(parent, crates, locked, cargo, rustc, deadline, cap, timeout)
    finally:
        os.close(lock)


def _locked(parent: Path, crates: list[tuple[str, str]], locked: bytes, cargo: Path, rustc: Path,
            deadline: float, cap: int, timeout: float) -> common.Prefetch:
    """``prefetch_rust`` under the repository's fetch lock."""
    def attempt(cache: Path) -> common.Prefetch | str:
        (cache / "registry").mkdir(mode=0o700, exist_ok=True)
        if not crates:
            return _rust_ready("Cargo.lock pins no crates.io dependencies", cache)
        return _fetch(cache, crates, locked, cargo, rustc, deadline, cap, timeout)

    in_use = CACHES.drop_older(parent)
    cache = CACHES.newest(parent)
    outcome = attempt(cache)
    if outcome is common.STOPPED and _has_crates(cache):
        # Over the cap with crates earlier PRs left: once more, in a new and empty generation.
        if in_use:
            return _over(cap, "; the previous cache is still in use by a running turn, so it "
                              "cannot be replaced yet")
        cache = CACHES.new(parent)
        outcome = attempt(cache)
        if outcome is common.STOPPED or not outcome.ready:
            common._rmtree(cache)      # this lockfile alone does not fit, or the retry failed:
    if outcome is common.STOPPED:      # the old one stays in use
        return _over(cap)
    if outcome.ready:
        outcome = replace(outcome, hold=common._Hold(common.hold(cache)))
    CACHES.drop_older(parent)
    return outcome


def _tools(rust) -> Tools:
    """``rust`` as the two binaries: a recorded toolchain root's, or ``seat_tools``' answer."""
    return rust if isinstance(rust, Tools) else Tools(Path(rust) / "bin" / "cargo",
                                                      Path(rust) / "bin" / "rustc")


# The operator's choice, not a fault: nothing is recorded, and the host could not *confirm* a
# cargo and rustc for this turn. That is not "there is none": ``seat_tools`` is also None when
# the probe found and ran a pair the host cannot show to be the same files, and when the probe's
# sandbox did not start (#2844). So it says what the host did, and ``seat_note`` has the seat
# check.
NO_TOOLCHAIN = ("this host records no Rust toolchain, and it could not confirm from outside "
                "this sandbox a cargo and rustc that run here, so none is mounted at /opt/rust "
                "and the host fetched no crates (`hermes dk setup --rust PATH` adds one)")

# A toolchain is recorded, and the seat was asked which cargo and rustc it runs. Unless the
# answer is a pair the host can confirm, the host fetches nothing: a cache the recorded cargo
# wrote would be offered to a seat that may run another, which is the fault #2841 is about.
# Each is what the host did, not a verdict; ``seat_note`` has the seat check for itself.
SHADOWED = ("this host records a Rust toolchain, but this sandbox's PATH finds a cargo or rustc "
            "the host could not identify from outside, so it fetched no crates rather than fetch "
            "with a different toolchain from the one that runs here")
UNASKED = ("this host records a Rust toolchain, but its question to a sandbox mounted like this "
           "one (which cargo and rustc run here) got no answer, so it fetched no crates rather "
           "than fetch with a toolchain it could not confirm is the one that runs here")
NOT_RUNNING = ("this host records a Rust toolchain, but in a sandbox mounted like this one it "
               "found no cargo and rustc that both run, so it fetched no crates")
_RECORDED_NONE = seat_rust._Outcome("RECORDED_NONE")
_NO_FETCH = {UNCONFIRMED: SHADOWED, NO_ANSWER: UNASKED, _RECORDED_NONE: NOT_RUNNING}
# The reasons that are about which toolchain runs, where the seat is inside and can look.
SEAT_CHECKS = frozenset({NO_TOOLCHAIN, SHADOWED, UNASKED, NOT_RUNNING})


def _is_rust(checkout: Path) -> bool:
    return (Path(checkout) / "Cargo.lock").exists() or (Path(checkout) / "Cargo.toml").exists()
