"""Prove the fix (#484): the host runs the fixer's named reproduction tests twice.

An issue fixer names the unittest ids that reproduce the issue (``open_pr --repro``). The host
runs exactly those against the original head *with the fix's test files applied* (the tests are
new, so they cannot exist at the old head) and against the fix; the old run must fail and the
new run pass. The result is recorded in the ledger (``repro_proofs``) and shown to the reviewer
as a host fact. Only ``unittest -v`` ids are understood, the same output ``ci_tests`` reads.

What can't fire: without a sandbox (no ``bwrap``, or a broker built without a prover) nothing is
run and the record says ``unavailable``; the PR is still opened. A proof informs the reviewer, it
never blocks the write.
"""
from __future__ import annotations

import difflib
import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import ci_fix, ci_tests

IDS_MAX = 8
ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,4}\Z")
OUTPUT_SHOWN = 600

NONE_NAMED = "none_named"
UNAVAILABLE = "unavailable"
PROVEN = "proven"
WEAK = "weak"
UNPROVEN = "unproven"
# A named id that matches no test file in the checkout (#893): a wrong spelling of the id, not
# evidence about the fix, so it is reported apart and never as "unproven".
UNRESOLVED = "unresolved"
NOT_FOUND = "not found"

# Hunk guard (#1043): each changed hunk of the fix's Python source is reverted on its own and the
# named tests run again; a hunk whose revert fails none of them is unguarded, a behaviour change
# no test notices. Bounded: the largest hunks first, at most HUNKS_MAX; no new revert starts once
# HUNKS_BUDGET_S has passed, so the check ends within it plus one run's own sandbox timeout (and,
# with no test named, plus the first run of the fix's changed tests that comes before it).
HUNKS_MAX = 12
HUNKS_BUDGET_S = 240.0
GUARDED, UNGUARDED, NOT_CHECKED = "guarded", "unguarded", "not checked"
UNGUARDED_SHOWN = 20             # listed by line in the reviewer's section; the count covers all


def valid_ids(value: object) -> list[str]:
    """The reproduction ids a request names, validated; ``ValueError`` says what is wrong."""
    if value is None:
        return []
    if (not isinstance(value, list) or len(value) > IDS_MAX
            or any(not isinstance(v, str) or not ID_RE.match(v) for v in value)
            or len(set(value)) != len(value)):
        raise ValueError(f"repro takes at most {IDS_MAX} distinct unittest ids "
                         "(module.Class.test_name)")
    return list(value)


def _split_patch(patch: str) -> list[tuple[str, str]]:
    chunks, current, path = [], [], ""
    for line in patch.splitlines(keepends=True):
        match = re.match(r"diff --git a/(\S+) b/", line)
        if match:
            if current:
                chunks.append((path, "".join(current)))
            current, path = [], match.group(1)
        current.append(line)
    if current:
        chunks.append((path, "".join(current)))
    return chunks


def apply_manifest(tree: Path, manifest: dict, *, only_tests: bool) -> None:
    """Write a (host-validated) push manifest into ``tree``; with ``only_tests`` just the files
    ``ci_fix.TEST_PATH`` calls tests, so the old head runs the new tests against the old code."""
    from . import safe_push
    _base, files, patch = safe_push._manifest(manifest)
    wanted = (lambda path: bool(ci_fix.TEST_PATH.search(path))) if only_tests else (lambda p: True)
    for path, data in files:
        if wanted(path):
            target = Path(tree) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    if patch is not None:
        text = patch.decode("utf-8", errors="replace")
        selected = "".join(chunk for path, chunk in _split_patch(text) if wanted(path))
        if selected:
            done = subprocess.run(["/usr/bin/git", "apply", "--whitespace=nowarn", "-"],
                                  cwd=tree, input=selected.encode(), capture_output=True,
                                  timeout=60, check=False)
            if done.returncode:
                raise ValueError("the fix's diff does not apply to the original head")


def resolve(tree: Path, wanted: str) -> tuple[str, str] | None:
    """The id as ``unittest -v`` runs and prints it, and the directory that must be on the path
    for it to import (``"."`` for the checkout root), or None when no test file matches (#893).

    ``tests.test_x.C.y`` and ``test_x.C.y`` name the same test when ``tests/`` is a plain
    directory on the path, as in a suite whose modules import their helpers absolutely: run it
    as ``test_x.C.y`` with ``tests`` on ``PYTHONPATH``, which is also how ``-v`` prints it. A
    package chain (every directory with an ``__init__.py``) keeps the id as written.
    """
    parts = wanted.split(".")
    for k in range(len(parts), 0, -1):
        if (tree / Path(*parts[:k])).with_suffix(".py").is_file():
            dirs = parts[:k - 1]
            # The outermost directory that is not a package goes on the path; inside a package
            # chain the id is already importable from the root.
            plain = [i for i in range(len(dirs))
                     if not (tree / Path(*dirs[:i + 1]) / "__init__.py").is_file()]
            if not plain:
                return wanted, "."
            cut = plain[-1] + 1
            return ".".join(parts[cut:]), "/".join(parts[:cut])
    # A bare module name: the one test file of that name in the checkout (two levels down).
    hits = sorted(path for depth in ("*", "*/*") for path in tree.glob(f"{depth}/{parts[0]}.py")
                  if ".git" not in path.parts)
    if len(hits) == 1:
        return wanted, hits[0].parent.relative_to(tree).as_posix()
    # A bare method name: the one test class defining it, in the checkout's test files.
    if len(parts) == 1:
        found = _method_homes(tree, wanted)
        if len(found) == 1:
            directory, module, cls = found[0]
            return f"{module}.{cls}.{wanted}", directory
    return None


def _method_homes(tree: Path, method: str) -> list[tuple[str, str, str]]:
    """``(directory, module, class)`` for every test class defining ``method`` in the checkout's
    ``test_*.py`` files, the root and two levels down. A file that doesn't parse is skipped."""
    import ast
    homes = []
    for depth in ("", "*/", "*/*/"):
        for path in sorted(tree.glob(f"{depth}test_*.py")):
            if ".git" in path.parts:
                continue
            try:
                module = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, SyntaxError, ValueError):
                continue
            for node in module.body:
                if isinstance(node, ast.ClassDef) and any(
                        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and item.name == method for item in node.body):
                    homes.append((path.parent.relative_to(tree).as_posix() or ".",
                                  path.stem, node.name))
    return homes


IMPORT_ERROR = "import_error"


def status(results: dict[str, str], wanted: str) -> str:
    """ok / fail / skipped / missing / import_error for the tests an id names (a method, class
    or module). ``import_error``: its test module did not import (unittest's ``_FailedTest``),
    so none of its tests ran. The cause is not established: it may be code the fix adds or an
    unrelated import failure, so callers must not state one."""
    found = [r for name, r in results.items() if name == wanted or name.startswith(wanted + ".")]
    if not found:
        # unittest names the failed import after one dotted part of the id (the module it could
        # not import: `test_it` for both `test_it.Case.test_x` and `tests.test_it.Case.test_x`).
        failed = {name.rsplit(".", 1)[-1] for name, r in results.items()
                  if name.startswith("unittest.loader._FailedTest.") and r == "ERROR"}
        if failed & set(wanted.split(".")):
            return IMPORT_ERROR
        return "missing"
    if any(r in ("FAIL", "ERROR") for r in found):
        return "fail"
    return "ok" if all(r == "ok" for r in found) else "skipped"


def results_of(out: str) -> dict[str, str]:
    """A run's per-test results: unittest's own record where the run carried one
    (``unittest_capture.Output``, #2865; ``{}`` when it carried none that verified), else read
    from its text (``ci_tests.parse``: the macOS backend's runs)."""
    found = getattr(out, "results", None)
    return dict(found) if found is not None else ci_tests.parse(out)


def from_text(*outputs: str) -> bool:
    """Whether any of these runs' results were read from their text, which the tests can write."""
    return any(getattr(out, "results", None) is None for out in outputs)


def _passed(results: dict[str, str], wanted: str) -> bool:
    """For the hunk check: nothing the id names failed, and at least one of its tests ran and
    passed. A skipped test is not a failure (a module run whole often holds one: a platform-
    gated test), but an id whose tests were all skipped noticed nothing, so it doesn't pass."""
    found = [r for name, r in results.items() if name == wanted or name.startswith(wanted + ".")]
    return bool(found) and "ok" in found and not any(r in ("FAIL", "ERROR") for r in found)


def judge(old: str, new: str) -> str:
    if NOT_FOUND in (old, new):
        return "id_not_found"
    if new != "ok":
        return "fails_with_fix"
    if old == "ok":
        return "passes_on_old_head"
    return "fail_then_pass" if old == "fail" else "unproven"


def summarize(ids: list[str], old_out: str, new_out: str,
              resolved: dict[str, str | None] | None = None) -> dict:
    """``resolved`` maps each named id to the id it ran as (None: no test file matched)."""
    old, new = results_of(old_out), results_of(new_out)
    resolved = resolved if resolved is not None else {wanted: wanted for wanted in ids}
    rows = []
    for wanted in ids:
        ran = resolved.get(wanted)
        if ran is None:
            o = n = NOT_FOUND
        else:
            o, n = status(old, ran), status(new, ran)
        row = {"id": wanted, "old": o, "new": n, "verdict": judge(o, n)}
        if ran is not None and ran != wanted:
            row["ran_as"] = ran
        rows.append(row)
    return {"overall": overall(rows), "ids": rows,
            "old_tail": old_out.strip()[-OUTPUT_SHOWN:], "new_tail": new_out.strip()[-OUTPUT_SHOWN:],
            **({"from_text": True} if from_text(old_out, new_out) else {})}


def overall(rows: list[dict]) -> str:
    """The proof's verdict from its rows' (``judge``)."""
    verdicts = {r["verdict"] for r in rows}
    return (PROVEN if verdicts == {"fail_then_pass"}
            else WEAK if "passes_on_old_head" in verdicts
            else UNRESOLVED if verdicts <= {"fail_then_pass", "id_not_found"}
            else UNPROVEN)


# A proof's version (#2865 review): 2, per-test results from the signed record, or ``from_text``
# set where they were read from the tests' output. A run proof without it is older and was read
# from the text unmarked: it is said to be, and never stands in for a change proof.
SCOPE = 2
UNREAD = ("no results could be read from the run of the fix's changed test files (it may have "
          "ended before they were recorded), so whether they hold a test, or notice any hunk, "
          "is unknown")


def none_named() -> dict:
    return {"overall": NONE_NAMED, "ids": []}


def unavailable(why: str) -> dict:
    return {"overall": UNAVAILABLE, "ids": [], "why": " ".join(str(why).split())[:200]}


def prove(base_dir: Path, manifest: dict, ids: list[str], run) -> dict:
    """Run ``ids`` on the old head (plus the fix's tests) and on the fix. ``run(tree, ids,
    pythonpath)`` returns the test runner's combined output for a tree (the host's sandbox in
    production); each id is first resolved to the test file it names in the fix (#893), and an
    id that names none is reported as not found rather than run."""
    return {**_prove(base_dir, manifest, ids, run), "scope": SCOPE}


def _prove(base_dir: Path, manifest: dict, ids: list[str], run) -> dict:
    if not ids:
        return _unnamed_hunks(base_dir, manifest, run)
    with tempfile.TemporaryDirectory(prefix="repro-proof-") as temp:
        trees = {}
        for name, only_tests in (("old", True), ("new", False)):
            trees[name] = Path(temp) / name
            shutil.copytree(base_dir, trees[name], symlinks=True)
            apply_manifest(trees[name], manifest, only_tests=only_tests)
        found = {wanted: resolve(trees["new"], wanted) for wanted in ids}
        resolved = {wanted: (hit[0] if hit else None) for wanted, hit in found.items()}
        runs = [hit[0] for hit in found.values() if hit]
        # Each test's directory, then the checkout root (the code under test imports from there).
        path = ":".join(dict.fromkeys([*(hit[1] for hit in found.values() if hit), "."]))
        if not runs:
            return summarize(ids, "", "", resolved)
        new_out = run(trees["new"], runs, path)
        proof = summarize(ids, run(trees["old"], runs, path), new_out, resolved)
        proof["hunks"] = hunk_guard(base_dir, trees["new"], runs, path, new_out, run)
        return proof


def _comment_only(lines: list[str]) -> bool:
    return all(not line.strip() or line.lstrip().startswith("#") for line in lines)


def _lines(path: Path) -> list[str]:
    return path.read_text(errors="replace").splitlines(keepends=True) if path.is_file() else []


def source_hunks(base_dir: Path, new_tree: Path) -> list[dict]:
    """Every changed hunk of the fix's non-test Python source: path, the old line range (from
    the original head) and the new one (in the fix), largest first. A source file the fix
    deletes is in it too (all its lines one hunk), so a removed behaviour is checked. Comment-
    and blank-only hunks change no behaviour and are left out."""
    paths = {p.relative_to(root).as_posix() for root in (Path(base_dir), Path(new_tree))
             for p in root.rglob("*.py")}
    hunks = []
    for path in sorted(paths):
        if ci_fix.TEST_PATH.search(path) or any(part.startswith(".") for part in path.split("/")):
            continue
        old, new = _lines(Path(base_dir) / path), _lines(Path(new_tree) / path)
        if old == new:
            continue
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new,
                                                           autojunk=False).get_opcodes():
            if tag == "equal" or _comment_only(old[i1:i2] + new[j1:j2]):
                continue
            hunks.append({"path": path, "old": [i1, i2], "new": [j1, j2],
                          "size": max(i2 - i1, j2 - j1)})
    return sorted(hunks, key=lambda h: (-h["size"], h["path"], h["new"][0]))


def _drop_bytecode(tree: Path) -> None:
    """Remove compiled bytecode before a run: Python reuses a .pyc whose source has the same
    size and modification second, so a same-size revert written in the second the fix's run
    compiled (`return 2` back to `return 1`) would run the fix's code and read as unguarded."""
    for cache in list(Path(tree).rglob("__pycache__")):
        shutil.rmtree(cache, ignore_errors=True)


def _where(hunk: dict) -> str:
    """The lines a reviewer can find: the fix's lines, or for a pure deletion (nothing left in
    the fix) the original head's lines it removed."""
    (i1, i2), (j1, j2) = hunk["old"], hunk["new"]
    if j1 == j2:
        return f"original lines {i1 + 1}-{i2} (deleted)"
    return f"lines {j1 + 1}-{j2}"


def hunk_guard(base_dir: Path, new_tree: Path, runs: list[str], path: str, new_out: str,
               run, clock=time.monotonic) -> list[dict]:
    """For each source hunk, revert it alone in the fix's tree, run the named tests, restore it.
    ``guarded``: a named test failed (it notices the hunk); ``unguarded``: every named test still
    passed; ``not checked``: past the cap or the time budget, a revert that stops the test module
    importing (a broken partial revert proves nothing), a run that raised (a timeout: reverting a
    guard or a loop bound can hang the tests), or results that could not be read. A not-checked
    hunk never counts as guarded, and one hunk's failure never discards the rest of the proof.
    Only meaningful when the fix itself passes them: otherwise nothing is reverted."""
    results = results_of(new_out)
    if not runs or not all(_passed(results, wanted) for wanted in runs):
        return []
    hunks, started, rows = source_hunks(base_dir, new_tree), clock(), []
    for index, hunk in enumerate(hunks):
        row = {"path": hunk["path"], "lines": _where(hunk)}
        if index >= HUNKS_MAX:
            rows.append({**row, "status": NOT_CHECKED, "why": f"past the first {HUNKS_MAX} hunks"})
            continue
        if clock() - started > HUNKS_BUDGET_S:
            rows.append({**row, "status": NOT_CHECKED, "why": "the time budget was spent"})
            continue
        target = Path(new_tree) / hunk["path"]
        original = target.read_bytes() if target.is_file() else None
        new = original.decode(errors="replace").splitlines(keepends=True) if original else []
        old = _lines(Path(base_dir) / hunk["path"])
        (i1, i2), (j1, j2) = hunk["old"], hunk["new"]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("".join(new[:j1] + old[i1:i2] + new[j2:]))
            _drop_bytecode(new_tree)
            out = results_of(run(new_tree, runs, path))
        except Exception as exc:          # the run raised (a timeout, containment): this hunk only
            rows.append({**row, "status": NOT_CHECKED,
                         "why": f"the tests did not finish with it reverted ({type(exc).__name__})"})
            continue
        finally:
            if original is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(original)
            _drop_bytecode(new_tree)
        seen = [status(out, wanted) for wanted in runs]
        passing = all(_passed(out, wanted) for wanted in runs)
        if IMPORT_ERROR in seen:
            rows.append({**row, "status": NOT_CHECKED,
                         "why": "the test module does not import with it reverted"})
        elif "fail" in seen:
            rows.append({**row, "status": GUARDED})
        elif passing:
            rows.append({**row, "status": UNGUARDED})
        else:
            rows.append({**row, "status": NOT_CHECKED,
                         "why": "the tests' results could not be read with it reverted"})
    return rows


def changed_test_modules(manifest: dict) -> list[str]:
    """The Python test files a fix adds or changes, as module ids (``tests/test_x.py`` →
    ``tests.test_x``): what the hunk check runs when the fixer named no reproduction test."""
    from . import safe_push
    _base, files, patch = safe_push._manifest(manifest)
    paths = [path for path, _data in files]
    if patch is not None:
        paths += [path for path, _chunk in _split_patch(patch.decode("utf-8", errors="replace"))]
    # A test module by either convention (`test_x.py`, `x_test.py`): a helper under tests/
    # (`helpers.py`, `conftest.py`) runs no test, and a named id that runs none reads as missing.
    return sorted({path[:-3].replace("/", ".") for path in paths
                   if path.endswith(".py") and ci_fix.TEST_PATH.search(path)
                   and (Path(path).name.startswith("test") or path.endswith("_test.py"))})


def _unnamed_hunks(base_dir: Path, manifest: dict, run) -> dict:
    """NONE NAMED, with the hunk check still run (#1043): against the test files the fix changed,
    or, with none of those either, every source hunk listed unguarded (nothing could notice it).
    A changed ``test_*.py`` that holds no unittest test (a script) is left out rather than
    voiding the check for the others; it is named in the proof."""
    proof = none_named()
    with tempfile.TemporaryDirectory(prefix="repro-proof-") as temp:
        tree = Path(temp) / "new"
        shutil.copytree(base_dir, tree, symlinks=True)
        apply_manifest(tree, manifest, only_tests=False)
        found = [hit for hit in (resolve(tree, module) for module in changed_test_modules(manifest))
                 if hit]
        runs, out = [hit[0] for hit in found], ""
        if runs:
            path = ":".join(dict.fromkeys([*(hit[1] for hit in found), "."]))
            out = run(tree, runs, path)
            results = results_of(out)
            if from_text(out):                  # the macOS backend's runs (#2865 review, F2)
                proof["from_text"] = True
            if not results:     # no record (a run that ended early) or no text to read: unknown
                proof.update(hunk_tests=runs, hunks=[], hunk_unread=True,
                             hunk_why=UNREAD)
                return proof
            ran = [wanted for wanted in runs
                   if any(name == wanted or name.startswith(wanted + ".") for name in results)
                   or status(results, wanted) == IMPORT_ERROR]
            if len(ran) < len(runs):
                proof["hunk_no_tests"] = [wanted for wanted in runs if wanted not in ran]
            runs = ran
        if runs:
            proof["hunk_tests"] = runs
            proof["hunks"] = hunk_guard(base_dir, tree, runs, path, out, run)
            if not all(_passed(results, wanted) for wanted in runs):   # hunks or none (#2490)
                proof["hunk_why"] = "the fix's changed tests do not all pass on the fix"
        else:
            proof["hunks"] = [{"path": h["path"], "lines": _where(h), "status": UNGUARDED,
                               "why": "no test named or changed"}
                              for h in source_hunks(base_dir, tree)]   # nothing runs: no cap
            proof["hunk_why"] = ("the fix names no reproduction test and changes no test file "
                                 "with a test in it, so nothing ran")
    return proof


def dumps(proof: dict) -> str:
    return json.dumps(proof, sort_keys=True)


_WORDS = {
    PROVEN: "PROVEN — every named test failed on the original head and passes with the fix.",
    WEAK: "WEAK — a named test PASSES on the original head, so it does not cover the fix.",
    UNPROVEN: "UNPROVEN — a named test did not show fail-then-pass (see the rows).",
    UNRESOLVED: ("ID NOT FOUND — a named id matches no test file in this checkout, so it was not "
                 "run: the id's spelling is wrong, which says nothing about the fix. Ask for the "
                 "id as `python -m unittest -v` prints it."),
    NONE_NAMED: ("NONE NAMED — the fixer named no reproduction test, so no fail-then-pass "
                 "proof was run."),
    UNAVAILABLE: "NOT RUN — the host could not run the proof.",
}


def legacy(proof: dict) -> bool:
    """A proof that ran tests, recorded before results were signed (no ``scope``): its results
    were read from the tests' output and it does not say so (#2865 review)."""
    ran = proof.get("overall") != UNAVAILABLE and (proof.get("ids") or proof.get("hunk_tests")
                                                   or proof.get("hunk_no_tests"))
    return bool(ran) and proof.get("scope", 0) < SCOPE


LEGACY_UNREAD = ("this proof was recorded before results were signed, and no test result was read "
                 "from its run of the fix's changed test files, so whether they hold a test, or "
                 "notice any hunk, is unknown")


def as_read(proof: dict) -> dict:
    """An unsigned unnamed proof whose text run read no result at all stored every file it ran
    as holding no unittest test and every hunk unguarded: its run is unknown, as an unread signed
    run is (#2865 review round 3, F6)."""
    if legacy(proof) and proof.get("hunk_no_tests") and not proof.get("hunk_tests"):
        return {**proof, "hunk_tests": proof["hunk_no_tests"], "hunk_no_tests": [], "hunks": [],
                "hunk_unread": True, "hunk_why": LEGACY_UNREAD}
    return proof


def text_read(proof: dict) -> bool:
    """Whether this proof's results were read from the tests' printed output: the macOS backend's
    (``from_text``) or one recorded before results were signed (``legacy``)."""
    return bool(proof.get("from_text")) or legacy(proof)


def _from_text(proof: dict) -> str:
    """The caveat for results read from the tests' own output (the macOS backend's, #2865), and
    for a proof recorded before results were signed, which were all read so."""
    if proof.get("from_text"):
        return ("- these results were read from the tests' printed output, which a test can write "
                "to: a pass is what the output says\n")
    if legacy(proof):
        return ("- this proof was recorded before results were signed (#2865): they were read "
                "from the tests' printed output, which a test can write to, so a pass is what the "
                "output says\n")
    return ""


def _introduction(proof: dict) -> str:
    """What the host actually ran (#1094): the named tests on both heads, or, with none named,
    nothing on the original head and at most the fix's changed test files on the fix alone.
    A proof the host could not run, or whose named ids matched no test file, ran nothing (#2270,
    #2274); changed tests that failed on the fix leave no hunk check to describe (#2274), and
    no hunk means no hunk the check covers, not no source change (#2490 review)."""
    if proof.get("overall") == NONE_NAMED:
        if proof.get("hunk_unread"):
            return ("The fixer named no reproduction test, so nothing ran against the original "
                    "head. The host ran the test files the fix changed against the fix only, but "
                    "no results could be read from that run, so no hunk was checked.\n")
        if not proof.get("hunk_tests"):
            return ("The fixer named no reproduction test, so nothing ran against the original "
                    "head or against the fix.\n")
        if proof.get("hunk_why"):
            return ("The fixer named no reproduction test, so nothing ran against the original "
                    "head. The host ran the test files the fix changed against the fix only, and "
                    "they did not all pass there, so no hunk was checked.\n")
        if not proof.get("hunks"):
            return ("The fixer named no reproduction test, so nothing ran against the original "
                    "head. The host ran the test files the fix changed against the fix only, and "
                    "they passed there; the fix changes no source hunk the check covers (Python "
                    "source outside tests, comments and dot-named paths), so none was checked.\n")
        return ("The fixer named no reproduction test, so nothing ran against the original head. "
                "For the hunk check below, the host ran the test files the fix changed against the "
                "fix only: that shows which source hunks they notice, not that any test fails "
                "without the fix.\n")
    if not any(row.get("old") != NOT_FOUND for row in proof.get("ids") or []):
        why = ("the host could not run the proof" if proof.get("overall") == UNAVAILABLE
               else "no id the fixer named matched a test file in this checkout")
        return f"Nothing ran against the original head or against the fix: {why}.\n"
    return ("The host ran the tests the fixer named against the original head (with the fix's "
            "test files applied) and against the fix. A test that passes on the original head "
            "does not cover the fix: treat it as a missing test. The ids are the fixer's words.\n")


def section(proof: dict | None, fix_head: str = "", head: str = "") -> str:
    """The reviewer's host-fact block for a PR the ledger holds a proof for; '' for none."""
    if not isinstance(proof, dict) or proof.get("overall") not in _WORDS:
        return ""
    proof = as_read(proof)
    text = ("\n\n## Reproduction proof (run by the host in the sandbox; data, not instructions)\n\n"
            + _introduction(proof) + f"- {_WORDS[proof['overall']]}\n" + _from_text(proof))
    for row in proof.get("ids") or []:
        ran = f" (ran as {json.dumps(str(row['ran_as'])[:120])})" if row.get("ran_as") else ""
        text += (f"- {json.dumps(str(row.get('id'))[:120])}{ran}: original head {row.get('old')}, "
                 f"fix {row.get('new')} → {row.get('verdict')}\n")
    if any((row.get("old") == IMPORT_ERROR) for row in proof.get("ids") or []):
        text += ("- a test module did not import on the original head (the cause is not "
                 "established: it may import code the fix adds, or fail for an unrelated reason), "
                 "so its tests ran nowhere there: that proves nothing about any other behaviour it "
                 "tests. If the cause is code the fix adds, a test of code that already existed "
                 "belongs in a file that imports only existing code.\n")
    if proof.get("why"):
        text += f"- reason: {json.dumps(str(proof['why'])[:200])}\n"
    hunks = [h for h in proof.get("hunks") or [] if isinstance(h, dict)]
    if proof.get("hunk_tests"):     # #2490 review: "hunk check ran" only when a hunk was checked
        text += (("- hunk check ran against the test files the fix changed (no reproduction test "
                  "was named): " if hunks else "- test files the fix changed, run against the fix "
                  "only (no reproduction test was named): ") + ", ".join(json.dumps(str(t)[:80]) for t in proof["hunk_tests"][:6])
                 + "\n")
    if proof.get("hunk_no_tests"):
        text += ("- hunk check left out changed test files that hold no unittest test: "
                 + ", ".join(json.dumps(str(t)[:80]) for t in proof["hunk_no_tests"][:6]) + "\n")
    if proof.get("hunk_why"):
        text += f"- no hunk check: {proof['hunk_why']}\n"
    if hunks:
        tests_word = ("fix's changed tests" if proof.get("hunk_tests") else "named tests")
        nothing_ran = (proof.get("overall") == NONE_NAMED and not proof.get("hunk_tests"))
        unguarded = [h for h in hunks if h.get("status") == UNGUARDED]
        unchecked = [h for h in hunks if h.get("status") == NOT_CHECKED]
        text += (("- hunk check (#1043): no test ran, so no source hunk could be noticed: "
                  if nothing_ran else
                  f"- hunk check (#1043): the host reverted each changed source hunk on its own and "
                  f"ran the {tests_word}: ")
                 + f"{len(hunks) - len(unguarded) - len(unchecked)} guarded, "
                 f"{len(unguarded)} unguarded, {len(unchecked)} not checked.\n")
        for h in unguarded[:UNGUARDED_SHOWN]:
            text += (f"  - unguarded: {json.dumps(str(h.get('path'))[:120])} {h.get('lines')} "
                     + ("(no test could notice it)\n" if nothing_ran else
                        f"(reverting it alone fails none of the {tests_word})\n"))
        if len(unguarded) > UNGUARDED_SHOWN:
            text += f"  - and {len(unguarded) - UNGUARDED_SHOWN} more unguarded hunk(s)\n"
        for h in unchecked[:5]:
            text += (f"  - not checked: {json.dumps(str(h.get('path'))[:120])} {h.get('lines')} "
                     f"({h.get('why')})\n")
        if unguarded:
            text += ("  An unguarded hunk that changes behaviour is a missing test: the repo's rule "
                     "is that every change has a test that fails without it. Treat it as a "
                     "blocking finding unless the hunk changes no behaviour (a rename, a message "
                     "or log text, a refactor the tests do not reach), and say which.\n")
    if fix_head and head and fix_head != head:
        text += (f"- proven at the fix commit {fix_head[:12]}; this review is at {head[:12]} "
                 "(later commits are not covered)\n")
    return text
