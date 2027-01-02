"""The tests that depend on a change, for a fixer turn that cannot run the whole suite (#362).

A fix turn has a fixed budget and this suite takes minutes, so the fixer used to run only the
tests it touched, and CI went red on tests elsewhere that depended on what it changed (#336,
#337, #343, #356, #358). Given the changed paths, this picks:

* the changed test files themselves;
* every ``tests/test_*.py`` that imports a changed ``diaktoros`` module, directly or through
  another ``diaktoros`` module that imports it (direct importers first), and every test that
  loads a gate script (``scripts/*.py``) importing one of those modules (#1662);
* the tests that load a changed gate script, ``tools/`` module (#1973) or test helper;
* always ``test_home_guard``, and the harness (``run_tests.py``) for any code, script or docs
  change: both are suite-wide. The harness runs right after the direct dependents.

The selection lives here, outside ``tests/``, so the host's base-failure proof (``change_proof``,
which copies the head's test paths onto the base) tests the base's selector, not the head's
(#1973); ``tests/affected.py`` is the command's entry point.
``python3 tests/affected.py PATH…`` lists them; ``--run`` runs them one module at a time and
stops starting new ones past ``--budget`` seconds (default 360), naming what it skipped — CI runs
everything. The loop's fixer prompt passes the changed paths as ``$CHANGED``:
``python3 tests/affected.py --run $CHANGED``.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
PACKAGE = ROOT / "diaktoros"
SCRIPTS = ROOT / "scripts"
ALWAYS = ("test_home_guard",)
HARNESS = "run_tests"
DOC_TESTS = ("test_commands_doc",)


def _module_imports(path: Path, in_package: bool = False) -> set[str]:
    """The ``diaktoros`` modules a ``diaktoros`` module imports (``from . import x`` too).

    ``in_package``: the file is inside a ``diaktoros/<pkg>/`` package (#676), where ``from ..
    import x`` names the sibling module ``x`` and ``from . import y`` stays inside the package."""
    found: set[str] = set()
    top = 2 if in_package else 1
    try:
        tree = ast.parse(path.read_text())
    except (OSError, SyntaxError, ValueError):
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level == top and not base:
                found.update(alias.name for alias in node.names)
            elif node.level == top:
                found.add(base.split(".")[0])
            elif base == "diaktoros":
                found.update(alias.name for alias in node.names)
            elif base.startswith("diaktoros."):
                found.add(base.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("diaktoros."):
                    found.add(alias.name.split(".")[1])
    return found


def _test_mentions(path: Path) -> set[str]:
    """The ``diaktoros`` modules a test file uses: imports and ``"diaktoros.x…"`` patch
    targets alike."""
    return _test_mentions_text(path.read_text(errors="replace"))


def _test_mentions_text(text: str) -> set[str]:
    # Patch strings such as "diaktoros.gh.issue_comments_read" do not require an import.
    found = set(re.findall(r"['\"]diaktoros\.(\w+)", text))
    # Parenthesized names run to the closing parenthesis, over lines; others to the line's end.
    # A comment after a name (the E402 ``noqa`` marker every import after a ``sys.path`` insert
    # carries) is not part of it (#1662).
    # A comment inside the parentheses may hold one of its own (``# (legacy)``, #2882).
    for match in re.finditer(r"^\s*from diaktoros import (?:\(((?:[^)#]|#[^\n]*)*)\)|([^\n]*))",
                             text, re.M):
        names = re.sub(r"#[^\n]*", "", match.group(1) or match.group(2) or "")
        found.update(name.strip().split(" as ")[0] for name in names.split(",") if name.strip())
    # A package's submodule (``from diaktoros.config import settings_form``) uses the package.
    found.update(re.findall(r"^\s*(?:from|import) diaktoros\.(\w+)", text, re.M))
    return found


def _path_import(module: str) -> str:
    """A module imported directly from a directory on sys.path, possibly with an alias."""
    return rf"^\s*(?:from|import)\s+{re.escape(module)}\b"


def _loads_script(text: str, script: str) -> bool:
    """Whether a test runs or imports a gate script or ``tools/`` module: by file name
    (``"watchdog.py"``) or as a module (``from scripts import watchdog``, ``scripts.watchdog``) —
    #378's lock broke tests that import it the second way — or from its own directory on the path
    (``from js_strip import ...``, #1973)."""
    module = script.removesuffix(".py")
    stem = re.escape(module)
    return bool(re.search(rf"\b{stem}\.py\b|\bscripts\.{stem}\b"
                          rf"|^\s*from scripts import [^\n]*\b{stem}\b"
                          rf"|{_path_import(module)}", text, re.M))


def _about(layer: set[str]):
    """Whether a test that loads a gate script is about a module of ``layer`` (#1662): its name
    shares a word with the module's (``test_stacked_reconciliation``), or it uses a public name
    of the module qualified by it (``conflict_scan.run``; a bare ``run`` is in every sweep test,
    Tuck on #2879). A module that can't be parsed names none, as in ``_module_imports``."""
    words = {w.rstrip("s") for m in layer for w in m.split("_") if len(w) > 3 and w != "watch"}
    uses = []
    for module in sorted(layer):
        try:
            body = ast.parse((PACKAGE / f"{module}.py").read_text()).body
        except (OSError, SyntaxError, ValueError):
            continue
        names = sorted(node.name for node in body if isinstance(node, (ast.FunctionDef,
                       ast.ClassDef)) and not node.name.startswith("_"))
        if names:
            uses.append(rf"\b{re.escape(module)}\.(?:{'|'.join(names)})\b")
    named = re.compile("|".join(uses)) if uses else None
    return lambda test, text: (bool(words & {w.rstrip("s") for w in test.split("_")[1:]})
                               or bool(named and named.search(text)))


def dependents(changed_modules: set[str]) -> list[set[str]]:
    """Layers of ``diaktoros`` modules: the changed ones, then each wave that imports them."""
    graph = {path.stem: _module_imports(path) for path in PACKAGE.glob("*.py")}
    for init in PACKAGE.glob("*/__init__.py"):          # a package is one module: all its files
        name = init.parent.name
        graph[name] = set().union(*(_module_imports(path, in_package=True)
                                    for path in init.parent.rglob("*.py"))) - {name}
    seen = set(changed_modules)
    layers = [set(changed_modules)]
    while True:
        wave = {name for name, imports in graph.items() if name not in seen and imports & layers[-1]}
        if not wave:
            return layers
        seen |= wave
        layers.append(wave)


def select(changed: list[str]) -> list[str]:
    """The test modules to run, in order: most direct first, the harness last."""
    tests = sorted(path.stem for path in TESTS.glob("test_*.py"))
    mentions = {name: _test_mentions(TESTS / f"{name}.py") for name in tests}
    texts = {name: (TESTS / f"{name}.py").read_text(errors="replace") for name in tests}
    order: list[str] = []

    def add(names):
        for name in names:
            if name not in order:
                order.append(name)

    modules, scripts, helpers, harness, docs = set(), set(), set(), False, False
    for raw in changed:
        path = Path(raw.strip().lstrip("./"))
        if not raw.strip():
            continue
        parts = path.parts
        if parts[:1] == ("diaktoros",) and path.suffix == ".py":
            modules.add(parts[1] if len(parts) > 2 else path.stem)    # a package file: the package
        elif parts[:1] in (("scripts",), ("tools",)) and path.suffix == ".py":
            scripts.add(path.name)
        elif parts[:1] == ("tests",) and path.name.startswith("test_") and path.suffix == ".py":
            if path.stem in mentions:
                add([path.stem])
        elif parts[:1] == ("tests",) and (path.name.startswith("_") or "harness" in parts
                                          or path.stem == HARNESS):
            if path.name.startswith("_") and path.suffix == ".py":
                helpers.add(path.stem)
            harness = True
        elif len(parts) == 2 and parts[0] == "tests" and path.suffix == ".py":
            helpers.add(path.stem)
        elif path.suffix == ".md" or path.name in ("plugin.yaml", "README.md"):
            docs = True
    add(ALWAYS)
    layers = dependents(modules) if modules else []
    # A gate script that imports a module in a layer belongs to it (#1662): code moved out of
    # ``scripts/watchdog.py`` into ``diaktoros/`` keeps the tests that load the script.
    importers = {path.name: _module_imports(path) for path in SCRIPTS.glob("*.py")}

    def layer_tests(layer: set[str]) -> tuple[list[str], list[str]]:
        """A layer's tests: those that import a module of it, then those that load a script that
        does and are about it, then the rest that load such a script (every sweep test loads the
        watchdog)."""
        loaders = [script for script, imports in importers.items() if imports & layer]
        loading = [name for name in tests if not mentions[name] & layer
                   and any(_loads_script(texts[name], script) for script in loaders)]
        about = _about(layer)
        near = [name for name in loading if about(name, texts[name])]
        return ([name for name in tests if mentions[name] & layer] + near,
                [name for name in loading if name not in near])
    first, wide = layer_tests(layers[0]) if layers else ([], [])
    add(first)
    add(name for name in tests if any(_loads_script(texts[name], script) for script in scripts))
    imports = [re.compile(_path_import(helper), re.M) for helper in helpers]
    consumers = [name for name in tests if any(pattern.search(texts[name]) for pattern in imports)]
    add(consumers)
    if docs:
        add(DOC_TESTS)
    # The harness is suite-wide (the gates, the CLI, the docs' commands): right after the direct
    # dependents, before the wide transitive layers a budget may cut.
    if harness or modules or scripts or consumers or docs:
        add([HARNESS])
    add(wide)
    for layer in layers[1:]:
        add(sum(layer_tests(layer), []))
    return order


def run(order: list[str], budget: float, clock=time.monotonic) -> int:
    start, failed, skipped = clock(), [], []
    for name in order:
        if clock() - start > budget:
            skipped.append(name)
            continue
        # Run as CI does: from the repository root, by discovery. Some tests start
        # `python -m diaktoros...` in a subprocess, which only resolves from the root.
        if name == HARNESS:
            command = [sys.executable, str(TESTS / "run_tests.py")]
        else:
            command = [sys.executable, "-m", "unittest", "discover", "-q", "-s", "tests",
                       "-p", f"{name}.py"]
        print(f"== {name}", flush=True)
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
        # unittest exits 5 when a module holds no tests (a helper named test_*): not a failure.
        if done.returncode and done.returncode != 5:
            failed.append(name)
            print((done.stdout + done.stderr)[-3000:], flush=True)
    print(f"\nran {len(order) - len(skipped)} of {len(order)}: "
          + (f"FAILED {', '.join(failed)}" if failed else "all passed"))
    if skipped:
        shown = ", ".join(skipped[:15]) + (f" and {len(skipped) - 15} more" if len(skipped) > 15 else "")
        print(f"not run (past the {int(budget)} s budget; CI runs them): {shown}")
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="*", help="changed paths, relative to the repository root")
    parser.add_argument("--run", action="store_true", help="run them instead of listing them")
    parser.add_argument("--budget", type=float, default=360,
                        help="seconds after which no new module starts (default 360)")
    args = parser.parse_args(argv)
    paths = [part for raw in args.paths for part in raw.split()]
    order = select(paths)
    if not args.run:
        print("\n".join(order))
        return 0
    return run(order, args.budget)


if __name__ == "__main__":
    sys.exit(main())
