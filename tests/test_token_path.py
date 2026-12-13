"""A token file the operator names is checked for the way to it, not only itself (#3026).

A loop reads a credential by its path every time it acts. A private file below a directory
someone else can write is a file they can swap for their own. So ``token_file_problem``, which
`init`, `set`, `identity`, `apply`, `setup` and `doctor` all go through for PATs and App keys,
walks the path as the wizard does for the files it saves (``path_safety``, #3016).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import shutil
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_one_seat_init as one_seat  # noqa: E402
import test_token_file_settings as tfs  # noqa: E402
from diaktoros import config, doctor  # noqa: E402
from diaktoros.config import credentials  # noqa: E402
from diaktoros.doctor import identity_checks  # noqa: E402

SWAP = "can be swapped for another file by someone else"


class Base(one_seat.Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.umask, os.umask(0o022))       # whatever this machine's: made as 755
        self.shared = self.pats["rev"].parent / "shared"  # a directory beside the fixture's PATs
        self.shared.mkdir()
        self.addCleanup(shutil.rmtree, self.shared, True)
        self.shared.chmod(0o775)
        self.exposed = self.shared / "rev.pat"            # private itself, in a place that is not
        self.exposed.write_text(self.pats["rev"].read_text())
        self.exposed.chmod(0o600)
        self.why = (f"{self.exposed} {SWAP}: {self.shared} is mode 775: group or other can "
                    "write it, so they can replace what is in it. If it is yours alone: "
                    f"chmod go-w {self.shared}")


class TheCheck(Base):
    def test_a_private_file_in_a_directory_others_can_write_is_refused(self):
        self.assertEqual(credentials.token_file_problem(str(self.exposed)), self.why)
        self.assertEqual(credentials.token_file_problem(str(self.pats["rev"])), "")
        for mode, safe in ((0o777, False), (0o757, False), (0o755, True), (0o700, True),
                           (0o1777, True)):                # sticky: nobody renames another's file
            self.shared.chmod(mode)
            self.assertEqual(credentials.token_file_problem(str(self.exposed)) == "", safe,
                             oct(mode))

    def test_the_file_itself_is_still_checked_first(self):
        self.exposed.chmod(0o644)
        self.assertIn("group/other can read it (chmod 600", credentials.token_file_problem(
            str(self.exposed)))
        self.assertNotIn(SWAP, credentials.token_file_problem(str(self.exposed)))

    def test_a_link_someone_else_owns_on_the_way_is_refused(self):
        self.shared.chmod(0o755)
        link = self.shared.parent / "link"
        link.symlink_to(self.shared)
        self.addCleanup(link.unlink, missing_ok=True)
        through = link / "rev.pat"
        self.assertEqual(credentials.token_file_problem(str(through)), "")     # this user's link
        real, mine = os.lstat, os.getuid()

        def strangers(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            theirs = os.stat_result((*info[:4], mine + 7, *info[5:]))
            return theirs if pathlib.Path(path) == link else info
        with mock.patch.object(os, "lstat", side_effect=strangers):
            said = credentials.token_file_problem(str(through))
            fix = credentials.token_file_fix(through, "x")
        self.assertIn(f"{through} {SWAP}: {link} is a link owned by uid {mine + 7}", said)
        self.assertIn(f"make every directory and link on the way to {through} yours or root's",
                      fix)

    def test_the_fix_is_for_what_is_wrong(self):
        self.assertEqual(credentials.token_file_fix(self.exposed, "x"),
                         f"chmod go-w {self.shared}: whoever can write a directory on the way "
                         "to a credential can swap it for their own")
        self.exposed.chmod(0o644)                         # the file too: the file's fix first
        self.assertEqual(credentials.token_file_fix(self.exposed, "a private credential"),
                         f"chmod 600 {self.exposed} (and own it): a private credential")
        self.assertEqual(credentials.token_file_fix(self.pats["rev"], "why"),
                         f"chmod 600 {self.pats['rev']} (and own it): why")


class TheCommand(Base):
    def test_the_command_it_names_runs_as_written_on_a_path_with_spaces_and_more(self):
        """#3029 review F2: it is there to be copied, so it is a shell argument, quoted."""
        odd = self.shared.parent / "my tokens; touch owned"
        self.addCleanup(shutil.rmtree, odd, True)
        odd.mkdir()
        odd.chmod(0o775)
        pat = odd / "rev.pat"
        pat.write_text("x")
        pat.chmod(0o600)
        said, fix = credentials.token_file_problem(str(pat)), credentials.token_file_fix(pat, "x")
        command = fix.split(": whoever", 1)[0]
        self.assertTrue(command.startswith("chmod go-w '"), command)
        self.assertIn(f"If it is yours alone: {command}", said)
        ran = subprocess.run(command, shell=True, cwd=self.shared, capture_output=True, text=True)
        self.assertEqual((ran.returncode, ran.stderr), (0, ""))
        self.assertEqual(odd.stat().st_mode & 0o777, 0o755)
        self.assertEqual(list(self.shared.glob("owned")), [])       # nothing else was run
        self.assertEqual(credentials.token_file_problem(str(pat)), "")
        pat.chmod(0o644)                                 # and the file's own command
        command = credentials.token_file_fix(pat, "x").split(" (and own it)", 1)[0]
        self.assertEqual(subprocess.run(command, shell=True, cwd=self.shared).returncode, 0)
        self.assertEqual(pat.stat().st_mode & 0o777, 0o600)


class AtTheCommands(Base):
    def test_init_refuses_it_by_name_and_writes_nothing(self):
        argv = [part.replace(str(self.pats["rev"]), str(self.exposed)) for part in self.argv()]
        rc, out = self.run_cli(argv)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"--token {tfs.REV}", out)
        self.assertIn(self.why, out)
        self.assertFalse(self.loop_file().exists())
        self.shared.chmod(0o755)                          # the command it named
        rc, out = self.run_cli(argv)
        self.assertEqual(rc, 0, out)

    def test_set_refuses_a_new_token_file_there_and_writes_nothing(self):
        self.install()
        before = self.loop_file().read_text()
        rc, out = self.run_cli(["set", "--loop", "widgets", "--token",
                                f"hook-admin={self.exposed}"])      # an extra login's file
        self.assertEqual(rc, 2, out)
        self.assertIn(self.why, out)
        self.assertEqual(self.loop_file().read_text(), before)

    def opened_since(self) -> dict:
        """A loop installed with its reviewer's PAT in ``shared``, opened to its group since;
        and the settings form as it names that same file."""
        self.shared.chmod(0o755)
        argv = [part.replace(str(self.pats["rev"]), str(self.exposed)) for part in self.argv()]
        rc, out = self.run_cli(argv)
        self.assertEqual(rc, 0, out)
        self.shared.chmod(0o775)
        return {"reviewer_login": tfs.REV, "reviewer_token_file": str(self.exposed)}

    def test_apply_of_something_else_is_not_refused_for_a_credential_it_does_not_move(self):
        """#3029 review F1: the form names every credential on every push."""
        form = self.opened_since()
        rc, out = self.run_cli(["apply", "--loop", "widgets"],
                               settings={**form, "reviewer_max_steps": "42"})
        self.assertEqual(rc, 0, out)
        self.assertNotIn(SWAP, out)
        loop = config.load_id("widgets")
        self.assertEqual((config.max_steps(loop, "reviewer"), loop["tokens"][tfs.REV]),
                         (42, str(self.exposed)))
        self.exposed.chmod(0o644)                        # the file itself is still checked
        rc, out = self.run_cli(["apply", "--loop", "widgets"],
                               settings={**form, "reviewer_max_steps": "43"})
        self.assertEqual(rc, 2, out)
        self.assertIn("group/other can read it", out)

    def test_apply_that_moves_a_credential_there_is_refused(self):
        self.install()                                   # its PAT is somewhere safe
        before = self.loop_file().read_text()
        rc, out = self.run_cli(["apply", "--loop", "widgets"], settings={
            "reviewer_login": tfs.REV, "reviewer_token_file": str(self.exposed)})
        self.assertEqual(rc, 2, out)
        self.assertIn(f"reviewer_token_file: {self.why}", out)
        self.assertEqual(self.loop_file().read_text(), before)

    def test_an_app_key_the_loop_already_has_is_checked_as_a_file_only(self):
        """The same thing for `set` and `apply`, which look at every App key the loop has."""
        loop = {"id": "x", "apps": {"vex-app[bot]": {"app_id": 5, "key_file": str(self.exposed)}}}
        credentials.verify_credentials(loop)
        self.exposed.chmod(0o644)
        with self.assertRaisesRegex(config.ConfigError, "group/other can read it"):
            credentials.verify_credentials(loop)

    def test_a_path_another_login_already_has_is_still_new_to_the_one_moved_there(self):
        """#3029 review F4: unchanged is per identity, not "some login names this file"."""
        self.shared.chmod(0o755)
        rc, out = self.run_cli([*self.argv(), "--token", f"extra={self.exposed}"])
        self.assertEqual(rc, 0, out)
        self.shared.chmod(0o775)
        before = self.loop_file().read_text()
        form = {"reviewer_login": tfs.REV, "reviewer_token_file": str(self.exposed)}
        rc, out = self.run_cli(["apply", "--loop", "widgets"], settings=form)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"reviewer_token_file: {self.why}", out)
        self.assertEqual(self.loop_file().read_text(), before)
        self.assertEqual(config.load_id("widgets")["tokens"][tfs.REV], str(self.pats["rev"]))

    def test_unchanged_means_the_same_login_kind_and_file(self):
        had = {"tokens": {"Vex": "/k/vex.pat", "extra": "/k/shared.pat"},
               "apps": {"bot[bot]": {"app_id": 1, "key_file": "/k/bot.pem"}}}
        same = credentials._assigned(had["tokens"], had["apps"])
        self.assertEqual(same, {("pat", "vex"): "/k/vex.pat", ("pat", "extra"): "/k/shared.pat",
                                ("app", "bot[bot]"): "/k/bot.pem"})
        now = credentials._assigned({"vex": "/k/shared.pat", "extra": "/k/shared.pat",
                                     "bot[bot]": "/k/bot.pem"}, {})
        self.assertEqual({path for who, path in now.items() if same.get(who) != path},
                         {"/k/shared.pat", "/k/bot.pem"})     # a login moved; a key now a PAT
        with self.assertRaisesRegex(config.ConfigError, "can be swapped"):   # and no loop:
            credentials.verify_token_settings({"reviewer_token_file": str(self.exposed)})

    def test_a_new_install_from_the_form_is_checked_in_full(self):
        argv = [part for part in self.argv() if str(self.pats["rev"]) not in part]
        argv = [part for i, part in enumerate(argv)
                if not (part == "--token" and str(self.pats["rev"]) in self.argv()[i + 1])]
        rc, out = self.run_cli(argv, settings={"reviewer_token_file": str(self.exposed)})
        self.assertEqual(rc, 2, out)
        self.assertIn(self.why, out)
        self.assertFalse(self.loop_file().exists())

    def test_an_app_key_is_a_credential_too(self):
        argv = self.argv("--app", f"vex-app[bot]=5:{self.exposed}")
        rc, out = self.run_cli(argv)
        self.assertEqual(rc, 2, out)
        self.assertIn(self.why, out)
        self.assertFalse(self.loop_file().exists())

    def test_doctor_reports_an_installed_loop_and_names_the_command(self):
        """A loop installed before this, or whose directory was opened since: it keeps
        running (the check is not on the read), and `doctor` says what to close."""
        self.shared.chmod(0o755)
        argv = [part.replace(str(self.pats["rev"]), str(self.exposed)) for part in self.argv()]
        rc, out = self.run_cli(argv)
        self.assertEqual(rc, 0, out)
        loop = config.load_id("widgets")
        self.assertEqual(identity_checks.check_credential(loop, "reviewer").status, doctor.VERIFIED)
        self.shared.chmod(0o775)
        self.assertEqual(config.load_id("widgets")["tokens"][tfs.REV], str(self.exposed))  # loads
        check = identity_checks.check_credential(loop, "reviewer")
        self.assertEqual(check.status, doctor.MISMATCH)
        self.assertIn(self.why, check.detail)
        self.assertEqual(check.fix, f"chmod go-w {self.shared}: whoever can write a directory on "
                         "the way to a credential can swap it for their own")
        token = identity_checks.check_token(tfs.REV, str(self.exposed))
        self.assertEqual((token.status, token.fix), (doctor.MISMATCH, check.fix))


if __name__ == "__main__":
    unittest.main()
