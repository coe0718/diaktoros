"""#2707: every use of a lock helper that puts its lock beside a path its caller gives is inventoried.

``LockInventory`` (``test_backup``) reads the places that *build* a ``*.lock`` name, not the
places that call a builder: ``observer.lock_path(st_dir / "new-ledger")`` from another module
stayed green while backup archived the unregistered ``new-ledger.lock`` it made. So each such
helper is listed in ``HELPERS``, and every reference to one (a call, or the helper passed on as a
value) is a site in ``CALLERS``, keyed ``(module, qualified scope, helper, place argument)`` and
covering one occurrence, as ``LockInventory.RUNTIME`` covers one builder (#2618). A new caller of
an existing helper, from any module or with another place, fails until it is listed with why.

Registering each name when its lock is opened (the issue's first idea) does not close this: a
backup is its own process and imports the writers' modules only (``backup._load_writers``), so a
name registered by a writer's open never reaches its registry, and a test registers only the
callers it happens to drive, which a new caller is not. Hence a static inventory of callers.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import tempfile
import unittest
from pathlib import Path

import test_backup

TEST = "test_every_reference_to_a_lock_helper_is_listed"
OBSERVED = "the loop's ledger, st.observations: registered by observer (lock_path(OBSERVATIONS_FILE))"
SUBS = "the route registry, routes.subs_path(): beside it in the host directory, not a state dir"


class LockCallers(unittest.TestCase):
    # Functions whose first argument is the place their lock goes beside, keyed (module, qualname).
    # A function that passes its own first parameter on to one is a helper too (a wrapper).
    HELPERS = {
        ("diaktoros.observer", "lock_path"): "builds <ledger>.lock beside the ledger it is given",
        ("diaktoros.observer", "_lock"): "flocks lock_path(path)",
        ("diaktoros.observer", "_record"): "takes _lock(path)",
        ("diaktoros.routes", "_registry_lock"): "flocks <registry>.lock beside the registry",
        ("diaktoros.routes", "_transact"): "takes _registry_lock(path)",
        ("diaktoros.state.ledger", "claim_lock"): "flocks <db>.claims.lock beside the ledger",
        ("diaktoros.run_supervisor.shadow_owing", "claim_lock"): "takes ledger.claim_lock(db)",
    }

    # ``LockInventory.RUNTIME`` builders that take an argument and are not helpers: the argument
    # never chooses the directory, so a new caller cannot put a lock anywhere new.
    PLACED = {
        ("diaktoros.safe_push", "_before_attempt"): "a git ref-name rule, not a file",
        ("diaktoros.safe_push", "update_branch"): "a git ref-name rule, not a file",
        ("diaktoros.seat_model", "profile_lock"): "a hashed name in its own seat_locks directory",
        ("diaktoros.app_tokens", "held"): "a name in its own app-token directory",
    }

    CALLERS = {
        **{("diaktoros.observer", scope, "observer._lock", "st.observations"): OBSERVED
           for scope in ("unsettled", "owed", "owed_entries", "recorded", "settle", "_mark_posting",
                         "_receipt", "_deliver", "report_claimed", "send_report", "retry", "resend")},
        ("diaktoros.observer", "notify", "observer._record", "st.observations"): OBSERVED,
        ("diaktoros.observer", "flush", "observer._lock", "path"): OBSERVED + " (path = st.observations)",
        ("diaktoros.ci_fix", "_identity", "observer._lock", "st.observations"): OBSERVED,
        ("diaktoros.observer", "<module>", "observer.lock_path",
         "pathlib.Path(state.OBSERVATIONS_FILE)"): "the registration itself",
        ("diaktoros.observer", "_lock", "observer.lock_path", "path"): "the wrapper _lock",
        ("diaktoros.observer", "_record", "observer._lock", "path"): "the wrapper _record",
        **{("diaktoros.routes", scope, "routes._transact", "subs_path()"): SUBS
           for scope in ("remove_route", "restore_entries", "heal_entries")},
        ("diaktoros.routes", "new_route", "routes._transact", "path"): SUBS + " (path = subs_path())",
        ("diaktoros.routes", "_transact", "routes._registry_lock", "path"): "the wrapper _transact",
        ("diaktoros.review_receipt", "ReceiptLedger.claim", "state.ledger.claim_lock", "self.db"):
            "a reviewer ledger: its claim lock is registered in ledger.CLAIMS_LOCKS",
        ("diaktoros.run_supervisor.intake", "RunIntake.submit",
         "run_supervisor.shadow_owing.claim_lock", "self.db"):
            "a reviewer ledger: its claim lock is registered in ledger.CLAIMS_LOCKS",
        ("diaktoros.run_supervisor.shadow_owing", "claim_lock", "state.ledger.claim_lock", "db"):
            "the wrapper shadow_owing.claim_lock",
    }

    PACKAGE_PARENT = test_backup.LockInventory.PACKAGE_PARENT
    ROOTS = test_backup.LockInventory.ROOTS
    probed = test_backup.LockInventory.probed

    @staticmethod
    def scopes(tree):
        """Each node with its qualified scope and the innermost function's ``(qualname, node)``."""
        stack = [(tree, "<module>", None)]
        while stack:
            node, scope, function = stack.pop()
            yield node, scope, function
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope = f"{scope}.{node.name}".removeprefix("<module>.")
                function = None if isinstance(node, ast.ClassDef) else (scope, node)
            stack.extend((child, scope, function) for child in ast.iter_child_nodes(node))

    @staticmethod
    def bindings(tree, module, package):
        """Names in ``tree`` bound to a module or function: its own top-level ones, and imports
        (``import a.b as c``, ``from ..x import y as z``, relative ones resolved)."""
        bound = {node.name: f"{module}.{node.name}" for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound[alias.asname or alias.name.partition(".")[0]] = (
                        alias.name if alias.asname else alias.name.partition(".")[0])
            elif isinstance(node, ast.ImportFrom):
                base = package.split(".")[:len(package.split(".")) - node.level + 1]
                source = ".".join((base if node.level else []) + [node.module or ""]).strip(".")
                for alias in node.names:
                    bound[alias.asname or alias.name] = f"{source}.{alias.name}"
        return bound

    def scan(self, roots=None):
        """``(references, wrappers, functions)``: each helper reference's site with its line
        numbers; each function passing its first parameter to a helper; every function defined."""
        helpers = {f"{module}.{name}" for module, name in self.HELPERS}
        references, wrappers, functions = {}, set(), set()
        for root in roots or self.ROOTS:
            for path in sorted(Path(root).rglob("*.py")):
                parts = path.relative_to(Path(root).parent).with_suffix("").parts
                package = ".".join(parts[:-1])
                module = package if parts[-1] == "__init__" else ".".join(parts)
                source = path.read_text()
                tree = ast.parse(source)
                bound = self.bindings(tree, module, package)
                parents = {child: node for node in ast.walk(tree)
                           for child in ast.iter_child_nodes(node)}
                for node, scope, function in self.scopes(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        functions.add((module, f"{scope}.{node.name}".removeprefix("<module>.")))
                    if not (isinstance(node, (ast.Name, ast.Attribute))
                            and isinstance(node.ctx, ast.Load)
                            and not isinstance(parents.get(node), ast.Attribute)):
                        continue
                    head, _, rest = ast.unparse(node).partition(".")
                    target = ".".join(filter(None, (bound.get(head), rest)))
                    if not head.isidentifier() or target not in helpers:
                        continue
                    call = parents.get(node)
                    called = isinstance(call, ast.Call) and call.func is node and call.args
                    place = ast.get_source_segment(source, call.args[0]) if called else None
                    key = (module, scope, target.removeprefix("diaktoros."), place)
                    references.setdefault(key, []).append(node.lineno)
                    params = function and [a.arg for a in function[1].args.posonlyargs
                                           + function[1].args.args if a.arg not in ("self", "cls")]
                    if called and params and isinstance(call.args[0], ast.Name) \
                            and call.args[0].id in params:
                        wrappers.add((module, function[0]))
        return references, wrappers, functions

    def test_every_reference_to_a_lock_helper_is_listed(self):
        """A reference to a helper not listed in ``CALLERS``, listed but made twice, or a wrapper
        not listed in ``HELPERS`` fails; so does a listed site or helper that no longer exists."""
        references, wrappers, functions = self.scan()
        unlisted = {site: lines for site, lines in references.items()
                    if site not in self.CALLERS or len(lines) > 1}
        self.assertEqual(unlisted, {}, "a lock helper is used where the inventory does not say "
                                       "which lock: list each site once in CALLERS with why")
        self.assertEqual(wrappers - set(self.HELPERS), set(), "wrappers: list them in HELPERS")
        self.assertEqual(set(self.CALLERS) - set(references), set(), "stale CALLERS entries")
        self.assertEqual(set(self.HELPERS) - functions, set(), "stale HELPERS entries")

    def test_every_runtime_builder_with_an_argument_is_a_helper(self):
        """A ``LockInventory.RUNTIME`` builder that takes an argument either has its callers
        inventoried (``HELPERS``) or is listed in ``PLACED`` with why the argument cannot move it."""
        functions = {}
        for root in self.ROOTS:
            for path in sorted(Path(root).rglob("*.py")):
                module = ".".join(path.relative_to(Path(root).parent).with_suffix("").parts)
                for node, scope, _ in self.scopes(ast.parse(path.read_text())):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        name = f"{scope}.{node.name}".removeprefix("<module>.")
                        functions[(module, name)] = [a.arg for a in node.args.args + node.args
                                                     .posonlyargs if a.arg not in ("self", "cls")]
        builders = {(module, scope) for module, scope, _ in test_backup.LockInventory.RUNTIME
                    if functions.get((module, scope))}
        self.assertEqual(builders - set(self.HELPERS) - set(self.PLACED), set())
        self.assertEqual(set(self.PLACED) - builders, set(), "stale PLACED entries")

    def test_the_issue_probe_a_new_caller_from_another_module_fails(self):
        """#2707's probe, through the enforcing test on a copy of the package: a new caller of
        ``observer.lock_path`` in ``ci_fix`` (which already calls ``observer._lock``) turns it red;
        so does one in a script reaching ``ledger.claim_lock`` under another name."""
        self.assertTrue(self.probed("diaktoros/ci_fix.py", "\n\ndef review_probe(st_dir):\n"
                                    "    return observer.lock_path(st_dir / 'new-ledger')\n", TEST))
        self.assertTrue(self.probed("scripts/lock_probe.py",
                                    "from diaktoros.state.ledger import claim_lock as beside\n"
                                    "LOCK = beside('/state/new.sqlite')\n", TEST))

    def test_a_second_caller_in_a_listed_scope_fails(self):
        """An entry covers one occurrence (as in #2618): a listed scope that calls the helper again
        fails, beside the same place or another (the place is in the key, so an edit to it fails)."""
        for place in ("st.observations", "st_dir / 'new-ledger'"):
            self.assertTrue(self.probed("diaktoros/ci_fix.py", "\n\ndef _identity(st, st_dir):\n"
                                        f"    return observer._lock({place})\n", TEST), place)

    def test_a_function_passing_its_place_on_is_a_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "diaktoros"
            package.mkdir()
            (package / "observer.py").write_text("def lock_path(path):\n    return path\n")
            (package / "other.py").write_text(
                "from . import observer\n"
                "def mine(where, name):\n    return observer.lock_path(where)\n"
                "def fixed(where):\n    return observer.lock_path('/x')\n")
            references, wrappers, _ = self.scan((package,))
        self.assertEqual(wrappers, {("diaktoros.other", "mine")})
        self.assertEqual(set(references), {("diaktoros.other", "mine", "observer.lock_path", "where"),
                                           ("diaktoros.other", "fixed", "observer.lock_path", "'/x'")})


if __name__ == "__main__":
    unittest.main()
