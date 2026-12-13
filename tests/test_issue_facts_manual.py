"""#3065: an item under a closing issue's ``Manual checks`` heading is the maintainer's, done by
hand before merging. The reviewer marks it ``for the maintainer``; the broker accepts that mark
only for as many items as those sections hold, and never when the closing issue has none."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_issue_facts as tif  # noqa: E402
from diaktoros import gh, issue_facts, prompts  # noqa: E402

LOOP = tif.LOOP
ISSUE = """## Acceptance checks

- [ ] Byte-identical poster (`test_poster_bytes`).

## Manual checks

- [ ] Desktop and mobile layouts with JavaScript off.
- [ ] A keyboard pass in a browser.
  - nested detail, not an item of its own

```
## Manual checks
- fenced: not a heading or an item
```

## Notes

- not a manual check
"""
MET = "- Byte-identical poster: met (tests/test_site.py::test_poster_bytes)\n"
LAYOUT = "- Desktop and mobile layouts with JavaScript off: for the maintainer\n"
KEYS = "- A keyboard pass in a browser: for the maintainer (manual)\n"


class Fake(tif.Fake):
    """PR 7 closes #5, whose body is ``ISSUE``; #9 exists."""

    def __init__(self, pr_body="Fixes #5", body=ISSUE):
        super().__init__(pr_body)
        self.body = body

    def api(self, loop, path, **kw):
        found = super().api(loop, path, **kw)
        if path.endswith("/issues/5"):
            return {**found, "body": self.body}
        return found


class ManualChecks(tif.IssueFacts):
    for _name in [n for n in dir(tif.IssueFacts) if n.startswith("test")]:
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.fake = Fake()
        patch = mock.patch.object(gh, "api", side_effect=lambda *a, **k: self.fake.api(*a, **k))
        patch.start()
        self.addCleanup(patch.stop)

    def check(self, verdict, *lines):
        return issue_facts.check(LOOP, 7, verdict, "## Requirements\n" + "".join(lines))

    def test_the_manual_checks_section_is_counted_by_its_top_level_items(self):
        self.assertEqual(issue_facts.manual_checks(ISSUE), 2)
        self.assertEqual(issue_facts.manual_checks("**Manual checks**\n1. one\n2. two\n3. three"), 3)
        self.assertEqual(issue_facts.manual_checks("## Done when\n- a\n- b"), 0)
        self.assertEqual(issue_facts.manual_checks(None), 0)

    def test_a_manual_check_marked_for_the_maintainer_may_approve(self):
        self.assertEqual(self.check("APPROVE", MET, LAYOUT, KEYS), "")
        self.assertEqual(self.check("APPROVE", MET, LAYOUT), "")
        self.assertEqual(self.check("REQUEST_CHANGES", "- poster: not met\n", LAYOUT), "")

    def test_more_marks_than_manual_checks_are_refused(self):
        extra = "- Byte-identical poster: for the maintainer\n"
        why = self.check("APPROVE", extra, LAYOUT, KEYS)
        self.assertIn("3 requirements are marked `for the maintainer`", why)
        self.assertIn("hold 2", why)
        self.assertTrue(self.check("REQUEST_CHANGES", extra, LAYOUT, KEYS))

    def test_the_mark_is_refused_when_no_closing_issue_has_manual_checks(self):
        self.fake.body = "## Done when\n- the layout works in a browser\n"
        why = self.check("APPROVE", "- the layout works in a browser: for the maintainer\n")
        self.assertIn("only for an item under a closing issue's `Manual checks` heading", why)
        self.assertEqual(self.check("APPROVE", "- the layout works in a browser: met (a.py:3)\n"),
                         "")

    def test_an_unreadable_closing_issue_refuses_the_mark(self):
        self.fake.api = lambda loop, path, **kw: (
            {"number": 7, "body": "Fixes #5"} if path.endswith("/pulls/7") else None)
        self.assertIn("could not read issue #5", self.check("APPROVE", MET, LAYOUT))

    def test_the_last_mark_on_a_line_counts(self):
        # #2309's rule holds for the new mark too: "met? no, for the maintainer" is the latter.
        self.fake.body = "## Done when\n- poster\n"
        self.assertIn("only for an item", self.check("APPROVE", "- poster: met? no, for the maintainer\n"))


class Prompts(unittest.TestCase):
    def test_each_seat_is_told_manual_checks_are_the_maintainers(self):
        for name in ("ISOLATED_REVIEWER", "ISOLATED_FIXER", "ISOLATED_ISSUE_FIX"):
            with self.subTest(name):
                text = " ".join(getattr(prompts, name).split())
                self.assertIn("`Manual checks` heading", text)
                self.assertIn("`for the maintainer`", text)


if __name__ == "__main__":
    unittest.main()
