"""The block subset of YAML the workflow time-limit guard reads (#2752), checked as text: the
tests are stdlib-only, so no YAML parser.

``workflow_jobs`` walks a workflow's jobs line by line; it is right only for a workflow written
the way it reads one. ``unreadable`` says why a workflow is not, so the guard fails closed on
structure rather than matching YAML spellings one by one (an escaped ``"runs\\u002don"`` key in
flow style passed the ``runs-on`` cross-check). The subset: no character a parser may break a
line on or reject; a column-0 root of bare, unique keys with one ``jobs:`` heading a block
mapping; under it, jobs at two spaces and each job's keys at four, no job or job key twice; and
every line under ``jobs`` read whole: no flow mapping, no anchor, alias or tag, no complex,
escaped or flow key, and no quoted scalar or flow sequence that runs on to the next line (whose
next lines could pass for a job's ``timeout-minutes``). A block scalar's text is skipped. Valid
YAML outside the subset is reported too, a false red to rewrite in the subset, never a pass.
"""
from __future__ import annotations

import re

# The top-level ``jobs`` key, bare or with a comment after it.
JOBS = re.compile(r"^jobs:\s*(?:#.*)?$")
# What a YAML parser may read as a line break, or reject, where ``str.splitlines`` and this reader
# might not agree: every control character but tab, LF and CR, a BOM, and U+2028 and U+2029.
ODD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufeff\u2028\u2029]")
TOP_KEY = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*:(?:\s|$)")
BLOCK_HEADER = re.compile(r"[|>][+-]?\s*(?:#.*)?$")
# A node may not start with these under ``jobs``: a flow mapping, a node property or alias, a
# reserved indicator.
NOT_READ = {"{": "a flow mapping", "}": "a flow mapping", "!": "a tag", "&": "an anchor",
            "*": "an alias", "%": "a reserved indicator", "@": "a reserved indicator",
            "`": "a reserved indicator", "?": "a complex key", ":": "a complex key"}


class Unreadable(ValueError):
    """A line under ``jobs`` outside the subset the reader walks."""


def _quoted(body: str, i: int) -> tuple[int, bool]:
    """One past the quote closing the scalar that opens at ``body[i]``, and whether it holds an
    escape. A scalar that runs on to the next line is unreadable: its next lines are text."""
    quote, j, escaped = body[i], i + 1, False
    while j < len(body):
        if quote == '"' and body[j] == "\\":
            j, escaped = j + 2, True
        elif body[j] == quote and quote == "'" and body[j + 1:j + 2] == "'":
            j += 2
        elif body[j] == quote:
            return j + 1, escaped
        else:
            j += 1
    raise Unreadable("a quoted scalar that runs on to the next line")


def _flow(body: str, i: int) -> int:
    """One past the ``]`` closing the flow sequence that opens at ``body[i]``: scalars only, on
    this line (a flow mapping, a pair or a property inside it is unreadable)."""
    depth, j, start = 0, i, True
    while j < len(body):
        char = body[j]
        if char in " \t":
            j += 1
            continue
        if char == "#" and body[j - 1] in " \t":
            break
        if start and char in "\"'":
            j, start = _quoted(body, j)[0], False
            if body[j:].lstrip(" \t")[:1] == ":":
                raise Unreadable("a pair inside a flow sequence")
            continue
        if char == ":" and body[j + 1:j + 2] in ("", " ", "\t", ",", "]"):
            raise Unreadable("a pair inside a flow sequence")
        if char in NOT_READ and (start or char in "{}"):
            raise Unreadable(NOT_READ[char])
        depth += {"[": 1, "]": -1}.get(char, 0)
        start = char in "[,"
        j += 1
        if depth == 0:
            return j
    raise Unreadable("a flow sequence that runs on to the next line")


def _node(body: str, i: int) -> tuple[int, str]:
    """The end of the node at ``body[i:]`` (after spaces) and its kind: ``empty`` (nothing or a
    comment), ``block`` (a block scalar's header), ``plain``, ``quoted``, ``escaped`` (double-
    quoted with an escape) or ``flow`` (a one-line flow sequence)."""
    while body[i:i + 1] in (" ", "\t"):
        i += 1
    char, rest = body[i:i + 1], body[i + 1:i + 2]
    if char in ("", "#"):
        return len(body), "empty"
    if char in NOT_READ and not (char in "?:" and rest not in ("", " ", "\t")):
        raise Unreadable(NOT_READ[char])
    if char in "|>":
        if not BLOCK_HEADER.match(body, i):
            raise Unreadable("a block scalar header it cannot read")
        return len(body), "block"
    if char in "\"'":
        end, escaped = _quoted(body, i)
        return end, "escaped" if escaped else "quoted"
    if char == "[":
        return _flow(body, i), "flow"
    if char == "-" and rest in ("", " ", "\t"):
        raise Unreadable("a sequence entry where a value goes")
    j = i
    while j < len(body) and not (body[j] == "#" and body[j - 1] in " \t") \
            and not (body[j] == ":" and body[j + 1:j + 2] in ("", " ", "\t")):
        j += 1
    return len(body[:j].rstrip(" \t")), "plain"


def _line(body: str) -> tuple[str | None, int | None]:
    """A line under ``jobs`` (after its indent): its key, if it has one (unquoted), and the offset
    above which the next lines are a block scalar's text, if it opens one."""
    i = 0
    while body[i:i + 1] == "-" and body[i + 1:i + 2] in ("", " ", "\t"):
        i += 1
        while body[i:i + 1] in (" ", "\t"):
            i += 1
    key, (end, kind) = None, _node(body, i)
    after = body[end:].lstrip(" \t")
    if kind != "empty" and after[:1] == ":" and (kind != "plain" or after[1:2] in ("", " ", "\t")):
        if kind in ("flow", "escaped"):        # "runs-on" is runs-on to a parser (#2752)
            raise Unreadable("an escaped key" if kind == "escaped" else "a flow key")
        text = body[i:end].strip()
        key = text[1:-1].replace("''", "'") if kind == "quoted" else text
        end, kind = _node(body, end + len(body[end:]) - len(after) + 1)
        after = body[end:].lstrip(" \t")
    if after and not (after[0] == "#" and len(after) < len(body[end:])):
        raise Unreadable("more than one node on a line")
    return key, i if kind == "block" else None


def _jobs_block(lines: list[str]) -> None:
    """Raise ``Unreadable`` unless the ``jobs`` block is in the subset the reader walks: jobs at two
    spaces, each job's keys at four, no job or job key twice, and every line read whole."""
    text_above, previous, names, keys = None, None, set(), set()
    for line in lines:
        indent = len(line) - len(line.lstrip(" "))
        if not line.strip() or (text_above is not None and indent > text_above):
            continue                                  # blank, or a block scalar's text
        text_above = None
        if line.lstrip(" ").startswith("#"):
            continue
        if line[indent] == "\t":
            raise Unreadable("a tab in an indent")
        if indent < 2 or indent == 3 or (previous is None and indent != 2) \
                or (previous == 2 and indent > 4):
            raise Unreadable(f"a line indented {indent} where the jobs or their keys go")
        key, block = _line(line[indent:])
        if indent == 2:
            name = key if key is not None else line.strip()
            if name in names:
                raise Unreadable(f"job {name} twice")
            names, keys = names | {name}, set()
        elif indent == 4 and key is not None:
            if key in keys:
                raise Unreadable(f"{key} twice in one job")
            keys.add(key)
        text_above, previous = (indent + block if block is not None else None), indent
    if previous is None:
        raise Unreadable("no job under jobs")


def unreadable(text: str) -> str | None:
    """Why the workflow is outside the subset the line reader walks, or None (#2752)."""
    if ODD.search(text):
        return "a character a YAML parser may break a line on, or reject"
    lines = text.splitlines()
    keyed = [(n, line) for n, line in enumerate(lines)
             if line.strip() and not line.lstrip().startswith("#")]
    if not keyed or keyed[0][1][0] in " \t":
        return "the root is not a mapping at column 0"
    top = [(n, line) for n, line in keyed if not line.startswith(" ")]
    names = [match.group(1) if (match := TOP_KEY.match(line)) else None for _, line in top]
    if None in names:
        return f"line {top[names.index(None)][0] + 1}: a top-level key that is not a bare name"
    if len(set(names)) != len(names) or names.count("jobs") != 1:
        return "the top-level keys are not unique, with one jobs"
    at = names.index("jobs")
    if not JOBS.match(top[at][1].rstrip()):
        return "the top-level jobs is not a block mapping"
    end = top[at + 1][0] if at + 1 < len(top) else len(lines)
    try:
        _jobs_block(lines[top[at][0] + 1:end])
    except Unreadable as exc:
        return str(exc)
    return None
