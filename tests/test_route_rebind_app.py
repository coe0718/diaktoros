"""#1419 / #2996 review F1: a rebind of an App's route, shared by every loop the App delivers for.

The route is one registry entry recorded in each sharing loop's intent record (#1239). A rebind
through one loop, with another loop's heal landing between its registry write and its record, had
that heal put the old entry back (the lock was per loop), and the rebinder then recorded the old
entry as live. Even without the race, the other loop's record kept the old entry, and its next
sweep undid the rebind. The rebind lock is the host's, and a rebinder's record is every sharing
loop's.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import config, prompts, route_intent, route_rebind, routes  # noqa: E402

HOST = "https://gateway.example"
APP = "dk-app-acme-reader"


class SharedAppRoute(unittest.TestCase):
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
        self.a, self.b = ({"id": name, "repo": f"acme/{name}", "host": HOST,
                           "state_dir": str(root / name), "ingress": "app-webhook",
                           "ingress_app": "acme-reader[bot]"} for name in ("widgets", "gadgets"))
        self.assertEqual(config.app_route(self.a), config.app_route(self.b))
        patcher = mock.patch.object(route_intent.config, "all_loops", return_value=[self.a, self.b])
        patcher.start()
        self.addCleanup(patcher.stop)
        written = self.write(["pull_request"])
        for loop in (self.a, self.b):
            route_intent.record(loop, {APP: written})

    def write(self, events):
        return routes.new_route(APP, profile="default", prompt=prompts.APP_EVENTS, events=events,
                                script="gate_app.py", deliver="discord", host=HOST)

    def live(self):
        return json.loads(self.subs.read_text())[APP]

    def test_a_rebind_through_one_loop_is_not_undone_by_the_others_heal(self):
        events = ["pull_request", "pull_request_review"]
        with route_rebind.rebinding(self.a):
            self.write(events)
            during = route_intent.heal(self.b)          # the other loop's sweep lands here
            self.assertEqual(self.live()["events"], events)
            route_intent.record_live(self.a, [APP])
        [line] = during
        self.assertIn("rebind is under way: NOT restored", line)
        for loop in (self.b, self.a):                   # both records hold the rebind now
            self.assertEqual(route_intent.load(loop)[APP]["events"], events)
            self.assertEqual(route_intent.heal(loop), [])
        self.assertEqual(self.live()["events"], events)

    def test_a_failed_share_is_rolled_back_with_the_registry(self):
        """Round 2, F4: the rebinder's own record was written before a sharing loop's failed, and
        the caller's rollback restored only the registry, so the rebinder's heal put the failed
        rebind back. Every record written is now put back before ``record`` raises."""
        old = ["pull_request"]
        real = route_intent._write

        def write(target, loop, entries, written=None):
            if loop["id"] == "gadgets":
                raise OSError("disk full")
            return real(target, loop, entries, written)

        with route_rebind.rebinding(self.a), \
                mock.patch.object(route_intent, "_write", write):
            previous = routes.route(APP)
            self.write(["pull_request", "issues"])
            with self.assertRaisesRegex(OSError, "disk full"):
                route_intent.record_live(self.a, [APP])
            routes.restore_entries({APP: previous})   # the caller's rollback (set, apply)
        for loop in (self.a, self.b):
            self.assertEqual(route_intent.load(loop)[APP]["events"], old)
        for loop in (self.a, self.b):
            self.assertEqual(route_intent.heal(loop), [])
        self.assertEqual(self.live()["events"], old)

    def test_a_put_back_that_fails_names_the_record_left_ahead(self):
        real_write, real_atomic = route_intent._write, route_intent.atomic_write

        def write(target, loop, entries, written=None):
            if loop["id"] == "gadgets":
                raise OSError("disk full")
            return real_write(target, loop, entries, written)

        def atomic(target, data, **kwargs):
            if isinstance(data, bytes):                 # only the put-back writes bytes
                raise OSError("read-only")
            return real_atomic(target, data, **kwargs)

        with mock.patch.object(route_intent, "_write", write), \
                mock.patch.object(route_intent, "atomic_write", atomic), \
                self.assertRaisesRegex(route_intent.IntentError,
                                       "could NOT put back .*widgets.*restore them by hand"):
            self.write(["pull_request", "issues"])
            route_intent.record_live(self.a, [APP])

    def test_a_sharing_record_unreadable_just_then_fails_the_rebind(self):
        """Round 8, F10: a sharing record that could not be read was skipped, so the rebind went
        through with that record still holding the old entry; once it read again, that loop's
        heal put the old entry back over the rebind. Now ``record`` fails, and the caller rolls
        the registry back with the records."""
        old, real = ["pull_request"], route_intent.load

        def load(loop):
            if loop["id"] == "gadgets":
                raise route_intent.IntentError("gadgets record is unreadable (EIO)")
            return real(loop)

        with route_rebind.rebinding(self.a), mock.patch.object(route_intent, "load", load):
            previous = routes.route(APP)
            self.write(["pull_request", "issues"])
            with self.assertRaisesRegex(route_intent.IntentError, "gadgets.*unreadable"):
                route_intent.record_live(self.a, [APP])
            routes.restore_entries({APP: previous})   # the caller's rollback (set, apply)
        for loop in (self.a, self.b):                   # the read works again from here
            self.assertEqual(route_intent.load(loop)[APP]["events"], old)
        for loop in (self.b, self.a, self.b):
            self.assertEqual(route_intent.heal(loop), [], loop["id"])
        self.assertEqual(self.live()["events"], old)

    def test_a_loop_whose_record_lacks_the_route_is_not_given_it(self):
        """Sharing brings a record up to the rebind; it never adds a route the record lacks
        (that loop's own heal adopts it, or the operator moved it off the App)."""
        route_intent.forget(self.b, [APP])
        with route_rebind.rebinding(self.a):
            self.write(["pull_request", "issues"])
            route_intent.record_live(self.a, [APP])
        self.assertNotIn(APP, route_intent.load(self.b) or {})


if __name__ == "__main__":
    unittest.main()
