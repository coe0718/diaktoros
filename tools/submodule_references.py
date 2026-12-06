"""References to a run_supervisor submodule's name that does not resolve (#2875 review F1, #2877).

When code moves between submodules, its references move with it (one binding, #676), so a
reference left naming the home the code left fails the scan, run or not. A reference is a
``<sub>.X`` or ``run_supervisor.<sub>.X`` read, a ``patch.object(<sub>, "X")`` (unless its
``create`` is a literal true) or a ``"diaktoros.run_supervisor.<sub>.X"`` string, where ``<sub>``
reaches a submodule through a name the source binds by ``from … import`` or ``import … [as …]``.
A name is looked up as Python looks it up: in the innermost function scope that imports it, else
the module's, so an unrelated import in another function never hides one (#2917 review F2).

It sits here, outside ``tests/``, with the other source scans, so the host's base-failure proof
(``change_proof``, which copies a PR's test paths onto the base) runs a PR's tests against the
base's scan and not the PR's (#1973, #2509, #2917 review F1). The regression tests stay in
``tests/test_run_supervisor_modules.py``. Standard library only.
"""
from __future__ import annotations

import ast
import importlib
import re

from submodule_shadows import ALL_SUBMODULES
from submodule_unbound_reads import scope_nodes

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_STRING = re.compile(r"\bdiaktoros\.run_supervisor\.(\w+)\.(\w+)")


def _resolves(sub: str, name: str) -> bool:
    return hasattr(importlib.import_module(f"diaktoros.run_supervisor.{sub}"), name)


def _bindings(scope: ast.AST, inside: bool) -> dict[str, set[str]]:
    """``name -> module paths`` that the imports directly in this scope bind it to, a path ""
    for anything that is not the package or one of its submodules (it shadows the name).
    ``inside``: the source is a package module, where ``from . import <sub>`` is a submodule."""
    bound: dict[str, set[str]] = {}
    for node in scope_nodes(scope):
        if isinstance(node, ast.ImportFrom):
            here = node.module is None and node.level == 1 and inside
            subs = here or (node.module or "").split(".")[-1] == "run_supervisor"
            package = node.module in ("diaktoros", None) and node.level in (0, 2 if inside else 1)
            for a in node.names:
                path = (f"run_supervisor.{a.name}" if subs and a.name in ALL_SUBMODULES else
                        "run_supervisor" if package and a.name == "run_supervisor" else "")
                bound.setdefault(a.asname or a.name, set()).add(path)
        elif isinstance(node, ast.Import):
            for a in node.names:   # `import a.b.c` binds `a`; `import a.b.c as x` binds x to a.b.c
                head = a.name.split(".")[0]
                bound.setdefault(a.asname or head, set()).add(a.name if a.asname else head)
    return bound


def _submodule(node: ast.AST, chain: list) -> str | None:
    """The submodule ``node`` (a name or a dotted read) stands for, through the innermost scope
    in ``chain`` that binds its first name; None when it is not one."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.insert(0, node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    paths = next((bound[node.id] for bound in reversed(chain) if node.id in bound), set())
    for bound in sorted(paths):
        path = [*bound.split("."), *parts]
        if path[:1] == ["diaktoros"]:
            path = path[1:]
        if len(path) == 2 and path[0] == "run_supervisor" and path[1] in ALL_SUBMODULES:
            return path[1]
    return None


def _creates(call: ast.Call) -> bool:
    """``patch.object``'s ``create`` (keyword, or the fifth argument) is a literal true: only
    then may the attribute be missing (#2877)."""
    value = next((k.value for k in call.keywords if k.arg == "create"),
                 call.args[4] if len(call.args) > 4 else None)
    return isinstance(value, ast.Constant) and bool(value.value)


def _scan(scope: ast.AST, chain: list, inside: bool, resolves, found: list) -> None:
    """Check the nodes of one scope, then each scope nested in it. A class body's names are not
    seen from the functions and classes inside it, so their chain leaves it out."""
    chain = [*chain, _bindings(scope, inside)] if not isinstance(scope, ast.Lambda) else chain
    outer = chain if not isinstance(scope, ast.ClassDef) else chain[:-1]
    for node in scope_nodes(scope):
        if node is not scope and isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            _scan(node, outer, inside, resolves, found)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            sub = _submodule(node.value, chain)
            if sub and not resolves(sub, node.attr):
                found.append((node.lineno, f"{sub}.{node.attr}"))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "object" and len(node.args) >= 2
              and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
              and not _creates(node)):
            sub = _submodule(node.args[0], chain)
            if sub and not resolves(sub, node.args[1].value):
                found.append((node.lineno, f"{sub}.{node.args[1].value}"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for sub, name in _STRING.findall(node.value):
                if sub in ALL_SUBMODULES and not resolves(sub, name):
                    found.append((node.lineno, f"{sub}.{name}"))


def unresolved_submodule_references(source: str, inside: bool = False,
                                    resolves=_resolves) -> list[tuple[int, str]]:
    """(line, reference) for each reference in ``source`` to a submodule's name that does not
    resolve (see the module docstring). ``resolves(sub, name)`` says whether a submodule binds a
    name; by default the submodule is imported and asked."""
    found: list[tuple[int, str]] = []
    _scan(ast.parse(source), [], inside, resolves, found)
    return sorted(found)
