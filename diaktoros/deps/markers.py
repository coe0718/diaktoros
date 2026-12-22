"""The Python a sandbox runs, and what a lock's conditions say about it (#669 step 4, #3201).

A Python lock is written for every system at once: a package may be needed only on Windows, or
only before Python 3.11. Those conditions are environment markers (``sys_platform == "win32"``)
and version ranges (``>=3.10``). ``Target`` is the one interpreter and system asked about.

``may_hold`` answers True, False or None. **None is "cannot be told from here"**: a condition on
the kernel's release, or on an extra. A caller keeps what may be needed, so only a definite False
leaves a package out. The one exception is the ``never`` a caller gives: extras it knows are not
asked for. uv writes a lock's conflicting groups and extras that way
(``extra == 'group-7-project-old'``), and only the lock that declares them can say so: anywhere
else that is an extra like any other.

The text is a pull request's. It is bounded, matched by a fixed grammar and never evaluated as
code; one that does not fit is a ``MarkerRefused``.
"""
from __future__ import annotations

from dataclasses import dataclass
import operator
import re

MAX_MARKER = 8192
MAX_DEPTH = 40
_TOKEN = re.compile(r"\s*(?:(?P<paren>[()])|(?P<text>\"[^\"]*\"|'[^']*')"
                    r"|(?P<op>===|<=|>=|==|!=|~=|<|>)|(?P<word>[A-Za-z_][A-Za-z0-9_.]*))")
_VERSION = re.compile(r"v?(?:(\d{1,9})!)?(\d{1,9}(?:\.\d{1,9}){0,9})"
                      r"(?:[-_.]?(a|b|c|rc|alpha|beta|pre|preview|post|dev)[-_.]?(\d{0,9}))?"
                      r"(?:[-_.]?dev\d{0,9})?\Z", re.IGNORECASE | re.ASCII)
_RELEASE = re.compile(r"\d{1,9}(?:\.\d{1,9}){0,9}\Z", re.ASCII)   # bounded as ``_VERSION`` is
_STAGES = {"dev": -4, "a": -3, "alpha": -3, "b": -2, "beta": -2, "c": -1, "rc": -1, "pre": -1,
           "preview": -1, "post": 1}
_COMPARE = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
            "==": operator.eq, "!=": operator.ne}
_FLIPPED = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}
_VERSIONS = frozenset({"python_version", "python_full_version", "implementation_version"})


class MarkerRefused(ValueError):
    """A marker that is not in the grammar, or is too long or too deep."""


@dataclass(frozen=True)
class Target:
    """One CPython on one Linux: ``python`` in full (``3.12.7``), ``machine`` as the kernel says
    it (``x86_64``), and the system's glibc, or None on one without it (musl)."""
    python: str
    machine: str = "x86_64"
    glibc: tuple[int, int] | None = (2, 28)

    @property
    def minor(self) -> int:
        """The Y of CPython 3.Y."""
        return int(self.python.split(".")[1])

    def value(self, name: str) -> str | None:
        """A marker variable's value here; None when it cannot be told."""
        return {
            "python_version": ".".join(self.python.split(".")[:2]),
            "python_full_version": self.python, "implementation_version": self.python,
            "os_name": "posix", "os.name": "posix",
            "sys_platform": "linux", "sys.platform": "linux", "platform_system": "Linux",
            "platform_machine": self.machine, "platform.machine": self.machine,
            "platform_python_implementation": "CPython", "python_implementation": "CPython",
            "platform.python_implementation": "CPython", "implementation_name": "cpython",
        }.get(name)


def may_hold(marker: str, target: Target, never: frozenset[str] = frozenset()) -> bool | None:
    """Whether ``marker`` holds on ``target``, with none of the extras in ``never``; None when
    that cannot be told."""
    if not isinstance(marker, str) or len(marker) > MAX_MARKER:
        raise MarkerRefused("not a marker, or too long")
    reader = _Reader(marker, target, never)
    held = reader.either(0)
    if reader.at < len(reader.tokens):
        raise MarkerRefused("text after the marker")
    return held


class _Reader:
    """A marker's tokens, read left to right: ``or`` of ``and`` of comparisons and groups."""

    def __init__(self, marker: str, target: Target, never: frozenset[str]):
        self.target, self.never, self.at = target, never, 0
        self.tokens: list[tuple[str, str]] = []
        marker, position = marker.rstrip(), 0
        while position < len(marker):
            found = _TOKEN.match(marker, position)
            if found is None:
                raise MarkerRefused("not in the marker grammar")
            self.tokens.append((found.lastgroup, found[found.lastgroup]))
            position = found.end()

    def next(self) -> tuple[str, str]:
        if self.at >= len(self.tokens):
            raise MarkerRefused("the marker ends early")
        self.at += 1
        return self.tokens[self.at - 1]

    def takes(self, word: str) -> bool:
        if self.at < len(self.tokens) and self.tokens[self.at][1] == word \
                and self.tokens[self.at][0] != "text":
            self.at += 1
            return True
        return False

    def either(self, depth: int) -> bool | None:
        held = self.both(depth)
        while self.takes("or"):
            other = self.both(depth)
            held = True if True in (held, other) else None if None in (held, other) else False
        return held

    def both(self, depth: int) -> bool | None:
        held = self.one(depth)
        while self.takes("and"):
            other = self.one(depth)
            held = False if False in (held, other) else None if None in (held, other) else True
        return held

    def one(self, depth: int) -> bool | None:
        if self.takes("("):
            if depth >= MAX_DEPTH:
                raise MarkerRefused("too many nested groups")
            held = self.either(depth + 1)
            if not self.takes(")"):
                raise MarkerRefused("a group that does not end")
            return held
        left, comparison, right = self.next(), self.comparison(), self.next()
        if {left[0], right[0]} != {"word", "text"}:
            raise MarkerRefused("not a comparison of a variable with a string")
        if left[0] == "word":
            return self.compare(left[1], comparison, right[1][1:-1], False)
        return self.compare(right[1], comparison, left[1][1:-1], True)

    def comparison(self) -> str:
        kind, text = self.next()
        if kind == "op" or (kind, text) == ("word", "in"):
            return text
        if (kind, text) == ("word", "not") and self.takes("in"):
            return "not in"
        raise MarkerRefused("not a comparison")

    def compare(self, name: str, comparison: str, text: str, text_first: bool) -> bool | None:
        if name == "extra" and text in self.never and comparison in ("==", "!="):
            return comparison == "!="
        value = self.target.value(name)
        if value is None:
            return None
        if comparison in ("in", "not in"):
            inside = text in value if text_first else value in text
            return inside if comparison == "in" else not inside
        if name in _VERSIONS:
            if text_first:
                comparison = _FLIPPED.get(comparison, comparison)
            return _satisfies(value, comparison, text)
        if comparison in ("==", "===", "!="):
            return (value == text) == (comparison != "!=")
        return None                                    # an order of names: nobody means it


def _key(version: str) -> tuple | None:
    """A version as something to compare (trailing zeros do not count), or None."""
    found = _VERSION.match(version.strip())
    if found is None:
        return None
    release = [int(part) for part in found[2].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    stage = _STAGES[found[3].lower()] if found[3] else 0
    return int(found[1] or 0), tuple(release), stage, int(found[4] or 0)


def _satisfies(version: str, comparison: str, wanted: str) -> bool | None:
    """One version comparison; None when ``wanted`` is not a version."""
    wanted = wanted.strip()
    if comparison == "===":
        return version == wanted
    if wanted.endswith(".*") and comparison in ("==", "!="):
        if not _RELEASE.match(wanted[:-2]):
            return None
        parts = wanted[:-2].split(".")
        have = (version.split(".") + ["0"] * len(parts))[:len(parts)]
        return ([int(part) for part in have] == [int(part) for part in parts]) \
            == (comparison == "==")
    mine, theirs = _key(version), _key(wanted)
    if mine is None or theirs is None:
        return None
    if comparison == "~=":
        parts = re.match(r"\d+(?:\.\d+)*", wanted)
        if parts is None or "." not in parts[0]:
            return None
        return mine >= theirs and bool(
            _satisfies(version, "==", parts[0].rsplit(".", 1)[0] + ".*"))
    return _COMPARE[comparison](mine, theirs)


def python_allowed(requires_python: str | None, target: Target) -> bool:
    """Whether a file's ``Requires-Python`` admits the target; pip ignores one it cannot read."""
    if not isinstance(requires_python, str) or len(requires_python) > MAX_MARKER:
        return True
    for part in requires_python.split(","):
        found = re.match(r"\s*(===|<=|>=|==|!=|~=|<|>)\s*(\S+)\s*\Z", part)
        if found and _satisfies(target.python, found[1], found[2]) is False:
            return False
    return True
