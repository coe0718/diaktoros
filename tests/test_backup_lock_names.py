"""The plugin's lock names are found when a file is first classified, not on import (#3607).

Importing ``backup`` used to scan the package and import every module that registers a lock.
Only a backup that lists files needs the names. They are still found the same way and are whole
before the first file is classified by one: ``_load_writers`` returns only once every writer is
imported, and its answer is kept for the process.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli  # noqa: E402
from diaktoros.state import backup  # noqa: E402

PLUGIN = Path(backup.__file__).resolve().parents[1]


def writers() -> set[str]:
    """The modules whose source registers a lock, as ``_load_writers`` finds them."""
    found = set()
    for path in PLUGIN.rglob("*.py"):
        parts = path.relative_to(PLUGIN).with_suffix("").parts
        if parts[-1] != "__main__" and "register_lock(" in path.read_text(errors="replace"):
            parts = parts[:-1] if parts[-1] == "__init__" else parts
            if parts and parts not in (("util",), ("state", "backup")):
                found.add("diaktoros." + ".".join(parts))
    return found


def fresh(code: str) -> dict:
    """Run ``code`` in a new interpreter that has imported nothing of the plugin; what it prints."""
    done = subprocess.run([sys.executable, "-P", "-c", "import json, sys, pathlib\n"
                           "sys.path.insert(0, sys.argv[1])\n" + code, str(PLUGIN.parent)],
                          capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": ""})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


class OnImport(unittest.TestCase):
    def test_importing_backup_neither_scans_the_package_nor_imports_a_writer(self):
        seen = fresh(
            "def refuse(*a, **k): raise AssertionError('the package was scanned')\n"
            "pathlib.Path.rglob = refuse\n"
            "from diaktoros.state import backup\n"
            "from diaktoros import util\n"
            "print(json.dumps({'modules': sorted(m for m in sys.modules if m.startswith('diaktoros')),"
            " 'names': sorted(util.LOCK_NAMES)}))")
        loaded = set(seen["modules"])
        unloaded = writers() - loaded
        self.assertGreater(len(unloaded), 5, "most writers are not imported by the import alone")
        self.assertLess(len(seen["names"]), len(backup._load_writers()))

    def test_the_first_classification_has_every_name_and_every_writer_loaded(self):
        """Jeremy's condition on #3607: the names are whole before the first file is classified
        by one. The size of a lock-named file is asked only after its name was looked up, so
        what is registered at that moment is what the lookup had."""
        seen = fresh(
            "import tempfile\n"
            "from diaktoros.state import backup, backup_walk\n"
            "from diaktoros import util\n"
            "before, at_lookup, real = sorted(util.LOCK_NAMES), [], backup_walk.size\n"
            "def size(path, error):\n"
            "    at_lookup.append(sorted(util.LOCK_NAMES))\n"
            "    return real(path, error)\n"
            "backup_walk.size = size\n"
            "root = pathlib.Path(tempfile.mkdtemp())\n"
            "(root / 'state.lock').touch(); (root / 'user.lock').touch()\n"
            "first = backup._transient(root / 'state.lock', root)\n"
            "print(json.dumps({'first': first, 'user': backup._transient(root / 'user.lock', root),"
            " 'before': before, 'at_lookup': at_lookup, 'names': sorted(backup._load_writers()),"
            " 'modules': sorted(m for m in sys.modules if m.startswith('diaktoros'))}))")
        self.assertIs(seen["first"], True, "an empty file of a writer's lock name is scaffolding")
        self.assertIs(seen["user"], False, "a user's lock file is state")
        self.assertEqual(writers() - set(seen["modules"]), set())
        self.assertLess(len(seen["before"]), len(seen["names"]), "the import alone knew fewer")
        self.assertEqual(seen["at_lookup"], [seen["names"]], "whole at the first lookup")
        self.assertEqual(set(seen["names"]), set(backup._load_writers()), "as this process has them")
        self.assertGreaterEqual(len(seen["names"]), 21)

    def test_a_file_below_the_root_needs_no_names_and_loads_none(self):
        seen = fresh(
            "from diaktoros.state import backup\n"
            "root = pathlib.Path('/nowhere')\n"
            "deeper = backup._transient(root / 'artifacts' / 'state.lock', root)\n"
            "print(json.dumps({'deeper': deeper, 'asked': backup._load_writers.cache_info().misses}))")
        self.assertEqual(seen, {"deeper": False, "asked": 0})


class Once(tb.Base):
    def test_the_package_is_scanned_once_for_a_process(self):
        backup._load_writers()
        with mock.patch.object(Path, "rglob", side_effect=AssertionError("scanned again")), \
                mock.patch.object(backup.importlib, "import_module",
                                  side_effect=AssertionError("imported again")):
            code, text = self.run_cmd(cli.cmd_backup, out=str(self.root / "b.tar.gz"))
            self.assertEqual(code, 0, text)
            self.assertIs(backup._load_writers(), backup._load_writers())


class AWriterThatDoesNotImport(tb.Base):
    def test_the_backup_is_refused_by_name_and_the_next_one_tries_again(self):
        """The failure used to come from ``import backup`` itself. It is a refusal in words now,
        at the backup that needs the names, and it is not kept."""
        real = backup.importlib.import_module

        def broken(name, package=None):
            if name == ".observer":
                raise ImportError("no module named yaml")
            return real(name, package)
        backup._load_writers.cache_clear()
        self.addCleanup(backup._load_writers)
        (self.state / "state.lock").touch()
        out = self.root / "b.tar.gz"
        with mock.patch.object(backup.importlib, "import_module", broken):
            code, text = self.run_cmd(cli.cmd_backup, out=str(out))
        self.assertEqual(code, 2, text)
        self.assertEqual(text.strip(), "cannot back up: cannot tell which files are the plugin's own "
                                       "locks: observer does not import (ImportError: no module "
                                       "named yaml)")
        self.assertFalse(out.exists())
        code, text = self.run_cmd(cli.cmd_backup, out=str(out))
        self.assertEqual(code, 0, text)


if __name__ == "__main__":
    unittest.main()
