"""Host-side dependency prefetch for the offline sandbox (issue #51).

The sandbox has no network, so a seat cannot download a single dependency: without help every
build on a repo with dependencies fails, and a reviewer told to verify would request changes on
every round. Before launch, the trusted host fetches the dependencies a staged PR head pins into a
per-repository host cache; ``contained`` then mounts that cache **read-only** and the seat builds
offline. When the prefetch is impossible or fails, the turn still runs and the seat is told plainly
that dependencies are unavailable, so it judges by reading instead of treating "could not build"
as a finding.

This package: ``prepare`` runs every applicable prefetcher (``ECOSYSTEMS``), ``release`` drops
the turn's holds, and ``ledger_text`` and ``seat_note`` say what happened. The parts every
ecosystem shares (the outcome, the cache, its byte cap and holds, the bounded run) are in
``common``; each ecosystem has its own module (``rust``). ``contained.DEPENDENCY_MOUNTS`` fixes
where (and only where) an ecosystem's cache is mounted and which environment makes it offline.
Only Rust is implemented (#669 adds npm and Python).
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time
from . import common
from . import rust as _rust    # ``rust`` is prepare's toolchain argument
from ..seat_rust import seat_tools

LEDGER_MAX = 600               # the run ledger's dependencies line

ECOSYSTEMS = {"rust": _rust.prefetch_rust}


def release(results: list[common.Prefetch]) -> None:
    """Drop the turn's holds once its sandbox has exited (safe to call more than once)."""
    for result in results:
        if result.hold is not None:
            result.hold.close()


def prepare(checkout: Path, cache_parent: Path | None, rust: Path | None,
            timeout: float = common.FETCH_TIMEOUT, seat=None) -> list[common.Prefetch]:
    """Run every applicable prefetcher; a crash in one is an UNAVAILABLE outcome, not a raise.

    ``cache_parent`` is ``None`` when the host cache is unusable: nothing is fetched, and a
    project that needed it is reported UNAVAILABLE rather than failing the turn. Each outcome
    records how long it took; READY ones hold their cache until ``release``.

    ``rust`` is the recorded toolchain, or none. For a Rust head, ``seat`` (the turn's
    ``(venv, runtime, node, go)``) is asked which cargo and rustc its sandbox runs
    (``seat_tools``): one short sandbox run, and only then. The host fetches with that pair and
    with no other. With a toolchain recorded, any answer that is not a confirmed pair (another
    pair it cannot identify, none that runs, or no answer at all) fetches nothing and says
    which: a probe that timed out is not permission to assume (#2855 review, F1).
    """
    if seat and _rust._is_rust(checkout):
        asked = seat_tools(*seat, rust=rust)
        if asked:
            rust = asked
        elif rust:      # recorded, and not confirmed: which of the three it was is the reason
            rust = _rust._RECORDED_NONE if asked is None else asked
        else:           # nothing recorded and no confirmed pair, however the question ended:
            rust = None     # NO_TOOLCHAIN, which claims no more than that (#2855 review, F6)
    results = []
    for name, prefetcher in ECOSYSTEMS.items():
        started = time.monotonic()
        try:
            outcome = prefetcher(checkout, cache_parent, rust, timeout)
        except Exception as exc:  # the turn still runs; the seat is told
            outcome = common.Prefetch(name, common.UNAVAILABLE,
                                      f"host prefetch error ({type(exc).__name__})")
        if outcome is not None:
            results.append(replace(outcome, seconds=time.monotonic() - started))
    return results


def caches(results: list[common.Prefetch]) -> dict[str, Path]:
    """The READY caches by ecosystem: what the sandbox mounts read-only for this turn."""
    return {r.ecosystem: r.cache for r in results if r.ready}


def _line(text: str) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in text)


def ledger_text(results: list[common.Prefetch]) -> str:
    """One bounded line for the run ledger: each ecosystem's status and host-written reason.

    Never tool output (``detail`` stays with the operator's selftest), so nothing a download
    printed — and no credential, since the fetch has none — reaches the ledger.
    """
    if not results:
        return "none — no dependency lockfile at the head's root"
    text = "; ".join(f"{r.ecosystem}: {r.status} — {r.reason} ({r.seconds:.1f}s)"
                     for r in results)
    text = _line(text)
    return text if len(text) <= LEDGER_MAX else text[:LEDGER_MAX - 1] + "…"


_LABEL = {"rust": ("Rust", "crates", "`cargo build`, `cargo test` and `cargo metadata`")}


def seat_note(results: list[common.Prefetch], role: str) -> str:
    """What the seat is told about building, appended to its query by the host."""
    if not results:
        return ""
    lines = ["Build environment (host-checked before this turn):"]
    for result in results:
        label, unit, commands = _LABEL.get(result.ecosystem, (result.ecosystem, "dependencies",
                                                             "builds"))
        if result.ready:
            lines.append(f"- {label}: dependencies are available offline ({result.reason}); the "
                         f"{unit} cache is read-only and the network is off, so {commands} work "
                         "as long as they need nothing beyond Cargo.lock.")
            continue
        if result.reason in _rust.SEAT_CHECKS:
            # The host looked at the sandbox's PATH from outside it. The seat is inside: it checks,
            # and what it finds outranks this note (#2836 review, round 2).
            lines.append(f"- {label}: {result.reason}. Confirm it before relying on it: run "
                         "`cargo --version`. If it answers, build and test offline "
                         "(`--offline --locked`) and go by what that shows, not by this note. "
                         "Only if it does not answer does the rest of this note apply.")
        else:
            lines.append(f"- {label}: dependencies are NOT available in this sandbox — "
                         f"{result.reason}. {commands} will fail on missing {unit}; that is the "
                         "sandbox, not the PR.")
        if result.boundary:
            lines.append("  This is a deliberate host boundary, not a failure: the host fetches "
                         "nothing it cannot name. A git dependency or another registry is a URL "
                         "the PR chose, so the host never contacts it, and the sandbox has no "
                         "network. Needing one is not a defect of the PR; only what the code "
                         "itself shows is.")
        if role == "fixer":
            lines.append("  You cannot build or test your fix here: check it by reading, and say "
                         "in your published answers that it is unbuilt.")
        elif role == "adjudicator":
            lines.append("  Neither seat could build either. Rule on what can be shown from the "
                         "code; a finding or answer that rests only on the missing build is not "
                         "evidence either way.")
        else:
            lines.append("  Judge by reading the code and the diff. That the build could not run "
                         "is not by itself a finding and not by itself a reason to request "
                         "changes: say plainly in your review what you could not run, and base "
                         "the verdict on what you can show from the code.")
    return "\n".join(lines)
