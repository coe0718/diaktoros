"""The desktop Set up page only reads (#2967): what the terminal kept is left as it is, and a
profile that is there is said to be, whatever its name."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_desktop_setup as base  # noqa: E402

from diaktoros import config, desktop_setup  # noqa: E402
from diaktoros.cli import start_resume  # noqa: E402


class Kept(unittest.TestCase):
    """Review of #3373, F5: opening the page ran the terminal's ``load``, which removes a kept
    file that is old or not its own. The page's read removes nothing."""

    def setUp(self):
        start_resume.forget()
        self.addCleanup(start_resume.forget)
        self.file = start_resume.path()
        base.Routes.setUpClass()
        self.route = base.Routes.routes["get", "/setup"]

    def keep(self, text=None, **change):
        start_resume.keep({"repo": "acme/widgets", "pr": "7"}, True)
        if text is None:
            text = json.dumps({**json.loads(self.file.read_text()), **change})
        self.file.write_text(text)
        return self.file.read_bytes(), os.stat(self.file).st_mtime_ns

    def test_the_page_leaves_an_old_or_malformed_file_as_it_found_it(self):
        day_old = int(time.time()) - start_resume.DAY - 5
        for name, made in (("old", lambda: self.keep(at=day_old)), ("not json", lambda: self.keep("{nope")),
                           ("another shape", lambda: self.keep(json.dumps({"version": 2}))),
                           ("a bad answer", lambda: self.keep(repo="not a repository"))):
            for read in (desktop_setup.setup_view, self.route):
                with self.subTest(name, read=getattr(read, "__name__", "route")):
                    before = made()
                    with mock.patch.object(config, "readable_loops", return_value=([], [])):
                        view = read()
                    self.assertEqual((view["kept"], view["next"]), ({}, "try"))
                    self.assertTrue(os.path.lexists(self.file), "the page removed the terminal's file")
                    self.assertEqual((self.file.read_bytes(), os.stat(self.file).st_mtime_ns), before)
                    # The terminal's own read still removes it.
                    self.assertIsNone(start_resume.load())
                    self.assertFalse(os.path.lexists(self.file))

    def test_a_good_file_is_shown_and_left_and_none_is_nothing(self):
        with mock.patch.object(config, "readable_loops", return_value=([], [])):
            self.assertEqual(self.route()["kept"], {})
            self.assertFalse(os.path.lexists(self.file))
            before = self.keep()
            self.assertEqual(self.route()["kept"], {"repo": "acme/widgets", "pr": "7"})
        self.assertEqual((self.file.read_bytes(), os.stat(self.file).st_mtime_ns), before)

    def test_peek_is_load_without_the_removal(self):
        self.assertIsNone(start_resume.peek())
        self.keep()
        self.assertEqual(start_resume.peek(), {"repo": "acme/widgets", "pr": "7"})
        self.assertEqual(start_resume.peek(), start_resume.load())
        self.assertIsNone(start_resume.peek(now=time.time() + start_resume.DAY + 5))
        self.assertTrue(os.path.lexists(self.file))
        self.assertIsNone(start_resume.load(now=time.time() + start_resume.DAY + 5))
        self.assertFalse(os.path.lexists(self.file))


class ProfileThere(unittest.TestCase):
    """Review of #3373, F4: the page used Hermes's rule for a new profile's name before asking
    whether the profile was there, and told a person their ``Vex.prod`` could not be one."""

    def asked(self, names, there):
        probes = []

        def exists(name):
            probes.append(name)
            return name in there
        with mock.patch.object(config, "profile_exists", side_effect=exists):
            said = {name: desktop_setup.command_view("try", {"reviewer_profile": name})
                    ["profiles"]["reviewer_profile"] for name in names}
        return said, probes

    def test_a_profile_that_is_there_is_said_to_be_whatever_hermes_would_name_a_new_one(self):
        names = ["Vex.prod", "UPPER", "a.b-c_d", "plain"]
        said, probes = self.asked(names, set(names))
        for name in names:
            self.assertEqual(said[name], {"name": name, "valid": True, "exists": True, "commands": []})
        self.assertEqual(probes, names)
        self.assertTrue(all(start_resume.existing_name(name) for name in names), "the terminal's rule")

    def test_one_that_is_not_there_is_offered_only_under_a_name_hermes_would_make(self):
        said, probes = self.asked(["Vex.prod", "plain", "../../etc", "a/b", ".hidden"], set())
        self.assertEqual(said["plain"]["commands"],
                         ["hermes -p default profile create plain", "hermes -p plain model"])
        self.assertEqual((said["plain"]["valid"], said["plain"]["exists"]), (True, False))
        for name in ("Vex.prod", "../../etc", "a/b", ".hidden"):
            self.assertEqual((said[name]["valid"], said[name]["exists"], said[name]["commands"]),
                             (False, False, []), name)
        # Only a name that could be a profile's is asked about: nothing outside is probed.
        self.assertEqual(set(probes), {"Vex.prod", "plain"})

    def test_the_real_check_finds_a_profile_with_such_a_name(self):
        made = config.profile_dir("Vex.prod")
        made.mkdir(parents=True)
        self.addCleanup(lambda: (os.remove(made / "config.yaml"), os.rmdir(made)))
        (made / "config.yaml").write_text("model: x\n")
        got = desktop_setup.command_view("try", {"reviewer_profile": "Vex.prod"})["profiles"]
        self.assertEqual(got, {"reviewer_profile": {"name": "Vex.prod", "valid": True, "exists": True,
                                                    "commands": []}})


class LongName(unittest.TestCase):
    """Review of #3373, F4, second round: a kept name longer than 200 characters was cut to 200,
    which is another profile's name, and a typed one was refused. The terminal takes a name as
    long as a directory's; so does the page, and it never cuts an answer to fit."""
    LONG = "A." * 105 + "A"                       # 211 characters, one the terminal takes

    def test_the_bound_is_the_terminals(self):
        self.assertEqual(desktop_setup.PROFILE_MAX, start_resume.NAME_MAX)
        self.assertTrue(start_resume.existing_name(self.LONG))
        self.assertTrue(start_resume.existing_name("a" * 255))
        self.assertFalse(start_resume.existing_name("a" * 256))

    def test_a_long_name_typed_is_asked_about_whole_and_is_in_the_command_whole(self):
        for name in (self.LONG, "ab." * 85):          # 211 and 255 characters
            with self.subTest(len(name)), mock.patch.object(config, "profile_exists",
                                                             side_effect=lambda asked, name=name: asked == name):
                got = desktop_setup.command_view("try", {"reviewer_profile": name})
                self.assertEqual(got["problems"], {})
                self.assertEqual(got["profiles"], {"reviewer_profile": {
                    "name": name, "valid": True, "exists": True, "commands": []}})
                self.assertEqual(got["command"], f"hermes dk start --reviewer-profile={name}")
        with mock.patch.object(config, "profile_exists", return_value=True) as asked:
            over = desktop_setup.command_view("try", {"reviewer_profile": "ab." * 85 + "a", "repo": "ab." * 67})
        self.assertEqual(over["problems"], {"reviewer_profile": "one line of at most 255 characters",
                                            "repo": "one line of at most 200 characters"})
        self.assertEqual((over["command"], over["profiles"]), ("", {}))
        asked.assert_not_called()

    def test_an_answer_shaped_like_a_key_is_refused_even_when_a_profile_has_that_name(self):
        # Review of #3373, F6: for a round, a profile of that name being there made the answer a
        # name, and a token given the name of a real profile came back in the reply and the command.
        names = ("ghp_" + "a1B2" * 9, "github_pat_" + "x" * 30, "review-seat-" * 4, "sk-" + "k" * 20)
        made = []
        for name in names:                          # real profiles, in the guarded temporary home
            folder = config.profile_dir(name)
            folder.mkdir(parents=True)
            (folder / "config.yaml").write_text("model: x\n")
            made.append(folder)
        self.addCleanup(lambda: [(os.remove(f / "config.yaml"), os.rmdir(f)) for f in made])
        start_resume.forget()
        self.addCleanup(start_resume.forget)
        for name in names:
            with self.subTest(name[:12]):
                self.assertTrue(config.profile_exists(name), "the collision is real")
                got = desktop_setup.command_view("try", {"repo": "acme/widgets", "reviewer_profile": name})
                self.assertEqual(got["problems"], {"reviewer_profile": desktop_setup.CREDENTIAL_NAME})
                self.assertEqual((got["command"], got["profiles"]), ("", {}))
                self.assertNotIn(name, json.dumps(got))
                # The same value as an answer the terminal kept: not shown, not asked about.
                start_resume.keep({"repo": "acme/widgets", "pr": "7", "reviewer_profile": name}, True)
                self.assertEqual(start_resume.peek()["reviewer_profile"], name)
                with mock.patch.object(config, "readable_loops", return_value=([], [])):
                    view = desktop_setup.setup_view()
                self.assertEqual((view["kept"], view["withheld"], view["profiles"]), ({}, True, {}))
                self.assertNotIn(name, json.dumps(view))
        self.assertIn("hermes dk start", desktop_setup.CREDENTIAL_NAME)
        with mock.patch.object(config, "profile_exists", return_value=True) as asked:
            got = desktop_setup.command_view("try", {"repo": "review-seat-" * 4, "reviewer_profile": names[0]})
        self.assertEqual(got["problems"], {"repo": desktop_setup.CREDENTIAL,
                                           "reviewer_profile": desktop_setup.CREDENTIAL_NAME})
        asked.assert_not_called()

    def test_a_withheld_kept_answer_does_not_leave_a_command_that_skips_it(self):
        # Review of #3373, F7: the kept reviewer profile was dropped in silence, the repository
        # and pull request kept with it were shown, and the command built from those two made the
        # terminal start afresh (flags given: no pick-up) and review as the launch profile.
        import argparse
        import contextlib
        import io
        name = "review-seat-" * 4                 # a real profile's name with a key's shape
        start_resume.forget()
        self.addCleanup(start_resume.forget)
        start_resume.keep({"repo": "acme/widgets", "pr": "7", "reviewer_profile": name}, True)
        with mock.patch.object(config, "readable_loops", return_value=([], [])):
            view = desktop_setup.setup_view()
        self.assertEqual((view["kept"], view["withheld"]), ({}, True))

        def flags(**given):
            return argparse.Namespace(**{key: given.get(key, "") for key in start_resume.FLAGS})

        def terminal(args):                       # the terminal's own decision, answered "yes"
            with mock.patch("builtins.input", return_value=""), contextlib.redirect_stdout(io.StringIO()):
                return start_resume.offer(args, lambda text: text, True)
        # What a person would do next: type the same repository, with or without the pull request.
        for typed, at in (({"repo": "acme/widgets", "pr": "7"}, "repo"), ({"repo": "ACME/Widgets"}, "repo"),
                          ({"repo": "https://github.com/acme/widgets/pull/7"}, "repo"),
                          # Second round: a pull request alone is a target flag too, of any number.
                          ({"pr": "7"}, "pr"), ({"pr": "8"}, "pr"), ({"pr": "#7"}, "pr")):
            with self.subTest(typed):
                got = desktop_setup.command_view("try", typed)
                self.assertEqual((got["command"], got["problems"]), ("", {at: desktop_setup.RESUME}))
                self.assertNotIn(name, json.dumps(got))
        # Every flag that stops the terminal's pick-up is one this covers, or a new start on purpose.
        self.assertEqual(set(start_resume.FLAGS), {"repo", "pr", "reviewer_profile"})
        self.assertEqual(terminal(flags(pr="7")), {})
        # With no answer typed the command is the bare one, which picks up.
        self.assertEqual(desktop_setup.command_view("try", {})["command"], "hermes dk start")
        self.assertIn("`hermes dk start` with no flags", desktop_setup.RESUME)
        # The command the page did build before, in the terminal: nothing picked up, so the
        # kept profile was never offered. The one the page now points at: picked up, profile and all.
        self.assertEqual(terminal(flags(repo="acme/widgets", pr="7")), {})
        self.assertEqual(terminal(flags())["reviewer_profile"], name)
        # Starting afresh on purpose is still possible, and another repository is not held up.
        with mock.patch.object(config, "profile_exists", return_value=True):
            named = desktop_setup.command_view("try", {"repo": "acme/widgets", "reviewer_profile": "vex"})
        self.assertEqual(named["command"], "hermes dk start --repo=acme/widgets --reviewer-profile=vex")
        self.assertEqual(desktop_setup.command_view("try", {"repo": "other/repo", "pr": "7"})["command"],
                         "hermes dk start --repo=other/repo --pr=7")
        with mock.patch.object(config, "profile_exists", return_value=True):
            self.assertEqual(desktop_setup.command_view("try", {"pr": "7", "reviewer_profile": "vex"})["command"],
                             "hermes dk start --pr=7 --reviewer-profile=vex")
        # With nothing withheld, the kept answers are shown and build their command as before.
        start_resume.keep({"repo": "acme/widgets", "pr": "7", "reviewer_profile": "vex"}, True)
        with mock.patch.object(config, "readable_loops", return_value=([], [])), \
                mock.patch.object(config, "profile_exists", return_value=True):
            view = desktop_setup.setup_view()
            self.assertEqual((view["kept"], view["withheld"]),
                             ({"repo": "acme/widgets", "pr": "7", "reviewer_profile": "vex"}, False))
            self.assertEqual(desktop_setup.command_view("try", {"repo": "acme/widgets", "pr": "7"})["command"],
                             "hermes dk start --repo=acme/widgets --pr=7")
            self.assertEqual(desktop_setup.command_view("try", {"pr": "9"})["command"], "hermes dk start --pr=9")

    def test_a_long_name_the_terminal_kept_is_shown_whole(self):
        start_resume.forget()
        self.addCleanup(start_resume.forget)
        start_resume.keep({"repo": "acme/widgets", "pr": "7", "reviewer_profile": self.LONG}, True)
        with mock.patch.object(config, "readable_loops", return_value=([], [])), \
                mock.patch.object(config, "profile_exists", side_effect=lambda asked: asked == self.LONG):
            view = desktop_setup.setup_view()
        self.assertEqual(view["kept"]["reviewer_profile"], self.LONG)
        self.assertEqual(view["profiles"], {"reviewer_profile": {
            "name": self.LONG, "valid": True, "exists": True, "commands": []}})

    def test_what_could_only_be_shown_cut_is_not_shown(self):
        for kept in ({"repo": "ab." * 67}, {"reviewer_profile": "A." * 128}, {"reviewer_profile": " padded"},
                     {"pr": "7\n8"}, {"repo": 7}):
            with self.subTest(kept), mock.patch.object(config, "readable_loops", return_value=([], [])), \
                    mock.patch.object(start_resume, "peek", return_value=kept), \
                    mock.patch.object(config, "profile_exists", return_value=True) as asked:
                view = desktop_setup.setup_view()
                self.assertEqual((view["kept"], view["withheld"], view["profiles"]), ({}, True, {}))
                asked.assert_not_called()


if __name__ == "__main__":
    unittest.main()
