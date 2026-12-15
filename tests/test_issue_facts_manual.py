"""#3065: an item under a closing issue's ``Manual checks`` heading is the maintainer's, done by
hand before merging. The reviewer answers it ``manual``, the whole answer after the item's colon;
the broker accepts that only for an item those sections list, for no more items than they hold,
and never when the closing issue has none."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_broker_ipc as tbi  # noqa: E402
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
LAYOUT = "- Desktop and mobile layouts with JavaScript off: manual\n"
KEYS = "1. **A keyboard pass in a browser**: `manual`.\n"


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

    def test_the_manual_checks_section_is_read_by_its_top_level_items(self):
        self.assertEqual(issue_facts.manual_items(ISSUE), [
            "desktop and mobile layouts with javascript off", "a keyboard pass in a browser"])
        self.assertEqual(len(issue_facts.manual_items("**Manual checks:**\n1. a\n2. b\n3. c")), 3)
        self.assertEqual(len(issue_facts.manual_items("## Manual checks ##\n- a\n- [ ]")), 1)
        for body in ("## Done when\n- a\n- b", None,
                     # Review on #3066 (F4): a heading that only starts with the words is no section.
                     "## Manual checks not required\n- run unit tests",
                     "**Manual checks are for later**\n- run unit tests"):
            with self.subTest(body):
                self.assertEqual(issue_facts.manual_items(body), [])

    def test_a_heading_with_a_note_is_still_the_section(self):
        # #3076: the prompt says any item under the heading may be answered manual, so a note
        # in parentheses or after a dash keeps it the section, also one that only describes the
        # checks with "no" or "not" in it (review on #3117, F1). No subtests: the change proof
        # reads this test's own result.
        headings = ["## Manual checks (maintainer)", "## Manual checks — a person",
                    "### Manual checks - by hand", "**Manual checks (by hand):**",
                    "**Manual checks — keyboard and phone**",
                    "## Manual checks (no browser automation)", "## Manual checks (not automated)",
                    "## Manual checks — no JS", "## Manual checks (mobile (iOS))",
                    "## Manual checks — iOS #1", "## Manual checks (none of the checks are automated)",
                    "## Manual checks (no checks are automated)", "## Manual checks (no tests are scripted)"]
        self.assertEqual([issue_facts.manual_items(h + "\n- Check layout\n") for h in headings],
                         [["check layout"]] * len(headings))
        answers = []
        for heading in headings:
            self.fake.body = heading + "\n- Check layout\n"
            answers.append(self.check("APPROVE", "- Check layout: manual\n"))
        self.assertEqual(answers, [""] * len(headings))

    def test_a_note_that_says_there_are_none_is_no_section(self):
        headings = ["## Manual checks (none)", "## Manual checks (None needed.)",
                    "## Manual checks — not needed", "## Manual checks - n/a",
                    "**Manual checks (n/a):**", "**Manual checks — none**",
                    "## Manual checks (no checks)", "## Manual checks and notes",
                    "## Manual checks not required", "## Manual checks (no manual testing required)",
                    "## Manual checks — none required!", "## Manual checks (N/A)",
                    "## Manual checks (zero checks)", "## Manual checks — 0 manual checks",
                    "## Manual checks (no browser checks)",
                    "## Manual checks (no manual security regression checks)",
                    "**Manual checks (by hand)", "**Manual checks", "#Manual checks (by hand)",
                    "#Manual checks", "## Manual checks (none of the checks are required)",
                    "## Manual checks (none of them needed)", "## Manual checks (no checks are needed)",
                    "## Manual checks (0 checks are required)", "## Manual checks (zero tests are needed)",
                    "## Manual checks (0 checks will run)", "## Manual checks (no checks will run)",
                    "## Manual checks (zero tests can run)",
                    "## Manual checks (no checks)"]
        self.assertEqual([issue_facts.manual_items(h + "\n- run unit tests") for h in headings],
                         [[]] * len(headings))
        # Through the real check too (review on #3117, F3): no manual answer passes under them.
        refused = []
        for heading in headings:
            self.fake.body = heading + "\n- run security tests\n"
            refused.append(bool(self.check("APPROVE", "- run security tests: manual\n")))
        self.assertEqual(refused, [True] * len(headings))

    def test_the_note_decides_the_heading_both_ways(self):
        # Review on #3117, F5: the base reads no note at all, so a negative-only test passes there.
        # One list, both ways, through the real check: a describing note keeps the section, a note
        # that says there are none does not (without the negative filter the last three pass).
        cases = {"## Manual checks (mobile (iOS))": "", "## Manual checks — no JS": "",
                 "## Manual checks (zero checks)": "refused", "## Manual checks — none required!": "refused",
                 "## Manual checks (no manual testing required)": "refused"}
        answers = {}
        for heading in cases:
            self.fake.body = heading + "\n- run security tests\n"
            answers[heading] = "refused" if self.check("APPROVE", "- run security tests: manual\n") else ""
        self.assertEqual(answers, cases)

    def test_the_refusal_says_the_headings_form(self):
        # #3076: "has none" read wrong beside a visible heading with another wording.
        self.fake.body = "## Manual checks and notes\n- Check layout\n"
        why = self.check("APPROVE", "- Check layout: manual\n")
        self.assertIn(issue_facts.MANUAL_FORM, why)
        self.assertNotIn("has none", why)

    def test_a_manual_check_answered_manual_may_approve(self):
        self.assertEqual(self.check("APPROVE", MET, LAYOUT, KEYS), "")
        self.assertEqual(self.check("APPROVE", MET, LAYOUT), "")
        self.assertEqual(self.check("APPROVE", MET, "- [x] A keyboard-pass in a browser!: manual\n"), "")
        # A bold line answered manual is an item, not a heading that ends the section.
        self.assertEqual(self.check("APPROVE", "**A keyboard pass in a browser: manual**\n", MET), "")
        self.assertEqual(self.check("REQUEST_CHANGES", "- poster: not met\n", LAYOUT), "")

    def test_more_manual_answers_than_manual_checks_are_refused(self):
        why = self.check("APPROVE", LAYOUT, LAYOUT, KEYS)
        self.assertIn("3 requirements are marked `manual`", why)
        self.assertIn("hold 2", why)
        self.assertTrue(self.check("REQUEST_CHANGES", LAYOUT, LAYOUT, KEYS))

    def test_an_acceptance_check_answered_manual_is_refused(self):
        # Review on #3066 (F2): the quota alone let an acceptance check take a manual item's slot.
        self.fake.body = "## Acceptance checks\n- Security tests pass\n\n## Manual checks\n- Check layout\n"
        why = self.check("APPROVE", "- Security tests pass: manual\n", "- Check layout: met (a.py:3)\n")
        self.assertIn('"security tests pass" is marked `manual` but is not an item', why)
        self.assertEqual(self.check("APPROVE", "- Security tests pass: met (a.py:3)\n",
                                    "- Check layout: manual\n"), "")

    def test_an_answer_sharing_words_with_a_manual_check_is_refused(self):
        # Review on #3066 (round 2, F2): one text containing the other let an acceptance check
        # through; only the item's own words, each item once, take a manual item's place.
        self.fake.body = ("## Acceptance checks\n- Security tests pass\n\n"
                          "## Manual checks\n- Check layout\n- Check security layout\n")
        for lines in (("- Security tests pass check layout: manual\n", "- Check layout: manual\n"),
                      ("- Security: manual\n", "- Check layout: manual\n"),
                      ("- Layout: manual\n",),
                      ("- Check layout: manual\n", "- Check layout: manual\n")):
            with self.subTest(lines):
                why = self.check("APPROVE", "- Security tests pass: met (a.py:1)\n", *lines)
                self.assertIn("is not an item under the closing issue's `Manual checks`", why)
        self.assertEqual(self.check("APPROVE", "- Security tests pass: met (a.py:1)\n",
                                    "- Check layout: manual\n", "- `Check security layout.`: manual\n"), "")

    def test_status_words_in_an_items_own_text_are_not_its_answer(self):
        # Review on #3066 (round 2, F7): ``met`` in the item's text hid a ``manual`` answer, which
        # then passed with no Manual checks section, and refused a real manual item as not met.
        self.fake.body = "## Done when\n- Check criteria are met on mobile\n"
        why = self.check("APPROVE", "- Check criteria are met on mobile: manual\n")
        self.assertIn("only for an item under a closing issue's `Manual checks` heading", why)
        self.fake.body = ("## Done when\n- Pages load\n\n## Manual checks\n"
                          "- Verify a missing image is not met with an error page\n"
                          "- Check the met deferred to #9 wording\n")
        self.assertEqual(self.check(
            "APPROVE", "- Pages load: met (a.py:1)\n",
            "- Verify a missing image is not met with an error page: manual\n",
            "- Check the met deferred to #9 wording: manual\n"), "")
        self.assertIn("cannot have a `not met`", self.check(
            "APPROVE", "- Pages load: met (a.py:1)\n",
            "- Verify a missing image is not met with an error page: not met: manual\n"))

    def test_a_manual_items_own_text_may_end_in_a_status(self):
        # Review on #3066 (round 3, F8): an item that is itself ``Verify status: not met`` is
        # answered ``manual`` by copying it; only a label that is no item keeps its ``not met``.
        self.fake.body = "## Done when\n- Pages load\n\n## Manual checks\n- Verify status: not met\n"
        self.assertEqual(issue_facts.manual_items(self.fake.body), ["verify status not met"])
        self.assertEqual(self.check("APPROVE", "- Pages load: met (a.py:1)\n",
                                    "- Verify status: not met: manual\n"), "")
        self.assertIn("cannot have a `not met`", self.check(
            "APPROVE", "- Pages load: not met: manual\n", "- Verify status: not met: manual\n"))

    def test_a_wrapped_manual_item_is_read_whole(self):
        # Review on #3066 (round 3, F9): an item wrapped onto the next line is one item, its text
        # all of it; a nested item, a blank line or the next item ends it.
        body = ("## Manual checks\n- Verify desktop and\n  mobile layout\n  - nested detail\n"
                "- Keyboard\npass in a browser\n\n  later paragraph\n- [ ] Last\n    one\n")
        self.assertEqual(issue_facts.manual_items(body), [
            "verify desktop and mobile layout", "keyboard pass in a browser", "last one"])
        self.fake.body = "## Manual checks\n- Verify desktop and\n  mobile layout\n"
        self.assertEqual(self.check("APPROVE", "- Verify desktop and mobile layout: manual\n"), "")
        self.assertIn("is not an item", self.check("APPROVE", "- Verify desktop and: manual\n"))

    def test_manual_in_prose_is_no_answer_and_hides_no_status(self):
        # Review on #3066 (F1, F3): only the whole answer counts, so prose keeps its real status.
        self.fake.body = "## Acceptance checks\n- Security tests pass\n\n## Manual checks\n- Check layout\n"
        for line in ("- Security tests pass: not met; evidence is for the maintainer\n",
                     "- Security tests pass: not met, a manual check\n",
                     "- Security tests pass: not met: manual\n",
                     "- Check layout: not met — manual\n"):
            with self.subTest(line):
                self.assertIn("cannot have a `not met`", self.check("APPROVE", line))
        self.assertIn("has no status", self.check(
            "APPROVE", "- Check layout: met (a.py:3)\n", "- Security tests pass: for the maintainer\n"))

    def test_the_answer_is_refused_when_no_closing_issue_has_manual_checks(self):
        self.fake.body = "## Done when\n- the layout works in a browser\n"
        why = self.check("APPROVE", "- the layout works in a browser: manual\n")
        self.assertIn("only for an item under a closing issue's `Manual checks` heading", why)
        self.assertEqual(self.check("APPROVE", "- the layout works in a browser: met (a.py:3)\n"),
                         "")

    def test_an_unreadable_closing_issue_refuses_the_answer(self):
        self.fake.api = lambda loop, path, **kw: (
            {"number": 7, "body": "Fixes #5"} if path.endswith("/pulls/7") else None)
        self.assertIn("could not read issue #5", self.check("APPROVE", MET, LAYOUT))


class ThroughTheBroker(tbi.BrokerIPCBase):
    """Review on #3066 (F5): the broker's review write runs the check."""

    def test_the_broker_refuses_a_manual_answer_the_closing_issue_does_not_list(self):
        outer = gh.api
        def api(loop, path, method="GET", body=None, login=None):
            if path.endswith("/issues/5"):
                return {"number": 5, "body": ISSUE}
            return outer(loop, path, method=method, body=body, login=login)
        server = self.start()
        review = {"operation": "review", "verdict": "APPROVE"}
        with mock.patch.object(issue_facts, "closing_numbers", return_value=[5]), \
                mock.patch.object(gh, "api", side_effect=api):
            refused = self.send(server, {**review, "body": "## Requirements\n"
                                         "- Byte-identical poster: manual\n\nNot verified: nothing\n"})
            self.assertFalse(refused["ok"])
            self.assertIn("is not an item", refused["error"])
            self.assertNotIn("POST", [c[1] for c in self.calls])
            good = self.send(server, {**review, "body": "## Requirements\n" + MET + LAYOUT + KEYS
                                      + "\nNot verified: the two manual checks\n"})
            self.assertTrue(good["ok"], good)


class Prompts(unittest.TestCase):
    def test_each_seat_is_told_manual_checks_are_the_maintainers(self):
        for name in ("ISOLATED_REVIEWER", "ISOLATED_FIXER", "ISOLATED_ISSUE_FIX"):
            with self.subTest(name):
                text = " ".join(getattr(prompts, name).split())
                self.assertIn("`Manual checks` heading", text)
                self.assertIn("`manual`", text)
        # #3076: the reviewer is told the heading's exact form, as the broker reads it.
        text = " ".join(prompts.ISOLATED_REVIEWER.split())
        self.assertIn(issue_facts.MANUAL_FORM, text)


if __name__ == "__main__":
    unittest.main()
