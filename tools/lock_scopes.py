"""How the lock-caller scan (``tools/lock_callers.py``) resolves a name to what it is bound to.

Bindings are read per lexical scope, as Python resolves them (review F2 on #2985): an import in
one function binds that function's name only, so ``import os as obs`` in an unrelated function
cannot hide ``obs.lock_path(...)`` in a writer whose ``obs`` is the module-level
``from diaktoros import observer as obs``. A class body's names are seen by the class body only,
not by its methods; ``global`` and ``nonlocal`` imports bind in the scope they name.

Imports, definitions and parameters are bindings here. A parameter is bound to nothing known
(``None``): what it holds was passed in, and a module passed in (or assigned, or kept in a
default) is first a bare reference to that module, which the scan fails on unless it is listed
(``lock_callers.ESCAPES``, review F4). An assignment is not a binding, so an assigned name falls
through to an import of it (a false red, never a false green). A name a scope binds more than
once (``try: import a as x`` / ``except: import b as x``) keeps every target, and a reference
matches if any of them does.

It sits here, outside ``tests/``, with the scan (see there why). Standard library only.
"""
from __future__ import annotations

import ast

DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = DEFS + (ast.ClassDef, ast.Lambda)


def frames(tree):
    """Each node with its chain of enclosing scopes (the module, then each class, function or
    lambda around it) and its qualified scope (``Class.method``, ``outer.inner``, ``<module>``).
    Only a scope's body is inside it: its decorators, defaults, annotations and a class's bases
    are evaluated where it is defined, so they stay in the enclosing scope (review F3)."""
    stack = [(tree, (tree,), "<module>")]
    while stack:
        node, chain, scope = stack.pop()
        yield node, chain, scope
        children = list(ast.iter_child_nodes(node))
        if isinstance(node, SCOPES):
            body = node.body if isinstance(node.body, list) else [node.body]
            inner = scope if isinstance(node, ast.Lambda) else \
                f"{scope}.{node.name}".removeprefix("<module>.")
            stack.extend((child, chain + (node,), inner) for child in body)
            children = [child for child in children if not any(child is b for b in body)]
        stack.extend((child, chain, scope) for child in children)


def _own(frame):
    """The nodes of ``frame``'s own body: nested scopes are entered for their name only."""
    stack = list(ast.iter_child_nodes(frame))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _imports(node, package):
    """``(name, target)`` for each name an import binds (relative ones resolved)."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            top = alias.name.partition(".")[0]
            yield alias.asname or top, alias.name if alias.asname else top
    elif isinstance(node, ast.ImportFrom):
        parts = package.split(".")
        base = parts[:len(parts) - node.level + 1] if node.level else []
        source = ".".join(base + [node.module or ""]).strip(".")
        for alias in node.names:
            yield alias.asname or alias.name, f"{source}.{alias.name}"


def bindings(tree, module, package):
    """``{scope node: {name: {targets}}}``. A definition binds its qualified name in the module
    and a local name (``None``, no helper) in a function, as a parameter does; an import binds
    its target."""
    table = {}
    for node, chain, scope in frames(tree):
        if node is not tree and not isinstance(node, SCOPES):
            continue
        own = table.setdefault(node, {})
        if isinstance(node, DEFS + (ast.Lambda,)):
            spec = node.args
            for arg in (spec.posonlyargs + spec.args + spec.kwonlyargs
                        + [a for a in (spec.vararg, spec.kwarg) if a]):
                own.setdefault(arg.arg, set()).add(None)
        moved = {}
        for child in _own(node):
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                where = tree if isinstance(child, ast.Global) else (
                    next((f for f in reversed(chain) if isinstance(f, DEFS + (ast.Lambda,))), tree))
                moved.update(dict.fromkeys(child.names, where))
        for child in _own(node):
            pairs = list(_imports(child, package))
            if isinstance(child, SCOPES) and not isinstance(child, ast.Lambda):
                qual = f"{scope}.{child.name}".removeprefix("<module>.")
                pairs.append((child.name, f"{module}.{qual}" if node is tree else None))
            for name, target in pairs:
                where = table.setdefault(moved.get(name, node), {})
                where.setdefault(name, set()).add(target)
    return table


def resolve(table, chain, name):
    """The targets ``name`` is bound to from a node in ``chain``: the innermost scope that binds
    it, skipping a class body around a function (Python does not look there)."""
    for depth, frame in enumerate(reversed(chain)):
        if isinstance(frame, ast.ClassDef) and depth:
            continue
        if name in table.get(frame, {}):
            return table[frame][name]
    return set()


def function_of(chain):
    """The ``def`` whose body a node is in (a lambda in it counts as its body), else ``None``."""
    frame = next((f for f in reversed(chain) if not isinstance(f, ast.Lambda)), None)
    return frame if isinstance(frame, DEFS) else None
