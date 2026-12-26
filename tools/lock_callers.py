"""The lock-caller inventory that ``tests/test_lock_callers.py`` enforces (#2707).

``LockInventory`` (``tests/test_backup.py``) reads the places that *build* a ``*.lock`` name, not
the places that call a builder: ``observer.lock_path(st_dir / "new-ledger")`` from another module
stayed green while backup archived the unregistered ``new-ledger.lock`` it made. So each helper
that puts its lock beside a path its caller gives is listed in ``HELPERS``, and every reference to
one (a call, or the helper passed on as a value) is a site in ``CALLERS``, keyed ``(module,
qualified scope, helper, place argument)`` and covering one occurrence, as ``RUNTIME`` covers one
builder (#2618). ``tools/lock_scopes.py`` resolves each name by lexical scope (review F2).

It sits here, outside ``tests/``, so the host's base-failure proof (``change_proof``, which
copies a PR's test paths onto the base) runs the regression tests against the base's inventory
and not this one (#1973, #2536 review F1; review F1 on #2985). Standard library only.
"""
from __future__ import annotations

import ast
from functools import lru_cache
from pathlib import Path

from lock_scopes import bindings, frames, function_of, resolve

# Functions whose first argument is the place their lock goes beside, keyed (module, qualname).
# A function that passes a parameter of its own on to one is a helper too (a wrapper).
HELPERS = {
    ("diaktoros.observer", "lock_path"): "builds <ledger>.lock beside the ledger it is given",
    ("diaktoros.observer", "_lock"): "flocks lock_path(path)",
    ("diaktoros.observer", "_record"): "takes _lock(path)",
    ("diaktoros.routes", "_registry_lock"): "flocks <registry>.lock and Hermes's own "
                                             "registry lock, both beside the registry",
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
    ("diaktoros.config_refused", "_locked"): "its argument is a wait in seconds; the lock is "
                                             "always beside the host's config-refusal record",
}

OBSERVED = "the loop's ledger, st.observations: registered by observer (lock_path(OBSERVATIONS_FILE))"
SUBS = "the route registry, routes.subs_path(): beside it in the host directory, not a state dir"
CLAIMS = "a reviewer ledger: its claim lock is registered in ledger.CLAIMS_LOCKS"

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
        CLAIMS,
    ("diaktoros.run_supervisor.intake", "RunIntake.submit",
     "run_supervisor.shadow_owing.claim_lock", "self.db"): CLAIMS,
    ("diaktoros.run_supervisor.shadow_owing", "claim_lock", "state.ledger.claim_lock", "db"):
        "the wrapper shadow_owing.claim_lock",
}


# A module that holds a helper (or a package above one) used as a value, not to reach a name in
# it: passed on, assigned, kept in a default or read with ``getattr``, its helpers are reached
# under a name the scan cannot follow (review F4). So is one, or a helper, imported into a class
# body, where it becomes an attribute (``self.obs.lock_path``), keyed by the name it binds. Each such reference is listed here, keyed
# ``(module, qualified scope, expression)``, with why it reaches no helper; none is needed today.
ESCAPES: dict = {}


def _modules(roots):
    """``(module, package, source)`` for each ``.py`` file under ``roots``."""
    for root in roots:
        for path in sorted(Path(root).rglob("*.py")):
            parts = path.relative_to(Path(root).parent).with_suffix("").parts
            package = ".".join(parts[:-1])
            yield package if parts[-1] == "__init__" else ".".join(parts), package, path.read_text()


def _exposed(full, names, holders):
    """Whether ``full`` reaches past a helper (``lock_path.__wrapped__``) or into a module holding
    one by a dunder (``observer.__dict__``): either hands the helper on as a value (review F6)."""
    parts = full.split(".")
    return any(".".join(parts[:depth]) in names
               or (".".join(parts[:depth]) in holders and parts[depth].startswith("__"))
               for depth in range(1, len(parts)))


def _params(function):
    """Every parameter a caller can fill, of any kind: positional, keyword-only, ``*args`` and
    ``**kwargs`` (#2990), so a function handing any of them to a helper is a wrapper. A method's
    receiver counts too: called through its class (``W.wrap(path)``), or under a decorator the
    scan cannot resolve (``@builtins.staticmethod``), the first parameter is the caller's, and a
    receiver handed on whole is caller-chosen anyway (#2993 review F4). A false red, never a
    false green: a method passing ``self.db`` passes an attribute, not the parameter."""
    args = function.args
    return [a.arg for a in (args.posonlyargs + args.args + [args.vararg] + args.kwonlyargs
                            + [args.kwarg]) if a]


def taking(functions, builders):
    """The ``LockInventory.RUNTIME`` builders that take an argument (``scan``'s ``functions``):
    each must be a helper or ``PLACED`` (#2993 review F2)."""
    return {builder for builder in builders if functions.get(builder)}


def scan(roots, helpers=HELPERS):
    """``(references, wrappers, functions, escapes)``: each helper reference's site with its line
    numbers; each function passing one of its own parameters as a helper's place; every function
    defined, with its parameters; each bare reference to a module holding a helper, or a package
    above one."""
    references, wrappers, functions, escapes = {}, set(), {}, {}
    for module, package, source in _modules(roots):
        found, wrapping, defined, escaping = _scan_file(module, package, source, frozenset(helpers))
        for whole, part in ((references, found), (escapes, escaping)):
            for key, lines in part.items():
                whole.setdefault(key, []).extend(lines)
        wrappers |= wrapping
        functions.update(defined)
    return references, wrappers, functions, escapes


@lru_cache(maxsize=4096)
def _scan_file(module, package, source, helpers):
    """``scan`` for one module, cached by its text: the probes copy the whole tree and change one
    file, so the rest are read once per run, not twice per probe (CI's job time limit)."""
    names = {f"{owner}.{name}" for owner, name in helpers}
    holders = {".".join(owner.split(".")[:depth]) for owner, _ in helpers
               for depth in range(1, owner.count(".") + 2)}
    references, wrappers, functions, escapes = {}, set(), {}, {}
    tree = ast.parse(source)
    table = bindings(tree, module, package)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node, chain, scope in frames(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[(module, f"{scope}.{node.name}".removeprefix("<module>."))] = _params(node)
        if isinstance(node, ast.ClassDef):    # an import there is a class attribute, which
            for name, targets in table.get(node, {}).items():   # ``self.obs`` reaches
                if any(t and (t in names | holders or _exposed(t, names, holders))
                       for t in targets):
                    site = (module, f"{scope}.{node.name}".removeprefix("<module>."), name)
                    escapes.setdefault(site, []).append(node.lineno)
        if not (isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load)
                and not isinstance(parents.get(node), ast.Attribute)):
            continue
        head, _, rest = ast.unparse(node).partition(".")
        if not head.isidentifier():
            continue
        fulls = {".".join(filter(None, (target, rest)))
                 for target in resolve(table, chain, head) if target}
        if any(full in holders or _exposed(full, names, holders) for full in fulls):
            escapes.setdefault((module, scope, ast.unparse(node)), []).append(node.lineno)
        found = sorted(fulls & names)
        if not found:
            continue
        call = parents.get(node)
        called = isinstance(call, ast.Call) and call.func is node and (call.args or call.keywords)
        # The place is the first argument, by position or else by keyword (``path=...``,
        # review F8). A function passing a parameter of its own there is a wrapper; with no
        # positional argument, in any keyword (a false red, never a false green).
        first = (call.args or call.keywords)[0] if called else None
        place = ast.get_source_segment(source, first) if called else None
        key = (module, scope, found[0].removeprefix("diaktoros."), place)
        references.setdefault(key, []).append(node.lineno)
        function = function_of(chain)
        passed = ([] if not called else [k.value for k in call.keywords] if not call.args
                  else [call.args[0].value if isinstance(call.args[0], ast.Starred)
                        else call.args[0]])
        if function and any(isinstance(a, ast.Name) and a.id in _params(function)
                            for a in passed):
            wrappers.add((module, scope))
    return references, wrappers, functions, escapes


def problems(roots, helpers=HELPERS, callers=CALLERS, escapes=None):
    """What the enforcing test fails on, by kind: references not listed in ``callers`` (or listed
    but made twice), wrappers not in ``helpers``, module escapes not in ``ESCAPES``, and stale
    entries in any of them."""
    listed = ESCAPES if escapes is None else escapes
    references, wrappers, functions, found = scan(roots, helpers)
    return {
        "escapes": {site: lines for site, lines in found.items()
                    if site not in listed or len(lines) > 1},
        "stale escapes": set(listed) - set(found),
        "unlisted": {site: lines for site, lines in references.items()
                     if site not in callers or len(lines) > 1},
        "wrappers": wrappers - set(helpers),
        "stale callers": set(callers) - set(references),
        "stale helpers": set(helpers) - set(functions),
    }
