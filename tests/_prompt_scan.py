"""The #515 seat-prompt scans that tests/test_maintainer_pr_reviews.py runs: ``builders`` and
``scan`` find every function that renders an isolated seat prompt, and ``launch_sinks`` every
place a prompt is handed to a seat, with whether it comes from a listed builder."""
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


def _assigned(fn) -> dict[str, list]:
    """``name -> [value, ...]`` for every name ``fn`` assigns (each name of a tuple target maps
    to the whole value)."""
    out: dict[str, list] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        out.setdefault(name.id, []).append(node.value)
    return out


def _sourced(expr, assigned: dict, helpers: set, names: set, depth: int = 0) -> bool:
    """Whether the prompt ``expr`` comes from a listed builder (``names``): it calls one, or a
    package function that calls one (``helpers``, e.g. ``_verdict_prompt``), or reads a
    launch's ``.prompt`` (its ``_Launch`` is itself a checked sink), or is a local name assigned
    from one of these. A string built by hand, or by a function not listed, is not."""
    for node in ast.walk(expr):
        if isinstance(node, ast.Call) and _call_name(node) in names | helpers:
            return True
        if isinstance(node, ast.Attribute) and node.attr == "prompt" \
                and isinstance(node.value, ast.Name) and node.value.id == "launch":
            return True
        if isinstance(node, ast.Name) and node.id in assigned and depth < 4 \
                and any(_sourced(value, assigned, helpers, names, depth + 1)
                        for value in assigned[node.id]):
            return True
    return False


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
    helpers = {fn.name for fn in functions
               if any(isinstance(n, ast.Call) and _call_name(n) in names for n in ast.walk(fn))}
    out = {}
    for where, tree in trees.items():
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(fn):
                prompt = _sink_prompt(call) if isinstance(call, ast.Call) else None
                if prompt is not None:
                    out[f"{where}::{fn.name}::{call.lineno}"] = _sourced(
                        prompt, _assigned(fn), helpers - {fn.name}, names)
    return out


def package_trees() -> dict:
    """Every module of the package and its scripts, parsed."""
    return {str(path.relative_to(ROOT)): ast.parse(path.read_text())
            for top in ("diaktoros", "scripts") for path in sorted((ROOT / top).rglob("*.py"))}
