"""#1419 / #2996 review F5: a failed rebind rolls back to what it read under the rebind lock.

Each rebinder snapshots the registry entries (and the loop config) its rollback restores. Read
before it took the lock, that snapshot could predate a heal or another rebind that finished in
between, and a failed record then put the stale entry back over it: the live route and its record
disagreed until some later sweep, and a completed rebind was undone. The snapshots are read under
the lock now.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_route_rebind  # noqa: E402
from diaktoros import route_intent, route_rebind  # noqa: E402
from diaktoros.cli import set_routes  # noqa: E402

SOURCES = ("routes.route", "routes.all_routes")


class Rollback(unittest.TestCase):
    setUp = test_route_rebind.Race.setUp
    live = test_route_rebind.Race.live

    def test_a_failed_rebind_does_not_undo_a_heal_that_ran_before_its_lock(self):
        data = json.loads(self.subs.read_text())
        data["widgets-obs"]["deliver"] = "slack"         # a native edit for the heal to undo
        self.subs.write_text(json.dumps(data))
        real = route_rebind.rebinding

        @contextlib.contextmanager
        def heal_first(loop):
            self.assertTrue(route_intent.heal(self.loop))   # a sweep lands just before the lock
            with real(loop):
                yield

        updated = {**self.loop, "observer": {**self.loop["observer"], "profile": "lookout",
                                             "deliver": "telegram"}}
        with mock.patch.object(route_rebind, "rebinding", heal_first), \
                mock.patch.object(route_intent, "record", side_effect=OSError("disk full")), \
                mock.patch.object(set_routes.cli_common, "_install_shims", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(set_routes.Refused):
            set_routes.observer_route(self.loop, updated, {}, {"route": "widgets-obs",
                                                               "deliver": "telegram"}, True)
        self.assertEqual(self.live("widgets-obs")["deliver"], "discord")
        self.assertEqual(route_intent.load(self.loop)["widgets-obs"]["deliver"], "discord")
        self.assertEqual(route_intent.heal(self.loop), [])

    def test_a_failed_recreation_keeps_a_route_a_heal_put_back(self):
        """``apply --recreate-routes`` read its missing routes before the lock; one a heal put
        back since is restored as the lock saw it, record kept, not removed with the rest."""
        from diaktoros import prompts, routes
        from diaktoros.cli import route_sync
        previous = {"widgets-obs": routes.route("widgets-obs"), "widgets-new": None}
        for name in previous:                           # the recreation, before it failed
            routes.new_route(name, profile="watcher", prompt=prompts.OBSERVER,
                             events=["pull_request"], script="observe.py", deliver="telegram",
                             deliver_only=True, host=test_route_rebind.HOST)
        route_sync._take_back(self.loop, list(previous), previous, sorted(previous))
        self.assertEqual(self.live("widgets-obs")["deliver"], "discord")
        self.assertIn("widgets-obs", route_intent.load(self.loop))
        self.assertIsNone(routes.route("widgets-new"))
        self.assertEqual(route_intent.heal(self.loop), [])


def _reads(node) -> bool:
    return any(isinstance(n, ast.Call) and (ast.unparse(n.func) in SOURCES or (
        isinstance(n.func, ast.Attribute) and n.func.attr == "read_bytes")) for n in ast.walk(node))


def stale_snapshots(root: pathlib.Path) -> list[str]:
    """Each name a function binds to a registry or file read outside its rebind lock and then
    uses inside it: a rollback snapshot that can predate a heal or another rebind."""
    found = []
    for path in sorted(root.rglob("*.py")):
        for function in ast.walk(ast.parse(path.read_text())):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            held = [node for node in ast.walk(function) if isinstance(node, ast.With) and any(
                isinstance(item.context_expr, ast.Call)
                and ast.unparse(item.context_expr.func) == "route_rebind.rebinding"
                for item in node.items)]
            inside = {id(node) for block in held for node in ast.walk(block)}
            before = {name.id for node in ast.walk(function)
                      if isinstance(node, (ast.Assign, ast.AnnAssign)) and id(node) not in inside
                      and node.value is not None and _reads(node.value)
                      for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
                      for name in ast.walk(target) if isinstance(name, ast.Name)}
            used = {node.id for block in held for node in ast.walk(block)
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
            found += [f"{path.relative_to(root.parent)}:{function.name}:{name}"
                      for name in sorted(before & used)]
    return found


class Snapshots(unittest.TestCase):
    def test_no_rebinder_restores_a_snapshot_read_before_its_lock(self):
        self.assertEqual(stale_snapshots(ROOT / "diaktoros"), [])

    def test_the_check_sees_a_snapshot_read_before_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "diaktoros"
            root.mkdir()
            (root / "probe.py").write_text(
                "def rebind(name, path):\n"
                "    existing, config = routes.route(name), path.read_bytes()\n"
                "    with route_rebind.rebinding({}):\n"
                "        routes.restore_entries({name: existing})\n"
                "        restore(path, config)\n"
                "def fresh(name):\n"
                "    with route_rebind.rebinding({}):\n"
                "        existing = routes.route(name)\n"
                "        routes.restore_entries({name: existing})\n")
            self.assertEqual(stale_snapshots(root),
                             ["diaktoros/probe.py:rebind:config", "diaktoros/probe.py:rebind:existing"])


if __name__ == "__main__":
    unittest.main()
