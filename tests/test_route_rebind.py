"""#1419: a route rebind's registry write and its intent record are one step to the self-heal.

A heal that ran between a rebind's registry write and its record saw a registry newer than the
record and put the old entry back. These tests run a real heal at that point and check it leaves
the rebind alone and says so (also through ``doctor --repair``), that a heal's adoption cannot
land over a rebind that ran beside it, and that every rebinder in the package holds the rebind
lock across the two. A rebind of an App's route shared by two loops: test_route_rebind_app.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import prompts, route_intent, route_rebind, routes  # noqa: E402
from diaktoros.cli import set_routes  # noqa: E402

HOST = "https://gateway.example"
RECORDERS = ("record", "record_live")


class Race(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.subs = root / "webhook_subscriptions.json"
        env = {"DIAKTOROS_SUBS": str(self.subs), "HERMES_HOME": str(root / "hermes"),
               "DIAKTOROS_CONFIG_DIR": str(root / "loops")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.loop = {"id": "widgets", "repo": "acme/widgets", "host": HOST,
                     "state_dir": str(root / "state"),
                     "observer": {"route": "widgets-obs", "profile": "watcher",
                                  "deliver": "discord"}}
        written = routes.new_route("widgets-obs", profile="watcher", prompt=prompts.OBSERVER,
                                   events=["pull_request"], script="observe.py",
                                   deliver="discord", deliver_only=True, host=HOST)
        route_intent.record(self.loop, {"widgets-obs": written})

    def live(self, name):
        return json.loads(self.subs.read_text())[name]

    def rebind(self, heal_with=None):
        """Rebind the observer route to a new profile through `set`'s own writer, with a heal
        (as the watchdog would run it, from the loop config on disk) just before its record."""
        self.updated = updated = {**self.loop, "observer": {**self.loop["observer"], "profile": "lookout",
                                             "deliver": "telegram"}}
        seen = {}
        real = route_intent.record

        def record(loop, entries, **kwargs):
            if heal_with is not None:
                seen["heal"] = route_intent.heal(heal_with)
                seen["live"] = self.live("widgets-obs")
            return real(loop, entries, **kwargs)

        after = {"route": "widgets-obs", "deliver": "telegram"}
        with mock.patch.object(route_intent, "record", record), \
                mock.patch.object(set_routes.cli_common, "_install_shims", return_value=True):
            self.assertTrue(set_routes.observer_route(self.loop, updated, {}, after, True))
        return seen

    def test_a_heal_during_a_rebind_leaves_the_new_route_in_place(self):
        seen = self.rebind(self.loop)
        [line] = seen["heal"]                           # left alone, and said so (#2996 F3)
        self.assertIn("widgets-obs", line)
        self.assertIn("rebind is under way: NOT restored", line)
        self.assertEqual(seen["live"]["deliver"], "telegram")
        self.assertEqual(seen["live"]["profile"], "lookout")
        # Recorded as rebound, so the next sweep (from the config ``set`` then writes) has
        # nothing to restore either.
        self.assertEqual(route_intent.heal(self.updated), [])
        self.assertEqual(self.live("widgets-obs")["profile"], "lookout")

    def test_a_heal_with_no_rebind_under_way_still_restores(self):
        """The lock keeps out only a heal that would split a rebind: a native edit is healed."""
        from diaktoros import route_rebind
        data = json.loads(self.subs.read_text())
        data["widgets-obs"]["deliver"] = "telegram"
        self.subs.write_text(json.dumps(data))
        self.assertTrue(route_intent.heal(self.loop))
        self.assertEqual(self.live("widgets-obs")["deliver"], "discord")
        with route_rebind.rebinding(self.loop), route_rebind.rebinding(self.loop):
            pass                                        # re-entrant within one thread
        with route_rebind.quiet() as free:
            self.assertTrue(free)                       # and released on the way out

    def test_an_adoption_cannot_land_over_a_rebind_beside_it(self):
        """#2996 F2: a heal adopts the routes its record lacks from its registry snapshot. A rebind
        that ran between that read and the adoption's write had its record overwritten with the
        snapshot, and the next sweep put the old route back. The heal now holds the lock from its
        first read, so the rebind waits for it and is recorded after."""
        route_intent.path(self.loop).unlink()           # no record: widgets-obs is adoptable
        real, ran = route_intent._adoptable, {}

        def adoptable(loop, registry, known):
            found = real(loop, registry, known)
            ran["thread"] = worker = threading.Thread(target=self.rebind)
            worker.start()
            worker.join(0.5)
            ran["waited"] = worker.is_alive()           # the rebind waits for the heal
            return found

        with mock.patch.object(route_intent, "_adoptable", adoptable):
            route_intent.heal(self.loop)
        ran["thread"].join(10)
        self.assertTrue(ran["waited"])
        self.assertFalse(ran["thread"].is_alive())
        recorded = route_intent.load(self.loop)["widgets-obs"]
        self.assertEqual((recorded["profile"], recorded["deliver"]), ("lookout", "telegram"))
        self.assertEqual(route_intent.heal(self.updated), [])
        self.assertEqual(self.live("widgets-obs")["deliver"], "telegram")

    def test_doctor_repair_names_a_sweep_a_rebind_held_up(self):
        """#2996 F3: a repair that found a rebind under way says so, not "nothing restored"; once
        the rebind lets go, the next one restores what it left unrecorded."""
        from diaktoros.cli import checks
        args = mock.Mock(loop="widgets", repair=True, offline=True, strict=False)
        out = io.StringIO()
        with mock.patch.object(checks.marked_loops, "loops_to_run", return_value=[self.loop]), \
                mock.patch.object(checks.gate_shims, "heal", return_value=[]), \
                mock.patch.object(checks.doctor, "check_loop", return_value=[]), \
                mock.patch.object(checks.doctor, "report", return_value=0), \
                contextlib.redirect_stdout(out):
            with route_rebind.rebinding(self.loop):     # a rebind that wrote and has not recorded
                data = json.loads(self.subs.read_text())
                data["widgets-obs"]["deliver"] = "telegram"
                self.subs.write_text(json.dumps(data))
                checks.cmd_doctor(args)
            self.assertIn("rebind is under way: NOT restored", out.getvalue())
            self.assertNotIn("nothing restored", out.getvalue())
            self.assertEqual(self.live("widgets-obs")["deliver"], "telegram")
            checks.cmd_doctor(args)
        self.assertEqual(self.live("widgets-obs")["deliver"], "discord")

    def test_doctor_repair_held_up_with_an_unreadable_file_does_not_say_clean(self):
        """#2996 round 2, F3: a held-up sweep that cannot read the registry or the record says so,
        never "routes match ... nothing restored"."""
        from diaktoros.cli import checks
        args = mock.Mock(loop="widgets", repair=True, offline=True, strict=False)
        record = route_intent.path(self.loop)
        for target, broken in ((self.subs, "[]"), (self.subs, "{"), (record, "{")):
            with self.subTest(target=target.name, broken=broken):
                good, out = target.read_text(), io.StringIO()
                with mock.patch.object(checks.marked_loops, "loops_to_run", return_value=[self.loop]), \
                        mock.patch.object(checks.gate_shims, "heal", return_value=[]), \
                        mock.patch.object(checks.doctor, "check_loop", return_value=[]), \
                        mock.patch.object(checks.doctor, "report", return_value=0), \
                        contextlib.redirect_stdout(out), route_rebind.rebinding(self.loop):
                    target.write_text(broken)
                    checks.cmd_doctor(args)
                target.write_text(good)
                self.assertIn("NOT checked or restored", out.getvalue())
                self.assertIn("rebind is under way", out.getvalue())
                self.assertNotIn("nothing restored", out.getvalue())


def _enclosing(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _holds_rebind(node, parents):
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.With) and any(
                isinstance(item.context_expr, ast.Call)
                and ast.unparse(item.context_expr.func) == "route_rebind.rebinding"
                for item in node.items):
            return True
    return False


class EveryRebinder(unittest.TestCase):
    def test_every_intent_record_outside_the_record_module_holds_the_rebind_lock(self):
        """A registry write is always followed by its record, so the record is where to look:
        any call recording a route's intent must sit inside ``route_rebind.rebinding``."""
        calls, bare = 0, []
        for path in sorted((ROOT / "diaktoros").rglob("*.py")):
            if path.name in ("route_intent.py", "route_rebind.py"):
                continue
            tree = ast.parse(path.read_text(), str(path))
            parents = _enclosing(tree)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in RECORDERS
                        and ast.unparse(node.func.value) == "route_intent"):
                    calls += 1
                    if not _holds_rebind(node, parents):
                        bare.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertGreaterEqual(calls, 9)
        self.assertEqual(bare, [])


if __name__ == "__main__":
    unittest.main()
