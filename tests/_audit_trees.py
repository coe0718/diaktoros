"""The per-file half of ``_audit_writers.Writers``, done once per file per process.

A ``Writers`` reads every ``diaktoros/*.py`` plus a test's synthetic sources, and the guard tests
build one per subtest: 60 in ``test_audit_guard_constants`` alone, each re-parsing and re-walking
the whole tree (about 4 s, so about 4 minutes for that one test). A file's tree, its audit calls
and its call index depend on its text alone, and its bindings on its text and the set of scanned
module names, so they are cached on exactly those keys. Every ``Writers`` still sees every file,
and a changed file or module set is a different key. The cached trees and lists are only read:
``Writers`` copies the lists it extends.

The cache holds millions of AST nodes, and every later garbage collection walks them, which made
each test module after it in the same process several times slower. So a module that builds
``Writers`` calls ``forget()`` in its ``tearDownModule``.
"""
from __future__ import annotations

import ast
import gc
import sys
from collections import Counter
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from audit_args import module_bindings  # noqa: E402

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef)


def name(func):
    return getattr(func, 'attr', getattr(func, 'id', ''))


@lru_cache(maxsize=None)
def parse(filename: str, text: str) -> ast.Module:
    return ast.parse(text, filename)


@lru_cache(maxsize=None)
def _file_bindings(filename: str, text: str, modules: frozenset) -> Counter:
    return module_bindings([parse(filename, text)], modules)


def bindings(sources, modules: frozenset) -> Counter:
    """``module_bindings`` over every source: it counts each tree on its own, so the sum of the
    per-file counts is the same Counter."""
    found = Counter()
    for filename, text in sources:
        found.update(_file_bindings(filename, text, modules))
    return found


def _audit_calls(node, fn=None):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.Call) and name(child.func) == '_audit':
            yield child, fn
        yield from _audit_calls(child, child if isinstance(child, _SCOPES) else fn)


def _index(node, fn, defs, calls):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _SCOPES):
            defs.setdefault(child.name, []).append(child)
            _index(child, child, defs, calls)
            continue
        if isinstance(child, ast.Call):
            calls.setdefault(name(child.func), []).append((child, fn))
        _index(child, fn, defs, calls)


@lru_cache(maxsize=None)
def index(filename: str, text: str):
    """``(audits, defs, calls)`` of one file: its ``_audit(...)`` calls with their function, and
    every function and call in it by name, in source order."""
    tree = parse(filename, text)
    # A bare ``_audit(...)`` in a module with its own ``_audit`` (``safe_push``'s, which takes a
    # record dict) calls that one: its records are read as dicts (``Writers.written``).
    own = any(isinstance(node, _SCOPES) and node.name == '_audit'
              and 'role' not in [a.arg for a in node.args.args + node.args.kwonlyargs]
              for node in tree.body)
    audits = [(call, fn) for call, fn in _audit_calls(tree)
              if not (own and isinstance(call.func, ast.Name))]
    defs, calls = {}, {}
    _index(tree, None, defs, calls)
    return audits, defs, calls


def forget() -> None:
    """Drop every cached tree, so the modules run after this one do not carry them."""
    for cached in (parse, _file_bindings, index):
        cached.cache_clear()
    gc.collect()
