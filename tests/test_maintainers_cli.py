"""#1222 ``maintainers``: the init / setup / set / apply paths write the top-level list."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros.cli import setup_command as cli_setup  # noqa: E402
import run_tests as t  # noqa: E402
import test_human_paths as thp  # noqa: E402


class Cli(unittest.TestCase):
    setUpClass = classmethod(thp.Cli.setUpClass.__func__)
    tearDownClass = classmethod(thp.Cli.tearDownClass.__func__)
    setUp = thp.Cli.setUp
    cli = thp.Cli.cli
    init = thp.Cli.init

    def written(self) -> list:
        return thp.json.loads(thp.LOOP_FILE.read_text()).get("maintainers", [])

    def test_init_from_the_form_and_the_flag_wins(self):
        for extra, settings, want in (
                ((), None, []),
                ((), {"maintainers": "Owner, Second"}, ["owner", "second"]),
                (("--maintainer", "Other"), {"maintainers": "owner"}, ["other"])):
            with self.subTest(extra=extra, settings=settings):
                thp.LOOP_FILE.unlink(missing_ok=True)
                rc, out = self.init(*extra, settings=settings)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.written(), want)

    def test_set_replaces_clears_and_refuses_and_apply_moves_it(self):
        self.assertEqual(self.init()[0], 0)
        rc, out = self.cli("set", "--loop", thp.LOOP_ID, "--maintainer", "Owner")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.written(), ["owner"])
        rc, out = self.cli("set", "--loop", thp.LOOP_ID, "--maintainer", "x", "--maintainer", "X")
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.written(), ["owner"])
        rc, out = self.cli("set", "--loop", thp.LOOP_ID, "--no-maintainers")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.written(), [])
        rc, out = self.cli("apply", "--loop", thp.LOOP_ID, settings={"maintainers": "boss"})
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.written(), ["boss"])
        rc, out = self.cli("show", "--loop", thp.LOOP_ID)
        self.assertIn("boss", out)

    def test_setup_hands_init_each_maintainer(self):
        args = t.parser_for({"maintainers": "a, b"}).parse_args(["setup", "--repo", t.REPO])
        argv, _ = cli_setup._setup_init_argv(args, t.REPO, thp.LOOP_ID, interactive=False)
        self.assertEqual([a for a in argv if a.startswith("--maintainer")],
                         ["--maintainer=a, b"])       # init splits and checks it (#2941, F8)


if __name__ == "__main__":
    unittest.main()
