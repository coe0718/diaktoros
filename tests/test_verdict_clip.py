"""#2734: the PR record never cuts a reviewer verdict partway through a finding. A whole verdict
(findings and the fixer's 8 KiB of answers) fits; one past the cap ends where a finding ends and
names the findings it leaves out, in the fixer's and the adjudicator's prompts alike."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import re
import unittest
from unittest import mock

from diaktoros import ci, filing_match, findings, gh, issue_facts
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
        self.assertTrue(out.endswith(
            "[…truncated by the host: F3 may go on past here; the rest of this text is left out]"))

    def test_a_first_finding_past_the_cap_is_cut_by_bytes_and_named(self):
        out = verdict_clip.clip(verdict(3, 3000), 2000)
        self.assertLessEqual(len(out.encode()), 2000)
        self.assertIn("F1 is cut short here; F2 and F3 and the rest of this text are left out", out)

    def test_text_with_no_findings_is_cut_as_before(self):
        self.assertEqual(verdict_clip.clip("x" * 50, 10), "x" * 10 + " […truncated]")
        self.assertEqual(verdict_clip.clip(None, 10), "")


    def test_a_finding_that_goes_on_past_a_blank_line_is_kept_or_named(self):
        # Review on #2890, F1: a finding's evidence often follows a blank line.
        f1 = "F1 [correctness]: x.py:1: P1, blocks. " + "a" * 400 + "\n\nEvidence: " + "e" * 400 + " EV1"
        body = "Requirements unmet.\n\n" + f1 + "\n\nRequirements\n- " + "r" * 4000
        out = verdict_clip.clip(body, 1500)
        self.assertIn("EV1", out)
        self.assertIn("F1 may go on past here", out)
        out = verdict_clip.clip(body, 700)          # the evidence no longer fits: F1 is named
        self.assertNotIn("EV1", out)
        self.assertIn("[…truncated by the host: F1 may go on past here;", out)
        two = f1 + "\n\n" + f1.replace("F1", "F2").replace("EV1", "EV2")
        out = verdict_clip.clip(two, len(f1) + 200)  # a whole earlier finding, evidence and all
        self.assertIn("EV1", out)
        self.assertTrue(out.endswith("F2 and the rest of this text are left out]"))

    def test_finding_lines_are_the_ones_the_broker_parses(self):
        # Review on #2890, F2: the broker accepts `-F2`; the clip must not cut inside it.
        forms = ["F1 [test]: a", "- F2: fixed", "* F3 [docs]: b", "**F4** c", "-F5 [test]: d",
                 "  *F6: open", "**F7**: e"]
        text = "\n\n".join(forms)
        self.assertEqual([fid for _, fid in verdict_clip._starts(text)],
                         [fid for fid, _, _ in findings.parse(text)])
        body = "F1 [c]: x " + "a" * 300 + "\n\n-F2 [c]: y " + "b" * 3000 + " END2\n\n- F3 [c]: z"
        out = verdict_clip.clip(body, 1000)
        self.assertNotIn("bbbb", out)
        self.assertIn("F2 and F3 and the rest of this text are left out", out)

    def test_the_note_stays_bounded_however_long_the_ids(self):
        # Review on #2890, F3: the parser takes ids of any length; a note must not outgrow the cap.
        long1, long2 = "F" + "1" * 25000, "F" + "2" * 25000
        body = f"{long1} [c]: a\n\n{long2} [c]: b\n\n" + "\n\n".join(
            f"F{n} [c]: c" for n in range(3, 400))
        for limit in (2000, pr_facts.RECORD_ITEM_BYTES):
            out = verdict_clip.clip(body, limit)
            self.assertLessEqual(len(out.encode()), limit)
            self.assertRegex(out, r"\d+ more findings and the rest of this text are left out\]$")
        seen = []
        record = pr_facts.pr_record(LOOP, {"repo": REPO, "pr": 7}, [review(body)], [], seen)
        self.assertIn(long1[:20], record)
        self.assertLessEqual(len(record.encode()), pr_facts.RECORD_BYTES)
        self.assertEqual(seen, [9])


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

    def test_evidence_after_a_blank_line_reaches_both_seats(self):
        body = "\n\n".join(f"F{n} [correctness]: x.py:{n}: P1. " + "w" * 300 + "\n\nEvidence: "
                             + "e" * 300 + f" EV{n}" for n in range(1, 30))
        for seat in ("fixer", "adjudicator"):
            with self.subTest(seat):
                text = prompt(seat, body)
                last = int(re.findall(r"^F(\d+) \[", text, re.M)[-1])
                for n in range(1, last):                 # every earlier finding, evidence and all
                    self.assertRegex(text, rf"EV{n}\b")
                if f"EV{last}" not in text:              # the last one shown is whole or named
                    self.assertIn(f"F{last} may go on past here;", text)
                self.assertIn(f"F{last + 1}, ", text)

    def test_the_last_findings_evidence_reaches_both_seats_ahead_of_a_long_tail(self):
        body = verdict(6, 600, tail="\n\nF7 [correctness]: x.py:7: P1. " + "w" * 300
                       + "\n\nEvidence: " + "e" * 300 + " EV7\n\nRequirements\n- " + "r" * 14000)
        for seat in ("fixer", "adjudicator"):
            with self.subTest(seat):
                text = prompt(seat, body)
                self.assertIn("EV7", text)
                self.assertIn("[…truncated by the host: F7 may go on past here; the rest of this "
                              "text is left out]", text)


if __name__ == "__main__":
    unittest.main()
