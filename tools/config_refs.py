"""A static scan for references to names moved out of the ``diaktoros.config`` core (#676):
``moved_references`` reads code, not text, so a comment or a string never counts (#2741).
tests/test_config_modules.py runs it over the package. It lives outside tests/ so a test of it
runs against the scan of the tree it is in, not a copy brought along with the test."""
from __future__ import annotations

import ast


def config_names(tree: ast.Module) -> set[str]:
    """The local names bound to the config package: ``config`` itself, and any alias an import
    gives it (``from .. import config as c``, ``import diaktoros.config as c``)."""
    names = {"config"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.asname for alias in node.names
                         if alias.asname and alias.name.rsplit(".", 1)[-1] == "config")
    return names


def moved_references(source: str, moved: set[str]) -> list[str]:
    """Each executable reference to a moved name through the config package, as ``line: code``:
    an attribute read (``config.X``, an alias's, or a chain's ``….config.X``) or a getattr-family
    call naming it in a literal. Read from the AST, so a comment or a string (a docstring
    included) never counts and an f-string's expressions do (#2741). A name built at run time
    (``getattr(config, name)``) is out of reach of any static scan."""
    tree = ast.parse(source)
    names, out = config_names(tree), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in moved and (
                (isinstance(node.value, ast.Name) and node.value.id in names)
                or (isinstance(node.value, ast.Attribute) and node.value.attr == "config")):
            out.append((node.lineno, ast.unparse(node)))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in ("getattr", "hasattr", "setattr", "delattr")
              and len(node.args) >= 2 and isinstance(node.args[0], ast.Name)
              and node.args[0].id in names and isinstance(node.args[1], ast.Constant)
              and node.args[1].value in moved):
            out.append((node.lineno, ast.unparse(node)))
    return [f"{line}: {code}" for line, code in sorted(out)]
