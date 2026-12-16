#!/usr/bin/env python3
"""#3162 review, round 2: the host notice never takes a route whose owner it can't establish
(F7), and a gate's sweep throttle counts only for the cause it was made for (F2).

F7. The destination is for the host whose loop config is refused, and that was the one case
its name check skipped: a loop file that doesn't load named nothing, so ``set`` wrote the
delivery-only notice route over that loop's reviewer route, and repairing the file left the
reviewer's webhook pointing at the notice adapter.

F2. The throttle's stamp was per repository: after one cause's sweep, a *changed* cause for the
same repository within the minute started none, and with no watchdog it was never announced.
"""
from __future__ import annotations
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_host_notice as hn  # noqa: E402
from diaktoros import (config, config_refused, host_notice, host_notice_route,  # noqa: E402
                       route_intent, routes)

HOST_ROUTE = hn.HOST_ROUTE


class RefusedLoop(hn.CliPaths):
    """A real ``init``, then its loop file stops loading: ``set`` must not take its routes."""
    for _name in [n for n in dir(hn.CliPaths) if n.startswith("test")]:      # not its base's
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        self.file = config.config_dir() / "widgets.json"
        self.good = self.file.read_text()
        self.seat_route = config.load_id("widgets")["seats"]["reviewer"]["route"]
        self.before = routes.route(self.seat_route)
        self.assertEqual((self.before["script"], bool(self.before.get("deliver_only"))),
                         ("gate_reviewer.py", False))

    def refuse(self, text=None):
        self.file.write_text(json.dumps({**json.loads(self.good), "rules": []})
                             if text is None else text)
        with self.assertRaises(config.ConfigError):
            config.load_id("widgets")

    def untouched(self, out):
        self.assertIsNone(self.destination(), out)
        self.assertEqual(routes.route(self.seat_route), self.before)
        self.file.write_text(self.good)                      # the repair
        config.load_id("widgets")
        self.assertEqual(routes.route(self.seat_route), self.before)

    def test_set_refuses_the_route_of_a_loop_that_does_not_load_and_its_repair_finds_it_whole(self):
        self.refuse()
        rc, out = self.run_cli(["set", "--host-notice-route", self.seat_route, "--host", self.GATEWAY])
        self.assertEqual(rc, 2, out)
        self.assertIn(f"route {self.seat_route!r} is named in widgets.json", out)
        self.untouched(out)

    def test_a_loop_file_that_cannot_be_read_at_all_refuses_every_name(self):
        for text in ("{not json", "[]", json.dumps({"seats": ["reviewer"]})):
            with self.subTest(text=text):
                self.refuse(text)
                rc, out = self.run_cli(["set", "--host-notice-route", HOST_ROUTE, "--host", self.GATEWAY])
                self.assertEqual(rc, 2, out)
                self.assertIn("can't tell whether route 'dk-host' is widgets.json's", out)
                self.assertIsNone(routes.route(HOST_ROUTE))
                self.untouched(out)

    def test_a_name_of_its_own_is_still_set_while_the_loop_does_not_load(self):
        # What the destination is for: the refused host can still be given one.
        self.refuse()
        rc, out = self.run_cli(["set", "--host-notice-route", HOST_ROUTE, "--host", self.GATEWAY])
        self.assertEqual((rc, self.destination()), (0, (HOST_ROUTE, "telegram", self.GATEWAY)), out)
        self.assertEqual(routes.route(self.seat_route), self.before)


class Registry(hn.Base):
    """With no loop file naming it: a route already in the registry that this destination did
    not write is not its to overwrite."""

    def own(self):
        return {"id": host_notice.HOST_ID, "state_dir": str(host_notice.state_dir())}

    def test_a_refused_loops_route_not_yet_in_the_registry_is_refused_too(self):
        cfg = self.widgets()                           # refused; its route was never installed
        cfg.update(id="lonely", repo=hn.OTHER, rules=[], state_dir=str(t.TMP / "lonely-state"))
        cfg["seats"]["reviewer"]["route"] = "lonely-review"
        (t.LOOPS_DIR / "lonely.json").write_text(json.dumps(cfg))
        self.addCleanup((t.LOOPS_DIR / "lonely.json").unlink)
        self.assertIsNone(routes.route("lonely-review"))
        with self.assertRaisesRegex(ValueError, "named in lonely.json"):
            self.set_host("lonely-review")
        self.assertIsNone(routes.route("lonely-review"))
        self.assertIsNone(host_notice.read())

    # Round 3, F7: every route a loop owns, triage and the App's derived route included, in a
    # file that loads and in one that doesn't, with nothing in the registry under the name.
    EVERY = {"reviewer": "own-review", "fixer": "own-fix", "adjudicator": "own-breach",
             "triage": "triage-reserved", "observer": "own-observe", "urgent": "own-urgent",
             "app": "dk-app-acme-bot"}

    def loop_naming_every_route(self) -> dict:
        cfg = self.widgets()
        cfg.update(id="lonely", repo=hn.OTHER, state_dir=str(t.TMP / "lonely-state"),
                   ingress="app-webhook", ingress_app="Acme-Bot[bot]")
        cfg["seats"]["reviewer"]["route"], cfg["seats"]["fixer"]["route"] = "own-review", "own-fix"
        cfg["adjudicator"] = {**(cfg.get("adjudicator") or {}), "route": "own-breach"}
        cfg["triage"] = {**(cfg.get("triage") or {}), "route": "triage-reserved"}
        cfg["observer"] = {"route": "own-observe", "urgent_route": "own-urgent",
                           "profile": "arbiter-profile", "deliver": "telegram"}
        return cfg

    def test_every_route_a_refused_loop_file_names_is_refused_absent_from_the_registry(self):
        (t.LOOPS_DIR / "lonely.json").write_text(json.dumps({**self.loop_naming_every_route(),
                                                             "rules": []}))
        self.addCleanup((t.LOOPS_DIR / "lonely.json").unlink)
        for role, name in self.EVERY.items():
            with self.subTest(role=role):
                self.assertIsNone(routes.route(name))
                with self.assertRaisesRegex(ValueError, "named in lonely.json"):
                    self.set_host(name)
                self.assertIsNone(routes.route(name))
        self.assertIsNone(host_notice.read())

    def test_every_route_a_loop_that_loads_names_is_refused_absent_from_the_registry(self):
        loop = self.loop_naming_every_route()
        with mock.patch.object(config, "readable_loops", return_value=([loop], [])):
            for role, name in self.EVERY.items():
                with self.subTest(role=role):
                    with self.assertRaisesRegex(ValueError, "is loop lonely's"):
                        self.set_host(name)
                    self.assertIsNone(routes.route(name))
        self.assertEqual(host_notice_route.names(loop), set(self.EVERY.values()))
        # Half-written raw shapes still count: an urgent route alone, an App without the mode.
        self.assertEqual(host_notice_route.names({"observer": {"urgent_route": "u"},
                                                  "ingress_app": "Acme-Bot[bot]"}),
                         {"u", "dk-app-acme-bot"})

    # Round 3, F8: clearing or moving removes the old route only while it is still its own.
    def replaced(self) -> dict:
        self.set_host()
        subs = json.loads(t.SUBS.read_text())
        subs[HOST_ROUTE].update(secret="another-secret", script="gate_reviewer.py")
        t.SUBS.write_text(json.dumps(subs))
        return routes.route(HOST_ROUTE)

    def test_clearing_leaves_a_route_that_was_replaced_since(self):
        theirs = self.replaced()
        said = host_notice.clear()
        self.assertIn(f"route {HOST_ROUTE!r} left in place", said)
        self.assertNotIn(f"(route {HOST_ROUTE})", said)
        self.assertEqual(routes.route(HOST_ROUTE), theirs)
        self.assertIsNone(host_notice.read())
        self.assertNotIn(HOST_ROUTE, route_intent.load_or_empty(self.own()))   # no longer claimed

    def test_moving_leaves_a_route_that_was_replaced_since(self):
        theirs = self.replaced()
        said = self.set_host("dk-host-2")
        self.addCleanup(host_notice.clear)
        self.assertIn(f"route {HOST_ROUTE!r} left in place", said)
        self.assertEqual(routes.route(HOST_ROUTE), theirs)
        self.assertEqual(routes.route("dk-host-2")["script"], "observe.py")

    def test_a_route_someone_else_wrote_is_refused_and_left_as_it_was(self):
        t.observer_route("someone-elses")
        cfg = self.widgets()
        cfg.pop("observer", None)                       # no loop names it now: only the registry
        (t.LOOPS_DIR / "widgets.json").write_text(json.dumps(cfg))
        before = routes.route("someone-elses")
        with self.assertRaisesRegex(ValueError, "already exists and is not one this destination"):
            host_notice.check("someone-elses", "telegram", t.HOST)
        # ``install`` asks again under the lock: an entry that never went through ``check``.
        entry = {"host": t.HOST, "observer": {"route": "someone-elses", "deliver": "telegram",
                                              "profile": "default"}}
        with self.assertRaisesRegex(ValueError, "already exists"):
            host_notice.install(entry)
        self.assertEqual(routes.route("someone-elses"), before)
        self.assertIsNone(host_notice.read())

    def test_its_own_route_is_set_again_and_a_stranger_under_its_name_is_not(self):
        self.set_host()
        self.assertIn(HOST_ROUTE, self.set_host())                    # its own: rewritten
        host_notice.path().unlink()
        self.assertIn(HOST_ROUTE, self.set_host())                    # still vouched for
        subs = json.loads(t.SUBS.read_text())
        subs[HOST_ROUTE]["secret"] = "another-secret"                 # re-created by someone else
        t.SUBS.write_text(json.dumps(subs))
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.set_host()
        self.assertEqual(routes.route(HOST_ROUTE)["secret"], "another-secret")

    def test_a_config_or_registry_that_cannot_be_read_frees_no_name(self):
        with mock.patch.object(config, "readable_loops", side_effect=RuntimeError("secret text")):
            with self.assertRaisesRegex(ValueError, r"loop config can't be read \(RuntimeError\)$"):
                host_notice.check(HOST_ROUTE, "telegram", t.HOST)
        with mock.patch.object(routes, "route", side_effect=OSError("gone")):
            with self.assertRaisesRegex(ValueError, "route registry can't be read"):
                host_notice_route.refuse_foreign(HOST_ROUTE, self.own())


class ChangedCause(hn.GateSend):
    for _name in [n for n in dir(hn.GateSend) if n.startswith("test")]:
        locals()[_name] = None
    del _name

    def test_a_changed_cause_for_the_same_repository_starts_its_own_sweep(self):
        self.stray()
        self.unswept()
        with mock.patch.object(config_refused, "_start_sweep", return_value=True) as start:
            self.event(9)
            first = self.record()["repos"][t.REPO]
            self.stray(junk="other_rules")               # the same repository, refused otherwise
            self.event(10)
            second = self.record()["repos"][t.REPO]
            self.assertNotEqual(first["key"], second["key"])
            self.assertEqual(start.call_count, 2)
            self.event(11)                               # the new cause's burst: still one
            self.assertEqual(start.call_count, 2)
        self.assertEqual(second["gate_send_key"], second["key"])

    def test_a_sweep_that_fails_to_start_leaves_no_stamp_for_its_cause(self):
        self.stray()
        self.unswept()
        with mock.patch.object(config_refused, "_start_sweep", return_value=False):
            self.event(9)
        entry = self.record()["repos"][t.REPO]
        self.assertEqual([k for k in entry if k.startswith("gate_send")], [])


if __name__ == "__main__":
    unittest.main()
