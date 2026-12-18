"""A change proof's per-test results, taken from unittest's result object, not its text (#2865).

``unittest_log.parse`` reads ``unittest -v`` text, which the tests being judged can write too, and
no reading of that text can tell a forged transcript of a run from a real one. So where the host
starts the run itself (a change proof, a reproduction proof) the ids run through ``RUNNER``
instead of ``python -m unittest -v``: the same loader, runner and output, plus a result class that
records each test's outcome as unittest reports it (``ok``, ``FAIL``, ``ERROR``, ``skipped``, the
vocabulary of ``unittest_log``; a failed subtest fails its test, as there).

The record reaches the host on the run's own output, as one line signed with a key only this run
was given: ``key()`` is fresh per run, the host passes it on the runner's stdin, and the runner
reads it and closes stdin before it imports a single test. A test can print a line of the same
shape, but not one that verifies, so ``read`` takes the last record whose signature checks and
ignores the rest. With no such record (a test that ended the process, or closed its output)
there are no results at all: falling back to the text would hand the verdict back to whatever
the tests printed.

Not proof against code that goes looking for the key in the runner's memory: it narrows the
forgery from "print a line" to "attack the runner", as the issue asks. CI logs are not covered:
the host does not start those runs (``ci_tests.read`` says so where its results are used).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets

MARK = "diaktoros-unittest-results:"
_SIGNATURE = re.compile(r"[0-9a-f]{64}")

# Run inside the sandbox as ``python -c RUNNER <ids>``: stdlib only, no host code imported.
RUNNER = r'''
import hashlib, hmac, json, os, re, sys, unittest
KEY = sys.stdin.buffer.readline().strip()
sys.stdin.close()
MARK = __MARK__
RANK = {"skipped": 0, "ok": 1, "FAIL": 2, "ERROR": 3}
RESULTS = {}
def put(test, word):
    if isinstance(test, unittest.case._SubTest):
        test = test.test_case
    name = test.id()
    if not isinstance(test, unittest.TestCase):    # setUpClass (mod.Class), a module fixture
        held = re.fullmatch(r"\w+ \((.+)\)", name)
        name = held.group(1) if held else name
    if RANK[word] >= RANK.get(RESULTS.get(name), -1):
        RESULTS[name] = word
class Result(unittest.TextTestResult):
    def addSuccess(self, test):
        super().addSuccess(test); put(test, "ok")
    def addFailure(self, test, err):
        super().addFailure(test, err); put(test, "FAIL")
    def addError(self, test, err):
        super().addError(test, err); put(test, "ERROR")
    def addSkip(self, test, reason):
        super().addSkip(test, reason); put(test, "skipped")
    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err); put(test, "skipped")
    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test); put(test, "FAIL")
    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            put(test, "FAIL" if issubclass(err[0], test.failureException) else "ERROR")
try:
    unittest.main(module=None, argv=["unittest", *sys.argv[1:]], exit=False,
                  testRunner=unittest.TextTestRunner(resultclass=Result, verbosity=2))
finally:
    body = json.dumps(RESULTS, sort_keys=True)
    sign = hmac.new(KEY, body.encode(), hashlib.sha256).hexdigest()
    sys.stdout.flush(); sys.stderr.flush()
    os.write(1, ("\n%s %s %s\n" % (MARK, sign, body)).encode())
'''.replace("__MARK__", repr(MARK), 1)


class Output(str):
    """A run's output, its record taken out, with ``results``: the verified record's
    ``{id: word}``, or ``{}`` when no record verified."""
    results: dict[str, str]


def key() -> bytes:
    return secrets.token_hex(32).encode()


def read(output: str, run_key: bytes) -> Output:
    """``output`` without its verified record line, carrying the record's results (``{}`` with
    none). Lines that look like a record and do not verify stay in the text: a test printed them."""
    lines = output.split("\n")
    for index in range(len(lines) - 1, -1, -1):
        parts = lines[index].split(" ", 2)
        if len(parts) != 3 or parts[0] != MARK:
            continue
        if not _SIGNATURE.fullmatch(parts[1]):     # compare_digest raises on non-ASCII text
            continue
        good = hmac.new(run_key, parts[2].encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, parts[1]):
            continue
        try:
            results = json.loads(parts[2])
        except ValueError:
            continue
        if isinstance(results, dict) and all(
                isinstance(k, str) and v in ("ok", "FAIL", "ERROR", "skipped")
                for k, v in results.items()):
            out = Output("\n".join(lines[:index] + lines[index + 1:]))
            out.results = results
            return out
    out = Output(output)
    out.results = {}
    return out
