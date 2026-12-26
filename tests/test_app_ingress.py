"""#1239: a loop whose events arrive through a GitHub App's own webhook. The App's route is shared
by every loop it delivers for; its dispatcher picks the gate from the payload's shape; the loop has
no repo hooks, and pausing it is a flag its dispatcher reads."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_app_cli as app_cli  # noqa: E402
import test_token_file_settings as tfs  # noqa: E402
from diaktoros import app_ingress, config, routes, state as state_mod  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402

READ_APP = "acme-reader[bot]"


class Flow(app_cli.Base):
    def setUp(self):
        super().setUp()
        self.key_read = self.key("read")
        rc, out = self.run_cli(self.app_argv(
            "--ingress", "app-webhook", "--ingress-app", READ_APP, reader=READ_APP,
            tokens=[(tfs.FIX, self.pats["fix"])],
            apps=[(app_cli.BOT_REV, 5416187, self.key("rev")), (READ_APP, 5416115, self.key_read)]))
        self.assertEqual(rc, 0, out)
        self.init_out = out
        self.addCleanup(lambda: routes.restore_entries({"dk-app-acme-reader": None}))
        # The App's webhook as GitHub answers it, read with the App's JWT: pointed at the route,
        # with the events the loop needs, unless a test says otherwise.
        from diaktoros import github_app, gh
        self.webhook = {"url": routes.target("dk-app-acme-reader", "https://gateway.example")[0],
                        "content_type": "json", "events": ["pull_request", "pull_request_review"],
                        "error": ""}

        def as_app(loop, login, path, method="GET", body=None):
            if self.webhook["error"]:
                return gh.Response(None, self.webhook["error"], 401, {})
            if path == "/app/hook/config":
                return gh.Response({k: self.webhook[k] for k in ("url", "content_type")}, "", 200, {})
            return gh.Response({"events": self.webhook["events"]}, "", 200, {})
        patch = mock.patch.object(github_app, "_as_app", side_effect=as_app)
        patch.start()
        self.addCleanup(patch.stop)
        # The App's delivery log (#1239 part 2, test_app_deliveries): empty unless a test says.
        from diaktoros import app_deliveries
        patch = mock.patch.object(app_deliveries, "latest", return_value=(None, ""))
        patch.start()
        self.addCleanup(patch.stop)

    def loop(self):
        return config.load_id("widgets")

    def test_doctor_reads_the_apps_webhook(self):
        from diaktoros import doctor
        from diaktoros.doctor import hook_checks
        for change, status, words in (
                ({}, doctor.VERIFIED, "posts to https://gateway.example/webhooks/dk-app-acme-reader"),
                ({"url": "https://example.com/dk-spike"}, doctor.MISMATCH,
                 "posts to https://example.com/dk-spike, not the route's"),
                ({"events": ["pull_request"]}, doctor.MISMATCH,
                 "does not subscribe to pull_request_review"),
                ({"content_type": "form"}, doctor.MISMATCH, "content type is form"),
                ({"error": "HTTP 401"}, doctor.UNKNOWN, "could not be read")):
            with self.subTest(change=change):
                saved = dict(self.webhook)
                self.webhook.update(change)
                check = hook_checks.check_app_webhook(self.loop(), offline=False)
                self.webhook.clear()
                self.webhook.update(saved)
                self.assertEqual(check.status, status, check)
                self.assertIn(words, check.detail)
                if status == doctor.MISMATCH:
                    self.assertIn("hermes dk app-webhook --loop widgets --set", check.fix)

    def test_a_wrong_url_does_not_hide_a_wrong_content_type(self):
        # #1294: doctor and arm name both defects at once, not the URL first and the content
        # type only on the next run.
        from diaktoros.doctor import hook_checks
        self.run_cli(["arm", "--loop", "widgets", "--pause"])
        self.webhook.update(url="https://example.com/dk-spike", content_type="form")
        check = hook_checks.check_app_webhook(self.loop(), offline=False)
        self.assertIn("posts to https://example.com/dk-spike, not the route's", check.detail)
        self.assertIn("content type is form, not json", check.detail)
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("posts to https://example.com/dk-spike, not the route's", out)
        self.assertIn("content type is form, not json", out)
        # `app-webhook --set` writes json too, so a wrong content type alone names that fix.
        self.webhook["url"] = routes.target("dk-app-acme-reader", "https://gateway.example")[0]
        rc, out = self.run_cli(["app-webhook", "--loop", "widgets"])
        self.assertEqual(rc, 1, out)
        self.assertIn("fix: hermes dk app-webhook --loop widgets --set", out)

    def test_doctor_and_explain_carry_the_apps_lines(self):
        from diaktoros import doctor
        from diaktoros.doctor import hook_checks
        with mock.patch.object(doctor.gh, "api", return_value=[]):
            names = [c.name for c in hook_checks.check_hooks(self.loop(), offline=False)]
        self.assertEqual(names, ["hooks", "app-webhook"])
        rc, out = self.run_cli(["explain", "--loop", "widgets", "--pr", "7"])
        self.assertIn("armed — events arrive through acme-reader[bot]'s webhook", out)
        self.assertNotIn("seat routes are active repo hooks", out)

    def test_arm_refuses_while_the_routes_script_cannot_run_and_apply_writes_it(self):
        from diaktoros.gate import shims as gate_shims
        entry = routes.route("dk-app-acme-reader")
        found, _ = gate_shims.resolve(gate_shims.home_for(entry["profile"]), entry["script"])
        found.unlink()
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("cannot run route dk-app-acme-reader's script", out)
        rc, out = self.run_cli(["apply", "--loop", "widgets"])
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertEqual(rc, 0, out)                   # the advice holds

    def test_status_names_the_app_route(self):
        rc, out = self.run_cli(["status", "--loop", "widgets"])
        self.assertIn("app dk-app-acme-reader → default (ok)", out)

    def test_arm_needs_the_webhook_to_deliver_and_explain_names_it(self):
        st = state_mod.state_for(self.loop())
        self.run_cli(["arm", "--loop", "widgets", "--pause"])
        self.webhook["url"] = "https://example.com/dk-spike"
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("would deliver nothing to dk-app-acme-reader", out)
        self.assertTrue(app_ingress.paused(st))           # still paused: nothing was switched
        from diaktoros import explain
        self.assertIn("PAUSED — events arrive through acme-reader[bot]'s webhook",
                      explain._explain_app_ingress(self.loop(), False))
        self.webhook["url"] = routes.target("dk-app-acme-reader", "https://gateway.example")[0]
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(explain._explain_app_ingress(self.loop(), True),
                         "armed — events arrive through acme-reader[bot]'s webhook "
                         "(`hermes dk doctor` reads that webhook)")

    def test_the_dispatcher_runs_the_real_gate_under_its_own_name(self):
        # The gateway's way in: gate_app.py as __main__, the payload on stdin. The reviewer gate
        # it starts stops at its first GitHub read (no network here), recorded under its name.
        import os
        import subprocess
        root = Path(__file__).resolve().parents[1]
        payload = json.dumps({"action": "opened", "number": 7, "pull_request": {
            "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"},
            "user": {"login": tfs.FIX}}, "repository": {"full_name": "acme/widgets"},
            "sender": {"login": tfs.FIX}})
        st_dir = state_mod.state_for(self.loop()).dir
        proc = subprocess.run([sys.executable, str(root / "scripts" / "gate_app.py")],
                              input=payload, capture_output=True, text=True, timeout=60,
                              cwd=str(root / "scripts"), env=dict(os.environ))
        self.assertNotIn("Traceback", proc.stderr, proc.stderr)
        rows = [json.loads(line) for line in
                (st_dir / "gate-decisions.jsonl").read_text().splitlines() if line.strip()] \
            if (st_dir / "gate-decisions.jsonl").exists() else []
        failures = (st_dir / "gate-failures.json").read_text() \
            if (st_dir / "gate-failures.json").exists() else ""
        self.assertTrue(any(row.get("gate") == "gate_reviewer" for row in rows)
                        or "gate_reviewer" in failures, (rows, failures, proc.stdout, proc.stderr))
        self.assertFalse(any(row.get("gate") == "gate_app" for row in rows), rows)

    def test_init_says_to_point_the_apps_webhook(self):
        self.assertIn("next: hermes dk app-webhook --loop widgets --set", self.init_out)
        self.assertNotIn("pass --hooks", self.init_out)

    def test_init_installs_the_apps_route_and_no_hooks(self):
        loop = self.loop()
        self.assertEqual((loop["ingress"], loop["ingress_app"]), ("app-webhook", READ_APP))
        self.assertEqual(config.app_route(loop), "dk-app-acme-reader")
        self.assertEqual(config.hook_roles(loop), ())
        entry = routes.route("dk-app-acme-reader")
        self.assertEqual(entry["script"], "gate_app.py")
        self.assertEqual(entry["profile"], "default")
        self.assertTrue({"pull_request", "pull_request_review", "issues"} <= set(entry["events"]))

    def test_an_app_route_missing_an_event_is_drift(self):
        from diaktoros.gate import shims as gate_shims
        entry = dict(routes.route("dk-app-acme-reader"))
        self.assertEqual(gate_shims.contract_drift(self.loop(), "app", entry), [])
        for event in ("pull_request", "pull_request_review", "issues"):
            with self.subTest(event=event):
                bad = {**entry, "events": [e for e in entry["events"] if e != event]}
                self.assertIn("events", gate_shims.contract_drift(self.loop(), "app", bad))

    def test_the_read_commands_take_an_app_loop(self):
        for argv in (["show", "--loop", "widgets"], ["status", "--loop", "widgets"],
                     ["doctor", "--loop", "widgets", "--offline"]):
            with self.subTest(argv=argv[0]):
                rc, out = self.run_cli(argv)
                self.assertNotIn("Traceback", out)
                self.assertNotIn("KeyError", out)
                self.assertNotIn("route:dk-app", out.replace("✅ route:dk-app", ""), out)  # app route checks out
        rc, out = self.run_cli(["show", "--loop", "widgets"])
        self.assertIn(f"events arrive through {READ_APP}'s webhook", out)
        rc, out = self.run_cli(["doctor", "--loop", "widgets", "--offline"])
        self.assertIn(f"not probed (--offline): events arrive through {READ_APP}'s webhook", out)

    def test_doctor_names_a_leftover_repo_hook_to_a_seat_route(self):
        from diaktoros import doctor, route_intent
        from diaktoros.doctor import hook_checks
        loop = self.loop()
        seat = route_intent.routes_of(loop)["reviewer"]
        other = {"id": 9, "config": {"url": "https://gateway.example/webhooks/someone-else"},
                 "events": ["push"], "active": True}
        left = {"id": 41, "config": {"url": f"https://gateway.example/webhooks/{seat}"},
                "events": ["pull_request"], "active": True}
        for listing, status, words in (([other], doctor.VERIFIED, "none, on purpose"),
                                       ([other, left], doctor.MISMATCH, "(id 41)"),
                                       ({"message": "Not Found"}, doctor.UNKNOWN, "not looked for")):
            with self.subTest(status=status), \
                    mock.patch.object(doctor.gh, "api", return_value=listing):
                check = hook_checks.check_leftover_hooks(loop, offline=False)
            self.assertEqual(check.status, status, check)
            self.assertIn(words, check.detail)

    def test_a_gate_woken_straight_from_a_repo_hook_drops_the_delivery(self):
        # The gateway runs a seat route's script as __main__: that is a leftover repo hook on a
        # loop whose events come through the App. Run the real script the way the gateway does.
        import os
        import subprocess
        from diaktoros.gate import failures as gate_failures
        root = Path(__file__).resolve().parents[1]
        payload = json.dumps({"action": "opened", "number": 7, "pull_request": {
            "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"},
            "user": {"login": tfs.FIX}}, "repository": {"full_name": "acme/widgets"},
            "sender": {"login": tfs.FIX}})
        decisions = state_mod.state_for(self.loop()).dir / "gate-decisions.jsonl"
        env = {k: v for k, v in os.environ.items() if k != gate_failures.REDRIVE_ENV}
        for redrive in (False, True):
            with self.subTest(redrive=redrive):
                decisions.unlink(missing_ok=True)
                proc = subprocess.run(
                    [sys.executable, str(root / "scripts" / "gate_reviewer.py")], input=payload,
                    capture_output=True, text=True, timeout=60, cwd=str(root / "scripts"),
                    env={**env, **({gate_failures.REDRIVE_ENV: "k"} if redrive else {})})
                self.assertIn("[SILENT]", proc.stdout, proc.stderr)
                text = decisions.read_text() if decisions.exists() else ""
                # A watchdog re-drive of a delivery the dispatcher once took runs as __main__
                # too, with its mark: never dropped as a leftover.
                self.assertEqual("leftover repo hook" in text, not redrive, text)
        self.assertFalse(app_ingress.woken_by_repo_hook())   # in-process (CLI, dispatcher)

    def test_a_watchdog_redrive_holds_arm_pause(self):
        # #1297: a delivery the dispatcher took before `arm --pause`, whose gate then failed, is
        # re-driven by the sweep straight through gate_reviewer.py, past the dispatcher's check.
        import os
        from diaktoros.gate import failures as gate_failures
        root = Path(__file__).resolve().parents[1]
        raw = json.dumps({"action": "opened", "number": 7, "pull_request": {
            "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"},
            "user": {"login": tfs.FIX}}, "repository": {"full_name": "acme/widgets"},
            "sender": {"login": tfs.FIX}})
        loop = self.loop()
        st = state_mod.state_for(loop)
        decisions = st.dir / "gate-decisions.jsonl"
        ledger = gate_failures.loop_ledger(loop)
        key = gate_failures.fingerprint("gate_reviewer", raw)
        env = {k: v for k, v in os.environ.items() if k != gate_failures.REDRIVE_ENV}
        # #1975/#1976: a damaged flag drops the re-drive too, but says unknown, as the dispatcher.
        damaged = "pause flag (app-ingress.json) cannot be read or is malformed"
        for paused in (True, False, None):
            with self.subTest(paused=paused), mock.patch.dict(os.environ, env, clear=True):
                if paused is None:
                    (st.dir / app_ingress.FILE).write_text("{not json")
                else:
                    app_ingress.set_paused(st, paused)
                decisions.unlink(missing_ok=True)
                ledger.record(key, {"gate": "gate_reviewer", "kind": "crash", "pr": 7,
                                    "repo": "acme/widgets", "redrivable": True}, raw)
                spent = ledger.entries()[key]["redrives"]
                lines = gate_failures.sweep(ledger, "widgets", root / "scripts", cooldown_s=0)
                text = decisions.read_text() if decisions.exists() else ""
                self.assertEqual("widgets is paused: the App's delivery is dropped" in text,
                                 paused is True, f"{lines}\n{text}")
                self.assertEqual(damaged in text, paused is None, f"{lines}\n{text}")
                if paused is not False:       # dropped, not run (#3371): still open, not counted
                    entry = ledger.entries()[key]
                    self.assertEqual((entry["resolved"], entry["redrives"]), (False, spent))
                    self.assertIn("not run: its loop is paused", lines[0])

    def test_a_redrive_by_hand_never_settles_an_event_the_gate_would_drop(self):
        # #3371 (review of #3389, F2): refused before it runs; and where the flag changes after
        # that check, the real gate drops the event and the failure stays open.
        from diaktoros import gate, redrive_action
        from diaktoros.gate import failures as gate_failures
        raw = json.dumps({"action": "opened", "number": 7, "pull_request": {
            "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"},
            "user": {"login": tfs.FIX}}, "repository": {"full_name": "acme/widgets"},
            "sender": {"login": tfs.FIX}})
        loop = self.loop()
        st = state_mod.state_for(loop)
        decisions = st.dir / "gate-decisions.jsonl"
        key = gate_failures.fingerprint("gate_reviewer", raw)
        entry = {"gate": "gate_reviewer", "kind": "crash", "pr": 7, "repo": "acme/widgets",
                 "redrivable": True}
        for where in (gate_failures.loop_ledger(loop), gate_failures.fallback_ledger()):
            for paused, why in ((True, "the loop is paused"), (None, "cannot be read or is malformed")):
                app_ingress.set_paused(st, True)
                if paused is None:
                    (st.dir / app_ingress.FILE).write_text("{not json")
                where.record(key, entry, raw)
                for late in (False, True):
                    decisions.unlink(missing_ok=True)
                    changed = (mock.patch.object(gate, "hooks_read", return_value=(True, ""))
                               if late else contextlib.nullcontext())
                    with self.subTest(ledger=where.path.parent.name, paused=paused, late=late), changed:
                        code, said = redrive_action.perform(key)
                        self.assertEqual(code, 2, said)
                        self.assertIn("not run: ", said)
                        self.assertIn("hermes dk arm --loop", said)
                        if not late:
                            self.assertIn(why, said)
                        self.assertEqual(decisions.exists(), late)      # the gate ran, and dropped it
                        kept = where.entries()[key]
                        self.assertFalse(kept["resolved"], said)
                        self.assertNotIn("claim", kept)
                        self.assertIsNotNone(where.payload(key))
            where.resolve(key, "done")

    def test_a_redrive_by_hand_runs_when_a_hook_list_is_only_unread(self):
        from diaktoros import gate, redrive_action
        loop = {"id": "widgets", "repo": "acme/widgets"}
        entry, ledger = {"redrivable": True}, mock.Mock()
        with mock.patch.object(gate, "hooks_read", return_value=(None, "HTTP 502")), \
                mock.patch.object(config, "hookless", return_value=False):
            self.assertEqual(redrive_action._refusal(loop, ledger, "k", entry), "")

    def test_a_paused_redrive_through_the_reviewer_gate_refreshes_no_merge_check(self):
        # #1297 (review of #1963): the reviewer gate's wrapper refreshes the merge check for a
        # declined event (#1797), which can read GitHub and post a status. A paused loop's re-drive
        # is dropped by gate.context; its exit must not reach that refresh either. Driven through
        # the decorated entry point, gate_reviewer.main, as the re-drive subprocess runs it.
        import os
        from diaktoros.gate import failures as gate_failures
        from scripts import gate_reviewer
        payload = json.dumps({"action": "synchronize", "number": 7, "pull_request": {
            "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"},
            "user": {"login": tfs.FIX}}, "repository": {"full_name": "acme/widgets"},
            "sender": {"login": tfs.FIX}})
        st = state_mod.state_for(self.loop())
        env = {k: v for k, v in os.environ.items() if k != gate_failures.REDRIVE_ENV}
        # (paused, re-drive) -> refreshed: only the paused re-drive is held; the normal declined
        # refresh still runs, and so does the operator's in-process run while paused.
        for paused, redrive, refreshed in ((True, True, False), (False, True, True),
                                           (True, False, True)):
            with self.subTest(paused=paused, redrive=redrive), \
                    mock.patch.dict(os.environ, {**env, **(
                        {gate_failures.REDRIVE_ENV: "k"} if redrive else {})}, clear=True), \
                    mock.patch.object(gate_reviewer.sys, "stdin", io.StringIO(payload)), \
                    mock.patch.object(gate_reviewer.merge_check, "refresh_new_head") as refresh, \
                    mock.patch.object(app_ingress, "woken_by_repo_hook", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                app_ingress.set_paused(st, paused)
                with self.assertRaises(SystemExit) as stop:
                    gate_reviewer.main()
                self.assertIn(stop.exception.code, (None, 0))
                self.assertIn("[SILENT]", out.getvalue())
                self.assertEqual(refresh.called, refreshed, refresh.call_args_list)
                if refreshed:
                    self.assertEqual(refresh.call_args.args[2:], (7, "a" * 40))

    def test_an_arm_after_the_redrive_drop_still_refreshes_no_merge_check(self):
        # #1297 (round 2 of #1963): gate.context drops the paused re-drive; if the operator arms
        # right after that read, the delivery is still dropped and its exit must not refresh the
        # merge check. The drop is carried on the exit, not decided again from the flag.
        import os
        from diaktoros.gate import failures as gate_failures
        from scripts import gate_reviewer
        payload = json.dumps({"action": "synchronize", "number": 7, "pull_request": {
            "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"},
            "user": {"login": tfs.FIX}}, "repository": {"full_name": "acme/widgets"},
            "sender": {"login": tfs.FIX}})
        st = state_mod.state_for(self.loop())
        app_ingress.set_paused(st, True)
        real_flag, reads = app_ingress.pause_flag, []

        def paused_then_armed(state):
            reads.append(real_flag(state))
            app_ingress.set_paused(st, False)        # the operator's `arm` lands right after
            return reads[-1]
        env = {k: v for k, v in os.environ.items() if k != gate_failures.REDRIVE_ENV}
        with mock.patch.dict(os.environ, {**env, gate_failures.REDRIVE_ENV: "k"}, clear=True), \
                mock.patch.object(gate_reviewer.sys, "stdin", io.StringIO(payload)), \
                mock.patch.object(gate_reviewer.merge_check, "refresh_new_head") as refresh, \
                mock.patch.object(app_ingress, "woken_by_repo_hook", return_value=False), \
                mock.patch.object(app_ingress, "pause_flag", side_effect=paused_then_armed), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                gate_reviewer.main()
        self.assertIn(stop.exception.code, (None, 0))
        self.assertIn("[SILENT]", out.getvalue())
        self.assertEqual(reads[:1], [True])
        self.assertFalse(app_ingress.paused(st))
        self.assertFalse(refresh.called, (reads, refresh.call_args_list))

    def test_a_gate_whose_main_has_no_script_file_drops_the_delivery(self):
        # #1289: an embedded interpreter or `python -c` has no __main__.__file__, so how the gate
        # was started cannot be told: the delivery is dropped (fail closed), not acted on.
        import os
        import subprocess
        from diaktoros import util
        from diaktoros.gate import failures as gate_failures
        root = Path(__file__).resolve().parents[1]
        payload = json.dumps({"action": "opened", "number": 7, "pull_request": {
            "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"},
            "user": {"login": tfs.FIX}}, "repository": {"full_name": "acme/widgets"},
            "sender": {"login": tfs.FIX}})
        decisions = state_mod.state_for(self.loop()).dir / "gate-decisions.jsonl"
        decisions.unlink(missing_ok=True)
        script = root / "scripts" / "gate_reviewer.py"
        code = ("import runpy, sys\n"
                f"sys.path.insert(0, {str(root)!r})\n"
                f"gate = runpy.run_path({str(script)!r}, run_name='embedded')\n"
                "from diaktoros.gate import failures as gate_failures\n"
                "gate_failures.run('gate_reviewer', gate['main'])\n")
        env = {k: v for k, v in os.environ.items() if k != gate_failures.REDRIVE_ENV}
        proc = subprocess.run([sys.executable, "-c", code], input=payload, capture_output=True,
                              text=True, timeout=60, cwd=str(root / "scripts"), env=env)
        self.assertIn("[SILENT]", proc.stdout, proc.stderr)
        text = decisions.read_text() if decisions.exists() else ""
        self.assertIn("leftover repo hook", text, proc.stderr)
        # Without a script file but inside an in-process gate call (the CLI's review): not dropped.
        with mock.patch.dict(sys.modules, {"__main__": type(sys)("__main__")}):
            self.assertTrue(app_ingress.woken_by_repo_hook())
            with util.gate_call():
                self.assertFalse(app_ingress.woken_by_repo_hook())

    def test_arm_refuses_while_the_apps_route_is_missing_and_repair_restores_it(self):
        routes.restore_entries({"dk-app-acme-reader": None})
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("not armed: the App's route dk-app-acme-reader is not installed", out)
        from diaktoros import doctor
        from diaktoros.doctor import hook_checks
        with mock.patch.object(doctor.gh, "api", return_value=[]):     # no hooks: still not green
            check = hook_checks.check_leftover_hooks(self.loop(), offline=False)
        self.assertEqual(check.status, doctor.UNKNOWN, check)
        self.assertIn("that route is not installed", check.detail)
        rc, out = self.run_cli(["doctor", "--loop", "widgets", "--offline", "--repair"])
        self.assertIsNotNone(routes.route("dk-app-acme-reader"), out)   # the advice holds
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertEqual(rc, 0, out)

    def test_selftest_reads_the_apps_log_not_repo_hooks_and_uninstall_sees_leftovers(self):
        from diaktoros import route_intent, selftest
        report = selftest.Report(out=io.StringIO())
        with mock.patch.object(selftest.gh, "hooks_read") as read:
            selftest.check_hook_signatures(report, self.loop())
        read.assert_not_called()
        # #1239 part 2: the App's own log is the evidence; it holds nothing for this repo yet.
        self.assertEqual([r[2] for r in report.results], [selftest.WARN])
        self.assertIn("no deliveries for this repository", report.results[0][3])
        seats = route_intent.routes_of(self.loop())
        self.assertEqual(cli_common._hook_route_names(self.loop()),
                         {seats["reviewer"], seats["fixer"]})

    def test_arm_and_pause_switch_the_flag(self):
        st = state_mod.state_for(self.loop())
        rc, out = self.run_cli(["arm", "--loop", "widgets", "--pause"])
        self.assertEqual(rc, 0, out)
        self.assertTrue(app_ingress.paused(st))
        self.assertIn("dropped before any gate runs", out)
        from diaktoros import gate
        self.assertEqual(gate.hooks_read(self.loop())[0], False)
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertEqual(rc, 0, out)
        self.assertFalse(app_ingress.paused(st))
        self.assertEqual(gate.hooks_read(self.loop())[0], True)

    def test_a_second_loop_shares_the_route_and_uninstall_keeps_it_for_the_other(self):
        other = {**self.loop(), "id": "gadgets", "repo": "acme/gadgets",
                 "state_dir": str(Path(self.loop()["state_dir"]).parent / "gadgets"),
                 "seats": {seat: {**cfg, "route": cfg["route"].replace("widgets", "gadgets")}
                           for seat, cfg in self.loop()["seats"].items()}}
        cli_common._verify_routes(other, ("app",))          # the same App's route: no collision
        with self.assertRaisesRegex(config.ConfigError, "same --host"):
            cli_common._verify_routes({**other, "host": "https://elsewhere.example"}, ("app",))
        cli_common._write_config(config.normalize(other))
        rc, out = self.run_cli(["uninstall", "--loop", "widgets"])
        self.assertIn("route kept: dk-app-acme-reader", out)
        self.assertIsNotNone(routes.route("dk-app-acme-reader"))

    def second_app_loop(self) -> Path:
        """A second loop the same App delivers for, written as ``init`` writes one."""
        other = {**self.loop(), "id": "gadgets", "repo": "acme/gadgets",
                 "state_dir": str(Path(self.loop()["state_dir"]).parent / "gadgets"),
                 "seats": {seat: {**cfg, "route": cfg["route"].replace("widgets", "gadgets")}
                           for seat, cfg in self.loop()["seats"].items()}}
        cli_common._write_config(config.normalize(other))
        return config.config_dir() / "gadgets.json"

    def mark(self, *loop_ids) -> None:
        from diaktoros.config import install_marker
        for loop_id in loop_ids:
            install_marker.path(loop_id).touch()
            self.addCleanup(install_marker.path(loop_id).unlink, missing_ok=True)

    def test_an_unfinished_sibling_does_not_stop_an_app_loops_uninstall(self):
        # #2938 review F3: uninstall reads every loop to see whether the App's route is shared.
        # That read raised on an unfinished sibling, after hooks and the job were already gone.
        from diaktoros.config import install_marker
        gadgets = self.second_app_loop()
        self.mark("gadgets")
        rc, out = self.run_cli(["uninstall", "--loop", "widgets"])       # the healthy one
        self.assertNotIn("did not finish", out)
        self.assertIn("route kept: dk-app-acme-reader", out)             # the sibling counts
        self.assertIsNotNone(routes.route("dk-app-acme-reader"))
        self.assertFalse((config.config_dir() / "widgets.json").exists(), out)
        rc, out = self.run_cli(["uninstall", "--loop", "gadgets"])       # then the unfinished one
        self.assertNotIn("route kept", out)
        self.assertIsNone(routes.route("dk-app-acme-reader"))
        self.assertEqual((gadgets.exists(), install_marker.path("gadgets").exists()),
                         (False, False), out)

    def take_back_both(self, first: str, second: str) -> None:
        from diaktoros.config import install_marker
        self.second_app_loop()
        self.mark("widgets", "gadgets")
        rc, out = self.run_cli(["uninstall", "--loop", first])
        self.assertNotIn("did not finish", out)
        self.assertIn("route kept: dk-app-acme-reader", out)
        self.assertFalse((config.config_dir() / f"{first}.json").exists(), out)
        self.assertFalse(install_marker.path(first).exists())
        self.assertEqual(install_marker.state(second), "unfinished")
        rc, out = self.run_cli(["uninstall", "--loop", second])
        self.assertNotIn("did not finish", out)
        self.assertIsNone(routes.route("dk-app-acme-reader"))
        self.assertFalse((config.config_dir() / f"{second}.json").exists(), out)
        self.assertFalse(install_marker.path(second).exists())

    def test_two_unfinished_app_loops_are_taken_back_first_made_first(self):
        self.take_back_both("widgets", "gadgets")

    def test_two_unfinished_app_loops_are_taken_back_last_made_first(self):
        self.take_back_both("gadgets", "widgets")

    def test_app_webhook_shows_and_sets_the_apps_webhook(self):
        from diaktoros import github_app, gh
        calls, state = [], {"url": "https://example.com/old", "events": ["pull_request"]}

        def as_app(loop, login, path, method="GET", body=None):
            calls.append((login, path, method, body))
            if path == "/app/hook/config" and method == "PATCH":
                state["url"] = body["url"]
                return gh.Response({"url": body["url"], "content_type": "json"}, "", 200, {})
            if path == "/app/hook/config":
                return gh.Response({"url": state["url"], "content_type": "json"}, "", 200, {})
            return gh.Response({"events": state["events"]}, "", 200, {})
        with mock.patch.object(github_app, "_as_app", side_effect=as_app):
            rc, out = self.run_cli(["app-webhook", "--loop", "widgets"])
            self.assertEqual(rc, 1, out)
            self.assertIn("not the route", out)
            self.assertIn("missing pull_request_review", out)
            self.assertIn("hermes dk app-webhook --loop widgets --set", out)
            state["events"] = ["pull_request", "pull_request_review"]
            rc, out = self.run_cli(["app-webhook", "--loop", "widgets", "--set"])
        self.assertEqual(rc, 0, out)
        self.assertIn("matches the route", out)
        [(login, _, _, body)] = [c for c in calls if c[2] == "PATCH"]
        self.assertEqual(login, READ_APP)
        url, secret = routes.target("dk-app-acme-reader", self.loop().get("host"))
        self.assertEqual((body["url"], body["secret"], body["content_type"]),
                         (url, secret.decode() if isinstance(secret, bytes) else secret, "json"))
        self.assertNotIn(body["secret"], out)                          # never printed

    def test_app_webhook_needs_a_mapped_app(self):
        loop = self.loop()
        for bad in ({"ingress_app": ""}, {"ingress_app": "not-mapped[bot]"},
                    {"ingress_app": tfs.FIX}):
            with self.subTest(bad=bad), self.assertRaisesRegex(config.ConfigError, "ingress_app"):
                config.normalize({**loop, **bad})
        with self.assertRaisesRegex(config.ConfigError, "'ingress' must be one of"):
            config.normalize({**loop, "ingress": "smoke-signals"})


class Switch(app_cli.Base):
    def test_set_moves_a_repo_hooks_loop_onto_the_apps_webhook(self):
        rc, out = self.run_cli(self.app_argv(
            reader=READ_APP, tokens=[(tfs.FIX, self.pats["fix"])],
            apps=[(app_cli.BOT_REV, 5416187, self.key("rev")), (READ_APP, 5416115, self.key("read"))]))
        self.assertEqual(rc, 0, out)
        self.addCleanup(lambda: routes.restore_entries({"dk-app-acme-reader": None}))
        self.assertIsNone(routes.route("dk-app-acme-reader"))
        rc, out = self.run_cli(["set", "--loop", "widgets", "--ingress", "app-webhook",
                                "--ingress-app", READ_APP])
        self.assertEqual(rc, 0, out)
        entry = routes.route("dk-app-acme-reader")
        self.assertEqual(entry["script"], "gate_app.py")
        from diaktoros import route_intent
        self.assertIn("dk-app-acme-reader", json.dumps(route_intent.load(config.load_id("widgets"))))
        self.assertIn("route written: dk-app-acme-reader", out)
        from diaktoros.gate import shims as gate_shims
        found, why = gate_shims.resolve(gate_shims.home_for(entry["profile"]), entry["script"])
        self.assertIsNotNone(found, why)               # the gateway can run the route's script
        self.assertEqual([c for c in gate_shims.live_checks(config.load_id("widgets"))
                          if c[1] == "absent"], [])
        self.assertIn("app-webhook --loop widgets --set", out)
        self.assertIn("the gates now drop what they deliver", out)

    def bounded(self, argv, seconds=20):
        """``run_cli(argv)`` in a thread: its result, or a failure when it does not come back."""
        import threading
        got = []
        run = threading.Thread(target=lambda: got.append(self.run_cli(argv)), daemon=True)
        run.start()
        run.join(seconds)
        self.assertFalse(run.is_alive(), f"`{' '.join(argv[:6])} ...` did not come back in {seconds}s")
        return got[0]

    def lock_is_free(self):
        import threading
        took = []

        def take():
            with config.push_policy_lock():
                took.append(True)
        other = threading.Thread(target=take, daemon=True)
        other.start()
        other.join(10)
        self.assertEqual(took, [True], "the config lock was left held")

    def test_a_bound_move_onto_the_apps_webhook_is_refused_and_would_not_hang(self):
        # #3485 F1/F2, on the case that deadlocked: an App mapped and `ingress_app` set in
        # advance, so nothing but the move itself is asked for and the App's route would be
        # installed. The bound run holds the config lock; that install's own write took it again.
        from diaktoros.cli import as_seen, set_adjudication
        rc, out = self.run_cli(self.app_argv(
            reader=READ_APP, tokens=[(tfs.FIX, self.pats["fix"])],
            apps=[(app_cli.BOT_REV, 5416187, self.key("rev")), (READ_APP, 5416115, self.key("read"))]))
        self.assertEqual(rc, 0, out)
        self.addCleanup(lambda: routes.restore_entries({"dk-app-acme-reader": None}))
        rc, out = self.run_cli(["set", "--loop", "widgets", "--ingress-app", READ_APP])
        self.assertEqual(rc, 0, out)
        file = config.config_dir() / "widgets.json"
        before = file.read_bytes()
        self.assertEqual(json.loads(before)["ingress_app"], READ_APP)
        move = ["set", "--loop", "widgets", "--ingress", "app-webhook",
                "--if-config", as_seen.digest(before)]
        rc, out = self.bounded(move)
        self.assertEqual(rc, 2, out)
        self.assertIn("--if-config binds a move between the sweep and repo hooks. Moving onto a "
                      "GitHub App's webhook installs the App's route as well", out)
        self.assertEqual(file.read_bytes(), before)
        self.assertIsNone(routes.route("dk-app-acme-reader"))
        self.lock_is_free()
        # The path itself, with the refusal taken away: it reaches the route install under the
        # held lock. That is an error at once now, not a wait, and still nothing is written.
        real = set_adjudication.unbound
        with mock.patch.object(set_adjudication, "unbound",
                               side_effect=lambda args: "" if "binds a move between" in real(args) else real(args)):
            rc, out = self.bounded(move)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("the config lock is already held by this command", out)
        self.assertEqual(file.read_bytes(), before)
        self.assertIsNone(routes.route("dk-app-acme-reader"))
        self.lock_is_free()
        rc, out = self.run_cli(move[:-2])               # and without the flag it is the move it was
        self.assertEqual(rc, 0, out)
        self.assertIn("route written: dk-app-acme-reader", out)

    def test_set_refuses_the_apps_route_when_a_sharing_loop_has_no_host(self):
        # #1298: another loop on the same App's route with an empty host is a host mismatch.
        rc, out = self.run_cli(self.app_argv(
            reader=READ_APP, tokens=[(tfs.FIX, self.pats["fix"])],
            apps=[(app_cli.BOT_REV, 5416187, self.key("rev")), (READ_APP, 5416115, self.key("read"))]))
        self.assertEqual(rc, 0, out)
        self.addCleanup(lambda: routes.restore_entries({"dk-app-acme-reader": None}))
        loop = config.load_id("widgets")
        hostless = {**loop, "id": "gadgets", "repo": "acme/gadgets", "host": "",
                    "ingress": "app-webhook", "ingress_app": READ_APP,
                    "state_dir": str(Path(loop["state_dir"]).parent / "gadgets"),
                    "seats": {seat: {**cfg, "route": cfg["route"].replace("widgets", "gadgets")}
                              for seat, cfg in loop["seats"].items()}}
        self.assertEqual(config.app_route(hostless), "dk-app-acme-reader")
        cli_common._write_config(config.normalize(hostless))
        rc, out = self.run_cli(["set", "--loop", "widgets", "--ingress", "app-webhook",
                                "--ingress-app", READ_APP])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("shared with loops on no host", out)
        self.assertIsNone(routes.route("dk-app-acme-reader"))


class InitHooks(app_cli.Base):
    def test_init_hooks_on_an_app_loop_promises_no_hooks(self):
        rc, out = self.run_cli(self.app_argv(
            "--ingress", "app-webhook", "--ingress-app", READ_APP, "--hooks",
            reader=READ_APP, tokens=[(tfs.FIX, self.pats["fix"])],
            apps=[(app_cli.BOT_REV, 5416187, self.key("rev")), (READ_APP, 5416115, self.key("read"))]))
        self.addCleanup(lambda: routes.restore_entries({"dk-app-acme-reader": None}))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("created paused", out)
        self.assertNotIn("the hooks are ARMED", out)
        self.assertIn("next: hermes dk app-webhook --loop widgets --set", out)


class Dispatch(unittest.TestCase):
    def test_the_gate_is_read_from_the_payloads_shape(self):
        pr = {"number": 7}
        repo = {"full_name": "acme/widgets"}
        for payload, want in (
                ({"action": "submitted", "review": {}, "pull_request": pr, "repository": repo}, "gate_fixer"),
                ({"action": "opened", "pull_request": pr, "repository": repo}, "gate_reviewer"),
                ({"action": "opened", "issue": {}, "repository": repo}, "gate_triage"),
                ({"zen": "Keep it simple.", "hook_id": 1}, ""),
                ({"action": "created", "comment": {}, "issue": {}, "repository": repo}, "gate_triage"),
                ({"action": "created", "comment": {}, "pull_request": pr, "repository": repo}, ""),
                ({"action": "edited", "rule": {"name": "main"}, "repository": repo}, "gate_reviewer"),
                ({"action": "deleted", "repository_ruleset": {}, "repository": repo}, "gate_reviewer"),
                ({"action": "created", "installation": {}}, ""),
                ({"ref": "refs/heads/main", "repository": repo}, "")):
            with self.subTest(want=want, keys=sorted(payload)):
                self.assertEqual(app_ingress.gate_for(payload)[0], want)

    def run_dispatch(self, payload, loop):
        from scripts import gate_app
        self.addCleanup(setattr, sys, "argv", list(sys.argv))   # the dispatcher renames argv[0]
        out = io.StringIO()
        with mock.patch.object(gate_app.sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(gate_app.config, "loop_for_repo", return_value=loop), \
                mock.patch.object(gate_app.gate_failures if hasattr(gate_app, "gate_failures")
                                  else __import__("diaktoros.gate.failures").gate.failures,
                                  "run") as run, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) if loop is None or not config.app_ingress(loop) \
                or loop.get("_paused") else contextlib.nullcontext():
            gate_app.main()
        return run, out.getvalue()

    def test_a_repo_hooks_loop_or_a_paused_loop_is_not_woken(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        payload = {"action": "opened", "pull_request": {"number": 7},
                   "repository": {"full_name": "acme/widgets"}}
        hooks_loop = {"id": "w", "repo": "acme/widgets", "ingress": "repo-hooks", "ingress_app": "",
                      "state_dir": tmp.name}
        run, out = self.run_dispatch(payload, hooks_loop)
        run.assert_not_called()
        self.assertIn("[SILENT]", out)
        app_loop = {**hooks_loop, "ingress": "app-webhook", "ingress_app": READ_APP}
        app_ingress.set_paused(state_mod.state_for(app_loop), True)
        run, out = self.run_dispatch(payload, {**app_loop, "_paused": True})
        run.assert_not_called()
        app_ingress.set_paused(state_mod.state_for(app_loop), False)
        run, out = self.run_dispatch(payload, app_loop)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], "gate_reviewer")
        self.assertTrue(sys.argv[0].endswith("gate_reviewer.py"))   # decisions name the real gate

    def test_a_corrupt_pause_flag_drops_the_delivery_and_reads_unknown(self):
        """#1295: an unreadable or malformed pause flag fails closed at the dispatcher, and the
        loop's armed state is unknown (not armed, not "paused") for the watchdog and explain."""
        import tempfile
        from diaktoros import explain, gate
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        payload = {"action": "opened", "pull_request": {"number": 7},
                   "repository": {"full_name": "acme/widgets"}}
        loop = {"id": "w", "repo": "acme/widgets", "ingress": "app-webhook", "ingress_app": READ_APP,
                "state_dir": tmp.name}
        flag = state_mod.state_for(loop).dir / app_ingress.FILE
        flag.parent.mkdir(parents=True, exist_ok=True)
        for bad in ("{not json", "[]", "{}", json.dumps({"paused": "no"}),
                    json.dumps({"paused": None})):
            with self.subTest(flag=bad):
                flag.write_text(bad)
                self.assertTrue(app_ingress.paused(state_mod.state_for(loop)))
                run, out = self.run_dispatch(payload, {**loop, "_paused": True})
                run.assert_not_called()
                self.assertIn("[SILENT]", out)
                armed, why = gate.hooks_read(loop)
                self.assertIsNone(armed)
                self.assertIn("cannot be read or is malformed", why)
                self.assertTrue(explain._explain_app_ingress(loop, armed).startswith("unknown"))
        flag.write_text(json.dumps({"paused": False}))
        run, out = self.run_dispatch(payload, loop)
        run.assert_called_once()
        self.assertEqual(gate.hooks_read(loop)[0], True)

    def app_loop(self) -> dict:
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        loop = {"id": "w", "repo": "acme/widgets", "ingress": "app-webhook", "ingress_app": READ_APP,
                "state_dir": tmp.name}
        state_mod.state_for(loop).dir.mkdir(parents=True, exist_ok=True)
        return loop

    PR_OPENED = {"action": "opened", "pull_request": {"number": 7},
                 "repository": {"full_name": "acme/widgets"}}

    def test_a_dangling_flag_symlink_is_unknown_and_a_missing_flag_is_armed(self):
        """#1295 review F2: an entry at the flag's path that cannot be read is not "missing"."""
        from diaktoros import gate
        loop = self.app_loop()
        st = state_mod.state_for(loop)
        flag = st.dir / app_ingress.FILE
        self.assertIs(app_ingress.pause_flag(st), False)          # missing: armed, delivers
        run, _ = self.run_dispatch(self.PR_OPENED, loop)
        run.assert_called_once()
        flag.symlink_to(st.dir / "nowhere.json")
        self.assertFalse(flag.exists())
        self.assertIsNone(app_ingress.pause_flag(st))
        self.assertIsNone(gate.hooks_read(loop)[0])
        run, out = self.run_dispatch(self.PR_OPENED, {**loop, "_paused": True})
        run.assert_not_called()
        self.assertIn("[SILENT]", out)

    def dispatch_logged(self, loop) -> list[str]:
        """The dispatcher's drop, with what it logged."""
        from scripts import gate_app
        with mock.patch.object(gate_app, "log") as log:
            run, _ = self.run_dispatch(self.PR_OPENED, {**loop, "_paused": True})
        run.assert_not_called()
        return [c.args[0] for c in log.call_args_list]

    def test_the_dispatcher_says_unknown_apart_from_paused(self):
        """#1295 review F4: a damaged flag's drop is logged and recorded as unknown, with the
        repair, and a real pause still as an ordinary pause."""
        from diaktoros.gate import decisions as gate_decisions
        loop = self.app_loop()
        st = state_mod.state_for(loop)
        (st.dir / app_ingress.FILE).write_text("{not json")
        logged = self.dispatch_logged(loop)
        recorded = gate_decisions.read(loop)[-1]
        for said in (logged[-1], recorded["reason"]):
            self.assertIn("pause flag (app-ingress.json) cannot be read or is malformed", said)
            self.assertIn("`hermes dk arm --loop w` rewrites it", said)
            self.assertNotIn("is paused", said)
        self.assertEqual(recorded["decision"], "declined")
        app_ingress.set_paused(st, True)
        logged = self.dispatch_logged(loop)
        recorded = gate_decisions.read(loop)[-1]
        for said in (logged[-1], recorded["reason"]):
            self.assertIn("w is paused: the App's delivery is dropped", said)
            self.assertNotIn("malformed", said)

    def test_arm_pause_does_not_confirm_a_damaged_read_back(self):
        """#1295 review F3: a pause write whose read-back is damaged is "state unknown"."""
        from diaktoros import arm_action
        loop = self.app_loop()
        st = state_mod.state_for(loop)

        def damaged(state, value):
            (state.dir / app_ingress.FILE).write_text(json.dumps({"paused": "yes"}))
        with mock.patch.object(app_ingress, "set_paused", side_effect=damaged):
            lines, ok = arm_action.perform(loop, False)
        self.assertFalse(ok, lines)
        self.assertEqual(lines, ["the pause flag did not read back: state unknown"])
        lines, ok = arm_action.perform(loop, False)      # control: a real pause reads back
        self.assertTrue(ok, lines)
        self.assertIs(app_ingress.pause_flag(st), True)

    def sweep(self, loop):
        """One real watchdog sweep (``watch_mode.TEST`` off, so it reads ``gate.hooks_read``),
        with GitHub's listing and probe stubbed: ``open_prs`` is called only by a sweep that
        goes on to recover, re-drive and drain."""
        from diaktoros import gh, watch_mode
        from scripts import watchdog
        with mock.patch.object(watch_mode, "TEST", False), \
                mock.patch.object(watchdog.gh, "auth_probe",
                                  return_value=gh.Response({"login": "rev"}, "", 200, {})), \
                mock.patch.object(watchdog.gh, "open_prs", return_value=None) as listing, \
                mock.patch.object(watchdog, "drain_queued") as drain, \
                mock.patch.object(watchdog, "_recover") as recover:
            lines = watchdog.sweep_loop(loop, state_mod.state_for(loop))
        return lines, listing, drain, recover

    def test_the_watchdog_starts_nothing_on_a_damaged_flag(self):
        """#1295 review F1: through the sweep itself, a damaged flag stops it before the listing,
        heal, re-drive, recovery and drain; it is said as unknown, not as a pause."""
        loop = self.app_loop()
        st = state_mod.state_for(loop)
        (st.dir / app_ingress.FILE).write_text("{not json")
        lines, listing, drain, recover = self.sweep(loop)
        listing.assert_not_called()
        drain.assert_not_called()
        recover.assert_not_called()
        self.assertTrue(any("armed state unknown" in line and "nothing started" in line
                            for line in lines), lines)
        self.assertFalse(any("sweeping anyway" in line for line in lines), lines)
        lines, *_ = self.sweep(loop)              # said once per cooldown, not every sweep
        self.assertFalse(any("armed state unknown" in line for line in lines), lines)
        app_ingress.set_paused(st, False)          # control: confirmed armed, the sweep goes on
        lines, listing, _, _ = self.sweep(loop)
        listing.assert_called()
        self.assertFalse(any("armed state unknown" in line for line in lines), lines)

    def test_drain_names_a_damaged_flag_not_a_hook_list(self):
        """#1969: ``--drain --loop`` on an App loop whose pause flag is damaged says so; the loop
        has no repo hook list, so "hook list unreadable" was the wrong reason."""
        import argparse
        from diaktoros import watch_mode
        from diaktoros.state import migrate
        from scripts import watchdog
        loop = self.app_loop()
        (state_mod.state_for(loop).dir / app_ingress.FILE).write_text("{not json")
        args = argparse.Namespace(loop="w", drain=True, seat="reviewer", conflicts=False)
        out = io.StringIO()
        with mock.patch.object(watch_mode, "TEST", False), \
                mock.patch.object(migrate, "migrating", return_value=None), \
                mock.patch.object(watchdog.config, "load_id", return_value=loop), \
                mock.patch.object(watchdog, "drain") as drain, \
                contextlib.redirect_stdout(out):
            watchdog.run(args, 60.0)
        drain.assert_not_called()
        said = out.getvalue()
        self.assertIn("w: pause flag unreadable (the pause flag (app-ingress.json)", said)
        self.assertIn("nothing drained", said)
        self.assertNotIn("hook list", said)
        repo_hooks = {"id": "w", "repo": "acme/widgets"}     # control: a repo-hook loop's wording
        self.assertEqual(watchdog.not_drained(repo_hooks, None, "HTTP 401"),
                         "w: hook list unreadable (HTTP 401) — nothing drained")
        self.assertEqual(watchdog.not_drained(loop, False, ""), "w: hooks are paused — nothing drained")


if __name__ == "__main__":
    unittest.main()
