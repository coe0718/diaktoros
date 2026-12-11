"""`init --no-fixer` installs a loop that only reviews (#2965).

No fixer login, profile, credential, route or gate shim: the loop file has the reviewer seat
alone, and what `init` prints says so. Anything on the command line that is about a fixer is
refused with the flag; the plugin settings' fixer fields describe other loops and are not taken.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_app_cli as app_cli  # noqa: E402
import test_token_file_settings as tfs  # noqa: E402
from diaktoros import config  # noqa: E402


class Base(app_cli.Base):
    def argv(self, *extra, review_only=("maintainer",), no_fixer=True):
        argv = ["init", "--repo", "acme/widgets", "--reviewer", tfs.REV,
                "--reviewer-profile", "critic", "--read-token", tfs.READER,
                "--host", "https://gateway.example",
                "--token", f"{tfs.READER}={self.pats['read']}",
                "--token", f"{tfs.REV}={self.pats['rev']}"]
        for login in review_only:
            argv += ["--review-only", login]
        return argv + (["--no-fixer"] if no_fixer else []) + list(extra)

    def install(self, *extra, settings=None):
        rc, out = self.run_cli(self.argv(*extra), settings=settings)
        self.assertEqual(rc, 0, out)
        return out


class Installs(Base):
    def test_the_loop_file_has_the_reviewer_seat_alone(self):
        self.install()
        raw = self.loop_json()
        self.assertFalse(raw.get("fixers"))
        self.assertEqual(list(raw["seats"]), ["reviewer"])
        self.assertEqual(raw["review_only"], ["maintainer"])
        self.assertEqual(sorted(raw["tokens"]), [tfs.READER, tfs.REV])
        loop = config.load_id("widgets")
        self.assertIs(config.has_fixer(loop), False)
        self.assertEqual(config.loop_seats(loop), ("reviewer",))
        self.assertIs(config.unattended_fixer_push_enabled(loop), False)
        self.assert_no_leak()

    def test_one_route_and_one_gate_shim_are_written(self):
        out = self.install()
        subs = json.loads((self.hermes / "webhook_subscriptions.json").read_text())
        self.assertEqual(sorted(subs), ["widgets-review"])
        self.assertIn("route written: widgets-review", out)
        self.assertNotIn("widgets-fix", out)
        scripts = self.hermes / "profiles"
        self.assertTrue((scripts / "critic" / "scripts" / "gate_reviewer.py").exists())
        self.assertFalse((scripts / "coder" / "scripts").exists())

    def test_what_it_prints_says_there_is_no_fixer(self):
        out = self.install()
        self.assertIn("  fixer        none: this loop only reviews (no fixer seat)", out)
        self.assertIn("parallel now: reviewer 1 ", out)
        self.assertIn(f"credentials: reviewer {tfs.REV} → {self.pats['rev']} · read {tfs.READER}",
                      out)
        self.assertIn("this loop only reviews: it has no fixer seat, so a changes-requested "
                      "verdict goes back to the pull request's author and nothing is pushed", out)
        self.assertNotIn("fixer-push", out)            # no opt-in to offer: there is no fixer

    def test_the_reviewers_own_limits_are_still_taken(self):
        self.install("--reviewer-max-steps", "40", "--reviewer-daily-tokens", "9000")
        seat = self.loop_json()["seats"]["reviewer"]
        self.assertEqual((seat["max_steps"], seat["daily_tokens"]), (40, 9000))

    def test_it_installs_on_the_sweep_with_no_hooks_at_all(self):
        self.install("--ingress", "sweep")
        loop = config.load_id("widgets")
        self.assertEqual((config.hook_roles(loop), config.loop_seats(loop)), ((), ("reviewer",)))


class TheForm(Base):
    """The plugin settings are one form for every loop: its fixer fields are another loop's."""

    FORM = {"fixer_login": tfs.FIX, "fixer_profile": "coder", "fixer_max_steps": "50",
            "fixer_daily_tokens": "1000", "fixer_concurrency": 2}

    def test_the_forms_fixer_is_not_installed(self):
        form = {**self.FORM, "fixer_token_file": str(self.pats["fix"])}
        self.install(settings=form)
        raw = self.loop_json()
        self.assertEqual((raw.get("fixers") or [], list(raw["seats"])), ([], ["reviewer"]))
        self.assertNotIn(tfs.FIX, raw["tokens"])
        self.assertNotIn(tfs.FIX, json.dumps(raw))

    def test_a_fixer_only_switch_in_the_form_does_not_refuse_the_install(self):
        """#3010: the form's switches are another loop's too, and are named as not taken."""
        out = self.install(settings={"fix_ci": True, "update_behind": True,
                                     "review_only_update": True, "fixer_check": "make test",
                                     "fixer_scope_lock": True, "cap": 5})
        self.assertIn("--no-fixer installs a loop with no fixer seat, so these plugin settings "
                      "are not taken: fix_ci, update_behind, review_only_update, fixer_check, "
                      "fixer_scope_lock\n", out)
        loop = config.load_id("widgets")
        self.assertEqual((loop["fix_ci"], loop["update_behind"], loop["review_only_update"],
                          loop["fixer_check"], loop["fixer_scope_lock"], loop["cap"]),
                         (False, False, False, "", False, 5))

    def test_a_form_with_no_fixer_field_is_not_mentioned(self):
        self.assertNotIn("are not taken", self.install(settings={"cap": 5}))

    def test_a_loop_with_a_fixer_still_takes_the_forms_fixer(self):
        argv = self.argv("--token", f"{tfs.FIX}={self.pats['fix']}", no_fixer=False)
        rc, out = self.run_cli(argv, settings={"fixer_login": tfs.FIX, "fixer_profile": "coder",
                                               "fix_ci": True})
        self.assertEqual(rc, 0, out)
        loop = config.load_id("widgets")
        self.assertEqual((loop["fixers"], loop["seats"]["fixer"]["profile"], loop["fix_ci"]),
                         ([tfs.FIX], "coder", True))
        self.assertNotIn("are not taken", out)

    def test_the_forms_reviewer_fields_still_are(self):
        self.install(settings={**self.FORM, "reviewer_max_steps": "45"})
        self.assertEqual(self.loop_json()["seats"]["reviewer"]["max_steps"], 45)


class Refused(Base):
    def refused(self, *extra, **kwargs) -> str:
        settings = kwargs.pop("settings", None)
        rc, out = self.run_cli(self.argv(*extra, **kwargs), settings=settings)
        self.assertEqual(rc, 2, out)
        self.assertFalse(self.loop_file().exists(), "a refused init wrote the loop file")
        return out

    def test_a_fixer_flag_beside_it_is_refused_by_name(self):
        for flags, named, verb in (
                (["--fixer", tfs.FIX], "--fixer", "is"),
                (["--fixer-profile", "coder"], "--fixer-profile", "is"),
                (["--fixer-max-steps", "50"], "--fixer-max-steps", "is"),
                (["--fixer-daily-tokens", "100"], "--fixer-daily-tokens", "is"),
                (["--fixer-concurrency", "2"], "--fixer-concurrency", "is"),
                (["--fixer-turn-budget", "600"], "--fixer-turn-budget", "is"),
                (["--fixer", tfs.FIX, "--fixer-profile", "coder"], "--fixer, --fixer-profile",
                 "are")):
            with self.subTest(flags=flags):
                self.assertIn(f"refused: --no-fixer installs a loop with no fixer seat, and "
                              f"{named} {verb} about a fixer: drop one or the other",
                              self.refused(*flags))

    def test_a_fixer_profile_that_is_also_the_forms_is_still_a_flag_that_was_passed(self):
        """#3009 review F1: the form's value is no longer the flag's default, so a passed
        --fixer-profile is refused whatever the form holds, and writes nothing."""
        for form in ({"fixer_profile": "coder"}, {"fixer_profile": "other"}, {}):
            with self.subTest(form=form):
                out = self.refused("--fixer-profile", "coder", settings=form)
                self.assertIn("and --fixer-profile is about a fixer: drop one or the other", out)
                self.assertNotIn("route written", out)

    def test_it_needs_somebodys_pull_requests_to_review(self):
        out = self.refused(review_only=())
        self.assertIn("a loop with no fixer seat reviews its 'review_only' authors' pull "
                      "requests; list at least one", out)

    def test_what_only_a_fixer_could_do_cannot_be_asked_of_it(self):
        for flag, value, key in (("--fix-ci", "on", "fix_ci"),
                                 ("--update-behind", "on", "update_behind"),
                                 ("--fixer-scope-lock", "on", "fixer_scope_lock"),
                                 ("--fixer-check", "make test", "fixer_check")):
            with self.subTest(flag=flag):
                self.assertIn(f"{key} needs a fixer seat, and this loop has none",
                              self.refused(flag, value, settings={key: False}))

    def test_without_the_flag_a_loop_with_no_fixer_is_told_about_it(self):
        out = self.refused(no_fixer=False)
        self.assertIn("(--no-fixer installs one that only reviews)", out)


if __name__ == "__main__":
    unittest.main()
