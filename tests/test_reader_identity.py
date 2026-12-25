"""The reader is its own account: init, set and doctor hold the four-identity rule (#56).

Also runs the docs' minimal install command (in getting-started since #3255) through ``init --dry-run`` — parsing it is not enough
(it parsed while every copy of it was refused), so the example is extracted from the file and
validated against a fixture home after its allowlisted placeholders resolve to fixture identities.

Stdlib only, disposable HOME/HERMES_HOME; the "tokens" are obviously-fake sentinels.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from diaktoros import cli, config, doctor, gh
from diaktoros.config import credentials
from diaktoros.doctor import identity_checks
from diaktoros.cli import operations as cli_operations
from diaktoros.cli import common as cli_common  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
INSTALL_DOC = ROOT / "docs" / "getting-started.md"   # the minimal init example (#3255)
READER, REV, FIX, ADJ = "reader-acct", "rev-acct", "fix-acct", "adj-acct"
SENTINEL = "pat-fixture"


class _Ctx:
    def register_cli_command(self, name, summary, setup, **kwargs):
        self.setup = setup


def readme_install_argv() -> list[str]:
    """The argv of the docs' first ``hermes dk init`` example, continuations joined."""
    lines = INSTALL_DOC.read_text().splitlines()
    in_fence = False
    for index, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence and line.strip().startswith("hermes dk init"):
            command = line.strip()
            while command.endswith("\\"):
                index += 1
                command = command[:-1] + " " + lines[index].strip()
            return shlex.split(re.sub(r"^hermes\s+(?:dk|diaktoros|review-loop)\s+", "", command), comments=True)
    raise AssertionError(f"{INSTALL_DOC.name} has no fenced `hermes dk init` example")


def resolve_readme_install_placeholders(argv: list[str]) -> list[str]:
    """Resolve only this example's documented placeholders, in memory and for tests only."""
    replacements = {
        "<owner>": "acme", "<repository>": "widgets",
        "<reader-login>": READER, "<reviewer-login>": REV, "<fixer-login>": FIX,
        "<reviewer-profile>": "critic", "<fixer-profile>": "coder",
        "<gateway-host>": "gateway.example",
    }

    def replace(match):
        placeholder = match.group(0)
        if placeholder not in replacements:
            raise AssertionError(f"unknown README install placeholder: {placeholder}")
        return replacements[placeholder]

    resolved = [re.sub(r"<[^<>]*>", replace, arg) for arg in argv]
    if any("<" in arg or ">" in arg for arg in resolved):
        raise AssertionError("unresolved README install placeholder")
    return resolved


class _Home(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.hermes = self.home / ".hermes"
        env = patch.dict(os.environ, {
            "HOME": str(self.home), "HERMES_HOME": str(self.hermes),
            "DIAKTOROS_CONFIG_DIR": str(self.hermes / "review-loops.d"),
            "DIAKTOROS_SUBS": str(self.hermes / "webhook_subscriptions.json")})
        env.start()
        self.addCleanup(env.stop)
        # No test here may reach GitHub: an unpatched call fails loudly instead of sending a
        # fixture token to the real API.
        offline = patch("urllib.request.urlopen",
                        side_effect=AssertionError("test reached the network"))
        offline.start()
        self.addCleanup(offline.stop)
        for profile in ("critic", "coder", "arbiter"):
            (self.hermes / "profiles" / profile).mkdir(parents=True)
            (self.hermes / "profiles" / profile / "config.yaml").write_text("model: {}\n")
        self.keys = self.hermes / "keys"
        self.keys.mkdir(parents=True)
        self.addCleanup(setattr, cli_common, "_SETTINGS", getattr(cli_common, "_SETTINGS", {}))

    def pat(self, name, mode=0o600):
        path = self.keys / f"{name}-pat"
        path.write_text(f"{SENTINEL}-{name}\n")
        path.chmod(mode)
        return path

    def run_cli(self, argv, settings=None):
        ctx = _Ctx()
        cli.register_cli(ctx, settings=settings or {})
        parser = argparse.ArgumentParser(prog="hermes dk")
        ctx.setup(parser)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            args = parser.parse_args(argv)
            rc = args.func(args)
        text = out.getvalue()
        self.assertNotIn(SENTINEL, text)
        return rc, text


class _Loop(_Home):
    def init_argv(self, *extra, reader=READER, reader_file="read"):
        argv = ["init", "--repo", "acme/widgets", "--fixer", FIX, "--reviewer", REV,
                "--reviewer-profile", "critic", "--fixer-profile", "coder",
                "--host", "https://gateway.example",
                "--token", f"{REV}={self.pat('rev')}", "--token", f"{FIX}={self.pat('fix')}"]
        if reader:
            argv += ["--read-token", reader]
        if reader and reader_file:
            argv += ["--token", f"{reader}={self.pat(reader_file)}"]
        return argv + list(extra)

    def loop_file(self):
        return config.config_dir() / "widgets.json"

    def refused(self, argv, reason):
        rc, out = self.run_cli(argv)
        self.assertEqual(rc, 2, out)
        self.assertRegex(out, reason)
        return out


class ReadmeInstallTests(_Home):
    def test_readme_install_command_passes_init_dry_run(self):
        readme = INSTALL_DOC
        before = readme.read_bytes()
        documented_argv = readme_install_argv()
        argv = resolve_readme_install_placeholders(documented_argv)
        self.assertEqual(argv[0], "init")
        self.assertTrue(any("<" in arg for arg in documented_argv))
        self.assertFalse(any("<" in arg or ">" in arg for arg in argv))
        identities = [argv[argv.index(flag) + 1]
                      for flag in ("--read-token", "--reviewer", "--fixer")]
        self.assertEqual(identities, [READER, REV, FIX])
        self.assertEqual(len(set(identities)), 3)
        # Every token file the example maps, created the way the docs say (mode 600).
        logins, paths = [], []
        for value in [argv[i + 1] for i, arg in enumerate(argv) if arg == "--token"]:
            login, path = value.split("=", 1)
            target = Path(path).expanduser()
            self.assertEqual(target.parent, self.keys, f"{value}: expected under ~/.hermes/keys")
            self.assertEqual(target.name, f"{login}-pat")
            self.assertEqual(self.pat(login), target)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            logins.append(login)
            paths.append(target)
        self.assertCountEqual(logins, identities)
        self.assertEqual(len(set(paths)), 3)
        rc, out = self.run_cli([*argv, "--dry-run"])
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing written", out)
        self.assertFalse(config.config_dir().exists() and any(config.config_dir().iterdir()))
        self.assertEqual(readme.read_bytes(), before)
        self.assertEqual(readme_install_argv(), documented_argv)

    def test_readme_install_unknown_placeholders_are_refused(self):
        for value in ("<unknown-login>", "<reader-login>=~/.hermes/keys/<unknown-path>-pat"):
            with self.subTest(value=value), self.assertRaisesRegex(
                    AssertionError, "unknown README install placeholder"):
                resolve_readme_install_placeholders([value])
        for value in ("<reader-login", "reader-login>"):
            with self.subTest(value=value), self.assertRaisesRegex(
                    AssertionError, "unresolved README install placeholder"):
                resolve_readme_install_placeholders([value])

    def test_the_old_readme_shape_is_refused(self):
        """The shape README used to print (reader on the reviewer seat) stays refused."""
        self.pat("rev-bot")
        self.pat("dev-account")
        rc, out = self.run_cli(["init", "--repo", "owner/name", "--fixer", "dev-account",
                                "--reviewer", "rev-bot", "--fixer-profile", "coder",
                                "--reviewer-profile", "critic",
                                "--token", f"rev-bot={self.keys / 'rev-bot-pat'}",
                                "--token", f"dev-account={self.keys / 'dev-account-pat'}",
                                "--read-token", "rev-bot", "--host", "https://gw.example",
                                "--dry-run"])
        self.assertEqual(rc, 2, out)
        self.assertIn("also the reviewer seat", out)
        self.assertIn("four-identity rule", out)


class ReaderIdentityTests(_Loop):
    def test_init_refuses_a_reader_that_is_a_seat(self):
        for seat, login in (("reviewer", REV), ("fixer", FIX)):
            out = self.refused(self.init_argv(reader=login, reader_file=""),
                               rf"the reader {login!r} is also the {seat} seat")
            self.assertIn("four-identity rule", out)
            self.assertFalse(self.loop_file().exists())

    def test_init_no_longer_defaults_the_reader_to_the_reviewer_seat(self):
        out = self.refused(self.init_argv(reader=""), r"--read-token LOGIN names the account")
        self.assertIn("four-identity rule", out)
        # Both credential kinds can be the reader, so both mappings are named (#1916).
        self.assertIn("(map it with --token LOGIN=/path/to/pat or --app "
                      "LOGIN=APP_ID:/abs/key.pem)", out)
        self.assertFalse(self.loop_file().exists())

    def test_init_refuses_a_reader_sharing_a_seat_token_file(self):
        self.refused(self.init_argv(reader_file="rev"), r"read the same credential file")

    def test_init_refuses_a_reader_that_is_the_adjudicator_login(self):
        out = self.refused(self.init_argv("--adjudicator-route", "widgets-breach",
                                          "--adjudicator-profile", "arbiter",
                                          "--adjudicator-login", READER),
                           r"also the reader")
        self.assertIn("four-identity rule", out)

    def test_init_refuses_an_admin_token_with_no_file(self):
        self.refused(self.init_argv("--hooks", "--admin-token", "owner-acct", "--dry-run"),
                     r"--admin-token 'owner-acct' has no credential mapped")

    def test_distinct_reader_installs(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.loop_file().read_text())["read_token"], READER)
        rc, out = self.run_cli(["doctor", "--loop", "widgets", "--offline"])
        self.assertIn(f"{READER} (mapped in tokens; its own account and file)", out)

    def install_legacy_shared_reader(self):
        """A loop written before this rule: the reader is the reviewer seat."""
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        data["read_token"] = REV
        self.loop_file().write_text(json.dumps(data))

    def test_doctor_flags_a_reader_on_a_seat(self):
        self.install_legacy_shared_reader()
        check = identity_checks.check_read_token(config.load_id("widgets"))
        self.assertEqual(check.status, doctor.MISMATCH)
        self.assertIn("also the reviewer seat", check.detail)
        self.assertIn("four-identity rule", check.detail)
        self.assertIn("set --loop widgets --read-token", check.fix)

    def test_set_read_token_moves_the_reader_off_the_seat(self):
        self.install_legacy_shared_reader()
        new = self.pat("new-reader")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--read-token", "new-reader",
                                "--token", f"new-reader={new}"])
        self.assertEqual(rc, 0, out)
        self.assertIn(f"read_token: {REV} → new-reader", out)
        data = json.loads(self.loop_file().read_text())
        self.assertEqual(data["read_token"], "new-reader")
        self.assertEqual(data["tokens"]["new-reader"], str(new))
        self.assertEqual(identity_checks.check_read_token(config.load_id("widgets")).status, doctor.VERIFIED)
        # An already-mapped login needs no --token.
        rc, out = self.run_cli(["set", "--loop", "widgets", "--read-token", READER])
        self.assertEqual(rc, 0, out)

    def settings_matching(self, **changes):
        """A settings form that matches the installed loop, plus ``changes``."""
        return {"reviewer_profile": "critic", "fixer_profile": "coder",
                "reviewer_login": REV, "fixer_login": FIX,
                "host": "https://gateway.example", **changes}

    def test_apply_refuses_a_legacy_reader_on_a_seat_even_when_no_identity_moves(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        rc, out = self.run_cli(["apply", "--loop", "widgets"], self.settings_matching(cap=4))
        self.assertEqual(rc, 0, out)            # control: a clean loop takes the cap push
        self.assertIn("cap: 3 → 4", out)
        data = json.loads(self.loop_file().read_text())
        data["read_token"] = REV
        self.loop_file().write_text(json.dumps(data))
        before = self.loop_file().read_bytes()
        for settings in (self.settings_matching(cap=5), self.settings_matching(cap=4)):
            for dry in ([], ["--dry-run"]):
                rc, out = self.run_cli(["apply", "--loop", "widgets", *dry], settings)
                self.assertEqual(rc, 2, out)
                self.assertIn(f"the reader {REV!r} is also the reviewer seat", out)
                self.assertIn("four-identity rule", out)
                self.assertIn("fix: hermes dk set --loop widgets --read-token", out)
                self.assertNotIn("already matches", out)
                self.assertEqual(self.loop_file().read_bytes(), before)

    def test_status_flags_a_reader_on_a_seat(self):
        self.install_legacy_shared_reader()
        rc, out = self.run_cli(["status", "--loop", "widgets"])
        self.assertIn(f"reader:  the reader {REV!r} is also the reviewer seat", out)
        self.assertIn("four-identity rule", out)
        self.assertIn("fix:        hermes dk set --loop widgets --read-token", out)
        rc, out = self.run_cli(self.init_argv("--id", "clean", "--repo", "acme/clean"))
        rc, out = self.run_cli(["status", "--loop", "clean"])
        self.assertNotIn("reader:", out)

    def test_a_loop_file_without_a_reader_is_refused_never_inferred(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        del data["read_token"]                      # hand-edited; the first token is a seat's
        self.assertIn(next(iter(data["tokens"])), (REV, FIX))
        self.loop_file().write_text(json.dumps(data))
        with self.assertRaisesRegex(config.ConfigError,
                                    r"'read_token' is not set, and the reader is never inferred "
                                    r"from 'tokens' — add \"read_token\": \"<login>\""):
            config.load_id("widgets")
        # Every verb answers with that reason and an exit code — never a traceback. The verbs
        # come from the parser itself, so a verb added later cannot be forgotten here.
        ctx = _Ctx()
        cli.register_cli(ctx, settings={})
        parser = argparse.ArgumentParser(prog="hermes dk")
        ctx.setup(parser)
        verbs = next(a for a in parser._actions
                     if isinstance(a, argparse._SubParsersAction)).choices
        extra = {"explain": ["--pr", "1"], "history": ["--pr", "1"], "fixer-push": ["--disable"],
                 "trace": ["--payload", "/nonexistent-payload.json"],
                 "models": ["--seat", "reviewer"], "retry": ["--pr", "1"], "unstick": ["--pr", "1"], "continue": ["--run", "1"],
                 "review": ["--pr", "1"], "escalate": ["--pr", "1"],
                 "fix": ["--issue", "1", "--from-pr", "2"],
                 "identity": ["--seat", "reviewer", "--app", "x-app[bot]=1:/nonexistent.pem"],
                 "regression": ["--issue", "1", "--pr", "1"],
                 "restore": ["/nonexistent-backup.tar.gz", "--dry-run"],
                 "observer": ["--list"], "create-apps": ["--owner", "x"], "init": ["--repo", "acme/other", "--dry-run"], "setup": ["--yes"],
                 # reads no loop file at all; stopped at its first check, before any turn
                 "try": ["--repo", "acme/other", "--pr", "1", "--token-file", "/nonexistent-token"],
                 "release": ["--since", "v1.0.0"],
                 "redrive": ["gate-0"],          # an id nothing recorded: reads the ledgers only
                 "start": ["--yes"]}        # asks nothing, and stops at its host check
        self.assertIn("uninstall", verbs)
        self.assertIn("cleanup", verbs)
        for verb, sub in verbs.items():
            loop_opt = next((a for a in sub._actions if "--loop" in a.option_strings), None)
            # With --loop where the verb takes one, and again without it where --loop is
            # optional (the verb then reads every loop file — `explain --pr 1`, `status`, …).
            argvs = [[verb, *(["--loop", "widgets"] if loop_opt else []), *extra.get(verb, [])]]
            if loop_opt is not None and not loop_opt.required:
                argvs.append([verb, *extra.get(verb, [])])
            for argv in argvs:
                try:
                    rc, out = self.run_cli(argv)
                except SystemExit as exc:      # argparse: a required option this list lacks
                    self.fail(f"{argv}: add its required options to `extra` ({exc})")
                except Exception as exc:       # noqa: BLE001 - the point of the test
                    self.fail(f"{argv} raised {type(exc).__name__}: {exc}")
                self.assertIsInstance(rc, int, argv)
                # create-apps without --loop makes Apps for no loop: it reads no loop file.
                loopless = verb == "create-apps" and "--loop" not in argv
                if (loop_opt is not None or verb == "list") and not loopless:
                    self.assertEqual(rc, 2, (argv, out))
                    self.assertIn("'read_token' is not set", out, argv)
        # scripts/cleanup.py is also run directly (and by the cleanup verb): same answer.
        proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "cleanup.py"),
                               "--loop", "widgets", "--sweep", "--dry-run"],
                              capture_output=True, text=True, env=os.environ.copy(), timeout=60)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("cannot clean up:", proc.stdout)
        self.assertIn("'read_token' is not set", proc.stdout)

    def test_release_refuses_a_loop_with_no_reader_before_any_github_read(self):
        # #3154 (review of #3179, F4): the verb exists, and reads GitHub as the reader or not
        # at all. With and without --loop, a loop file with no reader is the refusal every
        # other verb gives, and nothing is asked of GitHub.
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        del data["read_token"]
        self.loop_file().write_text(json.dumps(data))
        asked = []
        with patch.object(gh, "request", side_effect=lambda *a, **k: asked.append((a, k))), \
                patch.object(gh, "fetch", side_effect=lambda *a, **k: asked.append((a, k))):
            for argv in (["release", "--since", "v1.0.0", "--loop", "widgets"],
                         ["release", "--since", "v1.0.0"]):
                rc, out = self.run_cli(argv)
                self.assertEqual(rc, 2, (argv, out))
                self.assertIn("'read_token' is not set", out, argv)
        self.assertEqual(asked, [])

    def test_set_read_token_repairs_a_file_with_no_reader(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        del data["read_token"]
        del data["tokens"][READER]
        self.loop_file().write_text(json.dumps(data))
        # The refusal names the repair, and the repair works on exactly this defect.
        rc, out = self.run_cli(["status", "--loop", "widgets"])
        self.assertIn("with its own entry in 'tokens' or 'apps'. `hermes dk set` writes both: "
                      "hermes dk set --loop widgets --read-token LOGIN --token LOGIN=/path/to/pat "
                      "(or --app LOGIN=APP_ID:/abs/key.pem for a GitHub App reader)", out)
        new = self.pat("fresh-reader")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--read-token", "fresh-reader",
                                "--token", f"fresh-reader={new}"])
        self.assertEqual(rc, 0, out)
        self.assertIn("repairing widgets: it has no read_token", out)
        self.assertIn("read_token: (none) → fresh-reader", out)
        loop = config.load_id("widgets")
        self.assertEqual(loop["read_token"], "fresh-reader")
        self.assertEqual(identity_checks.check_read_token(loop).status, doctor.VERIFIED)
        # The repair still holds the four-identity rule, and repairs nothing else.
        del data["tokens"]
        data["tokens"] = {REV: str(self.keys / "rev-pat"), FIX: str(self.keys / "fix-pat")}
        self.loop_file().write_text(json.dumps(data))
        before = self.loop_file().read_bytes()
        self.refused(["set", "--loop", "widgets", "--read-token", REV], r"also the reviewer seat")
        self.assertEqual(self.loop_file().read_bytes(), before)
        data["cap"] = "many"
        self.loop_file().write_text(json.dumps(data))
        self.refused(["set", "--loop", "widgets", "--read-token", "fresh-reader",
                      "--token", f"fresh-reader={new}"], r"'cap' must be a whole number")
        # Without --read-token there is nothing to repair with: the ordinary refusal.
        data["cap"] = 3
        self.loop_file().write_text(json.dumps(data))
        self.refused(["set", "--loop", "widgets", "--cap", "4"], r"'read_token' is not set")

    def test_explain_without_loop_names_a_refused_file(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        del data["read_token"]
        self.loop_file().write_text(json.dumps(data))
        rc, out = self.run_cli(["explain", "--pr", "1"])
        self.assertEqual(rc, 2, out)
        self.assertIn("skipping widgets.json: ", out)
        # A healthy loop next to it: still ambiguous — the question may be about the bad one.
        (config.config_dir() / "clean.json").write_text(json.dumps(
            {**data, "id": "clean", "repo": "acme/clean", "read_token": READER,
             "seats": {"reviewer": {"profile": "critic", "route": "clean-review"},
                       "fixer": {"profile": "coder", "route": "clean-fix"}}}))
        rc, out = self.run_cli(["explain", "--pr", "1"])
        self.assertEqual(rc, 2, out)
        self.assertIn("2 loops are configured (clean, widgets) — name one with --loop", out)
        # The id comes from the file name, never re-parsed out of the printed line.
        self.loop_file().rename(config.config_dir() / "alpha:beta.json")
        rc, out = self.run_cli(["explain", "--pr", "1"])
        self.assertEqual(rc, 2, out)
        self.assertIn("skipping alpha:beta.json: ", out)
        self.assertIn("2 loops are configured (clean, alpha:beta) — name one with --loop", out)

    def test_explain_exit_2_is_one_closed_list_in_both_copies(self):
        # Every way explain exits 2, in its docstring and in docs/operations.md alike.
        rc, out = self.run_cli(["explain", "--pr", "5"])
        self.assertEqual(rc, 2, out)
        self.assertIn("no loops configured in", out)
        doc = " ".join(cli.cmd_explain.__doc__.split())
        ops = " ".join((ROOT / "docs" / "operations.md").read_text().split())
        for case in ("an unknown loop", "a loop file the loader refuses", "no `--loop`",
                     "no loop files at all"):
            self.assertIn(case.replace("`", "``"), doc, case)
            self.assertIn(case, ops, case)
        # argparse exits 2 for the subcommand before cmd_explain runs; both copies name those
        # paths too (#130). The cases are produced by the real parser (replicated per
        # test_gate_shims._Ctx), not hand-listed: a flag whose argument became required later
        # adds its own exit-2 path here and the guard fails until the docs name it.
        ctx = _Ctx()
        cli.register_cli(ctx, settings={})
        parser = argparse.ArgumentParser(prog="hermes dk")
        ctx.setup(parser)
        self.assertIn("explain", next(a for a in parser._actions
                                      if isinstance(a, argparse._SubParsersAction)).choices)
        parser_cases = [
            ["explain"],                       # --pr is required
            ["explain", "--pr", "abc"],        # not an integer
            ["explain", "--pr"],               # flag with no value
            ["explain", "--pr", "1", "--loop"],
        ]
        for argv in parser_cases:
            out2 = io.StringIO()
            with self.assertRaises(SystemExit) as exited, redirect_stderr(out2):
                parser.parse_args(argv)
            self.assertEqual(exited.exception.code, 2, argv)
            self.assertIn(out2.getvalue().strip().split(":")[0].split(" (")[0],
                          doc + ops, f"argparse exit-2 path not documented: {argv}")
        for case in ("the following arguments are required: --pr", "invalid int value",
                     "expected one argument", "unrecognized arguments"):
            self.assertIn(case.replace("`", "``"), doc, case)
            self.assertIn(case, ops, case)
        # Drift guard: the docstring's exit-2 sentence must keep enumerating every `return 2`
        # site in cmd_explain. A new one added without updating the list fails here.
        source = inspect.getsource(cli.cmd_explain)
        body_returns = len(re.findall(r"^\s+return 2\s*$", source, re.M))
        enumerated = ("an unknown loop", "a loop file the loader refuses", "several",
                      "no loop files at all")
        self.assertEqual(len(enumerated), body_returns,
                         "cmd_explain grew a `return 2` path the docstring and "
                         "docs/operations.md do not enumerate")
        for case in enumerated:
            self.assertIn(case.replace("`", "``"), doc, case)
            self.assertIn(case, ops, case)
        # and the formatter's docstring names only its real callers
        self.assertNotIn("``explain``):", cli_operations._readable_loops.__doc__)
        self.assertIn("``explain`` calls ``config.readable_loops``", " ".join(
            cli_operations._readable_loops.__doc__.split()))

    def test_apply_refuses_a_reader_with_no_token_file(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        data["read_token"] = "ghost-account"         # hand-edited; no tokens entry for it
        self.loop_file().write_text(json.dumps(data))
        before = self.loop_file().read_bytes()
        settings = {"reviewer_profile": "critic", "fixer_profile": "coder", "reviewer_login": REV,
                    "fixer_login": FIX, "host": "https://gateway.example", "cap": 5}
        rc, out = self.run_cli(["apply", "--loop", "widgets"], settings)
        self.assertEqual(rc, 2, out)
        self.assertIn("read_token 'ghost-account' has no entry in 'tokens'", out)
        self.assertIn("fix: hermes dk set --loop widgets --read-token ghost-account "
                      "--token ghost-account=", out)
        self.assertEqual(self.loop_file().read_bytes(), before)

    def test_every_reader_fix_line_names_the_app_alternative(self):
        """A reader with no credential can be given a PAT or a GitHub App: each place that prints
        the reader fix names both (#1194), so none sends an App operator to a PAT only."""
        app = "--app {0}=APP_ID:/abs/key.pem"
        # apply's refusal of a reader with no 'tokens' or 'apps' entry (the enforcing entry point)
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        data["read_token"] = "ghost-account"
        self.loop_file().write_text(json.dumps(data))
        rc, out = self.run_cli(["apply", "--loop", "widgets"], self.settings_matching())
        self.assertEqual(rc, 2, out)
        fix = [line for line in out.splitlines() if line.startswith("fix:")]
        self.assertEqual(len(fix), 1, out)
        self.assertIn("--token ghost-account=/path/to/pat", fix[0])
        # #1912: 'ghost-account' is not an App's bot login, so the App alternative renames the
        # reader to the App's bot login rather than mapping an App onto a person's login.
        self.assertNotIn(app.format("ghost-account"), fix[0])
        self.assertIn("--read-token <app-slug>[bot] " + app.format("<app-slug>[bot]"), fix[0])
        # apply's four-identity refusal, `status`, and doctor all print credentials.reader_fix
        data["read_token"] = REV
        self.loop_file().write_text(json.dumps(data))
        rc, out = self.run_cli(["apply", "--loop", "widgets"], self.settings_matching(cap=5))
        self.assertEqual(rc, 2, out)
        self.assertIn(app.format("<that login>"), out)
        rc, out = self.run_cli(["status", "--loop", "widgets"])
        self.assertIn(app.format("<that login>"), out)
        check = identity_checks.check_read_token(config.load_id("widgets"))
        self.assertIn(app.format("<that login>"), check.fix)
        self.assertIn("--token <that login>=/path/to/pat", check.fix)
        # a loop file with no reader named at all: doctor's line says the same
        loop = dict(config.load_id("widgets"), read_token="")
        absent = identity_checks.check_read_token(loop)
        self.assertEqual(absent.status, doctor.ABSENT)
        self.assertIn(app.format("<that login>"), absent.fix)

    def test_reader_fix_offers_the_same_login_app_only_for_a_bot_login(self):
        """#1912: `--app` takes only `<slug>[bot]`; a person's login gets the rename instead."""
        loop = {"id": "widgets"}
        bot = credentials.reader_fix(loop, "reader-app[bot]")
        self.assertIn("--app reader-app[bot]=APP_ID:/abs/key.pem for a GitHub App reader", bot)
        human = credentials.reader_fix(loop, "ghost-account")
        self.assertNotIn("--app ghost-account=", human)
        self.assertIn("--read-token <app-slug>[bot] --app <app-slug>[bot]=APP_ID:/abs/key.pem",
                      human)
        # `set --read-token` naming an unmapped person's login: the same advice
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        out = self.refused(["set", "--loop", "widgets", "--read-token", "ghost-account"],
                           r"no token file mapped for the reader 'ghost-account'")
        self.assertNotIn("--app ghost-account=", out)
        self.assertIn("--read-token <app-slug>[bot] --app <app-slug>[bot]=", out)

    def test_an_unmapped_reader_is_told_a_set_that_runs(self):
        # #2265: doctor's fix for a named reader with no credential named `set --token READER=…`,
        # which set refuses for the current reader; with --read-token it runs.
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        data = json.loads(self.loop_file().read_text())
        data["tokens"] = {k: v for k, v in data["tokens"].items() if k.lower() != READER.lower()}
        self.loop_file().write_text(json.dumps(data))
        check = identity_checks.check_read_token(config.load_id("widgets"))
        self.assertEqual(check.status, doctor.MISMATCH)
        self.assertIn(credentials.reader_fix(config.load_id("widgets"), READER), check.fix)
        self.assertIn(f"--read-token {READER} --token {READER}=", check.fix)
        self.assertNotIn("`", check.fix)       # #2268: no quoted span that takes the prose too
        pat = self.pat("read2")
        self.refused(["set", "--loop", "widgets", "--token", f"{READER}={pat}"],
                     r"is a seat or the current reader")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--read-token", READER,
                                "--token", f"{READER}={pat}"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(identity_checks.check_read_token(config.load_id("widgets")).status,
                         doctor.VERIFIED)

    def test_set_read_token_refusals(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        before = self.loop_file().read_bytes()
        out = self.refused(["set", "--loop", "widgets", "--read-token", FIX],
                           r"also the fixer seat")
        self.assertIn("four-identity rule", out)
        self.refused(["set", "--loop", "widgets", "--read-token", "ghost"],
                     r"no token file mapped for the reader 'ghost'")
        self.refused(["set", "--loop", "widgets", "--read-token", "twin",
                      "--token", f"twin={self.keys / 'fix-pat'}"], r"read the same credential file")
        loose = self.pat("loose", 0o644)
        self.refused(["set", "--loop", "widgets", "--read-token", "loose",
                      "--token", f"loose={loose}"], r"group/other can read it")
        self.refused(["set", "--loop", "widgets", "--token", f"{REV}={self.keys / 'rev-pat'}"],
                     r"is a seat or the current reader")
        self.assertEqual(self.loop_file().read_bytes(), before)


class HookWriteTests(_Loop):
    """Who edits the hooks, and what that login's file must carry. `arm`'s read-back and exit
    codes are tests/test_arm_verify.py's; these pin what init states and what the fix names."""

    def hook_fetch(self, patch_error):
        calls = []
        state = {1: False, 2: False}

        def fetch(loop, path, method="GET", body=None, login=None):
            calls.append((method, path, login))
            if path.endswith("/hooks?per_page=100"):
                # Each hook at its route's own URL (the seat's profile is part of it).
                return [{"id": n, "active": state[n], "events": [event], "config": {
                    "url": f"https://gateway.example/p/{profile}/webhooks/widgets-{r}",
                    "content_type": "json"}}
                    for n, r, profile, event in ((1, "review", "critic", "pull_request"),
                                                 (2, "fix", "coder", "pull_request_review"))], ""
            hook_id = int(path.rsplit("/", 1)[-1])
            if method == "PATCH":
                if patch_error:
                    return None, patch_error
                state[hook_id] = body["active"]
            return {"id": hook_id, "active": state[hook_id]}, ""
        return fetch, calls

    def test_dry_run_states_who_edits_the_hooks_and_what_it_needs(self):
        rc, out = self.run_cli(self.init_argv("--hooks", "--dry-run"))
        self.assertEqual(rc, 0, out)
        # Paused until `arm`: the line must not say "armed" under "paused until `arm`".
        self.assertIn(f"hooks would be created paused as {READER}, and `arm` / `arm --pause` "
                      f"edit them as {READER} too", out)
        self.assertNotIn("created and armed", out)
        self.assertIn("repository_hooks: write", out)
        self.assertIn("that is the reader's file", out)
        self.pat("owner")
        rc, out = self.run_cli(self.init_argv("--hooks", "--admin-token", "owner",
                                              "--token", f"owner={self.keys / 'owner-pat'}",
                                              "--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn("hooks would be created paused as owner", out)
        self.assertNotIn("that is the reader's file", out)
        rc, out = self.run_cli(self.init_argv("--hooks", "--arm", "--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"hooks would be created armed (--arm) as {READER}", out)

    def test_dry_run_counts_the_hooks_from_hook_roles(self):
        # The line is driven by config.hook_roles (what _install_hooks creates), not a fixed "two".
        rc, out = self.run_cli(self.init_argv("--hooks", "--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn("would create 2 repo hooks, one per role (reviewer: pull_request, "
                      "fixer: pull_request_review), paused until `arm`", out)
        self.assertNotIn("the two repo hooks", out)
        roles = ("reviewer", "fixer", "triage")
        with patch.object(config, "hook_roles", return_value=roles):
            rc, out = self.run_cli(self.init_argv("--hooks", "--arm", "--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn("would create 3 repo hooks, one per role (reviewer: pull_request, "
                      "fixer: pull_request_review, triage: issues), armed (--arm)", out)
        with patch.object(config, "hook_roles", return_value=()):
            rc, out = self.run_cli(self.init_argv("--hooks", "--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn("would create no repo hooks", out)
        self.assertNotIn("would create 2", out)
        self.assertNotIn("hooks would be created", out)     # no hook-editor line either (#1698)

    def test_a_successful_init_hooks_states_who_edits_them(self):
        # README: "`init --hooks` prints the login and this need" — on the real path, not only
        # in --dry-run or on failure.
        def api(loop, path, method="GET", body=None, login=None):
            if path.endswith("/hooks?per_page=100"):
                return []
            return {"id": 1 if body["events"] == ["pull_request"] else 2} if method == "POST" else None
        def fetch(loop, path, method="GET", body=None, login=None):
            # #57's stale-hook preflight reads the listing this way; nothing else may go out.
            self.assertEqual((method, path), ("GET", "/repos/acme/widgets/hooks?per_page=100"))
            return [], ""
        with patch("diaktoros.gh.api", side_effect=api), \
                patch("diaktoros.gh.fetch", side_effect=fetch):
            rc, out = self.run_cli(self.init_argv("--hooks"))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"hooks were created paused as {READER}, and `arm` / `arm --pause` edit "
                      f"them as {READER} too", out)
        self.assertIn("repository_hooks: write", out)
        self.assertIn("that is the reader's file", out)

    def test_next_step_arms_as_the_admin_login(self):
        self.pat("owner")
        created = []

        def api(loop, path, method="GET", body=None, login=None):
            if path.endswith("/hooks?per_page=100"):
                return []
            if method == "POST":
                created.append(login)
                return {"id": len(created)}
            return None
        listed = []

        def fetch(loop, path, method="GET", body=None, login=None):
            # init's stale-hook preflight (#57) reads the complete listing before writing
            # anything; any other call would reach the real API, so it fails the test instead.
            self.assertEqual((method, path), ("GET", "/repos/acme/widgets/hooks?per_page=100"))
            listed.append(login)
            return [], ""
        with patch("diaktoros.gh.api", side_effect=api), \
                patch("diaktoros.gh.fetch", side_effect=fetch):
            rc, out = self.run_cli(self.init_argv("--hooks", "--admin-token", "owner",
                                                  "--token", f"owner={self.keys / 'owner-pat'}"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(created, ["owner", "owner"])
        self.assertEqual(listed, ["owner"])  # the preflight reads as the hook admin too
        self.assertIn("hermes dk arm --loop widgets --admin-token owner", out)

    def test_a_refused_arm_as_the_reader_names_the_scope_and_the_owner_case(self):
        rc, out = self.run_cli(self.init_argv())
        self.assertEqual(rc, 0, out)
        fetch, calls = self.hook_fetch("HTTP 403 Resource not accessible")
        with patch("diaktoros.gh.fetch", side_effect=fetch):
            rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertEqual(rc, 1, out)
        self.assertIn("repository_hooks: write", out)
        self.assertIn("that is the reader's file", out)
        self.assertIn("only the owner can manage hooks", out)
        self.assertEqual({login for method, _, login in calls if method == "PATCH"}, {READER})


if __name__ == "__main__":
    unittest.main()
