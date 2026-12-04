"""Read ``unittest -v`` output: which tests ran, and how each one ended.

``parse(log)`` gives ``{"mod.Class.test_x": "ok" | "FAIL" | "ERROR" | "skipped"}``. Split out of
``ci_tests`` (the size ratchet); ``ci_tests.parse`` is this function.

What unittest writes for a test:

* ``test_x (id) ... ok``: its id, then its result. A test that printed while it ran has its own
  output after ``... `` and the result alone on a later line.
* A test with a docstring is on two lines: its id alone, then the docstring's first line,
  `` ... `` and the result. Until #2862 neither line was read, so every documented test was missing.
* A subtest's line carries its parameters after the id, indented under its test.
* A CI log puts a timestamp before each line, ahead of the line's own indentation.

A running test can print any of these lines itself, and reading line by line cannot always tell.
Two different runs can print the same bytes above the summary: "test_a passed, a documented
test_b printed ``ok`` and failed" and "test_a printed all of that and failed". So the lines are
checked against the two things only unittest writes, after every test has finished (#2863 review):

* ``Ran N tests``, confirmed by the status line unittest writes right after it (``OK`` or
  ``FAILED (...)``); without one the line is a test's output. Each line that starts a test is
  counted. More starts than N means some of them
  were printed by a test, and nothing above the summary says which. That run's line-by-line
  results are then not used at all.
* The failure banners (``FAIL: test_x (id)``, each right after a rule of ``=``). unittest's status
  line says how many it wrote (``failures=a, errors=b``). When the run holds exactly that many,
  every one is unittest's, and a test named in one failed whatever its own lines say. When it
  holds any other number, one of them is a test's output or text inside a failure message, and
  none is used. Then what failed is not known from anything only unittest wrote, so no test in
  that run is reported as ok or as skipped.

So a pass is credited only in a run whose starts add up and whose failures are either none
(unittest says OK) or each named by a banner that is certainly its own. Any other run reports
failures and nothing else: no passes, no skips. A run with no summary
in the log (cut short) is read line by line, as it always was.

Not defended against: a test that prints a complete, consistent transcript of a run, its
``Ran N`` and status line included, with a count that matches what it printed. Code that goes
that far decides its own result anyway, by passing.
"""
from __future__ import annotations

import re

_ID = r"(test\w*) \(([\w.]+)\)"
_PLAIN = re.compile(rf"^{_ID}( \(.*\))? \.\.\. (ok|FAIL|ERROR|skipped\b.*)$")
_START = re.compile(rf"^{_ID}(?: \(.*\))? \.\.\.(?: |$)")
_HEAD = re.compile(rf"^{_ID}( \(.*\))?$")
_DOC = re.compile(r"^.* \.\.\.(?: (.*))?$")
_ALONE = re.compile(r"^(ok|FAIL|ERROR|skipped\b.*)$")
_BANNER = re.compile(r"^(FAIL|ERROR): (.+)$")
_BANNER_ID = re.compile(rf"^{_ID}(?: \(.*\))?$")
_RAN = re.compile(r"^Ran (\d+) tests? in ")
_STATUS = re.compile(r"^(?:OK|FAILED)\b(?: \((.*)\))?$")
_COUNT = re.compile(r"\b(failures|errors)=(\d+)")
_RULE = "=" * 70
# Where a test's output ends: a rule, a banner, the run summary.
_SUMMARY = re.compile(r"^(?:={20,}|-{20,}|(?:FAIL|ERROR): test)")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# Only a timestamp is taken off a line: "FIZZ ok" is not a result.
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
RANK = {"skipped": 0, "ok": 1, "FAIL": 2, "ERROR": 3}   # a test that ran beats a skip


def _name(test: str, where: str) -> str:
    return where if where.endswith("." + test) else f"{where}.{test}"


def _word(raw: str) -> str:
    return "skipped" if raw.startswith("skipped") else raw


def _worse(a, b):
    return b if a is None or (b is not None and RANK[b] >= RANK[a]) else a


class _Reader:
    """One pass over a log. ``out`` is every finished run's results; ``run`` the current one's."""

    def __init__(self) -> None:
        self.out: dict[str, str] = {}
        self.waiting = self.last = self.worst_sub = self.candidate = None
        self.sub_owns_bare = False      # a bare result word belongs to a documented subtest
        self._new_run()

    def _new_run(self) -> None:
        self.run: dict[str, str] = {}
        self.starts, self.ran = 0, None
        self.banners: list[tuple[str, str]] = []
        self.after_rule = False

    def _keep(self, into: dict, name: str, result: str) -> None:
        if RANK[result] >= RANK.get(into.get(name), -1):
            into[name] = result

    def settle(self) -> None:
        """The waiting test's result: the last one read for it, or its worst subtest's."""
        result = _worse(self.last, self.worst_sub)
        if self.waiting and result is not None:
            self._keep(self.run, self.waiting, result)
        self.waiting = self.last = self.worst_sub = None
        self.sub_owns_bare = False

    def start(self, name: str) -> None:
        self.settle()
        self.waiting = name
        self.starts += 1

    def result(self, raw: str, sub: bool) -> None:
        if sub:
            self.worst_sub = _worse(self.worst_sub, _word(raw))
        else:
            self.last = _word(raw)

    def close(self, status) -> None:
        """End a run at its status line, or at the log's end (``status`` None: no summary, so
        nothing to check the lines against and they stand)."""
        self.settle()
        results = self.run
        if status is not None:
            counts = {kind: int(n) for kind, n in _COUNT.findall(status.group(1) or "")}
            failed = counts.get("failures", 0) + counts.get("errors", 0)
            if self.starts > self.ran:
                results = {}            # lines unittest did not write, and no telling which
            if len(self.banners) == failed:
                # As many banners as unittest counted failures: every one is its own, and a
                # test named in one failed, whatever its lines say (it printed a result and a
                # rule, and its real result came after). One more than that and some banner is
                # a test's output or text inside a failure message, with no telling which, so
                # none is believed.
                for kind, text in self.banners:
                    found = _BANNER_ID.match(text)
                    if found:
                        self._keep(results, _name(*found.groups()), kind)
            elif failed:
                # unittest says something failed, and its banners cannot be told from text a
                # test wrote, so they cannot say what. A test that reads ok may be the one, and
                # nothing a test can print is allowed to settle that (counting the failures the
                # lines show was tried, and a test printed lines to be counted: round 7). So no
                # test in the run is credited with anything but a failure. A skip is not kept
                # either: a test can print `skipped 'x'` and a rule as easily as `ok`, and a
                # skip reads as "did not fail" to a change proof and to flake detection (#2866).
                results = {name: result for name, result in results.items()
                           if result in ("FAIL", "ERROR")}
        for name, result in results.items():
            self._keep(self.out, name, result)
        self._new_run()

    def _docstring(self, head, line: str) -> bool:
        """The line after an id alone: its docstring line, if it ends `` ... ``. unittest writes
        the two in one piece, so it is the docstring whatever else it looks like."""
        described = _DOC.match(line)
        if not described:
            return False
        sub = bool(head.group(3))
        if not sub:
            self.start(_name(head.group(1), head.group(2)))
        self.sub_owns_bare = sub
        result = _ALONE.match(described.group(1) or "")
        if result:
            self.result(result.group(1), sub)
        return True

    def feed(self, line: str) -> None:
        after_rule, self.after_rule = self.after_rule, line == _RULE
        if self.ran is not None:
            # unittest follows "Ran N" with a blank line and its status. Anything else there
            # means a test printed the "Ran N" line: it is output, the run goes on, and nothing
            # is settled or kept on its word (#2863 review, round 4).
            if not line:
                return
            status = _STATUS.match(line)
            if status:
                self.close(status)
                return
            self.ran = None
        head, self.candidate = self.candidate, None
        if head and self._docstring(head, line):
            return
        found = _HEAD.match(line)
        if found:
            # A subtest's id belongs under its own test. Any other id starts a test, which
            # unittest does only once the test before it has its result.
            name = _name(found.group(1), found.group(2))
            settled = self.waiting is None or self.last is not None or self.worst_sub is not None
            if self.waiting == name if found.group(3) else settled:
                self.candidate = found
            return
        plain = _PLAIN.match(line)
        if plain:
            if self.waiting != _name(plain.group(1), plain.group(2)):
                self.start(_name(plain.group(1), plain.group(2)))
            self.result(plain.group(4), bool(plain.group(3)))
            return
        begun = _START.match(line)
        if begun:
            self.start(_name(*begun.groups()))
            return
        ran = _RAN.match(line)
        if ran:
            self.ran = int(ran.group(1))    # provisional until the status line confirms it
            return
        banner = _BANNER.match(line)
        if banner and after_rule:
            self.banners.append((banner.group(1), banner.group(2)))
        if _SUMMARY.match(line):
            # unittest writes these only after the last test has its result. Before that, the
            # line is the waiting test's own output, and its result is still to come.
            if self.last is not None or self.worst_sub is not None:
                self.settle()
            return
        alone = _ALONE.match(line)
        if alone and self.waiting:
            self.result(alone.group(1), self.sub_owns_bare)


def parse(log: str) -> dict[str, str]:
    """Qualified test name (``mod.Class.test_x``) -> ``ok`` / ``FAIL`` / ``ERROR`` / ``skipped``.

    Tests sharing a method name in different classes or modules stay distinct. A test whose
    subtests failed is ``FAIL``/``ERROR``: its own line then carries no result, only theirs do. A
    test that logged while it ran gets unittest's result: the last one read for it before the next
    test or the summary. Across runs in one log, and for a test run twice, the worst result stands.
    How the lines are checked against unittest's own summary is this module's docstring."""
    reader = _Reader()
    for raw in ANSI.sub("", log or "").replace("\r", "").splitlines():
        reader.feed(STAMP.sub("", raw, count=1).strip())
    reader.close(None)
    return reader.out
