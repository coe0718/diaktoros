"""The bindings the #515 prompt scan (``prompt_scan``) follows: ``assigned`` maps each local
name of a function to every value it is bound to, so a name is sourced only when all of them
are (#2737), a parameter or other unknown binding never is (#2803 review F1), and an unpacked
name gets its own element, never the whole value (review F4)."""
import ast


# Binds a name to a value no scan can follow: a parameter, a loop or ``with`` target, a
# comprehension's, an ``except … as``, an import, or an annotation with no value.
UNKNOWN = ast.Constant(None)
# The key under which ``assigned`` lists the names used other than as ``name[constant]``.
ESCAPED = "*escaped"


class Element(ast.expr):
    """Element ``index`` of ``value`` (a name unpacked from it, or ``value[index]``)."""
    _fields = ()

    def __init__(self, value, index):
        super().__init__()
        self.value, self.index = value, index


def assigned(fn) -> dict[str, list]:
    """``name -> [value, ...]`` for every way ``fn`` binds a name: ``=`` (see ``bind``),
    ``+=`` (its right side), ``:=``, an annotated ``=``, and ``UNKNOWN`` for every binding
    whose value is not an expression here (#2737), a parameter and a match capture included
    (``case p``, ``case [*p]``, ``case {**p}``, #2806): what the caller passed or the subject
    held is not a sourced prompt (#2803 review F1). Under ``ESCAPED``: every name loaded other than
    as ``name[constant]``, so a container that is changed (``x[1] = ...``, ``x.insert``, ``del
    x[1]``), aliased or passed on is never read by element (review F7)."""
    out: dict[str, list] = {}
    for node in ast.walk(fn):
        pairs = []
        if isinstance(node, ast.arg):
            out.setdefault(node.arg, []).append(UNKNOWN)
        elif isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
            pairs = [(node.target, node.value or UNKNOWN)]
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            pairs = [(node.target, UNKNOWN)]
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            pairs = [(node.optional_vars, UNKNOWN)]
        elif isinstance(node, ast.ExceptHandler) and node.name:
            out.setdefault(node.name, []).append(UNKNOWN)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:   # #2806
            out.setdefault(node.name, []).append(UNKNOWN)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            out.setdefault(node.rest, []).append(UNKNOWN)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                out.setdefault((alias.asname or alias.name).split(".")[0], []).append(UNKNOWN)
        for target, value in pairs:
            bind(target, value, out)
    read = {id(s.value) for s in ast.walk(fn) if isinstance(s, ast.Subscript)
            and isinstance(s.ctx, ast.Load) and isinstance(s.slice, ast.Constant)}
    out[ESCAPED] = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)
                    and isinstance(n.ctx, ast.Load) and id(n) not in read}
    return out


def bind(target, value, out: dict) -> None:
    """Bind ``target``'s names: an unpacked name gets its own element (of a literal tuple, else
    an ``Element``; ``UNKNOWN`` past a starred one), never the whole value (#2803 review F4:
    a builder's call beside hand-built text would vouch for it). An attribute or subscript
    target binds no local name."""
    if isinstance(target, ast.Name):
        out.setdefault(target.id, []).append(value)
    elif isinstance(target, ast.Starred):
        bind(target.value, UNKNOWN, out)
    elif isinstance(target, (ast.Tuple, ast.List)):
        elts = value.elts if isinstance(value, (ast.Tuple, ast.List)) else None
        starred = any(isinstance(e, ast.Starred) for e in (*(elts or ()), *target.elts))
        paired = elts is not None and len(elts) == len(target.elts) and not starred
        for i, element in enumerate(target.elts):
            bind(element, elts[i] if paired else UNKNOWN if starred else Element(value, i), out)
