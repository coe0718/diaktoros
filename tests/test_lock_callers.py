"""#2707: every use of a lock helper that puts its lock beside a path its caller gives is inventoried.

``LockInventory`` (``test_backup``) reads the places that *build* a ``*.lock`` name, not the
places that call a builder: ``observer.lock_path(st_dir / "new-ledger")`` from another module
stayed green while backup archived the unregistered ``new-ledger.lock`` it made. The inventory,
``HELPERS`` and ``CALLERS`` with the scan that reads them, is ``tools/lock_callers.py`` (with
``tools/lock_scopes.py``); see there why it is not in this file. A new caller of an existing
helper, from any module or with another place, fails until it is listed with why.

Registering each name when its lock is opened (the issue's first idea) does not close this: a
backup is its own process and imports the writers' modules only (``backup._load_writers``), so a
name registered by a writer's open never reaches its registry, and a test registers only the
callers it happens to drive, which a new caller is not. Hence a static inventory of callers.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import sys
import tempfile
import unittest
from pathlib import Path

import test_backup

# The inventory lives in tools/, outside tests/, so the host's base-failure proof runs the tests
# below against the base's inventory, not this PR's (#1973, #2536 review F1; #2985 review F1).
sys.path.insert(0, str(test_backup.LockInventory.PACKAGE_PARENT / "tools"))
import lock_callers  # noqa: E402
from lock_scopes import frames  # noqa: E402

TEST = "test_every_reference_to_a_lock_helper_is_listed"
WRITER = ("from diaktoros import observer as obs\n"
          "def write(st_dir):\n    return obs.lock_path(st_dir / 'new-ledger')\n")


class LockCallers(unittest.TestCase):
    PACKAGE_PARENT = test_backup.LockInventory.PACKAGE_PARENT
    ROOTS = test_backup.LockInventory.ROOTS
    probed = test_backup.LockInventory.probed

    def test_every_reference_to_a_lock_helper_is_listed(self):
        """A reference to a helper not listed in ``CALLERS``, listed but made twice, or a wrapper
        not listed in ``HELPERS`` fails; so does a listed site or helper that no longer exists."""
        found = lock_callers.problems(self.ROOTS)
        self.assertEqual(found["unlisted"], {}, "a lock helper is used where the inventory does "
                                                "not say which lock: list each site once in CALLERS")
        self.assertEqual(found["wrappers"], set(), "wrappers: list them in HELPERS")
        self.assertEqual(found["stale callers"], set(), "stale CALLERS entries")
        self.assertEqual(found["stale helpers"], set(), "stale HELPERS entries")
        self.assertEqual(found["escapes"], {}, "a module holding a lock helper is used as a value, "
                                               "where its helpers are out of sight: list it once "
                                               "in ESCAPES with why")
        self.assertEqual(found["stale escapes"], set(), "stale ESCAPES entries")

    def test_every_runtime_builder_with_an_argument_is_a_helper(self):
        """A ``LockInventory.RUNTIME`` builder that takes an argument either has its callers
        inventoried (``HELPERS``) or is listed in ``PLACED`` with why the argument cannot move it."""
        functions = lock_callers.scan(self.ROOTS)[2]
        builders = {(module, scope) for module, scope, _ in test_backup.LockInventory.RUNTIME
                    if functions.get((module, scope))}
        self.assertEqual(builders - set(lock_callers.HELPERS) - set(lock_callers.PLACED), set())
        self.assertEqual(set(lock_callers.PLACED) - builders, set(), "stale PLACED entries")

    def test_the_issue_probe_a_new_caller_from_another_module_fails(self):
        """#2707's probe, through the enforcing test on a copy of the package: a new caller of
        ``observer.lock_path`` in ``ci_fix`` (which imports ``observer`` in the functions that use it,
        as the probe does, and already calls ``observer._lock``) turns it red;
        so does one in a script reaching ``ledger.claim_lock`` under another name."""
        self.assertTrue(self.probed("diaktoros/ci_fix.py", "\n\ndef review_probe(st_dir):\n"
                                    "    from . import observer\n"
                                    "    return observer.lock_path(st_dir / 'new-ledger')\n", TEST))
        self.assertTrue(self.probed("scripts/lock_probe.py",
                                    "from diaktoros.state.ledger import claim_lock as beside\n"
                                    "LOCK = beside('/state/new.sqlite')\n", TEST))

    def test_an_import_in_another_scope_does_not_hide_a_caller(self):
        """Review F2's probe, through the enforcing test: ``import os as obs`` in an unrelated
        function (or a class body, or a lambda's function) leaves the writer's module-level ``obs``
        as it is, so the writer's new caller still turns it red."""
        for elsewhere in ("def other():\n    import os as obs\n    return obs\n",
                          "class Other:\n    import os as obs\n",
                          "def other():\n    return lambda: obs\n    import os as obs\n"):
            self.assertTrue(self.probed("scripts/lock_probe.py", WRITER + elsewhere, TEST), elsewhere)

    def test_a_functions_header_is_read_where_it_is_defined(self):
        """Review F3's probe, through the enforcing test: a default or a decorator is evaluated
        in the enclosing scope, so ``import os as obs`` in the body does not hide its
        ``obs.lock_path(...)``; the same import does decide what ``obs`` is in the body."""
        imports = "from diaktoros import observer as obs\nfrom pathlib import Path\n"
        made = "obs.lock_path(Path('/state/new-ledger'))"
        for header in (f"def writer(path={made}):\n", f"@{made}\ndef writer(path):\n",
                       f"def writer(path) -> {made}:\n",
                       f"class Writer(Path, base={made}):\n    def writer(self):\n"):
            body = "        import os as obs\n        return obs\n" if "class" in header else \
                "    import os as obs\n    return path\n"
            self.assertTrue(self.probed("scripts/lock_probe.py", imports + header + body, TEST),
                            header)
        self.assertFalse(self.probed("scripts/lock_probe.py", imports + "def writer(path=None):\n"
                                     "    import os as obs\n    return obs.lock_path\n", TEST))

    def test_a_module_holding_a_helper_used_as_a_value_fails(self):
        """Review F4's probe, through the enforcing test: ``obs = observer`` at module level or in
        the writer, a default, ``getattr`` or a package above the helper's module passed on hides
        the helper's name, so the bare reference fails; an alias of an unrelated module, a
        parameter that shadows the module's name, and the helper reached by name do not."""
        writer = "def writer(st_dir):\n    return obs.lock_path(st_dir / 'new-ledger')\n"
        for probe in ("from diaktoros import observer\nobs = observer\n" + writer,
                      "from diaktoros import observer\ndef writer(st_dir):\n    obs = observer\n"
                      "    return obs.lock_path(st_dir / 'new-ledger')\n",
                      "from diaktoros import observer\ndef writer(st_dir, obs=observer):\n"
                      "    return obs.lock_path(st_dir / 'new-ledger')\n",
                      "from diaktoros import observer\nmake = getattr(observer, 'lock_path')\n",
                      "from diaktoros.state import ledger\nfrom os import path\nuse(ledger)\n",
                      "import diaktoros.run_supervisor\nuse(diaktoros.run_supervisor)\n",
                      "from diaktoros import observer as obs\ndef writer(st_dir):\n"
                      "    return obs.__dict__['lock_path'](st_dir / 'new-ledger')\n",
                      "from diaktoros import observer\nmake = observer.lock_path.__wrapped__\n",
                      "import diaktoros\nuse(diaktoros.observer.__loader__)\n"):
            self.assertTrue(self.probed("scripts/lock_probe.py", probe, TEST), probe)
        self.assertFalse(self.probed("scripts/lock_probe.py",
                                     "import os\nfrom diaktoros import gh, observer\nobs = os\n"
                                     "g = gh\ndef writer(observer):\n    return observer.path\n"
                                     "def other():\n    return observer.notify, os.__dict__, "
                                     "gh.__name__\n", TEST))

    def test_a_wildcard_import_of_a_helper_fails(self):
        """Review F7: ``from diaktoros.observer import *`` binds ``lock_path``, so the writer's call
        fails, whether or not another binding of the name sits beside it; a wildcard import of an
        unrelated module stays green."""
        writer = "def writer(st_dir):\n    return lock_path(st_dir / 'new-ledger')\n"
        for imports in ("from diaktoros.observer import *\n",
                        "from os.path import join as lock_path\nfrom diaktoros.observer import *\n"):
            self.assertTrue(self.probed("scripts/lock_probe.py", imports + writer, TEST), imports)
        self.assertFalse(self.probed("scripts/lock_probe.py", "from os.path import *\n"
                                     "def writer(st_dir):\n    return join(st_dir, 'x')\n", TEST))

    def test_a_helper_or_its_module_imported_into_a_class_fails(self):
        """An import in a class body is a class attribute, which ``self`` reaches where the scan
        cannot follow, so it fails for a module holding a helper or a helper; an unrelated
        module imported there, and a helper module's other names, stay green."""
        for body in ("    from diaktoros import observer as obs\n",
                     "    from diaktoros.observer import lock_path\n",
                     "    import diaktoros\n"):
            probe = ("class Writer:\n" + body + "    def write(self, st_dir):\n"
                     "        return self.obs.lock_path(st_dir / 'new-ledger')\n")
            self.assertTrue(self.probed("scripts/lock_probe.py", probe, TEST), body)
        self.assertFalse(self.probed("scripts/lock_probe.py", "class Writer:\n    import os as obs\n"
                                     "    from diaktoros.observer import notify\n", TEST))

    def test_a_nonlocal_import_binds_where_the_name_is_local(self):
        """Review F5: ``nonlocal obs`` two functions in binds ``obs`` in the function where it is
        local, so the observer import there reaches ``outer``'s call; the same shape importing an
        unrelated module stays green."""
        shape = ("def outer(st_dir):\n    import os as obs\n    def middle():\n"
                 "        def bind():\n            nonlocal obs\n            {import}\n"
                 "        bind()\n    middle()\n    return obs.lock_path(st_dir / 'new-ledger')\n")
        self.assertTrue(self.probed("scripts/lock_probe.py", shape.replace(
            "{import}", "from diaktoros import observer as obs"), TEST))
        self.assertFalse(self.probed("scripts/lock_probe.py", shape.replace(
            "{import}", "import json as obs"), TEST))

    def test_a_second_caller_in_a_listed_scope_fails(self):
        """An entry covers one occurrence (as in #2618): a listed scope that calls the helper again
        fails, beside the same place or another (the place is in the key, so an edit to it fails)."""
        for place in ("st.observations", "st_dir / 'new-ledger'"):
            self.assertTrue(self.probed("diaktoros/ci_fix.py", "\n\ndef _identity(st, st_dir):\n"
                                        "    from . import observer\n"
                                        f"    return observer._lock({place})\n", TEST), place)

    def scanned(self, listed=None, **files):
        """``scan`` of ``files`` beside an ``observer.lock_path``, or with ``listed``, ``problems``."""
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "diaktoros"
            package.mkdir()
            (package / "observer.py").write_text("def lock_path(path):\n    return path\n")
            for name, text in files.items():
                (package / f"{name}.py").write_text(text)
            helpers = {("diaktoros.observer", "lock_path"): "test"}
            return (lock_callers.scan((package,), helpers) if listed is None
                    else lock_callers.problems((package,), helpers, listed, {}))

    def test_a_function_passing_its_place_on_is_a_wrapper(self):
        references, wrappers, _, _ = self.scanned(other=(
            "from . import observer\n"
            "def mine(where, name):\n    return observer.lock_path(where)\n"
            "def fixed(where):\n    return observer.lock_path('/x')\n"))
        self.assertEqual(wrappers, {("diaktoros.other", "mine")})
        self.assertEqual(set(references), {("diaktoros.other", "mine", "observer.lock_path", "where"),
                                           ("diaktoros.other", "fixed", "observer.lock_path", "'/x'")})

    def test_a_function_passing_its_place_on_by_keyword_is_a_wrapper(self):
        """Review F8: ``observer.lock_path(path=path)`` (or ``*paths``) passes the wrapper's own
        parameter on, so it is a wrapper (and fails listed, below); a fixed place by keyword is
        listed by that keyword and is no wrapper."""
        references, wrappers, _, _ = self.scanned(other=(
            "from . import observer\n"
            "def wrap(path):\n    return observer.lock_path(path=path)\n"
            "def spread(paths):\n    return observer.lock_path(*paths)\n"
            "def fixed(where):\n    return observer.lock_path(path='/x')\n"))
        self.assertEqual(wrappers, {("diaktoros.other", "wrap"), ("diaktoros.other", "spread")})
        self.assertEqual(set(references), {
            ("diaktoros.other", "wrap", "observer.lock_path", "path=path"),
            ("diaktoros.other", "spread", "observer.lock_path", "*paths"),
            ("diaktoros.other", "fixed", "observer.lock_path", "path='/x'")})

    def wrapping(self, params, place):
        """Unlisted wrappers for ``def wrap(<params>)`` handing on ``place``, its call listed."""
        found = self.scanned(
            {("diaktoros.wrapper", "wrap", "observer.lock_path", place): "test"},
            wrapper=f"from . import observer\ndef wrap({params}):\n    return observer.lock_path({place})\n",
            writer="from .wrapper import wrap\nLOCK = wrap(path='/state/new-ledger')\n")
        self.assertEqual(found["unlisted"], {})
        return found["wrappers"]

    def test_a_wrapper_passing_on_a_parameter_of_any_kind_fails(self):
        """Review F8 and #2990: a positional, keyword-only, ``*args`` or ``**kwargs`` parameter
        handed to the helper fails, its call listed; a fixed place in the same shape does not."""
        for params, place in (("path", "path=path"), ("*, path", "path=path"), ("*a", "*a"), ("**kw", "**kw")):
            self.assertEqual(self.wrapping(params, place), {("diaktoros.wrapper", "wrap")}, params)
            self.assertEqual(self.wrapping(params, "path='/x'"), set(), params)

    def test_names_resolve_by_lexical_scope(self):
        """A local import binds its own function (and the functions inside it, and a ``global``
        one the module); a local definition hides an import; a class body's import is not seen
        by its methods; a name bound twice keeps both targets."""
        references = self.scanned(other=(
            "import os as obs\nfrom .observer import lock_path\n"
            "def direct(p):\n    return lock_path(p)\n"
            "def local(p):\n    from . import observer as obs\n"
            "    def inner(q):\n        return obs.lock_path(q)\n    return obs.lock_path(p)\n"
            "def unbound(p):\n    return obs.lock_path(p)\n"
            "def hidden(p):\n    def lock_path(x):\n        return x\n    return lock_path(p)\n"
            "def make():\n    global ob2\n    from . import observer as ob2\n"
            "def later(p):\n    return ob2.lock_path(p)\n"
            "class C:\n    from . import observer as ob3\n"
            "    def m(self, p):\n        return ob3.lock_path(p)\n"
            "try:\n    import json as ob4\nexcept ImportError:\n    from . import observer as ob4\n"
            "def either(p):\n    return ob4.lock_path(p)\n"))[0]
        self.assertEqual({scope for _module, scope, _helper, _place in references},
                         {"direct", "local", "local.inner", "later", "either"})

    def test_frames_name_each_scope(self):
        tree = ast.parse("class A(b):\n    @d\n    def f(self, a=e) -> r:\n"
                         "        def g(c=lambda v=w: y):\n            x\n")
        scopes = {node.id: scope for node, _chain, scope in frames(tree) if isinstance(node, ast.Name)}
        self.assertEqual(scopes, {"b": "<module>", "d": "A", "e": "A", "r": "A", "w": "A.f",
                                  "y": "A.f", "x": "A.f.g"})


if __name__ == "__main__":
    unittest.main()
