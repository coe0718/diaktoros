"""The audit guards' per-file cache (``_audit_trees``): reused, re-keyed and released (#3069).

``Writers`` used to re-parse and re-bind every scanned file for each of the guards' subtests, and
the cache that stops that also has to go when the guard modules end: kept, its trees slowed every
later module in the same CI shard past the job's limit. These count the cache's own work, so no
timing is involved: a repeat ``Writers`` adds no parse, binding or index; a changed text redoes
that file only; a changed module set re-binds every file and re-parses none; a rebind from
another file still fails the guard with warm caches; and both modules that build ``Writers`` drop
the caches when they end.
"""
import _home_guard  # noqa: F401
import unittest

import _audit_trees
import test_audit_guard_constants
import test_audit_vocabulary
from _audit_writers import Unresolved, Writers

_CONST = "ALLOWED_3069 = ('reviewer',)\n"
_WRITER = ("def write_const_3069(loop, role):\n    if role not in ALLOWED_3069:\n"
           "        raise ValueError(role)\n"
           "    _audit(loop, 'acme/w', 1, 'a' * 40, '', role, 'review', 'x')\n")
SOURCES = [('synthetic.py', _CONST + _WRITER), ('other.py', "x = 1\n")]
CACHES = {'parse': _audit_trees.parse, 'bindings': _audit_trees._file_bindings,
          'index': _audit_trees.index}


def work():
    """How many times each cache has computed rather than reused."""
    return {name: cached.cache_info().misses for name, cached in CACHES.items()}


def added(before):
    return {name: count - before[name] for name, count in work().items()}


class AuditTrees(unittest.TestCase):
    def setUp(self):
        _audit_trees.forget()
        self.addCleanup(_audit_trees.forget)

    def test_a_repeated_writers_reuses_every_file(self):
        before = work()
        first = Writers(SOURCES).written()
        self.assertEqual(added(before), {'parse': 2, 'bindings': 2, 'index': 2})
        before = work()
        self.assertEqual(Writers(SOURCES).written(), first)
        self.assertEqual(added(before), {'parse': 0, 'bindings': 0, 'index': 0})
        self.assertEqual(first[0], {'reviewer'})

    def test_a_changed_text_redoes_that_file_only(self):
        Writers(SOURCES)
        before = work()
        Writers([SOURCES[0], ('other.py', "x = 2\n")])
        self.assertEqual(added(before), {'parse': 1, 'bindings': 1, 'index': 1})

    def test_a_changed_module_set_rebinds_every_file_and_reparses_none(self):
        Writers(SOURCES)
        before = work()
        Writers(SOURCES + [('third.py', "y = 2\n")])
        # The new file is parsed and indexed once; every file's bindings are keyed on the set.
        self.assertEqual(added(before), {'parse': 1, 'bindings': 3, 'index': 1})

    def test_a_rebind_from_another_file_still_fails_with_warm_caches(self):
        self.assertEqual(Writers(SOURCES).written()[0], {'reviewer'})   # control, and warm
        rebind = "import synthetic\nsynthetic.ALLOWED_3069 = ('intruder',)\n"
        with self.assertRaises(Unresolved):
            Writers([SOURCES[0], ('other.py', rebind)]).written()
        self.assertEqual(Writers(SOURCES).written()[0], {'reviewer'})   # nothing kept from it

    def test_both_guard_modules_drop_the_caches_when_they_end(self):
        for module in (test_audit_guard_constants, test_audit_vocabulary):
            with self.subTest(module.__name__):
                Writers(SOURCES)
                self.assertTrue(all(cached.cache_info().currsize for cached in CACHES.values()))
                self.assertIs(module.tearDownModule, _audit_trees.forget)
                module.tearDownModule()
                self.assertEqual({name: cached.cache_info().currsize
                                  for name, cached in CACHES.items()},
                                 {'parse': 0, 'bindings': 0, 'index': 0})


if __name__ == '__main__':
    unittest.main()
