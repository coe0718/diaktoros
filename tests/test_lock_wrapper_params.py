"""#2990: a function handing a parameter of any kind to a lock helper is a wrapper.

``tools/lock_callers.py`` once read only a function's positional parameters, so a wrapper taking
its place as keyword-only, ``*args`` or ``**kwargs`` was not one, and a new caller of it elsewhere
stayed green. Each shape below is a real wrapper with a runnable caller in another module: it
fails once its own call is listed, and the same shape with a fixed place does not. A method's
receiver is a parameter like any other: a call through the class, or a staticmethod under a
decorator the scan cannot resolve, fills it, and a receiver handed on whole is the caller's
(#2993 review F4).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import types
import unittest

import test_lock_callers

FIXED = "path='/x'"
WRAPPERS = (    # (definition, its place argument, a caller of it, the wrapper's scope)
    ("def wrap(path):", "path=path", "wrap(path='/state/new-ledger')", "wrap"),
    ("def wrap(*, path):", "path=path", "wrap(path='/state/new-ledger')", "wrap"),
    ("def wrap(*a):", "*a", "wrap('/state/new-ledger')", "wrap"),
    ("def wrap(**kw):", "**kw", "wrap(path='/state/new-ledger')", "wrap"),
    ("def wrap(*, self):", "path=self", "wrap(self='/state/new-ledger')", "wrap"),
    ("def wrap(**cls):", "**cls", "wrap(path='/state/new-ledger')", "wrap"),
    ("def wrap(self):", "self", "wrap('/state/new-ledger')", "wrap"),
    ("class W:\n    def wrap(self, path):", "path", "W().wrap('/state/new-ledger')", "W.wrap"),
    ("class W:\n    @staticmethod\n    def wrap(self):", "self", "W.wrap('/state/new-ledger')",
     "W.wrap"),
    ("import builtins\nclass W:\n    @builtins.staticmethod\n    def wrap(path):", "path",
     "W.wrap('/state/new-ledger')", "W.wrap"),
    ("class W:\n    def wrap(path):", "path", "W.wrap('/state/new-ledger')", "W.wrap"),
    ("class W(str):\n    def wrap(self):", "self", "W('/state/new-ledger').wrap()", "W.wrap"),
)


class WrapperParams(unittest.TestCase):
    scanned = test_lock_callers.LockCallers.scanned
    lock_callers = test_lock_callers.lock_callers

    def wrappers(self, definition, place, call, scope):
        """Unlisted wrappers for ``definition`` handing ``place`` on, its own call listed, with
        ``call`` from another module; ``call`` is run first, so the caller is a real one."""
        body = f"{definition}\n{'    ' * (definition.count(':'))}return observer.lock_path({place})\n"
        made = []
        namespace = {"observer": types.SimpleNamespace(lock_path=lambda path: made.append(path))}
        exec(body, namespace)
        eval(call, namespace)
        self.assertEqual(made, ["/x" if place == FIXED else "/state/new-ledger"], call)
        found = self.scanned(
            {("diaktoros.wrapper", scope, "observer.lock_path", place): "test"},
            wrapper=f"from . import observer\n{body}",
            writer=f"from .wrapper import {scope.split('.')[0]}\nLOCK = {call}\n")
        self.assertEqual(found["unlisted"], {})
        return found["wrappers"]

    def test_a_wrapper_passing_on_a_parameter_of_any_kind_fails(self):
        for definition, place, call, scope in WRAPPERS:
            with self.subTest(definition):
                self.assertEqual(self.wrappers(definition, place, call, scope),
                                 {("diaktoros.wrapper", scope)})
                self.assertEqual(self.wrappers(definition, FIXED, call, scope), set())

    def test_a_methods_receiver_is_a_parameter_too(self):
        """Review F4: skipping the first parameter of a class-body ``def`` missed a staticmethod
        under ``@builtins.staticmethod`` and a function called through its class."""
        functions = self.scanned(other=(
            "class W:\n    def m(self):\n        pass\n"
            "    @classmethod\n    def c(cls):\n        pass\n"
            "    @staticmethod\n    def s(self):\n        pass\n"
            "def f(self, /, cls):\n    pass\n"))[2]
        self.assertEqual({scope: params for (module, scope), params in functions.items()
                          if module == "diaktoros.other"},
                         {"W.m": ["self"], "W.c": ["cls"], "W.s": ["self"], "f": ["self", "cls"]})

    def test_a_runtime_builder_taking_any_kind_of_argument_must_be_listed(self):
        """Review F2: a ``LockInventory.RUNTIME`` builder with only a keyword-only, ``*args`` or
        ``**kwargs`` parameter, or only a receiver (review F4), takes an argument, so it must be a
        helper or ``PLACED``; one taking none need not."""
        functions = self.scanned(other=(
            "def kw(*, where): pass\ndef star(*a): pass\ndef double(**k): pass\n"
            "def none(): pass\nclass B:\n    def only(self): pass\n"))[2]
        builders = {("diaktoros.other", name) for name in ("kw", "star", "double", "none", "B.only")}
        self.assertEqual(self.lock_callers.taking(functions, builders),
                         {("diaktoros.other", name) for name in ("kw", "star", "double", "B.only")})


if __name__ == "__main__":
    unittest.main()
