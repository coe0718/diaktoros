"""#2734: the PR record never cuts a reviewer verdict partway through a finding. A whole verdict
(findings and the fixer's 8 KiB of answers) fits; one past the cap ends where a finding ends and
names the findings it leaves out, in the fixer's and the adjudicator's prompts alike."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import re
import unittest
from unittest import mock

from diaktoros import ci, filing_match, gh, issue_facts
from diaktoros.run_supervisor import pr_facts, turn_prompts, verdict_clip

REPO, HEAD = "acme/widgets", "a" * 40
LOOP = {"id": "w", "repo": REPO, "base": "main", "cap": 3, "read_token": "read",
        "fixers": ["fix"], "reviewers": ["review"], "reviewer_seat": "review",
        "seats": {"reviewer": {"login": "review", "agent": "Rex"},
                  "fixer": {"login": "fix", "agent": "Dee"}}}


def verdict(findings: int, size: int, tail: str = "\n\nCHANGES_REQUESTED") -> str:
    """A verdict shaped like the reviewer's on #2724: one paragraph per finding, ``size`` bytes."""
    return "Requirements unmet.\n\n" + "\n\n".join(
        f"F{n} [correctness]: diaktoros/x.py:{n}: P1, blocks. " + "w" * (size - 60) + f" END{n}"
        for n in range(1, findings + 1)) + tail


def review(body: str) -> dict:
    return {"id": 9, "user": {"login": "review"}, "state": "CHANGES_REQUESTED",
            "commit_id": HEAD, "submitted_at": "2026-11-25T00:00:00Z", "body": body}


def prompt(seat: str, body: str) -> str:
    row = {"seat": seat, "repo": REPO, "pr": 7, "head": HEAD}
    change = pr_facts.PRChange("## The change under review", "",
                               description=pr_facts.description_section("the PR body"))
    marker = {"pr": 7, "head": HEAD, "rounds": 3, "status": "awaiting-adjudication"}
    with mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
            mock.patch.object(ci, "read", return_value=ci.CIState()), \
            mock.patch.object(issue_facts, "section", return_value=""), \
            mock.patch.object(filing_match, "already_filed_section", return_value=""), \
            mock.patch.object(turn_prompts, "reproduction_section", return_value=""), \
            mock.patch("diaktoros.ci_tests.read", return_value=None), \
            mock.patch("diaktoros.ci_tests.section", return_value=""), \
            mock.patch("diaktoros.ci_fix.fix_history", return_value=""), \
            mock.patch("diaktoros.ci_fix.still_red", return_value=""):
        return str(turn_prompts.isolated_prompt(LOOP, row, [review(body)], marker, change))


class Clip(unittest.TestCase):
    def test_a_whole_verdict_like_2724s_is_kept_whole(self):
        # #2724's verdicts ran 6.5-6.9 KB and were cut inside F6: F7 and F8 never arrived.
        body = verdict(8, 850)
        self.assertGreater(len(body.encode()), 6500)
        self.assertEqual(verdict_clip.clip(body, pr_facts.RECORD_ITEM_BYTES), body)

    def test_a_verdict_past_the_cap_ends_with_a_finding_and_names_the_rest(self):
        body = verdict(12, 1200)
        out = verdict_clip.clip(body, 8000)
        self.assertLessEqual(len(out.encode()), 8000)
        kept = [int(n) for n in re.findall(r"^F(\d+) \[", out, re.M)]
        self.assertEqual(kept, list(range(1, len(kept) + 1)))
        for n in kept:
            self.assertIn(f"END{n}", out)            # every finding shown is shown whole
        left = ", ".join(f"F{n}" for n in range(len(kept) + 1, 12)) + " and F12"
        self.assertIn(f"[…truncated by the host: {left} and the rest of this text are left out]",
                      out)

    def test_findings_that_fit_are_kept_when_only_the_text_after_them_does_not(self):
        body = verdict(3, 500, tail="\n\nRequirements\n\n" + "r" * 5000)
        out = verdict_clip.clip(body, 2500)
        self.assertIn("END3", out)
        self.assertTrue(out.endswith("[…truncated by the host: the rest of this text is left out]"))

    def test_a_first_finding_past_the_cap_is_cut_by_bytes_and_named(self):
        out = verdict_clip.clip(verdict(3, 3000), 2000)
        self.assertLessEqual(len(out.encode()), 2000)
        self.assertIn("F1 (cut short), F2 and F3 and the rest of this text are left out", out)

    def test_text_with_no_findings_is_cut_as_before(self):
        self.assertEqual(verdict_clip.clip("x" * 50, 10), "x" * 10 + " […truncated]")
        self.assertEqual(verdict_clip.clip(None, 10), "")


class ReachesTheSeats(unittest.TestCase):
    def test_the_last_finding_of_a_whole_verdict_reaches_the_fixer_and_the_adjudicator(self):
        body = verdict(8, 850)
        for seat in ("fixer", "adjudicator"):
            with self.subTest(seat):
                text = prompt(seat, body)
                self.assertIn("F8 [correctness]", text)
                self.assertIn("END8", text)
                self.assertNotIn("truncated", text)

    def test_a_verdict_past_the_cap_names_what_it_leaves_out_to_both_seats(self):
        body = verdict(20, 1000)
        for seat in ("fixer", "adjudicator"):
            with self.subTest(seat):
                text = prompt(seat, body)
                self.assertRegex(text, r"\[…truncated by the host: F\d+, .* and F20 and the rest")
                last = int(re.findall(r"^F(\d+) \[", text, re.M)[-1])
                self.assertIn(f"END{last}", text)


if __name__ == "__main__":
    unittest.main()
