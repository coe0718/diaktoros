"""#425 stage 3 and #431: `migrate --rename-loop OLD=NEW`, and the pause that holds the install.

Offline, in a temporary home: the route registry, loop files, state, run ledger and pacing file
are real; GitHub (the hook listing, a hook PATCH, a ping) is faked at the CLI's own helpers.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import fcntl
import io
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
from diaktoros import (cli, config, gh, hook_ping, # noqa: E402
                         pacing, route_intent, routes, run_supervisor)
from diaktoros.state import ledger
from diaktoros.state import migrate
from diaktoros.gate import failures as gate_failures
from diaktoros.cli import lifecycle as cli_lifecycle  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402
from scripts import watchdog  # noqa: E402

HOST = "https://hooks.example.com"
SECRETS = {"one-review": "s" * 64, "one-fix": "t" * 64}


def entry(script: str, secret: str) -> dict:
    return {"description": "x", "events": ["pull_request"], "secret": secret, "prompt": "p",
            "skills": [], "deliver": "log", "profile": "reviewer", "created_at": "t",
            "script": script}


class Marker(fg.Base):
    def test_hold_writes_and_clears_the_marker(self):
        self.assertIsNone(migrate.migrating())
        with migrate.hold() as left:
            self.assertIsNone(left)
            self.assertEqual(migrate.migrating()["pid"], os.getpid())
        self.assertIsNone(migrate.migrating())

    def test_two_holds_at_once_cannot_both_start(self):
        # #447's race, directly: a second hold while the first is held is refused before it
        # writes anything, even in the same process (flock locks each open, not each process),
        # and the first run's marker is untouched by the refusal.
        with migrate.hold():
            first = migrate.migrating()
            with self.assertRaises(migrate.MigrationBusy):
                with migrate.hold():
                    self.fail("a second migrate started while the first held the lock")
            self.assertEqual(migrate.migrating(), first)
        self.assertIsNone(migrate.migrating())
        with migrate.hold():                   # released: the next one starts
            pass

    def test_a_live_migration_refuses_and_a_dead_one_is_picked_up(self):
        # A live migrate is one holding the lock (#447), whatever PID its marker names.
        migrate.marker_path().parent.mkdir(parents=True, exist_ok=True)
        migrate.marker_path().write_text(json.dumps({"pid": 999999, "started": 1}))
        holder = subprocess.Popen(
            [sys.executable, "-c", "import fcntl, os, sys, time\n"
             "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
             "fcntl.flock(fd, fcntl.LOCK_EX)\nprint('held', flush=True)\ntime.sleep(30)",
             str(migrate.lock_path())], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with self.assertRaises(migrate.MigrationBusy):
            with migrate.hold():
                pass
        self.assertIn("is running", migrate.describe({"pid": 999999, "started": 1}))
        holder.kill()
        holder.wait()
        with migrate.hold() as left:
            self.assertEqual(left["pid"], 999999)          # what the interrupted one left
            self.assertTrue(migrate._running())            # this run holds it now
        self.assertIsNone(migrate.migrating())
        self.assertFalse(migrate._running())
        self.assertIn("did not finish", migrate.describe({"pid": 999999, "started": 1}))

    def test_the_old_plugin_is_named_only_when_its_folder_still_holds_it(self):
        plugins = self.root / "plugins"
        folder = plugins / migrate.OLD_PLUGIN
        self.assertEqual(migrate.old_plugin_note(plugins), [])
        folder.mkdir(parents=True)
        (folder / "plugin.yaml").write_text("name: diaktoros\nversion: 0.2.0\n")
        self.assertEqual(migrate.old_plugin_note(plugins), [])       # updated in place: ours
        (folder / "plugin.yaml").write_text("name: hermes-review-loop\nversion: 0.1.1\n")
        self.assertIn("hermes plugins remove hermes-review-loop",
                      migrate.old_plugin_note(plugins)[0])

    def test_an_unreadable_marker_still_pauses(self):
        migrate.marker_path().parent.mkdir(parents=True, exist_ok=True)
        migrate.marker_path().write_text("not json")
        self.assertEqual(migrate.migrating(), {"unreadable": True})


class Paused(fg.Base):
    def setUp(self):
        super().setUp()
        migrate.marker_path().parent.mkdir(parents=True, exist_ok=True)
        migrate.marker_path().write_text(json.dumps({"pid": os.getpid(), "started": 1}))
        # gate_failures.run ends by ignoring SIGTERM (its bookkeeping must not be cut off) and
        # sets a SIGALRM handler; in-process that outlasts the test, and every child a later
        # test starts inherits the ignored SIGTERM (test_worker_wait's sleeper then ignores the
        # SIGTERM it is sent). Put both back.
        for sig in (signal.SIGTERM, signal.SIGALRM):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

    def test_a_gate_defers_its_delivery_with_the_payload(self):
        acted = mock.Mock()
        payload = json.dumps({"action": "opened", "repository": {"full_name": fg.REPO},
                              "pull_request": {"number": 7, "head": {"sha": fg.HEAD}}})
        with mock.patch.object(gate_failures.sys, "stdin", io.StringIO(payload)), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                gate_failures.run("gate_reviewer", acted)
        acted.assert_not_called()
        self.assertEqual(stop.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), "[SILENT]")
        [(key, recorded)] = gate_failures.fallback_ledger().entries().items()
        self.assertEqual((recorded["kind"], recorded["error_type"]),
                         (gate_failures.DEFERRED, "MigrationInProgress"))
        self.assertTrue((gate_failures.fallback_ledger().payload_dir / f"{key}.json").is_file())

    def test_the_worker_claims_nothing(self):
        settings = self.root / "runtime.json"
        settings.write_text("{}")
        settings.chmod(0o600)
        sup = Supervisor(config.home() / "state" / "diaktoros-runs.sqlite",
                         production_config=settings, hermes_home=self.root / "home")
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("d", fg.REPO, 7, fg.HEAD, "reviewer")
        with mock.patch.object(gh, "api") as api:
            self.assertIsNone(sup._claim())
        api.assert_not_called()
        self.assertEqual(sup.get("d")["state"], "pending")

    def hold_lock(self) -> None:
        """Make the marker a live migrate's: hold its lock, as a running ``migrate`` does."""
        fd = os.open(migrate.lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def sweep(self, drain: bool = False) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            watchdog.run(argparse.Namespace(loop=None, drain=drain, seat="reviewer"), 60)
        return out.getvalue()

    def test_the_watchdog_sweeps_nothing(self):
        self.hold_lock()
        with mock.patch.object(config, "readable_loops") as loops, \
                mock.patch.object(watchdog.observer, "notify") as notify:
            out = self.sweep()
        loops.assert_not_called()
        notify.assert_not_called()                 # a live migrate needs nobody (#1077)
        self.assertIn("paused", out)
        self.assertIn("is running", out)

    def test_a_dead_migrate_sends_an_urgent_held_notice_naming_the_remedy(self):
        # #1077: the pid is gone and no run holds the lock, so the pause lasts until someone
        # runs migrate again. The sweep still sweeps nothing, but it tells the operator.
        (self.root / "state").mkdir(exist_ok=True)
        with mock.patch.object(watchdog.observer, "notify") as notify, \
                mock.patch.object(watchdog, "sweep_loop") as swept:
            out = self.sweep()
        swept.assert_not_called()
        self.assertIn("did not finish", out)
        notify.assert_called_once()
        (loop, _st, event, number, head), kw = notify.call_args
        self.assertEqual((loop["id"], event, number, head), ("one", "held", 0, ""))
        self.assertTrue(watchdog.observer.is_urgent(event))
        self.assertIn(str(migrate.marker_path()), kw["outcome"])
        self.assertIn("hermes dk migrate", kw["outcome"])
        self.assertEqual(kw["identity"], "migrate-marker:started=1")
        with mock.patch.object(watchdog.observer, "notify") as again:
            self.sweep(drain=True)                 # a drain prints and sends nothing
        again.assert_not_called()

    def test_the_dead_migrate_notice_is_sent_once_per_marker(self):
        # Through the real observer ledger: the next sweep finds it recorded and posts nothing.
        (self.root / "state").mkdir(exist_ok=True)
        self.loop["observer"] = {"route": "watch"}
        with mock.patch.object(config, "readable_loops", return_value=([self.loop], [])), \
                mock.patch.object(watchdog.observer, "configured", return_value=""), \
                mock.patch.object(watchdog.observer, "_deliver", return_value=True) as sent:
            self.sweep()
            self.sweep()
        sent.assert_called_once()
        self.assertTrue(sent.call_args.kwargs.get("urgent", sent.call_args.args[-1]))

    def test_an_unreadable_marker_and_one_without_started_are_two_notices(self):
        # #2329: through the sweep and the real observer ledger, a readable marker with no
        # `started` must not be suppressed by an earlier unreadable marker's notice.
        (self.root / "state").mkdir(exist_ok=True)
        self.loop["observer"] = {"route": "watch"}
        with mock.patch.object(config, "readable_loops", return_value=([self.loop], [])), \
                mock.patch.object(watchdog.observer, "configured", return_value=""), \
                mock.patch.object(watchdog.observer, "_deliver", return_value=True) as sent:
            migrate.marker_path().write_text("not json")
            self.sweep()
            migrate.marker_path().write_text(json.dumps({"pid": 999999}))
            self.sweep()
        self.assertEqual(sent.call_count, 2)

    def test_no_accepted_start_value_shares_a_fallback_notice_identity(self):
        # Review of #2361: a hand-edited marker may carry any JSON `started`, including the
        # fallback words themselves. Each of these is a distinct fact, so through the sweep and
        # the real observer ledger each one is delivered; the last repeat is deduplicated.
        (self.root / "state").mkdir(exist_ok=True)
        self.loop["observer"] = {"route": "watch"}
        markers = ["not json", {"pid": 999999}, {"pid": 999998, "started": "unknown-start"},
                   {"pid": 999997, "started": "unreadable"}, {"pid": 999996, "started": 0},
                   {"pid": 999995, "started": "0"}, {"pid": 999994, "started": 1}]
        with mock.patch.object(config, "readable_loops", return_value=([self.loop], [])), \
                mock.patch.object(watchdog.observer, "configured", return_value=""), \
                mock.patch.object(watchdog.observer, "_deliver", return_value=True) as sent:
            for marker in markers + [{"pid": 999993, "started": "unreadable"}]:
                migrate.marker_path().write_text(
                    marker if isinstance(marker, str) else json.dumps(marker))
                self.sweep()
        self.assertEqual(sent.call_count, len(markers))

    def test_a_key_an_earlier_version_left_in_the_ledger_suppresses_no_new_notice(self):
        # Review of #2361 (F2): the ledger keeps a key for 30 days across an upgrade. Seed it
        # with every key the earlier identity builders gave a marker (the base's
        # `migrate:{started or 'unreadable'}` and the earlier `migrate:started=<JSON>`), each
        # through the real observer.notify, then sweep markers whose new identity could spell
        # one of them: each must still be delivered.
        (self.root / "state").mkdir(exist_ok=True)
        self.loop["observer"] = {"route": "watch"}
        st = watchdog.state_mod.state_for(self.loop)
        old_keys = ["migrate:unreadable", "migrate:unknown-start", "migrate:1", "migrate:1.5",
                    'migrate:started="unknown-start"', 'migrate:started="unreadable"',
                    "migrate:started=1", 'migrate:started="1.5"']
        markers = ["not json", {"pid": 999999}, {"pid": 999998, "started": "unknown-start"},
                   {"pid": 999997, "started": "unreadable"}, {"pid": 999996, "started": 1},
                   {"pid": 999995, "started": 1.5}, {"pid": 999994, "started": "1.5"}]
        with mock.patch.object(config, "readable_loops", return_value=([self.loop], [])), \
                mock.patch.object(watchdog.observer, "configured", return_value=""), \
                mock.patch.object(watchdog.observer, "_deliver", return_value=True) as sent:
            for key in old_keys:
                watchdog.observer.notify(self.loop, st, "held", 0, "", identity=key,
                                         outcome="install paused — seeded", next_turn="you")
            self.assertEqual(sent.call_count, len(old_keys))
            for marker in markers:
                migrate.marker_path().write_text(
                    marker if isinstance(marker, str) else json.dumps(marker))
                self.sweep()
        self.assertEqual(sent.call_count, len(old_keys) + len(markers))

    def test_a_dead_migrate_notice_skips_a_loop_whose_state_dir_is_gone(self):
        # A half-moved state directory must not be recreated by the observer ledger.
        with mock.patch.object(watchdog.observer, "notify") as notify:
            self.sweep()
        notify.assert_not_called()
        self.assertFalse((self.root / "state").exists())


class DeferredRedrive(fg.Base):
    def test_a_redriven_deferral_that_completes_says_nothing(self):
        ledger_ = gate_failures.fallback_ledger()
        ledger_.record("k1", {"gate": "gate_reviewer", "kind": gate_failures.DEFERRED,
                              "repo": fg.REPO, "pr": 7, "head": fg.HEAD, "action": "opened",
                              "error_type": "MigrationInProgress", "error": "deferred",
                              "redrivable": True}, "{}")
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "gate_reviewer.py").write_text("")

        def completed(ledger_arg, key, gate, scripts_dir):
            ledger_arg.resolve(key, "re-driven")
            return "re-driven"
        with mock.patch.object(gate_failures, "redrive", side_effect=completed) as driven:
            lines = gate_failures.sweep(ledger_, "[one]", scripts, cooldown_s=0)
        driven.assert_called_once()
        self.assertEqual(lines, [])


class Helpers(fg.Base):
    def current(self, **extra):
        return {**config.load_id("one"), **extra}

    def test_route_renames_follow_the_id_and_keep_custom_names(self):
        loop = self.current()
        loop["observer"] = {"route": "one-observe", "urgent_route": "my-urgent"}
        self.assertEqual(migrate.route_renames(loop, "one", "two"),
                         {"one-review": "two-review", "one-fix": "two-fix",
                          "one-observe": "two-observe"})
        renamed = migrate.renamed_loop(loop, "two", migrate.route_renames(loop, "one", "two"))
        self.assertEqual(migrate.route_renames(renamed, "one", "two"),
                         {"one-review": "two-review", "one-fix": "two-fix",
                          "one-observe": "two-observe"})
        self.assertEqual(renamed["observer"]["urgent_route"], "my-urgent")
        self.assertEqual(renamed["observer"]["route"], "two-observe")
        self.assertEqual(renamed["seats"]["reviewer"]["route"], "two-review")

    def test_only_the_default_state_directory_moves(self):
        loop = self.current(state_dir=str(migrate.default_state_dir("one")))
        self.assertEqual(migrate.renamed_loop(loop, "two", {})["state_dir"],
                         str(migrate.default_state_dir("two")))
        custom = self.current(state_dir="/somewhere/else")
        self.assertEqual(migrate.renamed_loop(custom, "two", {})["state_dir"], "/somewhere/else")

    def test_pacing_counts_follow_the_id(self):
        pacing.count_turn("one", "reviewer")
        pacing.count_turn("one", "reviewer")
        pacing.count_turn("two", "reviewer")
        self.assertEqual(pacing.rename_loop("one", "two"), 1)
        self.assertEqual(pacing.turns_today("two", "reviewer"), 3)
        self.assertEqual(pacing.turns_today("one", "reviewer"), 0)

    def test_token_spend_follows_the_id(self):
        pacing.count_turn("one", "reviewer")
        pacing.count_tokens("one", "reviewer", 500)
        pacing.count_tokens("two", "reviewer", 100)
        self.assertEqual(pacing.rename_loop("one", "two"), 2)
        self.assertEqual(pacing.tokens_today("two", "reviewer"), 600)
        self.assertEqual(pacing.tokens_today("one", "reviewer"), 0)
        self.assertEqual(pacing.rename_loop("one", "two"), 0)      # idempotent
        self.assertEqual(pacing.tokens_today("two", "reviewer"), 600)


PROFILE = {"review": "reviewer", "fix": "fixer"}


def url(route: str) -> str:
    return f"{HOST}/p/{PROFILE[route.rsplit('-', 1)[1]]}/webhooks/{route}"


def hook(hook_id: int, route: str) -> dict:
    return {"id": hook_id, "active": True, "config": {"url": url(route), "insecure_ssl": "0"}}


class Rename(fg.Base):
    def setUp(self):
        super().setUp()
        path = config.config_dir() / "one.json"
        data = json.loads(path.read_text())
        data.update(host=HOST, state_dir=str(migrate.default_state_dir("one")))
        path.write_text(json.dumps(data))
        self.loop = config.load_id("one")
        state = Path(self.loop["state_dir"])
        state.mkdir(parents=True, exist_ok=True)
        (state / "marker.json").write_text("{}")
        routes.subs_path().write_text(json.dumps({
            "one-review": entry("gate_reviewer.py", SECRETS["one-review"]),
            "one-fix": entry("gate_fixer.py", SECRETS["one-fix"]),
            "elsewhere": entry("someone.py", "u" * 64)}))
        route_intent.record_live(self.loop, ["one-review", "one-fix"])
        self.hooks = [hook(11, "one-review"), hook(12, "one-fix")]
        self.patched: list = []

    def patch_hook(self, loop, hook_id, url, login=None, **kw):
        self.patched.append((hook_id, url))
        for item in self.hooks:
            if item["id"] == hook_id:
                item["config"]["url"] = url

    def migrate(self, ping=(hook_ping.OK, "✅ answered"), *, dry_run=False, extra=()):
        pings = ping if isinstance(ping, list) else None
        with mock.patch.object(cli_common, "_hook_listing", side_effect=lambda *a, **k: [
                    {**h, "config": dict(h["config"])} for h in self.hooks]), \
                mock.patch.object(cli_common, "_patch_hook_url", side_effect=self.patch_hook), \
                mock.patch.object(hook_ping, "ping", side_effect=(pings if pings else None),
                                  return_value=None if pings else ping), \
                mock.patch.object(migrate, "doctor_step", return_value=[]), \
                mock.patch.object(migrate, "shim_step", return_value=[]), \
                mock.patch.object(migrate, "repo_step", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = cli.cmd_migrate(argparse.Namespace(*extra, dry_run=dry_run, rename_loop="one=two",
                                                    admin_token="admin"))
        return rc, out.getvalue()

    def test_no_uninstall_begins_while_the_rename_writes_the_loop(self):
        # #3407: `migrate` holds the host's install lock, the one `uninstall` runs inside. A
        # second process asks for it at the write of the renamed config, and again afterwards.
        import test_set_if_config as lock
        real, said = cli_common._write_config, []

        def then_an_uninstall_tries(*args, **kwargs):
            said.append(lock.other("pass").communicate(timeout=30)[0])
            return real(*args, **kwargs)
        with mock.patch.object(cli_common, "_write_config", side_effect=then_an_uninstall_tries):
            rc, out = self.migrate()
        self.assertEqual(rc, 0, out)
        self.assertTrue(said, "the rename wrote no config")
        self.assertEqual(set(said), {"busy\n"}, "an uninstall began inside the migration's write")
        self.assertTrue((config.config_dir() / "two.json").is_file())
        self.assertEqual(lock.other("pass").communicate(timeout=30)[0], "held\n")

    def test_a_proven_rename_moves_everything_and_a_rerun_is_quiet(self):
        rc, out = self.migrate()
        self.assertEqual(rc, 0, out)
        live = routes.all_routes()
        self.assertEqual({k for k in live if k != "elsewhere"}, {"two-review", "two-fix"})
        self.assertEqual(live["two-review"]["secret"], SECRETS["one-review"])
        self.assertIn("elsewhere", live)
        self.assertEqual(sorted(self.patched), [(11, url("two-review")), (12, url("two-fix"))])
        self.assertFalse((config.config_dir() / "one.json").exists())
        new = config.load_id("two")
        self.assertEqual((new["seats"]["reviewer"]["route"], new["seats"]["fixer"]["route"]),
                         ("two-review", "two-fix"))
        self.assertEqual(new["state_dir"], str(migrate.default_state_dir("two")))
        self.assertTrue((migrate.default_state_dir("two") / "marker.json").is_file())
        self.assertFalse(migrate.default_state_dir("one").exists())
        self.assertEqual(set(route_intent.load(new)), {"two-review", "two-fix"})
        self.assertIsNone(migrate.migrating())
        patched = list(self.patched)
        rc, out = self.migrate()                      # a re-run finds it finished: no-op
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.patched, patched)       # no hook is moved twice
        self.assertEqual(config.load_id("two")["seats"]["reviewer"]["route"], "two-review")

    def test_a_rejected_ping_puts_the_hook_back_and_moves_nothing_else(self):
        rc, out = self.migrate(ping=(hook_ping.REJECTED, "❌ HTTP 401"))
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED", out)
        self.assertEqual(self.patched[-1], (11, url("one-review")))
        self.assertTrue((config.config_dir() / "one.json").exists())
        self.assertFalse((config.config_dir() / "two.json").exists())
        self.assertIn("one-review", routes.all_routes())
        self.assertTrue(migrate.default_state_dir("one").exists())

    def test_an_unproven_ping_keeps_the_old_route_until_a_rerun_proves_it(self):
        rc, out = self.migrate(ping=[(hook_ping.SILENT, "⚠️ no delivery"),
                                     (hook_ping.OK, "✅ answered")])
        self.assertEqual(rc, 1)
        self.assertIn("NOT FINISHED", out)
        live = routes.all_routes()
        self.assertIn("one-review", live)              # not proven: kept
        self.assertNotIn("one-fix", live)              # proven: gone
        self.assertTrue((config.config_dir() / "two.json").exists())
        rc, out = self.migrate()                        # only two.json exists now
        self.assertEqual(rc, 0, out)
        self.assertNotIn("one-review", routes.all_routes())

    def test_a_run_in_flight_refuses_before_anything_moves(self):
        sup = Supervisor(run_supervisor.production_ledger())
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("d", self.loop["repo"], 7, fg.HEAD, "reviewer")
        with ledger.connect(run_supervisor.production_ledger()) as con:
            con.execute("UPDATE runs SET state='running'")
        rc, out = self.migrate()
        self.assertEqual(rc, 1)
        self.assertIn("in flight", out)
        self.assertEqual(self.patched, [])
        self.assertNotIn("two-review", routes.all_routes())

    def test_a_corrupt_ledger_refuses_instead_of_crashing(self):
        path = run_supervisor.production_ledger()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"this is not a sqlite database " * 40)
        with self.assertRaises(migrate.RunsUnknown):
            migrate.busy_runs(path, self.loop["repo"])
        # cmd_migrate's own backup refuses a corrupt ledger first (rc 2); the rename step is
        # driven directly, as it is also the step that must not crash on its own.
        with mock.patch.object(cli_common, "_hook_listing", side_effect=AssertionError("moved on")):
            lines, refused = cli_lifecycle._rename_loop("one=two", dry_run=False, admin="admin")
        self.assertTrue(refused, lines)
        self.assertIn("REFUSED", lines[0])
        self.assertIn("could not be read", lines[0])
        self.assertTrue((config.config_dir() / "one.json").exists())

    def test_a_new_name_held_with_another_secret_refuses(self):
        live = routes.all_routes()
        live["two-review"] = entry("gate_reviewer.py", "z" * 64)
        routes.subs_path().write_text(json.dumps(live))
        rc, out = self.migrate()
        self.assertEqual(rc, 1)
        self.assertIn("already exists with another secret", out)
        self.assertEqual(self.patched, [])

    def test_dry_run_writes_nothing(self):
        before = routes.subs_path().read_text()
        rc, out = self.migrate(dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("2 hook(s) to move and ping", out)
        self.assertEqual(routes.subs_path().read_text(), before)
        self.assertEqual(self.patched, [])
        self.assertTrue((config.config_dir() / "one.json").exists())
        self.assertTrue(migrate.default_state_dir("one").exists())
        self.assertFalse(migrate.default_state_dir("two").exists())

    def test_bad_ids_and_a_taken_name_refuse(self):
        for spec in ("one", "one=one", "one=../x", "=two", "one=a b"):
            with self.subTest(spec=spec):
                lines, refused = cli_lifecycle._rename_loop(spec, dry_run=True, admin=None)
                self.assertTrue(refused, lines)
                self.assertIn("give OLD=NEW", lines[0])
        other = json.loads((config.config_dir() / "one.json").read_text())
        other.update(id="two", repo="owner/other")
        (config.config_dir() / "two.json").write_text(json.dumps(other))
        lines, refused = cli_lifecycle._rename_loop("one=two", dry_run=True, admin=None)
        self.assertTrue(refused)
        self.assertIn("already exists", lines[0])


if __name__ == "__main__":
    unittest.main()
