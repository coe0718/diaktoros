"""#3398: a verdict left with only findings the reviewer could not check goes to a ruling, not
back to the author or the fixer. Driven through ``scripts/gate_fixer.main`` and
``findings.check``; GitHub is mocked, state is real."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import time
import unittest
from unittest import mock

import test_escalate as te
import test_fixer_gating as fg  # noqa: E402
from diaktoros import config, explain, findings, gh, prompts  # noqa: E402
from diaktoros.run_supervisor import pr_facts, turn_prompts  # noqa: E402

HEAD = fg.HEAD
CLAIM = ("[unchecked]: src/a.py:3: the real scan passes. Missing: the scanner's own run. "
         "Looked: /work and the CI section")
DEFECT = "[correctness]: src/a.py:9: off by one"


class Gate(te.Base):
    def verdict(self, body, pr=None, recorded=True):
        """One changes-requested verdict through the fixer gate, recorded first as the broker
        does; (stderr, fix enqueue, breach mock, notices)."""
        self.reviews = [te.verdict(6)]
        if recorded:
            self.st.findings_put(7, findings.apply(self.st.findings_get(7), HEAD, body, review=6))
        return self.fixer_gate(te.verdict(6) | {"state": "changes_requested", "body": body},
                               self.reviews, pr=pr, real_breach=True)

    def assert_ruled(self, body, ids, **kw):
        err, enqueue, breach, notify = self.verdict(body, **kw)
        enqueue.assert_not_called()                              # no fixer turn
        breach.assert_called_once()                              # one escalation
        marker = self.st.breach_get(7)
        self.assertEqual((marker["head"], marker["escalated"]["by"]),
                         (HEAD, "unchecked"))
        self.assertIn(f"could not check {ids}, and nothing else", marker["reason"])
        self.assertIn("handed to adjudication instead of a fix", err)
        return marker, notify

    def assert_to_the_fixer(self, body, **kw):
        _, enqueue, breach, _ = self.verdict(body, **kw)
        breach.assert_not_called()
        enqueue.assert_called_once()
        self.assertEqual(self.st.breach_get(7), {})

    def review_only(self, adjudicator=True):
        self.configure(adjudicator=adjudicator)
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "review_only": ["opus"]}))
        self.loop = config.load_id("one")
        self.live = {**fg.LIVE, "user": {"login": "Opus"}}
        return self.live

    def test_only_unchecked_findings_go_to_a_ruling_whether_or_not_recorded_yet(self):
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                self.st.breach.unlink(missing_ok=True)
                self.st.findings_put(7, {})
                self.assert_ruled(f"F1 {CLAIM}\nF2 {CLAIM}\n", "F1, F2", recorded=recorded)

    def test_one_defect_among_them_goes_the_usual_way(self):
        self.assert_to_the_fixer(f"F1 {CLAIM}\nF2 {DEFECT}\n")

    def test_a_later_round_keeps_the_kind_it_recorded(self):
        self.st.findings_put(7, findings.apply({}, "b" * 40, f"F1 {CLAIM}\nF2 {DEFECT}\n", review=5))
        self.assert_ruled("F1: open\nF2: fixed\n", "F1")

    def test_a_state_lines_tag_moves_a_finding_to_or_from_the_kind(self):
        both = f"F1 {CLAIM}\nF2 {DEFECT}\n"
        self.st.findings_put(7, findings.apply({}, "b" * 40, both, review=5))
        self.assert_to_the_fixer("F1 [correctness]: open — it fails\nF2: fixed\n")
        self.assertEqual(self.st.findings_get(7)["findings"]["F1"]["category"], "correctness")
        self.st.findings_put(7, findings.apply({}, "b" * 40, both, review=5))
        self.assert_ruled("F1: fixed\nF2 [unchecked]: open — Missing: a run. Looked: CI\n", "F2")

    def test_a_verdict_that_leaves_an_open_finding_out_or_numbers_none_is_not_only_unchecked(self):
        from diaktoros import unchecked
        entry = findings.apply({}, "b" * 40, f"F1 {CLAIM}\nF2 {DEFECT}\n", review=5)
        self.assertEqual(unchecked.only(entry, f"F3 {CLAIM}", 6), [])
        entry["findings"].pop("F2")
        self.assertEqual(unchecked.only(entry, "Please also fix the header.", 6), [])
        self.assertEqual(unchecked.only(entry, "F1: open", 6), ["F1"])

    def test_a_review_only_authors_pr_goes_too_and_the_worker_takes_it(self):
        """The maintainer's decision on #3398: such a PR's other rulings are on request only."""
        pr = self.review_only()
        self.assert_ruled(f"F1 {CLAIM}\n", "F1", pr=pr)
        live = {**pr, "head": {"sha": HEAD, "ref": "x"}}
        row = {"repo": fg.REPO, "pr": 7, "head": HEAD, "seat": "adjudicator",
               "turn_key": "breach:1", "id": "r", "created": time.time()}
        with mock.patch.object(gh, "api", return_value=live), \
                mock.patch.object(gh, "reviews", return_value=self.reviews), \
                mock.patch.object(pr_facts, "effective_reviews", return_value=self.reviews):
            self.assertEqual(pr_facts.adjudication_state(self.loop, row)[0], "ok")

    def test_a_review_only_authors_defect_is_returned_to_them(self):
        err, enqueue, breach, _ = self.verdict(f"F1 {CLAIM}\nF2 {DEFECT}\n", pr=self.review_only())
        breach.assert_not_called()
        enqueue.assert_not_called()
        self.assertIn("returned to", err)

    def test_it_goes_once_per_head(self):
        self.assert_ruled(f"F1 {CLAIM}\n", "F1")
        _, enqueue, breach, _ = self.verdict(f"F1 {CLAIM}\n")      # redelivered
        breach.assert_not_called()
        enqueue.assert_not_called()

    def explained(self):
        facts = {"pr": self.live, "reviews": self.reviews, "armed": True, "read_at": time.time()}
        with mock.patch.object(explain, "_ruled", return_value=None):
            return explain.explain(self.loop, self.st, 7, facts)

    def test_explain_gives_the_reason(self):
        self.assert_ruled(f"F1 {CLAIM}\n", "F1")
        report = self.explained()
        self.assertIn("could not check F1", report["escalation"])
        self.assertEqual(report["next"]["kind"], "adjudication")
        self.assertIn("only what it could not check", report["next"]["action"])

    def test_with_no_adjudicator_it_is_held_for_a_person_with_the_reason(self):
        for pr in (None, "review-only"):
            with self.subTest(pr=pr):
                self.st.breach.unlink(missing_ok=True)
                self.st.findings_put(7, {})
                self.configure(adjudicator=False)
                live = self.review_only(adjudicator=False) if pr else None
                _, notify = self.assert_ruled(f"F1 {CLAIM}\n", "F1", pr=live)
                sent = [c.kwargs for c in notify.call_args_list if c.args[2] == "escalation"]
                self.assertEqual([c["next_turn"] for c in sent], ["you"])
                self.assertIn("could not check F1", sent[0]["outcome"])
                report = self.explained()
                self.assertIn("could not check F1", report["escalation"])
                self.assertIn("this loop has no adjudicator route", report["next"]["action"])

    def test_the_rulings_brief_lists_each_claim_with_its_kind(self):
        """A defect tagged to skip a fix round is ruled on as one: its text and tag are there."""
        marker, _ = self.assert_ruled(f"F1 {CLAIM}\nF2 [unchecked]: src/a.py:9: the loop is off by "
                                      "one. Missing: a fix. Looked: src/a.py\n", "F1, F2")
        self.assertIn("found no defect", turn_prompts.adjudication_situation(marker))
        text = turn_prompts._ruled_on_sections(self.loop, {"pr": 7, "head": HEAD}, marker, None, [])
        self.assertIn("## Claims the reviewer could not check", text)
        self.assertIn("> F1 [unchecked]: src/a.py:3: the real scan passes. Missing: the scanner's "
                      "own run. Looked: /work and the CI section", text)
        self.assertIn("> F2 [unchecked]: src/a.py:9: the loop is off by one.", text)
        self.assertIn("ruled on as a defect, whatever its tag", text)

    def test_the_brief_has_the_end_of_a_long_claim_too(self):
        """What is missing and where the reviewer looked stand at the end of the line."""
        long = "the real scan passes" + " and so on" * 60
        first = f"F1 [unchecked]: src/a.py:3: {long}. Missing: its own run. Looked: /work\n"
        again = f"F1: open — {long}. Missing: a second run. Looked: CI\n"
        from diaktoros import unchecked
        text = unchecked.section(findings.apply(findings.apply({}, "b" * 40, first), HEAD, again))
        for end in ("Missing: its own run. Looked: /work", "Missing: a second run. Looked: CI"):
            self.assertIn(f"{long}. {end}", text)
        kept = findings.apply({}, HEAD, first.replace("unchecked", "test"))["findings"]["F1"]
        self.assertEqual(len(kept["text"]), 300)                 # any other kind: as before

    def test_a_ruling_at_the_cap_lists_them_beside_the_defects(self):
        from diaktoros import unchecked
        entry = findings.apply({}, HEAD, f"F1 {CLAIM}\nF2 {DEFECT}\n", review=5)
        self.assertIn("It also left F2 open as defects", unchecked.section(entry))
        self.assertEqual(unchecked.section(findings.apply({}, HEAD, f"F2 {DEFECT}\n")), "")


class Broker(unittest.TestCase):
    """``findings.check``, which the broker asks before it spends the review's one write."""

    def check(self, body, entry=None):
        return findings.check({"repo": "o/r"}, entry or {}, 7, HEAD, body, "REQUEST_CHANGES")

    def test_it_must_say_what_is_missing_and_where_it_looked(self):
        self.assertEqual(self.check(f"F1 {CLAIM}\n"), "")
        for body in ("F1 [unchecked]: src/a.py:3: unsure", "F1 [unchecked]: a.py:3: x. Missing: y",
                     "F1 [unchecked]: a.py:3: x. Looked: z", "**F1** [unchecked]: a.py:3: unsure",
                     "F1 [unchecked]: a.py:3: x. Missing: Looked:"):
            with self.subTest(body=body):
                self.assertIn("does not say, on its own line, what is missing", self.check(body))

    def test_it_is_still_no_approval(self):
        entry = findings.apply({}, HEAD, f"F1 {CLAIM}\n")
        self.assertIn("cannot APPROVE with open finding(s) F1",
                      findings.check({"repo": "o/r"}, entry, 7, HEAD, "F1: open", "APPROVE"))

    def test_the_prompts_name_the_tag(self):
        text = " ".join(prompts.ISOLATED_REVIEWER.split())
        self.assertIn("Tag that finding `[unchecked]`", text)
        self.assertIn("goes to the adjudicator for a ruling, not back to its author", text)
        self.assertIn("answer it with evidence", " ".join(prompts.ISOLATED_FIXER.split()))


if __name__ == "__main__":
    unittest.main()
