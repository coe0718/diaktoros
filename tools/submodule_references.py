"""References to a run_supervisor submodule's name that does not resolve (#2875 review F1, #2877).

When code moves between submodules, its references move with it (one binding, #676), so a
reference left naming the home the code left fails the scan, run or not. A reference is a
``<sub>.X`` or ``run_supervisor.<sub>.X`` read, a ``patch.object(<sub>, "X")`` (unless its
``create`` is a literal true) or a ``"diaktoros.run_supervisor.<sub>.X"`` string, where ``<sub>``
reaches a submodule through a name the source binds by ``from … import`` or ``import … [as …]``.
A name is looked up as Python looks it up: in the innermost function scope that imports it, else
the module's, so an unrelated import in another function never hides one (#2917 review F2). An
import under ``global`` (or ``nonlocal``) binds the module's (or the enclosing function's) name,
and is looked up there (#2917 review F4). A name one scope binds to more than one submodule is
checked against each, since any of them may be the one it holds at run time (#2917 review F3).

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


_GLOBAL = object()     # a table's mark for a name its scope declares ``global``


def _declared(scope: ast.AST) -> set[str]:
    """The names a function scope declares ``global`` or ``nonlocal``."""
    return {name for node in scope_nodes(scope) if isinstance(node, (ast.Global, ast.Nonlocal))
            for name in node.names}


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _local(scope: ast.AST, name: str) -> bool:
    """Whether a function scope binds ``name`` itself: a parameter, an assignment or deletion
    target, an import, a nested def or class, an ``except … as`` name or a ``match`` capture,
    and not declared global or nonlocal there. A
    comprehension's own target binds only the comprehension (#2917 review); an ``:=`` inside one
    binds the function."""
    if name in _declared(scope):
        return False
    own = {id(n) for node in scope_nodes(scope) if isinstance(node, _COMPREHENSIONS)
           for g in node.generators for n in ast.walk(g.target)}
    args = scope.args
    if name in {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs,
                                *(x for x in (args.vararg, args.kwarg) if x))}:
        return True
    for node in scope_nodes(scope):
        if node is scope or id(node) in own:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) or (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))):
            if getattr(node, "id", getattr(node, "name", None)) == name:
                return True
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                (a.asname or a.name.split(".")[0]) == name for a in node.names):
            return True
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and (
                node.name == name):
            return True             # `except … as t`, `case … as t`, `case [*t]`: a bare str
        elif isinstance(node, ast.MatchMapping) and node.rest == name:
            return True             # `case {**t}`
    return False


def _tables(tree: ast.Module, inside: bool) -> dict[int, dict]:
    """Each scope's binding table (``_bindings``), by ``id(scope)``. A name a function declares
    ``global`` is bound in the module's table by its imports there, and marked ``_GLOBAL`` in its
    own (#2917 F4); one it declares ``nonlocal`` is bound in the table of the nearest enclosing
    function that binds it itself, past any between that do not (#2917 F5)."""
    tables: dict[int, dict] = {}

    def visit(scope: ast.AST, functions: list) -> None:
        table = _bindings(scope, inside) if not isinstance(scope, ast.Lambda) else {}
        tables[id(scope)] = table
        for node in scope_nodes(scope):
            if isinstance(node, (ast.Global, ast.Nonlocal)) and scope is not tree:
                for name in node.names:
                    home = tables[id(tree)] if isinstance(node, ast.Global) else next(
                        (tables[id(f)] for f in reversed(functions) if _local(f, name)), None)
                    paths = table.pop(name, set())
                    if home is not None:
                        got = home.setdefault(name, set())
                        if got is not _GLOBAL:
                            got.update(paths)
                    if isinstance(node, ast.Global):
                        table[name] = _GLOBAL
        inner = [*functions, scope] if isinstance(scope, _FUNCTIONS) else functions
        for node in scope_nodes(scope):
            if node is not scope and isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
                visit(node, inner)
    visit(tree, [])
    return tables


def _submodules(node: ast.AST, chain: list) -> set[str]:
    """Every submodule ``node`` (a name or a dotted read) may stand for, through the innermost
    scope in ``chain`` that binds its first name (the module's, for a ``global``)."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.insert(0, node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return set()
    paths = next((bound[node.id] for bound in reversed(chain) if node.id in bound), set())
    if paths is _GLOBAL:
        paths = chain[0].get(node.id, set())
    subs = set()
    for bound in paths:
        path = [*bound.split("."), *parts]
        if path[:1] == ["diaktoros"]:
            path = path[1:]
        if len(path) == 2 and path[0] == "run_supervisor" and path[1] in ALL_SUBMODULES:
            subs.add(path[1])
    return subs


def _creates(call: ast.Call) -> bool:
    """``patch.object``'s ``create`` (keyword, or the fifth argument) is a literal true: only
    then may the attribute be missing (#2877)."""
    value = next((k.value for k in call.keywords if k.arg == "create"),
                 call.args[4] if len(call.args) > 4 else None)
    return isinstance(value, ast.Constant) and bool(value.value)


def _annotations(function: ast.AST) -> list:
    """A function's parameter and return annotations, and a function's or class's type
    parameters' bounds and defaults (3.12+): read from the scope around it, which
    ``scope_nodes`` does not walk them in (#2917 review F6)."""
    params = [part for p in getattr(function, "type_params", None) or ()
              for part in (getattr(p, "bound", None), getattr(p, "default_value", None)) if part]
    if isinstance(function, ast.Lambda) or not isinstance(function, _FUNCTIONS):
        return params
    args = function.args
    return params + [a.annotation for a in (*args.posonlyargs, *args.args, *args.kwonlyargs,
                                            *(x for x in (args.vararg, args.kwarg) if x))
                     if a.annotation is not None] + (
        [function.returns] if function.returns else [])


def _scan(scope: ast.AST, chain: list, tables: dict, resolves, found: list,
          seen: set | None = None) -> None:
    """Check the nodes of one scope, then each scope nested in it. A class body's names are not
    seen from the functions and classes inside it, so their chain leaves it out. ``seen`` gathers
    the id of each node checked, for the test that every node of the source is."""
    chain = [*chain, tables[id(scope)]]
    outer = chain if not isinstance(scope, ast.ClassDef) else chain[:-1]
    for node in scope_nodes(scope):
        nested = node is not scope and isinstance(node, (*_FUNCTIONS, ast.ClassDef))
        for part in (_annotations(node) if nested else ()):
            for inner in ast.walk(part):
                _check(inner, chain, resolves, found, seen)
        if nested:
            _scan(node, outer, tables, resolves, found, seen)
        else:
            _check(node, chain, resolves, found, seen)
        if isinstance(scope, ast.Module) and isinstance(node, ast.comprehension):
            # scope_nodes leaves a module comprehension's target out (it binds nothing in the
            # module), but a read inside it, `for t.x.y in …`, is still a read (#2917 review F7).
            for inner in ast.walk(node.target):
                _check(inner, chain, resolves, found, seen)


def _check(node: ast.AST, chain: list, resolves, found: list, seen: set | None) -> None:
    """Record ``node`` in ``found`` if it is a reference that does not resolve."""
    if seen is not None:
        seen.add(id(node))
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        for sub in sorted(_submodules(node.value, chain)):
            if not resolves(sub, node.attr):
                found.append((node.lineno, f"{sub}.{node.attr}"))
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "object" and len(node.args) >= 2
          and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
          and not _creates(node)):
        for sub in sorted(_submodules(node.args[0], chain)):
            if not resolves(sub, node.args[1].value):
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
    tree = ast.parse(source)
    _scan(tree, [], _tables(tree, inside), resolves, found)
    return sorted(found)


def unchecked_nodes(source: str) -> list[ast.AST]:
    """The reads, calls and strings of ``source`` the scan never checks: none, or a reference
    in them could go unseen (#2917 review F6, which found annotations missed)."""
    tree, seen = ast.parse(source), set()
    _scan(tree, [], _tables(tree, False), lambda _sub, _name: True, [], seen)
    return [node for node in ast.walk(tree) if id(node) not in seen and (
        isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
        or isinstance(node, ast.Call)
        or isinstance(node, ast.Constant) and isinstance(node.value, str))]
