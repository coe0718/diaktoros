#!/usr/bin/env python3
"""#3372: a Hermes profile made from the desktop page, through Hermes's own commands. Hermes is
two stand-ins here: a ``hermes`` on disk that records how it was run and makes a profile, and a
``hermes_cli`` whose model list the real child program reads in its own process."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parents[n]) for n in (1, 0)]
import test_desktop_setup as setup  # noqa: E402
from diaktoros import config, profile_setup, seat_model  # noqa: E402
from diaktoros.desktop_api import BadRequest, Conflict  # noqa: E402

ASK, RESOLVE = seat_model.run_resolver, seat_model.resolve_profile       # Base stands in for both
KEY = "sk-or-v1-0123456789abcdef0123"
HERMES = f"""#!{sys.executable}
import json, os, pathlib, shutil, sys
home = pathlib.Path(os.environ["HERMES_HOME"])
args = sys.argv[1:]
with open(home / "ran.jsonl", "a") as out:
    out.write(json.dumps({{"args": args, "env": sorted(os.environ), "input": not os.path.samestat(os.fstat(0), os.stat(os.devnull))}}) + "\\n")
fail = home / "fail"
if fail.exists() and fail.read_text() in args:
    print("Working...\\nError: no {KEY} for you")
    sys.exit(3)
meanwhile = home / "meanwhile"
if meanwhile.exists():                      # someone else makes the profile just before this does
    theirs = home / "profiles" / meanwhile.read_text()
    theirs.mkdir()
    (theirs / "config.yaml").write_text("model: theirs\\n")
if "create" in args:
    made = home / ("elsewhere" if (home / "lost").exists() else "profiles") / args[4]
    made.mkdir(parents=True)
    (made / "config.yaml").write_text("model: {{}}\\n")
elif "set" in args:
    config, late = home / "profiles" / args[1] / "config.yaml", home / "late"
    late = late.exists() and late.read_text().split()
    if late and late[0] in args:            # someone else replaces it once this has started
        shutil.rmtree(config.parent)
        config.parent.mkdir()
        config.write_text("x: 1\\n")
    with open(config, "a") as out:
        out.write(args[4] + ": " + args[5] + "\\n")
    if late and late[0] in args:
        sys.exit(int(late[1]))
"""
INVENTORY = """
import os
def load_picker_context():
    print("Hermes says this on stdout")
    return os.environ["HERMES_HOME"]
def build_models_payload(ctx, **how):
    assert how == {"probe_custom_providers": False, "non_blocking_catalogs": True, "canonical_order": True}
    row = lambda slug, models, own=False: {"slug": slug, "name": slug.title(), "models": models,
                                           "is_user_defined": own, "api_key": "%s"}
    return {"providers": [row("anthropic", ["opus", "sonnet"]), row("copilot", ["gpt"]),
                          row("empty", []), row("custom:mine", ["local"], own=True),
                          row(os.path.basename(ctx), ["m%%d" %% n for n in range(300)])]}
""" % KEY
CREATE = "hermes -p default profile create seat1 --no-alias"
PROVIDER = "hermes -p seat1 config set model.provider anthropic"
MODEL = "hermes -p seat1 config set model.default opus"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.home = root / "hermes-home"
        (self.home / "profiles").mkdir(parents=True)
        source = root / "source" / "hermes_cli"
        source.mkdir(parents=True)
        (source / "__init__.py").write_text("")
        (source / "inventory.py").write_text(INVENTORY)
        script = root / "hermes"
        script.write_text(HERMES)
        script.chmod(0o755)
        self.described = {"model": "", "requested": "auto"}
        self.resolve = mock.Mock(return_value=mock.Mock(provider="anthropic", model="opus"))
        for patch in (mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home),
                                                   "DIAKTOROS_HERMES": str(script),
                                                   "OPENROUTER_API_KEY": KEY}),
                      mock.patch.object(seat_model, "hermes_interpreter",
                                        return_value=(sys.executable, str(source.parent))),
                      mock.patch.object(seat_model, "run_resolver",
                                        side_effect=lambda *a, **k: self.described),
                      mock.patch.object(seat_model, "resolve_profile", self.resolve)):
            patch.start()
            self.addCleanup(patch.stop)

    def profile(self, name="seat1"):
        (self.home / "profiles" / name).mkdir()
        (self.home / "profiles" / name / "config.yaml").write_text("x: 1\n")

    def ran(self) -> list[dict]:
        path = self.home / "ran.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def make(self, provider="anthropic", model="opus"):
        shown = profile_setup.plan_view("seat1", provider, model)
        return profile_setup.perform_view("seat1", provider, model, shown["confirmation"])


class Plan(Base):
    def test_it_lists_the_signed_in_providers_a_seat_can_use_and_no_key(self):
        got = profile_setup.plan_view("seat1")
        self.assertEqual([(row["provider"], len(row["models"])) for row in got["providers"]],
                         [("anthropic", 2), ("hermes-home", profile_setup.MODELS_MAX)],
                         "read as the default profile; a provider the proxy cannot forward, one "
                         "with no model and a custom endpoint are left out")
        self.assertNotIn(KEY, json.dumps(got))
        self.assertEqual((got["commands"], got["exists"]), ([CREATE], False))
        self.assertEqual(self.ran(), [], "a plan runs none of Hermes's commands")

    def test_the_commands_are_hermes_own_and_say_keys_may_be_copied(self):
        got = profile_setup.plan_view("seat1", "anthropic", "opus")
        self.assertEqual(got["commands"], [CREATE, PROVIDER, MODEL])
        self.assertIn("API keys", got["keys"])

    def test_a_profile_that_is_there_is_never_changed_with_a_model_or_without_one(self):
        self.profile()
        for model, terminal in (("theirs", ""), ("", "`hermes -p seat1 model`")):
            with self.subTest(model=model):
                self.described = {"model": model}
                got = profile_setup.plan_view("seat1")
                self.assertEqual((got["exists"], got["model"], got["commands"], got["providers"],
                                  got["keys"], got["confirmation"]), (True, model, [], [], "", ""))
                self.assertIn(terminal, got["terminal"])
                self.assertEqual(bool(got["terminal"]), not model)
                with self.assertRaisesRegex(Conflict, "does not change it"):
                    profile_setup.plan_view("seat1", "anthropic", "opus")
                with self.assertRaises(Conflict):
                    profile_setup.perform_view("seat1", "", "", "")
        self.assertEqual(self.ran(), [])

    def test_with_no_signed_in_provider_it_sends_the_person_to_a_terminal(self):
        with mock.patch.object(profile_setup, "_providers", return_value=[]):
            self.assertIn("`hermes -p default model`", profile_setup.plan_view("seat1")["terminal"])

    def test_a_name_or_a_model_that_could_be_anything_else_is_refused_and_not_repeated(self):
        token = "ghp_" + "a1b2c3d4" * 5
        for name in ("", None, 7, "default", "-p", "Bad", "a b", "../x", "a" * 65, "seat1\n",
                     token, "a" * 40):
            with self.subTest(name=name), self.assertRaises(BadRequest) as caught:
                profile_setup.plan_view(name)
            if isinstance(name, str) and len(name) > 30:
                self.assertNotIn(name, str(caught.exception))
        for provider, model in (("anthropic", ""), ("", "opus"), ("anthropic", "gpt"), ("nope", "opus"),
                                ("copilot", "gpt"), ("custom:mine", "local"), (["anthropic"], "opus")):
            with self.subTest(provider=provider), self.assertRaises(BadRequest):
                profile_setup.plan_view("seat1", provider, model)

    def test_something_else_where_the_profile_would_be_is_not_built_on(self):
        (self.home / "profiles" / "seat1").symlink_to(self.home)
        with self.assertRaisesRegex(Conflict, "not a profile"):
            profile_setup.plan_view("seat1")

    def test_what_hermes_or_the_host_cannot_answer_is_a_refusal(self):
        with mock.patch.object(profile_setup, "MODELS", "print('no')"), \
                self.assertRaisesRegex(Conflict, "did not list"):
            profile_setup.plan_view("seat1")
        with mock.patch.object(config, "profile_exists", side_effect=config.ConfigError("named launch")), \
                self.assertRaisesRegex(Conflict, "named launch"):
            profile_setup.plan_view("seat1")
        self.profile()
        self.described = {"error": "unreadable"}
        with self.assertRaisesRegex(Conflict, "cannot be read"):
            profile_setup.plan_view("seat1")


class Perform(Base):
    def test_it_runs_exactly_what_was_shown_with_no_terminal_and_no_key_of_this_process(self):
        got = self.make()
        self.assertEqual(got, {"name": "seat1", "ran": [CREATE, PROVIDER, MODEL], "stopped": "", "left": [],
                               "ready": True, "ours": True, "detail": "anthropic · opus"})
        ran = self.ran()
        self.assertEqual(["hermes " + " ".join(run["args"]) for run in ran], [CREATE, PROVIDER, MODEL])
        for run in ran:
            self.assertFalse(run["input"], "nothing of this process is there to read")
            self.assertNotIn("OPENROUTER_API_KEY", run["env"])
            self.assertNotIn("HERMES_DISABLE_LAZY_INSTALLS", run["env"])
        self.assertEqual(self.resolve.call_args.args[:2], ("seat1", "reviewer"))

    def test_a_confirmation_is_for_one_plan_as_it_was_shown(self):
        shown = profile_setup.plan_view("seat1", "anthropic", "opus")["confirmation"]
        for provider, model, given in (("anthropic", "sonnet", shown), ("", "", shown),
                                       ("anthropic", "opus", ""), ("anthropic", "opus", "0" * 64)):
            with self.subTest(model=model, given=given), self.assertRaises(Conflict):
                profile_setup.perform_view("seat1", provider, model, given)
        with self.assertRaises(BadRequest):
            profile_setup.perform_view("seat1", "anthropic", "opus", None)
        self.profile()                              # made meanwhile, in a terminal
        with self.assertRaises(Conflict):
            profile_setup.perform_view("seat1", "anthropic", "opus", shown)
        self.assertEqual(self.ran(), [])

    def test_a_confirmation_nobody_was_given_cannot_be_worked_out(self):
        steps = [["-p", "default", "profile", "create", "seat1", "--no-alias"]]
        for form in (steps, [CREATE], CREATE):
            made = hashlib.sha256(json.dumps(form).encode()).hexdigest()
            with self.assertRaisesRegex(Conflict, "changed since"):
                profile_setup.perform_view("seat1", "", "", made)
        given = profile_setup.plan_view("seat1")["confirmation"]
        spec = importlib.util.spec_from_file_location("diaktoros.started_again", profile_setup.__file__)
        again = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(again)              # what a restart of the server has for a key
        with mock.patch.object(profile_setup, "_SECRET", again._SECRET), \
                self.assertRaisesRegex(Conflict, "changed since"):
            profile_setup.perform_view("seat1", "", "", given)
        self.assertEqual(self.ran(), [])

    def test_a_profile_someone_else_makes_while_it_runs_keeps_their_model(self):
        (self.home / "meanwhile").write_text("seat1")
        got = self.make()
        self.assertEqual((got["ready"], got["ran"], got["stopped"], got["left"], got["ours"]),
                         (False, [], CREATE, [PROVIDER, MODEL], False))
        self.assertNotIn("no longer leads", got["detail"], "it was never the one made here")
        self.assertEqual(len(self.ran()), 1, "Hermes refused the name, and nothing followed")
        self.assertEqual((self.home / "profiles/seat1/config.yaml").read_text(), "model: theirs\n")

    def test_ready_is_hermes_own_answer_not_the_exit_status(self):
        self.resolve.side_effect = seat_model.SeatModelError("resolved without a usable credential")
        got = self.make()
        self.assertEqual((got["ready"], got["ran"]), (False, [CREATE, PROVIDER, MODEL]))
        self.assertIn("usable credential", got["detail"])

    def test_a_command_that_fails_stops_the_rest_and_says_what_is_left(self):
        (self.home / "fail").write_text("model.provider")
        got = self.make()
        self.assertEqual((got["ready"], got["ran"], got["stopped"], got["left"], got["ours"]),
                         (False, [CREATE], PROVIDER, [MODEL], True), "started is not never run")
        self.assertNotIn("no longer leads", got["detail"])
        self.assertIn("exited with status 3: Error: no ", got["detail"])
        self.assertNotIn(KEY, got["detail"])
        self.resolve.assert_not_called()

    def test_a_profile_made_where_it_is_not_read_gets_nothing_more(self):
        (self.home / "lost").write_text("")
        got = self.make()
        self.assertEqual((got["ran"], got["left"], got["ours"]), ([CREATE], [PROVIDER, MODEL], False))
        self.assertIn("could not open it (FileNotFoundError)", got["detail"])
        self.assertEqual(len(self.ran()), 1)

    def test_a_profile_that_could_not_be_opened_is_not_called_ours_whoever_has_the_name_now(self):
        seat = self.home / "profiles/seat1"
        for raised in (PermissionError(13, "no"), OSError(24, "too many open files")):
            def cannot(path, *args, real=os.open, raised=raised, **how):
                if path != seat:
                    return real(path, *args, **how)
                seat.rename(self.home / type(raised).__name__)      # and another has the name now
                self.profile()
                raise raised
            with self.subTest(raised=raised), mock.patch.object(profile_setup.os, "open", cannot):
                got = self.make()
                self.assertEqual((got["ready"], got["ran"], got["stopped"], got["left"], got["ours"]),
                                 (False, [CREATE], "", [PROVIDER, MODEL], False))
                self.assertIn(f"could not open it ({type(raised).__name__})", got["detail"])
                self.assertIn("is not known", got["detail"])
                self.assertEqual((seat / "config.yaml").read_text(), "x: 1\n")
            shutil.rmtree(seat)

    def test_one_at_a_time_and_the_next_one_may_run_after_a_refusal(self):
        shown = profile_setup.plan_view("seat1")["confirmation"]
        with profile_setup._BUSY, self.assertRaisesRegex(Conflict, "another profile"):
            profile_setup.perform_view("seat1", "", "", shown)
        with self.assertRaises(Conflict):
            profile_setup.perform_view("seat1", "", "", "0" * 64)
        self.assertEqual(profile_setup.perform_view("seat1", "", "", shown)["ran"], [CREATE])

    def test_no_hermes_or_one_that_hangs_is_said(self):
        shown = profile_setup.plan_view("seat1")["confirmation"]
        with mock.patch("diaktoros.cli.common._hermes_bin", return_value=None), \
                self.assertRaisesRegex(Conflict, "no `hermes`"):
            profile_setup.perform_view("seat1", "", "", shown)
        with mock.patch.object(profile_setup, "RUN_TIMEOUT", 0.001):
            self.assertIn("did not finish", profile_setup.perform_view("seat1", "", "", shown)["detail"])


class Replaced(Base):
    """#3405: someone else's profile takes the name of the one made here."""

    def replace(self, ran):
        """Let someone else delete the profile and make their own once ``ran`` commands are done."""
        def same(held, name, real=profile_setup._is):
            if len(self.ran()) == ran:
                shutil.rmtree(self.home / "profiles/seat1")
                self.profile()
            return real(held, name)
        return mock.patch.object(profile_setup, "_is", same)

    def test_one_that_replaces_it_before_a_setting_gets_none_of_them(self):
        for ran in ([CREATE], [CREATE, PROVIDER]):
            with self.subTest(ran=ran), self.replace(len(ran)):
                got = self.make()
            self.assertEqual((self.home / "profiles/seat1/config.yaml").read_text(), "x: 1\n")
            self.assertEqual((got["ready"], got["ran"], got["stopped"], got["left"], got["ours"]),
                             (False, ran, "", [CREATE, PROVIDER, MODEL][len(ran):], False))
            self.assertIn("seat1 no longer leads to the profile made here", got["detail"])
            shutil.rmtree(self.home / "profiles/seat1")
            (self.home / "ran.jsonl").unlink()
        self.resolve.assert_not_called()

    def test_one_that_replaces_it_as_a_setting_starts_is_said_whether_the_command_fails_or_not(self):
        """The moment that cannot be closed (#3405, still open): the other profile was changed."""
        for setting, status, ran, stopped, left in (
                ("model.provider", 0, [CREATE, PROVIDER], "", [MODEL]),
                ("model.provider", 3, [CREATE], PROVIDER, [MODEL]),
                ("model.default", 3, [CREATE, PROVIDER], MODEL, [])):
            with self.subTest(setting=setting, status=status):
                (self.home / "late").write_text(f"{setting} {status}")
                got = self.make()
                self.assertIn(setting, (self.home / "profiles/seat1/config.yaml").read_text())
                self.assertEqual((got["ready"], got["ran"], got["stopped"], got["left"], got["ours"]),
                                 (False, ran, stopped, left, False))
                self.assertIn("may have changed the other one", got["detail"])
                self.assertEqual("exited with status 3" in got["detail"], bool(status))
                shutil.rmtree(self.home / "profiles/seat1")
        self.resolve.assert_not_called()

    def test_one_that_replaces_it_at_the_end_is_not_called_ready(self):
        with self.replace(3):
            got = self.make()
        self.assertEqual((got["ready"], got["left"], got["ours"]), (False, [], False))
        self.assertIn("no longer leads to the profile made here", got["detail"])

    def test_a_profile_that_is_gone_is_not_ready_and_nothing_stays_open(self):
        opened = []

        def held(path, flags, *mode, real=os.open, **how):
            opened.append(real(path, flags, *mode, **how))
            return opened[-1]
        self.resolve.side_effect = lambda *a: shutil.rmtree(self.home / "profiles/seat1") or mock.Mock()
        real = profile_setup._make

        def make(*args):                            # only what _make itself opens is counted
            with mock.patch.object(profile_setup.os, "open", held):
                return real(*args)
        with mock.patch.object(profile_setup, "_make", make):
            got = self.make()
        self.assertFalse(got["ready"])
        self.assertIn("removed or replaced it", got["detail"])
        self.assertTrue(opened)
        for fd in opened:
            with self.assertRaises(OSError):
                os.fstat(fd)


class Budget(Base):
    """#3408: the page waits longer than every child the host may wait for, one after the other."""

    def waits(self, call) -> tuple[float, dict]:
        limits = []

        def run(*args, real=subprocess.run, **how):
            limits.append(how["timeout"])
            return real(*args, **how)
        with mock.patch.object(subprocess, "run", run), \
                mock.patch.object(seat_model, "run_resolver", ASK), \
                mock.patch.object(seat_model, "resolve_profile", RESOLVE):
            got = call()
        return sum(limits), got

    def test_the_page_outwaits_the_hosts_own_limits(self):
        page = (pathlib.Path(__file__).resolve().parents[1] / "desktop/plugin.js").read_text()
        plan_ms, make_ms = (int(re.search(rf"^const SETUP_{name}_MS = (\d+)$", page, re.M)[1])
                            for name in ("PLAN", "MAKE"))
        waited, shown = self.waits(lambda: profile_setup.plan_view("seat1", "anthropic", "opus"))
        self.assertEqual(waited, seat_model.RESOLVE_TIMEOUT)
        self.assertGreaterEqual(plan_ms, (waited + 60) * 1000)
        waited, got = self.waits(lambda: profile_setup.perform_view(
            "seat1", "anthropic", "opus", shown["confirmation"]))
        self.assertEqual(got["ran"], [CREATE, PROVIDER, MODEL])
        self.assertEqual(waited, 2 * seat_model.RESOLVE_TIMEOUT + 3 * profile_setup.RUN_TIMEOUT)
        self.assertGreaterEqual(make_ms, (waited + 60) * 1000)


class Routes(Base):
    """The two routes, loaded without FastAPI as ``test_desktop_setup`` loads them."""

    def setUp(self):
        super().setUp()
        setup.Routes.setUpClass()
        self.routes = setup.Routes.routes

    def refused(self, path, body) -> int:
        with self.assertRaises(setup._HTTPException) as raised:
            self.routes["post", path](body)
        self.assertNotIn(KEY, str(raised.exception.detail))
        return raised.exception.status_code

    def test_each_takes_only_its_body_and_the_plan_it_gave_is_what_runs(self):
        plan, perform = "/setup/profile/plan", "/setup/profile"
        body = {"name": "seat1", "provider": "anthropic", "model": "opus"}
        for bad in (None, [], {**body, "api_key": KEY}):
            self.assertEqual(self.refused(plan, bad), 400)
            self.assertEqual(self.refused(perform, bad), 400)
        self.assertEqual(self.refused(perform, body), 400, "never without a confirmation")
        self.assertEqual(self.refused(plan, {}), 400)
        self.assertEqual(self.refused(perform, {**body, "confirmation": "0" * 64}), 409)
        self.assertEqual(self.ran(), [])
        shown = self.routes["post", plan](body)
        got = self.routes["post", perform]({**body, "confirmation": shown["confirmation"]})
        self.assertEqual((got["ran"], got["ready"]), (shown["commands"], True))


if __name__ == "__main__":
    unittest.main()
