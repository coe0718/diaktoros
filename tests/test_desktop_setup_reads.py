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


if __name__ == "__main__":
    unittest.main()
