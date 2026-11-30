"""#515: every seat prompt builder that carries PR or issue text calls the shared maintainer
reader (``issue_facts.section``), and every prompt a seat is launched with comes from a listed
builder. The scans are tools/prompt_scan.py (with tools/prompt_bindings.py), imported when a
test runs, so a tree without them fails each test that needs them rather than the whole
module."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import inspect
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from diaktoros.run_supervisor import turn_prompts  # noqa: E402


def _scan():
    import prompt_scan
    return prompt_scan


class EveryBuilderCallsTheReader(unittest.TestCase):
    # Every seat prompt builder that carries PR or issue text: every function in the package
    # that renders an isolated seat prompt (``prompts.render_isolated``, the one renderer every
    # seat turn's prompt goes through). A new one is found by the scan and fails until it is
    # listed here, and it must call the shared reader.
    BUILDERS = {"diaktoros/run_supervisor/turn_prompts.py::isolated_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::conflict_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::ci_fix_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::bounce_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::issue_fix_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::triage_prompt"}

    def test_every_builder_in_the_package_is_listed_and_calls_the_shared_reader(self):
        found = _scan().scan()
        self.assertEqual(set(found), self.BUILDERS)
        self.assertEqual([name for name, ok in found.items() if not ok], [])

    def test_a_builder_that_skips_the_reader_fails_the_scan(self):
        # The negative case: a builder anywhere, with or without the reader.
        skips = ("from .. import prompts\n"
                 "def new_prompt(loop, row):\n"
                 "    return prompts.render_isolated('x', pr=row['pr'])\n")
        self.assertEqual(_scan().builders(skips, "diaktoros/other.py"),
                         {"diaktoros/other.py::new_prompt": False})
        calls = skips.replace("row['pr'])", "row['pr']) + issue_facts.section(loop, 1)")
        self.assertEqual(_scan().builders(calls, "diaktoros/other.py"),
                         {"diaktoros/other.py::new_prompt": True})
        # The triage builder as it stood before #515 review F2 fails it.
        src = inspect.getsource(turn_prompts.triage_prompt).replace(
            "issue_facts.comments_section", "len")
        self.assertFalse(_scan().builders(src, "t")["t::triage_prompt"])

    def builder_names(self) -> set:
        return {name.rsplit("::", 1)[1] for name in self.BUILDERS}

    def sinks(self, trees: dict, extra: set = frozenset()) -> dict:
        return _scan().launch_sinks(trees, self.builder_names() | extra)

    def new(self, src: str) -> dict:
        """The sinks of a module ``diaktoros/new.py`` holding ``src``, scanned alone."""
        return self.sinks({"diaktoros/new.py": ast.parse(src)})

    def test_every_prompt_a_seat_is_launched_with_comes_from_a_listed_builder(self):
        """#515 review F2, round 2: a builder that never calls ``render_isolated`` is still found,
        where its prompt is handed to a seat (a worker ``_Launch`` or ``run_turn``).

        The scan's limits (tools/prompt_scan.py): it sees only those two sinks, so a prompt
        handed to a seat any other way is not checked; it reads source, so a helper reached by
        a lambda, ``partial``, ``getattr`` or as a passed value is no helper (those launches
        fail, closed); it follows a local name four assignments deep, a parameter is never
        sourced (a helper that overwrites one and returns it is no helper), and an unpacked name
        is sourced only by its own element; a helper is a bare name, package-wide, trusted only
        when every function of that name returns a sourced prompt on every path (#2737), so
        recursion with no builder at its root is never trusted; and a
        prompt counts as sourced when any part of it is (``_nudged(row, launch.prompt)``), so
        hand-built text joined onto a builder's prompt is not caught here."""
        sinks = self.sinks(_scan().package_trees())
        self.assertGreaterEqual(len(sinks), 9, sinks)
        self.assertEqual([where for where, ok in sinks.items() if not ok], [])

    def test_a_launch_of_a_hand_built_prompt_fails_the_scan(self):
        # The reviewer's probe: a new builder returning issue text with no reader and no
        # ``render_isolated``, launched by the worker or handed to ``run_turn``.
        src = ("def new_prompt(loop, row):\n"
               "    return 'Issue text: ' + row['issue_body']\n"
               "def _prepare_new_launch(self, turn):\n"
               "    prompt = new_prompt(turn.loop, turn.row)\n"
               "    return _Launch(prompt, None)\n"
               "def selfcheck(loop, row):\n"
               "    trusted_turn.run_turn(loop, None, prompt=new_prompt(loop, row))\n")
        trees = {**_scan().package_trees(), "diaktoros/other.py": ast.parse(src)}
        bad = [where for where, ok in self.sinks(trees).items() if not ok]
        self.assertEqual(sorted(bad), ["diaktoros/other.py::_prepare_new_launch::5",
                                       "diaktoros/other.py::selfcheck::7"])
        # Once listed, its launches pass here, and the listed-builder test holds it to the reader.
        listed = self.sinks({"diaktoros/other.py": ast.parse(src)}, {"new_prompt"})
        self.assertTrue(all(listed.values()))

    BRANCHED = ("def new_prompt(loop, row, ci):\n"
                "    if ci:\n"
                "        return ci_fix_prompt(loop, row, None, [])\n"
                "    return 'Issue: ' + row['issue_body']\n"
                "def launch(self, row):\n"
                "    return _Launch(new_prompt(self.loop, row, False))\n")

    def test_a_helper_that_hand_builds_a_prompt_on_any_path_fails_the_scan(self):
        # #2737: a helper calling a listed builder on one branch was trusted on every branch.
        trees = {**_scan().package_trees(), "diaktoros/new.py": ast.parse(self.BRANCHED)}
        sinks = self.sinks(trees)
        self.assertIs(sinks["diaktoros/new.py::launch::6"], False)
        fix = "    return ci_fix_prompt(loop, row, None, [])\n"
        paths = {   # each a way out of new_prompt that hands back no builder's prompt
            "a local bound on one branch": self.BRANCHED.replace(
                "        return ci_fix_prompt(loop, row, None, [])\n    return 'Issue: ' + ",
                "        p = ci_fix_prompt(loop, row, None, [])\n    else:\n        p = ")
            .replace("['issue_body']\n", "['issue_body']\n    return p\n", 1),
            "text added to a local": fix.replace("    return", "    p =") + "    p += row['b']\n"
            "    return p\n",
            "an implicit None": "    if ci:\n    " + fix,
            "a bare return": "    if ci:\n        return\n" + fix,
            "a handler that falls through": "    try:\n    " + fix + "    except KeyError:\n"
            "        pass\n",
            "no return": "    ci_fix_prompt(loop, row, None, [])\n    raise ValueError(row['b'])\n",
            "a generator": "    yield row['b']\n" + fix,
            "a nested function's return": "    def inner():\n    " + fix + "    return row['b']\n",
            "a helper with no builder at its root": "    return other(loop, row, ci)\n"
            "def other(loop, row, ci):\n    ci_fix_prompt(loop, row, None, [])\n"
            "    return new_prompt(loop, row, ci)\n",
            "a namesake that hand-builds": fix + "def new_prompt(loop, row, ci):\n"
            "    ci_fix_prompt(loop, row, None, [])\n    return row['b']\n",
        }
        launch = "def launch(self, row):\n    return _Launch(new_prompt(self.loop, row, False))\n"
        for name, body in paths.items():
            src = body if name == "a local bound on one branch" else (
                "def new_prompt(loop, row, ci):\n" + body + launch)
            with self.subTest(path=name):
                found = self.new(src)
                self.assertEqual([ok for where, ok in found.items() if "::launch::" in where],
                                 [False], src)
        # Every path out sourced: a raise, a try whose handler raises, a nested function's own
        # return (not the helper's), and a helper of a helper.
        good = ("def new_prompt(loop, row, ci):\n    def fmt(x):\n        return 'Issue: ' + x\n"
                "    if not ci:\n        raise ValueError(fmt('x'))\n"
                "    try:\n        p = ci_fix_prompt(loop, row, None, [])\n"
                "    except KeyError:\n        raise\n    return p\n"
                "def outer(loop, row):\n    return new_prompt(loop, row, True)\n" + launch
                + "def again(self, row):\n    return _Launch(outer(self.loop, row))\n")
        found = self.new(good)
        self.assertEqual(sorted(found.values()), [True, True], found)

    def test_a_helper_that_hands_back_a_parameter_on_any_path_fails_the_scan(self):
        # #2803 review F1: a parameter was no binding, so a helper that overwrote it with a
        # builder's prompt on one branch was trusted, though the other returns what was passed.
        reviewer = ("def new_prompt(loop, row, ci, p):\n"
                    "    if ci:\n"
                    "        p = ci_fix_prompt(loop, row, None, [])\n"
                    "    return p\n"
                    "def launch(self, row):\n"
                    "    return _Launch(new_prompt(self.loop, row, False,\n"
                    "                              'Issue: ' + row['issue_body']))\n")
        trees = {**_scan().package_trees(), "diaktoros/new.py": ast.parse(reviewer)}
        self.assertIs(self.sinks(trees)["diaktoros/new.py::launch::6"], False)
        build = "    ci_fix_prompt(loop, row, None, [])\n"
        kinds = {"positional": ("p", "p"), "keyword-only": ("*, p", "p=x"),
                 "positional-only": ("p, /", "x"), "*args": ("*p", "x"), "**kwargs": ("**p", "p=x")}
        for kind, (param, arg) in kinds.items():
            with self.subTest(param=kind):
                src = (f"def new_prompt(loop, row, {param}):\n" + build + "    return p\n"
                       "def launch(self, row, x):\n"
                       f"    return _Launch(new_prompt(self.loop, row, {arg}))\n")
                found = self.new(src)
                self.assertEqual(list(found.values()), [False], src)
        # A parameter that only feeds a builder leaves the helper trusted.
        feeds = ("def new_prompt(loop, row, extra):\n"
                 "    return ci_fix_prompt(loop, row, extra, [])\n"
                 "def launch(self, row):\n    return _Launch(new_prompt(self.loop, row, None))\n")
        found = self.new(feeds)
        self.assertEqual(list(found.values()), [True])

    def test_an_unpacked_name_is_sourced_only_by_its_own_element(self):
        # #2803 review F4: each name of a tuple target took the whole value, so a builder's call
        # in one element vouched for the hand-built text another name got.
        reviewer = ("def new_prompt(loop, row):\n"
                    "    safe, unsafe = ci_fix_prompt(loop, row, None, []), 'Issue: ' + row['b']\n"
                    "    return unsafe\n"
                    "def launch(self, row):\n    return _Launch(new_prompt(self.loop, row))\n")
        trees = {**_scan().package_trees(), "diaktoros/new.py": ast.parse(reviewer)}
        self.assertIs(self.sinks(trees)["diaktoros/new.py::launch::5"], False)
        build = "ci_fix_prompt(loop, row, None, [])"
        cases = {   # the unpacking, and whether the name returned is sourced
            "[safe, unsafe] = [{b}, row['b']]": False, "(safe, (unsafe,)) = {b}, (row['b'],)": False,
            "safe, unsafe = pair": False, "safe, *unsafe = {b}, row['b'], row['c']": False,
            "unsafe, safe = {b}, {b}": True, "x, (unsafe, y) = row, ({b}, row)": True,
        }
        # A call's return: only the element every return of the callee has sourced there.
        calls = {"safe, unsafe = two(loop, row)": False, "unsafe = two(loop, row)[1]": False,
                 "unsafe = two(loop, row)": False, "unsafe, safe = odd(loop, row)": False,
                 "unsafe, safe = two(loop, row)": True, "unsafe = two(loop, row)[0]": True}
        two = f"def two(loop, row):\n    return {build}, 'Issue: ' + row['b']\n"
        odd = (f"def odd(loop, row):\n    if row:\n        return {build}, 1\n"
               f"    return {build}, 1, 2\n")
        indexed = {"duo = ({b}, row['b'])\n    unsafe = duo[1]": False,      # #2803 review F5
                   "duo = two(loop, row)\n    unsafe = duo[1]": False,
                   "unsafe = pair[0]": False, "unsafe = [{b}, row['b']][row['k']]": False,
                   "duo = ({b}, row['b'])\n    unsafe = duo[0]": True,
                   "duo = two(loop, row)\n    unsafe = duo[0]": True}
        for line, ok in {**cases, **calls, **indexed}.items():
            src = ("def new_prompt(loop, row, pair):\n    " + line.format(b=build) + "\n"
                   "    return unsafe\n" + two + odd +
                   "def launch(self, row):\n    return _Launch(new_prompt(self.loop, row, ()))\n")
            with self.subTest(unpacking=line):
                self.assertEqual(list(self.new(src).values()), [ok], src)

    def test_an_alternative_or_a_changed_container_fails_the_scan(self):
        # #2803 review F6: one arm of an alternative vouched for another; F7: a changed list.
        b, h = "ci_fix_prompt(loop, row, None, [])", "'Issue: ' + row['b']"
        cases = {f"return {b} if ci else {h}": False, f"return {h} or {b}": False, f"return {b} "
                 f"and {h}": False, f"return {b} if ci else {b}": True, f"return {b} or {b}": True,
                 f"return ({h} if ci else 'x') + {b}": True}
        for change in (f"duo[1] = {h}", f"duo.insert(1, {h})", "del duo[0]", f"duo[1] += {h}",
                       f"other = duo\n    other[1] = {h}", "fill(duo)", f"duo[1:] = [{h}]"):
            cases[f"duo = [{b}, {b}]\n    {change}\n    return duo[1]"] = False
        cases[f"duo = [{b}, {b}]\n    first = duo[0]\n    return duo[1]"] = True
        for body, ok in cases.items():
            src = (f"def new_prompt(loop, row, ci):\n    {body}\n"
                   "def launch(self, row):\n    return _Launch(new_prompt(self.loop, row, False))\n")
            with self.subTest(body=body):
                self.assertEqual(list(self.new(src).values()), [ok], src)
        trees = {**_scan().package_trees(), "diaktoros/new.py": ast.parse(src.replace(
            body, f"return {b} if ci else {h}"))}     # the reviewer's case, with the package
        self.assertIs(self.sinks(trees)["diaktoros/new.py::launch::4"], False)

    def test_namesakes_of_other_widths_are_no_element_helper(self):
        # #2805: namesakes of other tuple widths crashed the scan; each must have the element.
        build = "ci_fix_prompt(loop, row, None, [])"
        uses = ("def launch(self, row):\n    p, x = pair(self.loop, row)\n    return _Launch(p)\n"
                "def launch_b(self, row):\n    return _Launch(pair(self.loop, row)[1])\n")
        for second, ok in {f"{build}, 'x', 'y'": [True, False], "'x', 'y', 'z'": [False, False],
                           f"{build}, {build}, 'y'": [True, True]}.items():
            trees = {"diaktoros/a.py": ast.parse(f"def pair(loop, row):\n    return {build}, "
                                                 f"{build}\n" + uses),
                     "diaktoros/b.py": ast.parse(f"def pair(loop, row):\n    return {second}\n")}
            with self.subTest(second=second):
                self.assertEqual(list(self.sinks(trees).values()), ok)


if __name__ == "__main__":
    unittest.main()
