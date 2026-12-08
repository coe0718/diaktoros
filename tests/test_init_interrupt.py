#!/usr/bin/env python3
"""Issue #2920: Ctrl-C partway through ``hermes dk init`` takes back what it had written.

``test_setup``'s fixture: the real ``init`` through ``setup``, a stub GitHub, a temp HOME. An
interrupt is raised right after a step has done its work, so what is taken back was really
there. What is asserted is the host afterwards, not only what was printed: the Hermes home is
as it was before, the repo has no hook, and the same command then installs the loop.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import os
import pathlib
import shlex
import signal
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_setup as base  # noqa: E402
from diaktoros import config, gh, route_intent, routes  # noqa: E402
from diaktoros.cli import common as cli_common, init_interrupt  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402
from diaktoros.gate import shims as gate_shims  # noqa: E402

LOOP_ID, LOOP_FILE = base.LOOP_ID, base.LOOP_FILE
HANDLER = signal.getsignal(signal.SIGINT)     # as the process started: before any rollback ran
TAKEN_BACK = ("\ninit interrupted. What it had written was taken back ({}gate shims, routes, "
              "route intent, config); nothing is installed.\n")


def after(module, name):
    """``module.name`` doing its real work, then Ctrl-C (its dry run is let by)."""
    real = getattr(module, name)

    def step(*args, dry_run=False, **kwargs):
        if dry_run:
            return real(*args, dry_run=True, **kwargs)
        real(*args, **kwargs)
        raise KeyboardInterrupt
    return patch.object(module, name, side_effect=step)


class Interrupt(base.Setup):
    ADMIN = ("--admin-token", t.FIXER)

    def setUp(self):
        super().setUp()
        self.world({"hooks": []})

    def world(self, change=None) -> dict:
        now = json.loads(t.WORLD_FILE.read_text())
        if change:
            t.WORLD_FILE.write_text(json.dumps({**now, **change}))
        return now

    def host(self) -> dict:
        """Every file under the Hermes home with its bytes (lock files apart: they are made
        once and never deleted), and the repo's hooks."""
        home = pathlib.Path(os.environ["HERMES_HOME"])
        files = {str(path.relative_to(home)): path.read_bytes()
                 for path in sorted(home.rglob("*"))
                 if path.is_file() and path.suffix != ".lock"}
        return {"files": files, "hooks": self.world()["hooks"]}

    def ready(self, *flags) -> dict:
        """The host once setup has done its own first step (the runtime file, which it keeps)
        and init has written nothing: what an interrupted init must leave."""
        with patch.object(cli_common, "_write_config", side_effect=KeyboardInterrupt):
            rc, out = self.setup_cli(*self.flags(*flags))
        self.assertEqual((rc, LOOP_FILE.exists()), (130, False), out)
        self.assertIn("Run it again to go on", out)
        self.assertNotIn("uninstall", out)
        return self.host()

    def assert_as_it_was(self, before: dict, out: str):
        now = self.host()
        self.assertEqual(sorted(now["files"]), sorted(before["files"]), out)
        self.assertEqual(now, before, out)
        self.assertEqual((LOOP_FILE.exists(), install_marker.state(LOOP_ID)), (False, ""))

    def posting(self, stop_at: int, lose_response: bool = False):
        """``gh.api`` with Ctrl-C at the ``stop_at``-th hook POST: before it is sent, or (a
        response that never arrived) after GitHub has made the hook."""
        real, posts = gh.api, []

        def api(loop, path, *args, **kwargs):
            if kwargs.get("method") == "POST" and path.endswith("/hooks"):
                posts.append(path)
                if len(posts) == stop_at:
                    if lose_response:
                        real(loop, path, *args, **kwargs)
                    raise KeyboardInterrupt
            return real(loop, path, *args, **kwargs)
        return patch.object(gh, "api", api)

    def test_ctrl_c_after_any_step_leaves_the_host_as_it_was_and_setup_installs_it_next(self):
        steps = {                      # the step, and whether the hook step had begun by then
            "config": (lambda: after(cli_common, "_write_config"), False),
            "routes": (lambda: after(cli_common, "_install_routes"), False),
            "route intent": (lambda: after(route_intent, "record_live"), False),
            "gate shims": (lambda: after(gate_shims, "install"), False),
            "one hook made": (lambda: self.posting(2), True),
            "a hook whose response was lost": (lambda: self.posting(1, lose_response=True), True),
            "the last hook's response lost": (lambda: self.posting(2, lose_response=True), True),
            "every hook made": (lambda: after(cli_common, "_install_hooks"), True),
            "the marker removed": (lambda: after(install_marker, "_remove"), True),
        }
        before = self.ready(*self.ADMIN)
        for name, (interrupt, hooking) in steps.items():
            with self.subTest(name):
                with interrupt():
                    rc, out = self.setup_cli(*self.flags(*self.ADMIN))
                self.assertEqual(rc, 130, out)
                self.assertIn(TAKEN_BACK.format("hooks, " * hooking), out)
                self.assertIn("Run it again to go on", out)
                self.assertNotIn("uninstall", out)
                self.assertNotIn("ROLLBACK FAILED", out)
                self.assert_as_it_was(before, out)
        rc, out = self.setup_cli(*self.flags(*self.ADMIN))
        self.assertEqual((rc, len(self.world()["hooks"])), (0, 2), out)
        self.assertEqual(config.load_id(LOOP_ID)["repo"], t.REPO)
        t.run_cli(t.parser_for(None).parse_args(
            ["uninstall", "--loop", LOOP_ID, *self.ADMIN]))

    def test_init_interrupted_before_it_writes_anything_is_safe_to_run_again(self):
        before = self.ready()
        self.assertEqual(self.ready(), before)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)

    def test_without_hooks_the_repos_hooks_are_not_read_or_touched(self):
        """No hook step: a hook that is there (an earlier install's) stays, and is not listed."""
        left = {"id": 7, "active": True, "events": ["pull_request"],
                "config": {"url": "https://elsewhere.example/hook"}}
        self.world({"hooks": [left]})
        real, calls = gh.request, []
        # Interrupted at the very end, past where a hook step would have been.
        with after(install_marker, "_remove"), patch.object(
                gh, "request", side_effect=lambda *a, **k: calls.append(a[1]) or real(*a, **k)):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual((rc, self.world()["hooks"]), (130, [left]), out)
        self.assertIn(TAKEN_BACK.format(""), out)
        self.assertEqual([path for path in calls if "/hooks" in path], [])

    def test_the_interrupt_still_reaches_whoever_ran_init(self):
        init = ["init", "--repo", t.REPO, "--id", LOOP_ID, "--host", t.HOST,
                "--reviewer", t.REVIEWER, "--fixer", t.FIXER,
                "--reviewer-profile", "reviewer-profile", "--fixer-profile", "fixer-profile",
                "--token", f"{t.REVIEWER}={t.SEAT_PATS[0]}",
                "--token", f"{t.FIXER}={t.SEAT_PATS[1]}", *t.READER_ARGS]
        before = self.ready()
        with after(gate_shims, "install"), self.assertRaises(KeyboardInterrupt):
            t.run_cli(t.parser_for(None).parse_args(init))
        self.assert_as_it_was(before, "")

    def test_a_second_ctrl_c_during_the_rollback_is_held_off_and_the_handler_put_back(self):
        real, seen = routes.restore_entries, []

        def restore(entries):
            seen.append(signal.getsignal(signal.SIGINT))
            os.kill(os.getpid(), signal.SIGINT)          # the operator, again
            return real(entries)
        self.addCleanup(signal.signal, signal.SIGINT, HANDLER)
        before = self.ready()
        with after(gate_shims, "install"), patch.object(routes, "restore_entries", restore):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual((rc, seen), (130, [signal.SIG_IGN]), out)
        self.assertIs(signal.getsignal(signal.SIGINT), HANDLER)
        self.assert_as_it_was(before, out)

    def test_a_step_that_cannot_be_undone_is_named_and_the_rest_still_are(self):
        before = self.ready()
        with after(gate_shims, "install"), patch.object(
                routes, "restore_entries", side_effect=OSError("registry is read-only")):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 130, out)
        self.assertIn("init interrupted. ROLLBACK FAILED — inspect before retrying: routes: "
                      "registry is read-only\n", out)
        self.assertNotIn("nothing is installed", out)
        # The routes are still there: this is what "inspect" finds. Put the registry right.
        leftover = [name for name in json.loads(routes.subs_path().read_text()) if LOOP_ID in name]
        self.assertTrue(leftover)
        routes.restore_entries({name: None for name in leftover})
        self.assert_as_it_was(before, out)               # nothing else was left

    def test_a_config_that_cannot_be_removed_stays_marked_and_setup_names_the_uninstall(self):
        """What is left when the rollback cannot finish is what an init that died leaves: a
        marked loop. With a hook admin the command printed carries it, and works as printed."""
        with self.posting(2), patch.object(init_interrupt, "take_back"):     # nothing undone
            rc, out = self.setup_cli(*self.flags(*self.ADMIN))
        self.assertEqual((rc, install_marker.state(LOOP_ID)), (130, "unfinished"), out)
        self.assertIn("It is marked unfinished and is not run.", out)
        printed = next(line.strip() for line in out.splitlines() if "dk uninstall" in line)
        self.assertEqual(printed, f"hermes dk uninstall --loop {LOOP_ID} --admin-token {t.FIXER}")
        rc, gone = t.run_cli(t.parser_for(None).parse_args(shlex.split(printed)[2:]))
        self.assertEqual((rc, LOOP_FILE.exists(), self.world()["hooks"]), (0, False, []), gone)

    def test_hooks_added_to_an_installed_loop_are_removed_on_ctrl_c_too(self):
        """``_install_hooks`` as ``set``/``apply`` use it: no init around it, so its own cleanup."""
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        for name, lost in (("before the second POST", False), ("its response lost", True)):
            with self.subTest(name), self.posting(2, lose_response=lost), \
                    self.assertRaises(KeyboardInterrupt):
                said = io.StringIO()
                try:
                    with contextlib.redirect_stdout(said):
                        cli_common._install_hooks(loop, t.FIXER)
                finally:
                    self.assertEqual(self.world()["hooks"], [], name)
                    self.assertEqual(said.getvalue(), "interrupted while creating hooks: the "
                                     "ones already created were removed\n")
        self.assertEqual(len(cli_common._install_hooks(loop, t.FIXER)), 2)
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID, *self.ADMIN]))

    def test_a_hook_that_cannot_be_deleted_is_named(self):
        real, before = gh.fetch, self.ready(*self.ADMIN)
        for answer, said in (((None, "HTTP 403"), "not deleted: {0} (HTTP 403), {1} (HTTP 403)"),
                             ((None, ""), "still there after DELETE: {0}, {1}")):
            self.world({"hooks": []})

            def fetch(loop, path, method="GET", *args, answer=answer, **kwargs):
                return answer if method == "DELETE" else real(loop, path, method, *args, **kwargs)
            with self.subTest(said), after(cli_common, "_install_hooks"), \
                    patch.object(gh, "fetch", fetch):
                rc, out = self.setup_cli(*self.flags(*self.ADMIN))
            made = sorted(hook["id"] for hook in self.world()["hooks"])
            self.assertEqual((rc, len(made)), (130, 2), out)
            self.assertIn("ROLLBACK FAILED — inspect before retrying: hooks: "
                          + said.format(*made) + "\n", out)
            self.assertEqual(self.host()["files"], before["files"], "the rest was taken back")
        # The next init refuses those hooks loudly, with the commands that delete them.
        rc, out = self.setup_cli(*self.flags(*self.ADMIN))
        self.assertIn("already has repo hook(s) posting to this loop's routes", out)
        self.world({"hooks": []})


for _name in dir(base.Setup):          # setup's own tests are run by their own module
    if _name.startswith("test_") and _name not in vars(Interrupt):
        setattr(Interrupt, _name, None)

if __name__ == "__main__":
    unittest.main()
