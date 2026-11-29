"""The #515 seat-prompt scans that tests/test_prompt_sinks.py runs: ``builders`` and ``scan``
find every function that renders an isolated seat prompt, and ``launch_sinks`` every place a
prompt is handed to a seat, with whether it comes from a listed builder. It lives outside tests/
so a test of it runs against the scan of the tree it is in, not a copy brought along with the
test."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
READERS = ("issue_facts.section", "issue_facts.comments_section")


def _called(node) -> set[str]:
    """Dotted names (``a.b``) and bare names called anywhere inside ``node``."""
    out = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                out.add(f"{fn.value.id}.{fn.attr}")
            elif isinstance(fn, ast.Attribute):
                out.add(fn.attr)
            elif isinstance(fn, ast.Name):
                out.add(fn.id)
    return out


def builders(source: str, where: str) -> dict[str, bool]:
    """Every function in ``source`` that renders a seat prompt (calls ``render_isolated``),
    keyed ``where::name``, mapped to whether it calls the shared reader."""
    out = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name != "render_isolated":
            calls = _called(node)
            if "prompts.render_isolated" in calls or "render_isolated" in calls:
                out[f"{where}::{node.name}"] = any(r in calls for r in READERS)
    return out


def scan() -> dict[str, bool]:
    """``builders`` over every module of the package, so a builder anywhere is found."""
    found = {}
    for path in sorted((ROOT / "diaktoros").rglob("*.py")):
        found.update(builders(path.read_text(), str(path.relative_to(ROOT))))
    return found


def _call_name(call) -> str:
    """The bare name a call calls: ``f`` for ``f(...)`` and ``a.b.f(...)``."""
    fn = call.func
    return fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""


# Binds a name to a value no scan can follow: a parameter, a loop or ``with`` target, a
# comprehension's, an ``except … as``, an import, or an annotation with no value.
_UNKNOWN = ast.Constant(None)


class _Element(ast.expr):
    """Element ``index`` of what ``call`` returns (a name unpacked from it, or ``f(...)[i]``)."""
    _fields = ()

    def __init__(self, call, index: int):
        super().__init__()
        self.key = f"{_call_name(call)}[{index}]"


def _assigned(fn) -> dict[str, list]:
    """``name -> [value, ...]`` for every way ``fn`` binds a name: ``=`` (see ``_bind``),
    ``+=`` (its right side), ``:=``, an annotated ``=``, and ``_UNKNOWN`` for every binding
    whose value is not an expression here (#2737), a parameter included: what the caller passed
    is not a sourced prompt (#2803 review F1)."""
    out: dict[str, list] = {}
    for node in ast.walk(fn):
        pairs = []
        if isinstance(node, ast.arg):
            out.setdefault(node.arg, []).append(_UNKNOWN)
        elif isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
            pairs = [(node.target, node.value or _UNKNOWN)]
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            pairs = [(node.target, _UNKNOWN)]
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            pairs = [(node.optional_vars, _UNKNOWN)]
        elif isinstance(node, ast.ExceptHandler) and node.name:
            out.setdefault(node.name, []).append(_UNKNOWN)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                out.setdefault((alias.asname or alias.name).split(".")[0], []).append(_UNKNOWN)
        for target, value in pairs:
            _bind(target, value, out)
    return out


def _bind(target, value, out: dict) -> None:
    """Bind ``target``'s names: an unpacked name gets its own element of a literal tuple or of
    a call's return (``_Element``), else ``_UNKNOWN``, never the whole value (#2803 review F4:
    a builder's call beside hand-built text would vouch for it). An attribute or subscript
    target binds no local name."""
    if isinstance(target, ast.Name):
        out.setdefault(target.id, []).append(value)
    elif isinstance(target, ast.Starred):
        _bind(target.value, _UNKNOWN, out)
    elif isinstance(target, (ast.Tuple, ast.List)):
        elts = value.elts if isinstance(value, (ast.Tuple, ast.List)) else None
        starred = any(isinstance(e, ast.Starred) for e in (*(elts or ()), *target.elts))
        paired = elts is not None and len(elts) == len(target.elts) and not starred
        for i, element in enumerate(target.elts):
            _bind(element, elts[i] if paired else _Element(value, i) if isinstance(
                value, ast.Call) and not starred else _UNKNOWN, out)


def _sourced(expr, assigned: dict, helpers: set, names: set, depth: int = 0) -> bool:
    """Whether the prompt ``expr`` comes from a listed builder (``names``): it calls one, or a
    package function every return of which is sourced (``helpers``, e.g. ``_verdict_prompt``),
    or reads a launch's ``.prompt`` (its ``_Launch`` is itself a checked sink), or is a local
    name every binding of which is one of these (#2737: one branch is not enough), or element
    ``i`` of a call whose callee's every return has a sourced element there (review F4)."""
    stack = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Call) \
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
            node = _Element(node.value, node.slice.value)   # ``f(...)[i]``: that element only
        if isinstance(node, _Element) and node.key in helpers:
            return True
        stack.extend(() if isinstance(node, _Element) else ast.iter_child_nodes(node))
        if isinstance(node, ast.Call) and _call_name(node) in names | helpers:
            return True
        if isinstance(node, ast.Attribute) and node.attr == "prompt" \
                and isinstance(node.value, ast.Name) and node.value.id == "launch":
            return True
        if isinstance(node, ast.Name) and node.id in assigned and depth < 4 \
                and all(_sourced(value, assigned, helpers, names, depth + 1)
                        for value in assigned[node.id]):
            return True
    return False


def _own(fn):
    """The nodes of ``fn``'s own scope: a nested function, lambda or class is not walked, so its
    ``return`` is not ``fn``'s."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _exits(body: list) -> bool:
    """Whether ``body`` never runs off its end: it ends in a ``return`` or ``raise``, or in an
    ``if``/``with``/``try`` every way through which does. Anything else (a loop, a ``match``)
    may fall through to an implicit ``return None``."""
    last = body[-1] if body else None
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    if isinstance(last, ast.If):
        return _exits(last.body) and _exits(last.orelse)
    if isinstance(last, (ast.With, ast.AsyncWith)):
        return _exits(last.body)
    if isinstance(last, ast.Try):
        return _exits(last.finalbody) or ((_exits(last.body) or _exits(last.orelse))
                                          and all(_exits(h.body) for h in last.handlers))
    return False


def _helpers(functions: list, names: set) -> set[str]:
    """The package functions that hand back a sourced prompt on every path (#2737): each calls a
    listed builder or helper, has a ``return``, can't fall off its end or yield, and every
    ``return`` has a value ``_sourced`` accepts (``name[i]``: element ``i`` of the tuple every
    ``return`` is). Grown to a fixpoint, so a helper of a helper counts and a cycle with no
    builder at its root never does; a name is a helper only if every function of it is."""
    by_name: dict[str, list] = {}
    for fn in functions:
        by_name.setdefault(fn.name, []).append(fn)
    helpers: set[str] = set()
    while True:
        grown = {key for name, fns in by_name.items()
                 for key, index in ((name, None), *((f"{name}[{i}]", i) for i in range(
                     max(_widths(fns) or {0})))) if key not in helpers | names
                 and all(_hands_back(fn, helpers, names, index) for fn in fns)}
        if not grown:
            return helpers
        helpers |= grown


def _widths(fns) -> set[int]:   # the lengths of the tuples ``fns`` return
    return {len(n.value.elts) for fn in fns for n in _own(fn)
            if isinstance(n, ast.Return) and isinstance(n.value, (ast.Tuple, ast.List))}


def _hands_back(fn, helpers: set, names: set, index: int | None = None) -> bool:
    """Whether every way out of ``fn`` returns a sourced prompt (see ``_helpers``), or, with
    ``index``, a tuple of one length with a sourced prompt there. A whole tuple is no prompt."""
    own = list(_own(fn))
    returns = [node for node in own if isinstance(node, ast.Return)]
    called = names | {h.split("[")[0] for h in helpers}
    if not returns or not _exits(fn.body) or any(isinstance(n, (ast.Yield, ast.YieldFrom))
                                                 for n in own) or not any(
            isinstance(n, ast.Call) and _call_name(n) in called for n in own):
        return False
    assigned, tuples = _assigned(fn), [isinstance(r.value, (ast.Tuple, ast.List)) for r in returns]
    if index is None:
        return not any(tuples) and all(
            ret.value is not None and _sourced(ret.value, assigned, helpers, names)
            for ret in returns)
    if not all(tuples) or len(_widths([fn])) != 1 or any(
            isinstance(e, ast.Starred) for r in returns for e in r.value.elts):
        return False
    return all(_sourced(r.value.elts[index], assigned, helpers, names) for r in returns)


def _sink_prompt(call):
    """The prompt a call hands to a seat, or None: ``_Launch``'s first argument (what the worker
    launches) or ``run_turn``'s ``prompt=`` (the sandbox itself)."""
    name, keyword = _call_name(call), None
    if name not in ("_Launch", "run_turn"):
        return None
    keyword = next((k.value for k in call.keywords if k.arg == "prompt"), None)
    return call.args[0] if name == "_Launch" and call.args else keyword


def launch_sinks(trees: dict, names: set) -> dict[str, bool]:
    """Every place in ``trees`` (``where -> ast.Module``) a prompt is handed to a seat, keyed
    ``where::function::line``, mapped to whether that prompt comes from a listed builder. This
    finds a seat prompt however it is built, not only through ``render_isolated`` (#515 review
    F2, round 2)."""
    functions = [node for tree in trees.values() for node in ast.walk(tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    helpers = _helpers(functions, names)
    out = {}
    for where, tree in trees.items():
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(fn):
                prompt = _sink_prompt(call) if isinstance(call, ast.Call) else None
                if prompt is not None:
                    out[f"{where}::{fn.name}::{call.lineno}"] = _sourced(prompt, _assigned(
                        fn), {h for h in helpers if h.split("[")[0] != fn.name}, names)
    return out


def package_trees() -> dict:
    """Every module of the package and its scripts, parsed."""
    return {str(path.relative_to(ROOT)): ast.parse(path.read_text())
            for top in ("diaktoros", "scripts") for path in sorted((ROOT / top).rglob("*.py"))}
