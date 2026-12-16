"""`arm` reports what GitHub shows after the PATCH, and `init --schedule` fails when no job exists.

Issue #55 / #84: a refused PATCH used to print "hook 1 → paused" and exit 0; a failed
`cron create` printed an unquoted fallback and exited 0. Disposable config/state only.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from diaktoros import cli, config, gh
from diaktoros.cli import route_sync  # noqa: E402
from diaktoros.cli import install as cli_install  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402

HOST = "https://gw.example"


def raw_loop(loop_id):
    return {"id": loop_id, "repo": f"owner/{loop_id}", "fixers": ["fixer"],
            "reviewers": ["reviewer"], "read_token": "reader", "host": HOST,
            "seats": {"reviewer": {"route": f"{loop_id}-review", "profile": "reviewer"},
                      "fixer": {"route": f"{loop_id}-fix", "profile": "fixer"}}}


class FakeGitHub:
    """Hooks by id; PATCH may be refused (403) or silently ignored."""

    def __init__(self, hooks, patch_error="", ignore_patch=False, list_error="", get_error=""):
        self.hooks = hooks
        self.patch_error = patch_error
        self.ignore_patch = ignore_patch
        self.list_error = list_error
        self.get_error = get_error
        self.calls = []

    def fetch(self, loop, path, method="GET", body=None, login=None):
        self.calls.append((method, path, login))
        if path.endswith("/hooks?per_page=100"):
            if self.list_error:
                return None, self.list_error
            return [dict(h) for h in self.hooks.values()], ""
        hook_id = int(path.rsplit("/", 1)[-1])
        if method == "PATCH":
            error = (self.patch_error.get(hook_id, "") if isinstance(self.patch_error, dict)
                     else self.patch_error)
            if error:
                return None, error
            if not self.ignore_patch:
                self.hooks[hook_id]["active"] = body["active"]
            return dict(self.hooks[hook_id]), ""
        if self.get_error:
            return None, self.get_error
        return dict(self.hooks[hook_id]), ""


def hooks(active):
    # As GitHub lists them: each seat's hook subscribes to its gate's event and posts JSON.
    return {1: {"id": 1, "active": active, "events": ["pull_request"],
                "config": {"url": f"{HOST}/p/reviewer/webhooks/widgets-review",
                           "content_type": "json"}},
            2: {"id": 2, "active": active, "events": ["pull_request_review"],
                "config": {"url": f"{HOST}/p/fixer/webhooks/widgets-fix", "content_type": "json"}},
            3: {"id": 3, "active": active, "events": ["push"],
                "config": {"url": "https://elsewhere.example/ci", "content_type": "json"}}}


class ArmVerifyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"DIAKTOROS_CONFIG_DIR": str(self.root / "configs"),
                                      "HERMES_HOME": str(self.root / "hermes")})
        env.start()
        self.addCleanup(env.stop)
        config.config_dir().mkdir()
        (config.config_dir() / "widgets.json").write_text(json.dumps(raw_loop("widgets")))
        # The gateway's binding: every arm test runs against a real route registry, so the
        # predicate under test is the registry's URL, never one derived from the loop file.
        self.write_registry({"widgets-review": "reviewer", "widgets-fix": "fixer"})

    def write_registry(self, bindings):
        from diaktoros import routes
        path = routes.subs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({name: {"profile": profile, "secret": "fixture-secret",
                                           "events": ["pull_request"], "prompt": "p",
                                           "host": HOST}
                                    for name, profile in bindings.items()}))

    def arm(self, fake, pause=False, admin_token="", loop="widgets"):
        args = argparse.Namespace(loop=loop, pause=pause, admin_token=admin_token)
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(gh, "fetch", fake.fetch))
            if hasattr(cli_common, "_ping_loop_hooks"):
                # The post-arm ping (#57) has its own tests; this fake speaks hooks, not pings.
                stack.enter_context(patch.object(cli_common, "_ping_loop_hooks", lambda *a, **k: True))
            stack.enter_context(redirect_stdout(out))
            rc = cli.cmd_arm(args)
        return rc, out.getvalue()

    def test_refused_patch_reports_truth_and_fails(self):
        fake = FakeGitHub(hooks(True), patch_error="HTTP 403 Resource not accessible")
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        self.assertNotIn("→ paused", out)
        self.assertIn("hook 1 is still active, not paused", out)
        self.assertIn("HTTP 403", out)
        self.assertEqual(out.count("--admin-token <owner login>"), 1, out)
        # On a user-owned repo the reader usually *is* the owner, so "--admin-token <owner>" alone
        # would name the same read-only file: the fix must say the reader's file needs hook write.
        self.assertIn("that is the reader's file", out)
        self.assertIn("if the reader is the owner give that file hook write", out)
        self.assertIn("`repository_hooks: write`", out)
        self.assertEqual([h["active"] for h in fake.hooks.values()], [True, True, True])
        self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/3", "reader"), fake.calls)

    def test_admin_token_names_that_login(self):
        fake = FakeGitHub(hooks(True), patch_error="HTTP 403")
        rc, out = self.arm(fake, pause=True, admin_token="owner")
        self.assertEqual(rc, 1)
        self.assertIn("'owner'", out)
        self.assertIn("check that login's token file", out)
        self.assertNotIn("reader's file", out)
        self.assertIn(("PATCH", "/repos/owner/widgets/hooks/1", "owner"), fake.calls)

    def test_accepted_but_unchanged_patch_fails(self):
        fake = FakeGitHub(hooks(True), ignore_patch=True)
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        self.assertIn("read-back disagrees", out)

    def test_unreadable_read_back_fails(self):
        fake = FakeGitHub(hooks(False), get_error="HTTP 502")
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertIn("NOT CONFIRMED active", out)
        self.assertIn("retry `arm`", out)

    def test_success_reports_read_back_state(self):
        fake = FakeGitHub(hooks(True))
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("hook 1 → paused (read back)", out)
        self.assertIn("hook 2 → paused (read back)", out)
        self.assertTrue(fake.hooks[3]["active"])
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("hook 1 already paused", out)

    def test_unreadable_listing_fails_with_fix(self):
        rc, out = self.arm(FakeGitHub(hooks(True), list_error="HTTP 404"))
        self.assertEqual(rc, 1, out)
        self.assertIn("could not read the repo's hooks", out)
        self.assertIn("--admin-token", out)

    def test_no_loop_hooks_fails(self):
        fake = FakeGitHub({3: hooks(True)[3]})
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertIn("no loop hooks found", out)

    def test_one_seat_hook_missing_fails_and_names_it(self):
        # Only the reviewer's hook exists: the loop would be armed halfway, which is not "armed".
        fake = FakeGitHub({1: hooks(False)[1], 3: hooks(False)[3]})
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook 1 → active (read back)", out)
        self.assertIn("hook:widgets-fix ABSENT (fixer seat)", out)
        self.assertNotIn("widgets-review ABSENT", out)
        self.assertIn("init --hooks", out)
        self.assertIn("doctor --loop widgets", out)
        self.assertIn("arm NOT confirmed for: widgets", out)
        # And the other way round, pausing with only the fixer's hook.
        fake = FakeGitHub({2: hooks(True)[2]})
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook:widgets-review ABSENT (reviewer seat)", out)
        self.assertNotIn("widgets-fix ABSENT", out)

    def test_hook_without_a_real_active_bool_is_not_already_in_state(self):
        # A listing entry with no `active` key is not proof the hook is paused: PATCH and read back.
        listing = hooks(True)
        del listing[1]["active"]
        listing[2]["active"] = "false"
        fake = FakeGitHub(listing)
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("already paused", out)
        self.assertIn("hook 1 → paused (read back)", out)
        self.assertIn("hook 2 → paused (read back)", out)
        self.assertIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls)
        self.assertIn(("PATCH", "/repos/owner/widgets/hooks/2", "reader"), fake.calls)

    def test_transient_patch_failure_gets_the_retry_fix(self):
        fake = FakeGitHub(hooks(True), patch_error="HTTP 502 Bad Gateway")
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook 1 is still active, not paused: PATCH failed (HTTP 502", out)
        fix = [line for line in out.splitlines() if "fix:" in line]
        self.assertEqual(len(fix), 1, out)
        self.assertTrue(fix[0].startswith("[widgets] fix: hooks 1, 2: retry `arm`"), fix)

    def test_each_failed_hook_gets_its_own_fix(self):
        # One refusal must not hide the retry advice another hook's 5xx earned (and vice versa).
        fake = FakeGitHub(hooks(True), patch_error={1: "HTTP 403 Resource not accessible",
                                                    2: "HTTP 502 Bad Gateway"})
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        fix = [line for line in out.splitlines() if "fix:" in line]
        self.assertEqual(len(fix), 2, out)
        self.assertTrue(fix[0].startswith("[widgets] fix: hook 1: the token for 'reader' needs "
                                          "hook write"), fix)
        self.assertTrue(fix[1].startswith("[widgets] fix: hook 2: retry `arm`"), fix)

    def write_loop(self, reviewer_route, fixer_route):
        loop = raw_loop("widgets")
        loop["seats"]["reviewer"]["route"] = reviewer_route
        loop["seats"]["fixer"]["route"] = fixer_route
        (config.config_dir() / "widgets.json").write_text(json.dumps(loop))
        self.write_registry({reviewer_route: "reviewer", fixer_route: "fixer"})

    def test_a_seat_route_missing_from_the_registry_is_absent_not_armed(self):
        # No registry entry = no gateway binding: the hooks at the loop-file URL wake nothing.
        self.write_registry({"widgets-fix": "fixer"})
        fake = FakeGitHub(hooks(False))
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook:widgets-review ABSENT (reviewer seat) — route 'widgets-review' is "
                      "not in webhook_subscriptions.json", out)
        self.assertIn("hook 1 posts to route 'widgets-review'; route 'widgets-review' is not "
                      "in webhook_subscriptions.json", out)
        self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls)
        self.assertIn("hook 2 → active (read back)", out)
        self.assertIn("names what each route needs (its `route:` line and fix)", out)
        # An empty registry: nothing is armed, both seats named.
        self.write_registry({})
        fake = FakeGitHub(hooks(False))
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertEqual([c for c in fake.calls if c[0] == "PATCH"], [])
        self.assertIn("hook:widgets-fix ABSENT (fixer seat) — route 'widgets-fix' is not in", out)

    def test_pause_stops_the_loops_own_hooks_even_once_their_routes_are_gone(self):
        # `uninstall` removes the routes, then prints `arm --pause` as the way to stop any hooks
        # it left: pausing must not demand the route back. It stops every hook at a URL this
        # install made (the loop config's route URL), and still never touches another's.
        self.write_registry({})
        listing = hooks(True)
        listing[4] = {"id": 4, "active": True, "events": ["pull_request"],
                      "config": {"url": "https://other-gw.example/p/reviewer/webhooks/"
                                        "widgets-review", "content_type": "json"}}
        fake = FakeGitHub(listing)
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("hook 1 → paused (read back)", out)
        self.assertIn("hook 2 → paused (read back)", out)
        self.assertEqual([c[1] for c in fake.calls if c[0] == "PATCH"],
                         ["/repos/owner/widgets/hooks/1", "/repos/owner/widgets/hooks/2"])
        self.assertTrue(fake.hooks[4]["active"])
        self.assertIn("hook 4 posts to route 'widgets-review' at another origin", out)
        self.assertNotIn("fix:", out)

    def test_a_route_binding_another_profile_is_the_wrong_agent_not_armed(self):
        from diaktoros import doctor
        from diaktoros.doctor import route_checks
        self.write_registry({"widgets-review": "someone-else", "widgets-fix": "fixer"})
        fake = FakeGitHub(hooks(False))
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook:widgets-review ABSENT (reviewer seat) — route 'widgets-review' wakes "
                      "profile 'someone-else', but seats.reviewer.profile is 'reviewer' — the "
                      "wake would run the wrong agent", out)
        self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls)
        # The review's case: the hook posts to the registry's (other-profile) URL itself. The
        # event would reach 'someone-else', not the reviewer seat — still not armed.
        drifted = hooks(False)
        drifted[1]["config"]["url"] = f"{HOST}/p/someone-else/webhooks/widgets-review"
        fake = FakeGitHub(drifted)
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertIn("the wake would run the wrong agent", out)
        self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls)
        # Pausing that hook is still allowed: it stops deliveries to the wrong agent.
        drifted = hooks(True)
        drifted[1]["config"]["url"] = f"{HOST}/p/someone-else/webhooks/widgets-review"
        fake = FakeGitHub(drifted)
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("hook 1 → paused (read back)", out)
        # doctor says the same thing about the same loop.
        from diaktoros import routes
        check = route_checks.check_route(config.load_id("widgets"), routes.all_routes(), "reviewer")
        self.assertEqual(check.status, doctor.MISMATCH)
        self.assertIn("the wake would run the wrong agent", check.detail)

    def test_the_registry_url_is_the_one_credited(self):
        from diaktoros.doctor import hook_checks
        loop = config.load_id("widgets")
        self.assertEqual(hook_checks.seat_hook_url(loop, "widgets-review"),
                         f"{HOST}/p/reviewer/webhooks/widgets-review")
        self.write_registry({"widgets-review": "default", "widgets-fix": "fixer"})
        loop["seats"]["reviewer"]["profile"] = "default"
        self.assertEqual(hook_checks.seat_hook_url(loop, "widgets-review"),
                         f"{HOST}/webhooks/widgets-review")

    def test_host_case_alone_is_the_same_url(self):
        upper = hooks(True)
        upper[1]["config"]["url"] = "HTTPS://GW.EXAMPLE/p/reviewer/webhooks/widgets-review"
        rc, out = self.arm(FakeGitHub(upper), pause=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("hook 1 → paused (read back)", out)
        self.assertNotIn("another path", out)

    def test_a_hook_that_would_not_wake_its_seat_is_not_armed(self):
        # doctor.check_hook calls these MISMATCH; arm must not call the loop armed over them.
        for change, problem in ((("events", ["push"]), "subscribes to ['push'], not 'pull_request'"),
                                (("content_type", "form"), "has content_type 'form', expected 'json'")):
            listing = hooks(False)
            key, value = change
            if key == "events":
                listing[1]["events"] = value
            else:
                listing[1]["config"]["content_type"] = value
            for start in (False, True):             # to flip, and "already active"
                for hook in listing.values():
                    hook["active"] = start
                fake = FakeGitHub(listing)
                rc, out = self.arm(fake)
                self.assertEqual(rc, 1, out)
                self.assertIn(f"hook 1 NOT armed: it {problem}, so it would not wake the "
                              "reviewer seat", out)
                self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls)
                self.assertNotIn("hook 1 already active", out)
                self.assertIn("fix: hook 1: `hermes dk doctor --loop widgets`", out)
        # Pausing it is fine: that only stops deliveries.
        listing = hooks(True)
        listing[1]["events"] = ["push"]
        rc, out = self.arm(FakeGitHub(listing), pause=True)
        self.assertEqual(rc, 0, out)

    def test_a_trailing_slash_is_found_as_ours_but_never_armed(self):
        # Pinned gateway source: /webhooks/{route_name} and /p/{profile}/webhooks/{route_name}
        # only, so ".../widgets-review/" is a 404. Arming refuses it (and names why); pausing
        # still finds it as this install's hook and stops it; doctor calls it a MISMATCH.
        from diaktoros import doctor
        from diaktoros.doctor import hook_checks
        slashed = hooks(False)
        slashed[1]["config"]["url"] = f"{HOST}/p/reviewer/webhooks/widgets-review/"
        for start in (False, True):
            for hook in slashed.values():
                hook["active"] = start
            fake = FakeGitHub(slashed)
            rc, out = self.arm(fake)
            self.assertEqual(rc, 1, out)
            self.assertIn("hook 1 NOT armed: it posts to the route's URL with a trailing slash — "
                          "the gateway does not route it (404), so this seat is never woken", out)
            self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls)
            self.assertIn("drop the URL's trailing slash", out)
        for hook in slashed.values():
            hook["active"] = True
        fake = FakeGitHub(slashed)
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("hook 1 → paused (read back)", out)
        check = hook_checks.check_hook(config.load_id("widgets"), [slashed[1]], "reviewer",
                                       "widgets-review", f"{HOST}/p/reviewer/webhooks/widgets-review")
        self.assertEqual(check.status, doctor.MISMATCH)
        self.assertIn("the gateway does not route it (404)", check.detail)
        self.assertIn("drop the trailing slash", check.fix)

    def test_a_percent_2f_hook_is_named_not_silently_skipped(self):
        # #133: `route_name_of` decodes nothing, so ".../widgets-review%2F" resolves to the name
        # "widgets-review%2F" — not "widgets-review". split_route_hooks drops a hook whose name is
        # in no route, so it landed in neither `own` nor `other`, `arm` never saw it, stayed ok,
        # and exited 0 while `gate.hooks_read` correctly reported the seat unarmed. The hook must
        # be named (and arm must fail), the same way the trailing-slash spelling already is.
        from diaktoros import doctor
        from diaktoros.doctor import hook_checks
        encoded = hooks(False)
        encoded[1]["config"]["url"] = f"{HOST}/p/reviewer/webhooks/widgets-review%2F"
        fake = FakeGitHub(encoded)
        rc, out = self.arm(fake)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook 1", out)
        self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls,
                         "a hook arm could not confirm must never be PATCHed blind")
        # Pausing still finds it as this install's hook (ownership matching, not route-name).
        for hook in encoded.values():
            hook["active"] = True
        rc, out = self.arm(FakeGitHub(encoded), pause=True)
        self.assertIn("hook 1", out)
        # And doctor refuses it as a MISMATCH rather than reporting ABSENT.
        check = hook_checks.check_hook(config.load_id("widgets"), [encoded[1]], "reviewer",
                                       "widgets-review", f"{HOST}/p/reviewer/webhooks/widgets-review")
        self.assertNotEqual(check.status, doctor.ABSENT,
                            "a %2F hook must be named, not reported as no hook at all")

    def test_a_query_string_is_the_same_route_url(self):
        # The gateway's router matches the path only, so "?x=1" is delivered like the bare URL.
        from diaktoros import doctor
        from diaktoros.doctor import hook_checks
        listing = hooks(False)
        listing[1]["config"]["url"] = f"{HOST}/p/reviewer/webhooks/widgets-review?x=1"
        rc, out = self.arm(FakeGitHub(listing))
        self.assertEqual(rc, 0, out)
        self.assertIn("hook 1 → active (read back)", out)
        check = hook_checks.check_hook(config.load_id("widgets"), [listing[1]], "reviewer",
                                       "widgets-review", f"{HOST}/p/reviewer/webhooks/widgets-review")
        # Not a URL mismatch (later branches may still leave it unproven on delivery evidence).
        self.assertNotEqual(check.status, doctor.MISMATCH, check.detail)
        self.assertNotIn("another path", check.detail)

    def test_a_malformed_number_is_a_clean_refusal(self):
        for key, value in (("cap", "many"), ("concurrency", "two"), ("cap", None),
                           ("cap", float("inf")), ("concurrency", float("inf")),
                           ("cap", 3.5), ("concurrency", 1.5)):
            loop = raw_loop("widgets")
            loop[key] = value
            (config.config_dir() / "widgets.json").write_text(json.dumps(loop))
            rc, out = self.arm(FakeGitHub(hooks(True)))
            self.assertEqual(rc, 2, (key, value, out))
            self.assertIn(f"{key!r} must be a whole number", out)
        loop = raw_loop("widgets")
        loop["seats"]["reviewer"]["concurrency"] = "lots"
        (config.config_dir() / "widgets.json").write_text(json.dumps(loop))
        rc, out = self.arm(FakeGitHub(hooks(True)))
        self.assertEqual(rc, 2, out)
        self.assertIn("'seats.reviewer.concurrency' must be a whole number", out)
        loop["seats"] = ["not", "an", "object"]
        (config.config_dir() / "widgets.json").write_text(json.dumps(loop))
        rc, out = self.arm(FakeGitHub(hooks(True)))
        self.assertEqual(rc, 2, out)
        self.assertIn("'seats' must be an object", out)

    def test_a_route_name_inside_another_never_credits_the_wrong_seat(self):
        # Probe (a): reviewer route "widgets" is a substring of the fixer's "widgets-fix". The
        # fixer's hook alone must not count for the reviewer too.
        self.write_loop("widgets", "widgets-fix")
        fake = FakeGitHub({2: hooks(True)[2]})
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook 2 → paused (read back)", out)
        self.assertIn("hook:widgets ABSENT (reviewer seat)", out)
        self.assertIn("pause NOT confirmed for: widgets", out)

    def test_hooks_at_a_retired_gateway_are_not_the_loops(self):
        # Probe (b): the route names are right, the origin is an old gateway's — events go
        # nowhere this loop listens, so neither seat is armed or paused by them.
        retired = {n: {**h, "config": {"url": h["config"]["url"].replace(
            HOST, "https://old-gw.example")}} for n, h in hooks(True).items() if n in (1, 2)}
        fake = FakeGitHub(retired)
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        for hook_id, route in ((1, "widgets-review"), (2, "widgets-fix")):
            self.assertIn(f"hook {hook_id} posts to route {route!r} at another origin "
                          "(https://old-gw.example, not this loop's gateway)", out)
        self.assertIn("no loop hooks found at the routes' own URLs", out)
        self.assertFalse([c for c in fake.calls if c[0] == "PATCH"], fake.calls)
        # Next to a real one: only the loop's own hook is flipped; the other seat is ABSENT.
        fake = FakeGitHub({**retired, 5: {**hooks(True)[1], "id": 5}})
        rc, out = self.arm(fake, pause=True)
        self.assertEqual(rc, 1, out)
        self.assertIn("hook 5 → paused (read back)", out)
        self.assertIn("hook:widgets-fix ABSENT (fixer seat)", out)
        self.assertEqual([c[1] for c in fake.calls if c[0] == "PATCH"],
                         ["/repos/owner/widgets/hooks/5"])

    def test_another_profile_or_path_on_the_loops_gateway_is_not_that_seats_hook(self):
        # The gateway binds a route to its profile by URL and answers another profile's URL 404,
        # so such a hook wakes nothing: never flipped, and the seat is ABSENT (rc 1).
        for url, cause in ((f"{HOST}/p/someone-else/webhooks/widgets-review",
                            "another profile ('someone-else'; the route is bound to 'reviewer'"),
                           (f"{HOST}/webhooks/widgets-review", "another profile ('default'"),
                           (f"{HOST}/hooks/x/webhooks/widgets-review", "another path")):
            moved = hooks(True)
            moved[1]["config"]["url"] = url
            fake = FakeGitHub(moved)
            rc, out = self.arm(fake, pause=True)
            self.assertEqual(rc, 1, (url, out))
            self.assertIn(f"hook 1 posts to route 'widgets-review' at {cause}", out)
            self.assertIn("hook:widgets-review ABSENT (reviewer seat)", out)
            self.assertNotIn(("PATCH", "/repos/owner/widgets/hooks/1", "reader"), fake.calls)
            self.assertIn("hook 2 → paused (read back)", out)

    def test_doctor_names_the_actual_cause_of_a_mismatch(self):
        from diaktoros import doctor
        from diaktoros.doctor import hook_checks
        loop = config.load_id("widgets")
        url = f"{HOST}/p/reviewer/webhooks/widgets-review"
        for posted, cause in ((f"{HOST}/p/someone-else/webhooks/widgets-review", "another profile"),
                              ("https://old-gw.example/p/reviewer/webhooks/widgets-review",
                               "another origin"),
                              (f"{HOST}/hooks/x/webhooks/widgets-review", "another path")):
            hook = {"id": 1, "active": True, "events": ["pull_request"],
                    "config": {"url": posted, "content_type": "json"}}
            check = hook_checks.check_hook(loop, [hook], "reviewer", "widgets-review", url)
            self.assertEqual(check.status, doctor.MISMATCH, posted)
            self.assertIn(f"posts to {cause}", check.detail)

    def test_a_successful_run_prints_no_fix_line(self):
        rc, out = self.arm(FakeGitHub(hooks(True)), pause=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual([line for line in out.splitlines() if "fix:" in line], [])

    def test_two_seats_on_one_route_are_refused_on_load(self):
        self.write_loop("widgets-review", "widgets-review")
        with self.assertRaisesRegex(config.ConfigError, r"seats.reviewer.route and "
                                    r"seats.fixer.route are both 'widgets-review'"):
            config.load_id("widgets")
        rc, out = self.arm(FakeGitHub({1: hooks(True)[1]}), pause=True)
        self.assertEqual(rc, 2, out)
        self.assertIn("cannot pause:", out)
        self.assertIn("each seat needs its own route", out)

    def test_fix_lines_are_formatted_alike(self):
        outs = [self.arm(FakeGitHub(hooks(True), list_error="HTTP 404"))[1],
                self.arm(FakeGitHub(hooks(True), patch_error="HTTP 403"), pause=True)[1],
                self.arm(FakeGitHub({1: hooks(False)[1]}))[1]]
        for out in outs:
            fix = [line for line in out.splitlines() if "fix:" in line]
            self.assertTrue(fix, out)
            for line in fix:
                self.assertTrue(line.startswith("[widgets] fix: "), repr(line))

    def test_no_loops_or_unknown_loop_fail(self):
        (config.config_dir() / "widgets.json").unlink()
        rc, out = self.arm(FakeGitHub({}), loop=None)
        self.assertEqual(rc, 2, out)
        rc, out = self.arm(FakeGitHub({}), loop="nope")
        self.assertEqual(rc, 2, out)


class ApplyHookMoveTests(unittest.TestCase):
    """`apply` repoints a seat's hook when its profile (so its URL) changes. It must use the same
    URL rules as arm and doctor: a hook on one of the loop's routes is left (already right),
    moved, or refused — never skipped while the push reports itself applied (#100 review)."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"DIAKTOROS_CONFIG_DIR": str(Path(temp.name) / "configs"),
                                      "HERMES_HOME": str(Path(temp.name) / "hermes")})
        env.start()
        self.addCleanup(env.stop)
        self.before = config.normalize(raw_loop("widgets"))
        moved = raw_loop("widgets")
        moved["seats"]["reviewer"]["profile"] = "reviewer2"
        self.after = config.normalize(moved)

    def moves(self, reviewer_url, fixer_url=f"{HOST}/p/fixer/webhooks/widgets-fix"):
        """``_hook_moves``' moves, as ``(id, old, new)`` — #106 returns ``(moves, redundant)`` with
        each hook's ``insecure_ssl`` carried along; a case here with a redundant hook fails."""
        listing = [{"id": 1, "active": True, "events": ["pull_request"],
                    "config": {"url": reviewer_url, "content_type": "json"}},
                   {"id": 2, "active": True, "events": ["pull_request_review"],
                    "config": {"url": fixer_url, "content_type": "json"}}]
        with patch.object(gh, "api", return_value=listing):
            moves, redundant = route_sync._hook_moves(self.before, self.after, {})
        self.assertEqual(redundant, [])
        return [move[:3] for move in moves]

    def test_the_old_url_moves_to_the_new_one(self):
        self.assertEqual(self.moves(f"{HOST}/p/reviewer/webhooks/widgets-review"),
                         [(1, f"{HOST}/p/reviewer/webhooks/widgets-review",
                           f"{HOST}/p/reviewer2/webhooks/widgets-review")])

    def test_a_slashed_old_url_is_moved_not_silently_skipped(self):
        # Reported as applied while this seat's hook stayed put: the review's case.
        slashed = f"{HOST}/p/reviewer/webhooks/widgets-review/"
        self.assertEqual(self.moves(slashed),
                         [(1, slashed, f"{HOST}/p/reviewer2/webhooks/widgets-review")])

    def test_a_query_string_is_the_same_route(self):
        with_query = f"{HOST}/p/reviewer/webhooks/widgets-review?x=1"
        self.assertEqual(self.moves(with_query),
                         [(1, with_query, f"{HOST}/p/reviewer2/webhooks/widgets-review")])

    def test_a_slashed_hook_on_an_unchanged_seat_is_repointed_by_name(self):
        # #106 repairs this spelling (the gateway 404s it) rather than refusing the whole push:
        # the hook is named in the moves and put on the exact URL, never skipped in silence.
        self.assertEqual(self.moves(f"{HOST}/p/reviewer/webhooks/widgets-review",
                                    f"{HOST}/p/fixer/webhooks/widgets-fix/"),
                         [(1, f"{HOST}/p/reviewer/webhooks/widgets-review",
                           f"{HOST}/p/reviewer2/webhooks/widgets-review"),
                          (2, f"{HOST}/p/fixer/webhooks/widgets-fix/",
                           f"{HOST}/p/fixer/webhooks/widgets-fix")])

    def test_an_unexpected_url_is_still_refused(self):
        with self.assertRaisesRegex(config.ConfigError, r"points at unexpected URL"):
            self.moves("https://old-gw.example/p/reviewer/webhooks/widgets-review")


class ScheduleFailureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"HERMES_HOME": str(self.root / "hermes")})
        env.start()
        self.addCleanup(env.stop)
        self.hermes = self.root / "bin dir" / "hermes"
        self.hermes.parent.mkdir()

    def fake_hermes(self, rc):
        self.hermes.write_text(f"#!/bin/sh\necho 'cron: store is locked' >&2\nexit {rc}\n")
        self.hermes.chmod(0o755)

    def test_failed_cron_create_is_not_ok_and_fallback_is_quoted(self):
        self.fake_hermes(1)
        with patch.object(shutil, "which", return_value=str(self.hermes)):
            lines, ok = cli_install._install_schedule({"id": "widgets"}, "15m", "local")
        self.assertFalse(ok)
        self.assertIn("store is locked", lines[0])
        command = lines[1].split("run it yourself: ", 1)[1]
        self.assertEqual(shlex.split(command)[:6],
                         [str(self.hermes), "cron", "create", "15m", "--name",
                          "diaktoros watchdog"])
        subprocess.run(["bash", "-n", "-c", command], check=True)

    def test_init_exits_nonzero_when_the_job_was_not_created(self):
        self.fake_hermes(1)
        hermes_home = self.root / "hermes"
        for profile in ("rp", "fp"):
            (hermes_home / "profiles" / profile).mkdir(parents=True)
            (hermes_home / "profiles" / profile / "config.yaml").write_text("model: x\n")
        tokens = self.root / "tokens"
        tokens.mkdir()
        for login in ("rv", "fx", "rd"):
            (tokens / login).write_text("dummy")
            (tokens / login).chmod(0o600)

        class Ctx:
            def register_cli_command(self, name, help_text, setup, **kw):
                self.setup = setup

        ctx = Ctx()
        cli.register_cli(ctx, {})
        parser = argparse.ArgumentParser()
        ctx.setup(parser)
        args = parser.parse_args([
            "init", "--repo", "acme/gadgets", "--fixer", "fx", "--reviewer", "rv",
            "--host", HOST, "--reviewer-profile", "rp", "--fixer-profile", "fp",
            "--token", f"rv={tokens / 'rv'}", "--token", f"fx={tokens / 'fx'}",
            "--read-token", "rd", "--token", f"rd={tokens / 'rd'}",   # the reader is its own account
            "--schedule", "15m"])
        out = io.StringIO()
        with patch.dict(os.environ, {"DIAKTOROS_CONFIG_DIR": str(self.root / "configs")}), \
                patch.object(shutil, "which", return_value=str(self.hermes)), \
                redirect_stdout(out):
            rc = args.func(args)
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn("init INCOMPLETE", out.getvalue())
        self.assertNotIn("Next:", out.getvalue())

    def test_successful_cron_create_is_ok(self):
        self.fake_hermes(0)
        with patch.object(shutil, "which", return_value=str(self.hermes)):
            lines, ok = cli_install._install_schedule({"id": "widgets"}, "15m", "local")
        self.assertTrue(ok, lines)


if __name__ == "__main__":
    unittest.main()


class ArmRecordsOnboardingTests(unittest.TestCase):
    """#1617: ``arm`` records the ``armed`` stage, and only for a confirmed arm."""
    setUp = ArmVerifyTests.setUp
    write_registry = ArmVerifyTests.write_registry
    arm = ArmVerifyTests.arm

    def stored(self):
        from diaktoros import onboarding
        return onboarding._load(config.load_id("widgets"))

    def test_a_confirmed_arm_records_armed_with_the_plan_state(self):
        rc, out = self.arm(FakeGitHub(hooks(False)))
        self.assertEqual(rc, 0, out)
        entry = self.stored()["armed"]
        self.assertEqual(entry["status"], "passed", entry)
        self.assertEqual(entry["command"], "hermes dk arm --loop widgets")
        from diaktoros import onboarding
        self.assertEqual(onboarding.read(config.load_id("widgets"),
                                         hook_state=lambda loop: "armed")["armed"], "passed")

    def test_pause_records_nothing(self):
        rc, out = self.arm(FakeGitHub(hooks(True)), pause=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.stored(), {})

    def test_an_arm_that_was_not_confirmed_records_nothing(self):
        rc, out = self.arm(FakeGitHub(hooks(False), patch_error="HTTP 403"))
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.stored(), {})

    def test_an_ok_arm_whose_fresh_plan_is_not_armed_records_nothing(self):
        from diaktoros import arm_action
        with patch.object(arm_action, "plan", return_value={"state": "unknown"}):
            rc, out = self.arm(FakeGitHub(hooks(False)))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.stored(), {})
        self.assertIn("the armed stage was not recorded", out)
        self.assertIn("'unknown'", out)

    def test_admin_token_arm_records_armed_when_the_reader_cannot_read_hooks(self):    # #1689
        fake = FakeGitHub(hooks(False))
        real = fake.fetch

        def fetch(loop, path, method="GET", body=None, login=None):
            if path.endswith("/hooks?per_page=100") and login in (None, "reader"):
                fake.calls.append((method, path, login))
                return None, "HTTP 404 Not Found"
            return real(loop, path, method=method, body=body, login=login)
        fake.fetch = fetch
        rc, out = self.arm(fake, admin_token="owner")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.stored()["armed"]["status"], "passed", out)
        # #2124: the arm records who confirmed it, and onboard, reading as the reader that
        # can't list the hooks, names that confirmation instead of `arm`.
        self.assertEqual(self.stored()["armed"]["confirmed_as"], "owner")
        from diaktoros import onboarding
        loop = config.load_id("widgets")
        with patch.object(gh, "fetch", fake.fetch):
            rows = onboarding.inspect(loop)
        self.assertTrue(rows["armed"].get("unverified"), rows["armed"])
        self.assertIn("arm was confirmed as owner at ", rows["armed"]["reason"])
        stage, command, _ = onboarding.next_step(loop, {**rows, **{
            s: dict(rows[s], status="passed") for s in onboarding.STAGES[:-1]}})
        self.assertEqual(stage, "armed")
        self.assertNotIn("hermes dk arm", command)

    def reader_blind(self, fake):
        """``fake`` as seen by a reader that gets a 404 on the hook list (#1689, #2124)."""
        real = fake.fetch

        def fetch(loop, path, method="GET", body=None, login=None):
            if path.endswith("/hooks?per_page=100") and login in (None, "reader"):
                fake.calls.append((method, path, login))
                return None, "HTTP 404 Not Found"
            return real(loop, path, method=method, body=body, login=login)
        fake.fetch = fetch
        return fake

    def onboard_rows(self, fake):
        from diaktoros import onboarding
        loop = config.load_id("widgets")
        with patch.object(gh, "fetch", fake.fetch):
            rows = onboarding.inspect(loop)
        later = {**rows, **{s: dict(rows[s], status="passed") for s in onboarding.STAGES[:-1]}}
        return rows, onboarding.next_step(loop, later)

    def test_a_pause_or_an_unconfirmed_change_supersedes_a_confirmed_arm(self):
        """#2124 review F1: arm then pause (both as the admin), read by a reader that can't list
        the hooks: the old confirmation no longer counts, so onboard names `arm` and setup arms.
        The same for an arm or a pause GitHub did not confirm."""
        from diaktoros.cli import setup_command
        for second in ({"pause": True}, {"patch_error": "HTTP 403"},
                       {"pause": True, "patch_error": "HTTP 403"}):
            with self.subTest(second=second):
                from diaktoros import onboarding
                onboarding.path(config.load_id("widgets")).unlink(missing_ok=True)
                fake = self.reader_blind(FakeGitHub(hooks(False)))
                rc, out = self.arm(fake, admin_token="owner")
                self.assertEqual(rc, 0, out)
                rows, _ = self.onboard_rows(fake)
                self.assertTrue(rows["armed"].get("unverified"), rows["armed"])  # the baseline
                fake.patch_error = second.get("patch_error", "")
                if not second.get("pause"):
                    fake.hooks[1]["active"] = False     # an arm with a write that GitHub refuses
                rc, out = self.arm(fake, pause=second.get("pause", False), admin_token="owner")
                self.assertEqual(rc, 1 if fake.patch_error else 0, out)
                if second == {"pause": True}:
                    self.assertEqual([h["active"] for h in fake.hooks.values()],
                                     [False, False, False])
                entry = self.stored()["armed"]
                self.assertEqual(entry["status"], "failed", entry)
                self.assertIn("superseded: ", entry["summary"])
                rows, (stage, command, _) = self.onboard_rows(fake)
                self.assertFalse(rows["armed"].get("unverified"), rows["armed"])
                self.assertEqual(stage, "armed")
                self.assertIn("hermes dk arm --loop widgets", command)
                self.assertFalse(setup_command._armed_current(rows))

    def test_a_desktop_pause_supersedes_a_confirmed_arm(self):
        """#2124 review F1: Desktop's confirmed pause is a hook change like `arm --pause`."""
        from diaktoros import arm_action
        fake = FakeGitHub(hooks(False))
        rc, out = self.arm(fake, admin_token="owner")
        self.assertEqual((rc, self.stored()["armed"]["status"]), (0, "passed"), out)
        loop = config.load_id("widgets")
        with patch.object(gh, "fetch", fake.fetch), \
                patch.object(cli_common, "_ping_loop_hooks", lambda *a, **k: True):
            confirmation = arm_action.plan(loop)["confirmation"]
            answer = arm_action.confirmed_perform(loop, "pause", confirmation)
        self.assertTrue(answer["ok"], answer)
        entry = self.stored()["armed"]
        self.assertEqual(entry["status"], "failed", entry)
        self.assertIn("superseded: a Desktop pause", entry["summary"])

    def blind_arm(self):
        """An admin-token arm read by a reader that can't list the hooks: recorded `passed`,
        read `confirmed, unverified` (the #2124 baseline)."""
        fake = self.reader_blind(FakeGitHub(hooks(False)))
        rc, out = self.arm(fake, admin_token="owner")
        self.assertEqual(rc, 0, out)
        rows, _ = self.onboard_rows(fake)
        self.assertTrue(rows["armed"].get("unverified"), rows["armed"])
        return fake

    def test_no_hook_changes_when_the_recorded_arm_cannot_be_superseded(self):
        """#2124 review round 2, F1: the earlier arm is superseded *before* the hooks change. When
        that write fails, or the record can't be read, nothing is changed: the CLI exits 1 with
        the reason, Desktop answers its Conflict, and the old `passed` still describes hooks
        nobody touched."""
        import types
        from diaktoros import arm_action, desktop_api, onboarding
        from diaktoros import util as real_util

        def refused(*_a, **_k):
            raise OSError(28, "No space left on device")
        failures = {
            "write": lambda: patch.object(onboarding, "util", types.SimpleNamespace(
                now_iso=real_util.now_iso, atomic_write=refused)),
            "read": lambda: patch.object(onboarding, "path", lambda loop: config.state_dir(loop)),
        }
        for failure, broken in failures.items():
            for how in ("pause", "arm", "desktop pause"):
                with self.subTest(failure=failure, how=how):
                    onboarding.path(config.load_id("widgets")).unlink(missing_ok=True)
                    fake = self.blind_arm()
                    if how == "arm":
                        fake.hooks[1]["active"] = False          # an arm that has work to do
                    before = {k: h["active"] for k, h in fake.hooks.items()}
                    stored = self.stored()["armed"]
                    fake.calls.clear()
                    loop = config.load_id("widgets")
                    with broken():
                        if how == "desktop pause":
                            with patch.object(gh, "fetch", fake.fetch):
                                confirmation = arm_action.plan(loop, "owner")["confirmation"]
                            with patch.object(gh, "fetch", fake.fetch), \
                                    patch.object(arm_action, "plan",
                                                 lambda lp, login=None, _p=arm_action.plan:
                                                 _p(lp, "owner")), \
                                    self.assertRaises(desktop_api.Conflict) as caught:
                                desktop_api.hooks_action_view("widgets", "pause", confirmation)
                            self.assertIn("no hook was changed", str(caught.exception))
                        else:
                            rc, out = self.arm(fake, pause=how == "pause", admin_token="owner")
                            self.assertEqual(rc, 1, out)
                            self.assertIn("could not be updated before changing the hooks", out)
                            self.assertIn("no hook was changed", out)
                    self.assertEqual([c for c in fake.calls if c[0] != "GET"], [])
                    self.assertEqual({k: h["active"] for k, h in fake.hooks.items()}, before)
                    self.assertEqual(self.stored()["armed"], stored)   # still true: no change

    def test_a_later_arm_not_read_back_armed_leaves_no_earlier_confirmation(self):
        """#2124 review round 2, F3: a later `arm` whose own write succeeds but whose fresh read
        is not `armed` (a concurrent pause) or fails leaves `armed` failed, superseded before
        the hooks changed: onboard is not unverified and names `arm`, and setup arms again."""
        from diaktoros import arm_action, onboarding
        from diaktoros.cli import setup_command
        fresh = {"paused": lambda loop, login=None: {"state": "paused", "reason": "a pause"},
                 "unknown": lambda loop, login=None: {"state": "unknown", "reason": "?"},
                 "raises": lambda loop, login=None: (_ for _ in ()).throw(OSError("read"))}
        for name, plan in fresh.items():
            with self.subTest(fresh=name):
                onboarding.path(config.load_id("widgets")).unlink(missing_ok=True)
                fake = self.blind_arm()
                with patch.object(arm_action, "plan", plan):
                    rc, out = self.arm(fake, admin_token="owner")
                self.assertEqual(rc, 0, out)                      # GitHub confirmed the PATCHes
                self.assertEqual(self.stored()["armed"]["status"], "failed")
                self.assertIn("superseded: `arm` changed the hooks", self.stored()["armed"]["summary"])
                self.assertNotIn("confirmed_as", self.stored()["armed"])
                rows, (stage, command, _) = self.onboard_rows(fake)
                self.assertFalse(rows["armed"].get("unverified"), rows["armed"])
                self.assertEqual(stage, "armed")
                self.assertIn("hermes dk arm --loop widgets", command)
                self.assertFalse(setup_command._armed_current(rows))
        onboarding.path(config.load_id("widgets")).unlink(missing_ok=True)
        fake = self.blind_arm()                                   # and a confirmed one records
        rc, out = self.arm(fake, admin_token="owner")
        self.assertEqual((rc, self.stored()["armed"]["status"]), (0, "passed"), out)
        self.assertEqual(self.stored()["armed"]["confirmed_as"], "owner")

    def arm_with_interleaved(self, fake, between):
        """An admin-token ``arm`` that runs ``between()`` after its fresh read of the hooks has
        come back ``armed`` and before it records that read (#2124 review round 3, F1)."""
        from diaktoros import arm_action
        real, ran = arm_action.plan, []

        def plan(loop, login=None):
            snapshot = real(loop, login)
            if not ran:
                ran.append(snapshot["state"])
                between()
            return snapshot
        with patch.object(arm_action, "plan", plan):
            rc, out = self.arm(fake, admin_token="owner")
        self.assertEqual(ran, ["armed"])
        return rc, out

    def test_a_pause_during_an_arms_fresh_read_is_not_overwritten(self):
        """#2124 review round 3, F1, under round 4's lock: a pause begun after an arm's fresh
        read and before its record can't interleave. The arm holds the loop's hook change, so
        the pause is refused at once and changes nothing; the arm's `passed` describes hooks
        that are still active."""
        from diaktoros import onboarding
        fake = self.reader_blind(FakeGitHub(hooks(False)))
        paused = []

        def pause():
            paused.append(self.arm(fake, pause=True, admin_token="owner"))
        rc, out = self.arm_with_interleaved(fake, pause)
        self.assertEqual(rc, 0, out)
        self.assertEqual(paused[0][0], 1, paused[0][1])
        self.assertIn("another hook change for loop widgets is in progress", paused[0][1])
        self.assertIn("no hook was changed", paused[0][1])
        self.assertEqual([fake.hooks[1]["active"], fake.hooks[2]["active"]], [True, True])
        self.assertEqual(self.stored()["armed"]["status"], onboarding.PASSED, out)

    def test_a_supersede_during_an_arms_fresh_read_still_wins(self):
        """#2124 review round 3, F1's generation token, kept behind round 4's lock: a supersede
        that took no lock (a supersede outside every hook change) between an arm's fresh read
        and its record still keeps that read from being recorded; onboard names `arm`."""
        from diaktoros import onboarding, onboarding_record
        from diaktoros.cli import setup_command
        fake = self.reader_blind(FakeGitHub(hooks(False)))

        def supersede():
            onboarding_record.invalidate_arm(config.load_id("widgets"), "a pause elsewhere")
        rc, out = self.arm_with_interleaved(fake, supersede)
        self.assertEqual(rc, 0, out)
        self.assertNotEqual(self.stored().get("armed", {}).get("status"), onboarding.PASSED,
                            self.stored())
        self.assertIn("ArmSuperseded", out)
        rows, (stage, command, _) = self.onboard_rows(fake)
        self.assertFalse(rows["armed"].get("unverified"), rows["armed"])
        self.assertEqual(stage, "armed")
        self.assertIn("hermes dk arm --loop widgets", command)
        self.assertFalse(setup_command._armed_current(rows))

    def test_another_stages_record_during_an_arm_keeps_its_generation(self):
        """#2124 review round 3, F1: recording another stage (a selftest) between an arm's
        supersede and its record changes no hook: the record keeps the arm's generation, so the
        arm's confirmed read is still recorded `passed`."""
        from diaktoros import onboarding
        fake = FakeGitHub(hooks(False))

        def selftest():
            onboarding._store(config.load_id("widgets"), "identities",
                              {"status": "passed", "fingerprint": "f", "at": "now"})
        rc, out = self.arm_with_interleaved(fake, selftest)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.stored()["armed"]["status"], onboarding.PASSED, out)
        self.assertEqual(self.stored()["identities"]["status"], onboarding.PASSED)

    def test_only_arm_makes_a_record_where_there_was_none(self):
        """#2124 round 3, CI: a pause or a hook creation (init, a route repair) on a loop with no
        onboarding record writes none, so an init taken back leaves the host as it was; `arm`
        makes one to hold its generation, and its confirmed read is recorded against it."""
        from diaktoros import onboarding
        loop = config.load_id("widgets")
        record = onboarding.path(loop)
        self.assertFalse(record.exists())
        rc, out = self.arm(FakeGitHub(hooks(True)), pause=True)
        self.assertEqual((rc, record.exists()), (0, False), out)
        with patch.object(cli_common, "_hook_listing", lambda *a, **k: []), \
                patch.object(gh, "api", lambda loop, path, **k: {"id": 9}):
            try:
                cli_common._install_hooks(loop, "owner")
            except Exception:              # noqa: BLE001, S110 - only the record before the POST matters
                pass
        self.assertFalse(record.exists())
        rc, out = self.arm(FakeGitHub(hooks(False)))
        self.assertEqual(rc, 0, out)
        data = json.loads(record.read_text())
        self.assertEqual(data["stages"]["armed"]["status"], onboarding.PASSED, data)
        self.assertTrue(data.get(onboarding.GENERATION), data)

    def test_hooks_created_by_init_or_a_route_repair_supersede_a_recorded_arm(self):
        """#2124 review round 2: `_install_hooks` (init --hooks, apply's route repair) creates
        hooks, paused unless asked; an earlier arm's confirmation does not outlive them, and a
        record that can't be superseded refuses the install before any hook is created."""
        import types
        from diaktoros import onboarding
        from diaktoros import util as real_util
        self.blind_arm()
        loop = config.load_id("widgets")
        with patch.object(cli_common, "_hook_listing",
                          side_effect=AssertionError("listed after a refused supersede")), \
                patch.object(onboarding, "util", types.SimpleNamespace(
                    now_iso=real_util.now_iso,
                    atomic_write=lambda *a, **k: (_ for _ in ()).throw(OSError("ro")))), \
                self.assertRaises(config.ConfigError) as caught:
            cli_common._install_hooks(loop, "owner")
        self.assertIn("no hook was changed", str(caught.exception))
        self.assertEqual(self.stored()["armed"]["status"], "passed")
        posted = []
        with patch.object(cli_common, "_hook_listing", lambda *a, **k: []), \
                patch.object(gh, "api", lambda loop, path, **k: posted.append(path) or {"id": 9}):
            try:
                cli_common._install_hooks(loop, "owner")
            except Exception:              # noqa: BLE001, S110 - only the record before the POST matters
                pass
        self.assertTrue(posted)
        entry = self.stored()["armed"]
        self.assertEqual(entry["status"], "failed", entry)
        self.assertIn("superseded: hooks were created", entry["summary"])

    def test_only_a_failed_hook_listing_reads_unverified(self):
        """#2124 review F2, through the real plan: a listing the reader could not get (404, 403,
        a transport error) marks the plan and reads `confirmed, unverified`; a listing it did
        get with no loop hooks, or with malformed ones, is plan's same reason unmarked, and reads
        stale and names `arm`."""
        from diaktoros import arm_action, onboarding
        fake = self.reader_blind(FakeGitHub(hooks(False)))
        rc, out = self.arm(fake, admin_token="owner")
        self.assertEqual(rc, 0, out)
        loop = config.load_id("widgets")
        malformed = {k: dict(v, active="yes") for k, v in hooks(True).items()}
        no_events = {k: dict(v, events=None) for k, v in hooks(True).items()}
        cases = {"404": (FakeGitHub({}, list_error="HTTP 404 Not Found"), True),
                 "403": (FakeGitHub({}, list_error="HTTP 403 Forbidden"), True),
                 "transport": (None, True),
                 "empty": (FakeGitHub({}), False),
                 "not a list": ("not a list", False),
                 "only other hooks": (FakeGitHub({3: hooks(True)[3]}), False),
                 "malformed active": (FakeGitHub(malformed), False),
                 "malformed events": (FakeGitHub(no_events), False)}
        for name, (seen, unlisted) in cases.items():
            with self.subTest(listing=name):
                def fetch(loop, path, method="GET", body=None, login=None, seen=seen):
                    if seen is None:
                        raise OSError("connection reset")
                    if seen == "not a list":                 # answered, but no hook listing
                        return {"message": "unexpected"}, ""
                    return seen.fetch(loop, path, method=method, body=body, login=login)
                with patch.object(gh, "fetch", fetch):
                    plan = arm_action.plan(loop)
                    rows = onboarding.inspect(loop)
                self.assertEqual(plan["state"], "unknown", plan)
                self.assertEqual(plan["reason"], "Hook state could not be verified.", plan)
                self.assertIs(plan.get(onboarding.UNLISTED, False), unlisted, plan)
                self.assertNotIn(onboarding.UNLISTED, arm_action.public_plan(plan))
                self.assertIs(bool(rows["armed"].get("unverified")), unlisted, rows["armed"])
                self.assertNotEqual(rows["armed"]["status"], "passed", rows["armed"])

    def test_a_failed_record_write_keeps_the_exit_code_and_says_so(self):
        from diaktoros import onboarding
        with patch.object(onboarding, "record", side_effect=OSError("disk full")):
            rc, out = self.arm(FakeGitHub(hooks(False)))
            bad_rc, bad_out = self.arm(FakeGitHub(hooks(False), patch_error="HTTP 403"))
        self.assertEqual(rc, 0, out)
        self.assertIn("the armed stage could not be recorded", out)
        self.assertIn("disk full", out)
        self.assertEqual(bad_rc, 1, bad_out)

    def test_doctor_records_nothing(self):
        # doctor only produces the runtime:* checks; the stages are selftest's and arm's.
        args = argparse.Namespace(loop="widgets", offline=True, strict=False, repair=False)
        with patch.object(gh, "fetch", FakeGitHub(hooks(True)).fetch), \
                redirect_stdout(io.StringIO()):
            cli.cmd_doctor(args)
        self.assertEqual(self.stored(), {})

    def test_fixer_push_setting_survives_a_recording_arm_on_disk(self):
        for value in (True, False):
            with self.subTest(unattended_fixer_push=value):
                file = config.config_dir() / "widgets.json"
                file.write_text(json.dumps({**raw_loop("widgets"), "unattended_fixer_push": value}))
                before = file.read_bytes()
                rc, out = self.arm(FakeGitHub(hooks(False)))
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.stored()["armed"]["status"], "passed")   # it really recorded
                self.assertEqual(file.read_bytes(), before)
                self.assertIs(json.loads(file.read_text())["unattended_fixer_push"], value)
                self.assertIs(config.load_id("widgets")["unattended_fixer_push"], value)
                self.assertNotIn("unattended_fixer_push", json.dumps(self.stored()))
                rc, out = self.arm(FakeGitHub(hooks(True)), pause=True)
                self.assertEqual(file.read_bytes(), before)
