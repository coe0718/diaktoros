"""The config package split (#676): each moved group lives in one submodule, with one binding.

``config/__init__.py`` is the core every module imports; the groups that move out become
submodules (``config/settings_form.py`` first). A moved name must not stay reachable as
``config.<name>`` (a second binding a test could patch without reaching the code), a submodule
reaches the core only through the package (``from .. import config``, so a patch on a core rule
reaches it too), and the core never imports a submodule at module level (that would be a cycle:
the submodule imports the core).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import importlib
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402

PACKAGE = pathlib.Path(config.__file__).resolve().parent
SUBMODULES = ("settings_form", "credentials", "host_guards", "blocks", "lists", "loop_checks",
              "number_settings")


def _top_level_names(path: pathlib.Path) -> set[str]:
    names = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _config_names(tree: ast.Module) -> set[str]:
    """The local names bound to the config package: ``config`` itself, and any alias an import
    gives it (``from .. import config as c``, ``import diaktoros.config as c``)."""
    names = {"config"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.asname for alias in node.names
                         if alias.asname and alias.name.rsplit(".", 1)[-1] == "config")
    return names


def _moved_references(source: str, moved: set[str]) -> list[str]:
    """Each executable reference to a moved name through the config package, as ``line: code``:
    an attribute read (``config.X``, an alias's, or a chain's ``….config.X``) or a getattr-family
    call naming it in a literal. Read from the AST, so a comment or a string (a docstring
    included) never counts and an f-string's expressions do (#2741). A name built at run time
    (``getattr(config, name)``) is out of reach of any static scan."""
    tree = ast.parse(source)
    names, out = _config_names(tree), []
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


class Split(unittest.TestCase):
    def test_a_moved_name_has_one_home(self):
        core = _top_level_names(PACKAGE / "__init__.py")
        for name in SUBMODULES:
            module = importlib.import_module(f"diaktoros.config.{name}")
            for moved in _top_level_names(PACKAGE / f"{name}.py"):
                with self.subTest(module=name, name=moved):
                    self.assertNotIn(moved, core, "defined in both the core and the submodule")
                    self.assertFalse(hasattr(config, moved), f"call {name}.{moved}")
                    self.assertTrue(hasattr(module, moved))

    def test_nothing_imports_a_moved_name_from_config(self):
        # `from .config import guard_network` inside a function is the form a rename sweep of
        # `config.X` misses; it would fail only when that function runs.
        moved = {name for sub in SUBMODULES for name in _top_level_names(PACKAGE / f"{sub}.py")}
        root = PACKAGE.parents[1]
        files = [*(root / "diaktoros").rglob("*.py"), *(root / "scripts").glob("*.py"),
                 *(root / "tests").rglob("*.py"), root / "__init__.py"]
        for path in files:
            if path.parent == PACKAGE:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.ImportFrom) and node.module in ("config", "diaktoros.config")
                        and {alias.name for alias in node.names} & moved):
                    self.fail(f"{path.relative_to(root)}:{node.lineno} imports "
                              f"{sorted({a.name for a in node.names} & moved)} from config")

    def test_no_dynamic_or_chained_reference_to_a_moved_name(self):
        # The forms a `config.X` sweep misses, each of which once kept a test passing while it
        # checked nothing: getattr/hasattr by string (a fallback branch, or None), a chain through
        # another module (`routes.config.guard_network`), and a string patch target.
        moved = {name for sub in SUBMODULES for name in _top_level_names(PACKAGE / f"{sub}.py")}
        alt = "|".join(sorted(map(re.escape, moved), key=len, reverse=True))
        pattern = re.compile(rf"""\b(?:getattr|hasattr|setattr|delattr)\(\s*\w*config\w*\s*,\s*["']"""
                             rf"""(?:{alt})["']|\b\w+\.config\.(?:{alt})\b|["']diaktoros\.config\."""
                             rf"""(?:{alt})["']|patch\.object\(\s*[\w.]*config\s*,\s*["'](?:{alt})["']""")
        root = PACKAGE.parents[1]
        for path in [*(root / "diaktoros").rglob("*.py"), *(root / "scripts").glob("*.py"),
                     *(root / "tests").rglob("*.py")]:
            if path.parent == PACKAGE or path.name == "test_config_modules.py":
                continue
            found = pattern.search(path.read_text())
            with self.subTest(file=path.name):
                self.assertIsNone(found, found and f"{path.relative_to(root)}: {found.group(0)}")

    def test_a_submodule_reaches_the_core_through_the_package(self):
        for name in SUBMODULES:
            tree = ast.parse((PACKAGE / f"{name}.py").read_text())
            with self.subTest(module=name):
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.level == 1 and not node.module:
                        self.fail(f"{name}: `from . import …` binds core names; use "
                                  "`from .. import config`")

    def test_no_config_module_reaches_a_moved_name_through_config(self):
        # The one-home scan above skips the package's own files; inside it, a moved name read as
        # ``config.X`` fails only when that path runs (the number parsers, split at the ceiling).
        moved = {name for sub in SUBMODULES for name in _top_level_names(PACKAGE / f"{sub}.py")}
        for path in sorted(PACKAGE.glob("*.py")):
            with self.subTest(file=path.name):
                self.assertEqual(_moved_references(path.read_text(), moved), [], path.name)

    def test_the_reference_scan_reads_code_not_text(self):
        # #2741: a first-'#' cut missed a reference after a string holding '#', and a regex over
        # the text failed a docstring that names the old path. The AST sees code only.
        found = {
            'x = "#"; config._as_int(1, "x", "y")\n': ["1: config._as_int"],
            'x = f"{config._as_int(1)} #"\n': ["1: config._as_int"],         # an f-string's code
            "def f():\n    return getattr(config, '_as_int')\n": ["2: getattr(config, '_as_int')"],
            "from .. import config as c\nc._as_int(1)\n": ["2: c._as_int"],
            "import diaktoros.config\ndiaktoros.config._as_int(1)\n":
                ["2: diaktoros.config._as_int"],
        }
        for source, expected in found.items():
            with self.subTest(source=source):
                self.assertEqual(_moved_references(source, {"_as_int"}), expected)
        for source in ('"""Documentation: config._as_int was moved."""\n',
                       "x = 1  # config._as_int was here\n", 'x = """\nconfig._as_int(1)\n"""\n',
                       'x = "config._as_int"\n', "config._as_integer(1)\n",
                       "number_settings._as_int(1)\n"):
            with self.subTest(source=source):
                self.assertEqual(_moved_references(source, {"_as_int"}), [])

    def test_the_core_imports_no_submodule_at_module_level(self):
        tree = ast.parse((PACKAGE / "__init__.py").read_text())
        for node in tree.body:                       # module level only: a lazy import is fine
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                with self.subTest(line=node.lineno):
                    self.assertNotIn(node.module, SUBMODULES)
                    self.assertFalse({a.name for a in node.names} & set(SUBMODULES))


if __name__ == "__main__":
    unittest.main()
