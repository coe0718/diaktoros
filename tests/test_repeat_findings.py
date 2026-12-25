"""#3399: a finding still open after ``finding_fix_cap`` fixes goes to a ruling on whether the case
that is left matters. Counted per finding over verdicts at different heads. Driven through
``scripts/gate_fixer.main``; GitHub is mocked, state and the run ledger are real."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import time
import unittest
from unittest import mock

import test_escalate as te
import test_fixer_gating as fg  # noqa: E402
import test_ruled_round as trr  # noqa: E402
from diaktoros import config, explain, findings, gh, ruled_round  # noqa: E402
from diaktoros.config import lists  # noqa: E402
from diaktoros.run_supervisor import pr_facts, turn_prompts  # noqa: E402

HEAD = fg.HEAD
H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
RAISED = "F1 [correctness]: src/a.py:3: two lines alike in one function\n"


def record(*rounds, entry=None):
    """The findings record after these ``(head, body)`` reviews."""
    entry = entry or {}
    for n, (head, body) in enumerate(rounds):
        entry = findings.apply(entry, head, body, review=100 + n)
    return entry


TWICE = ((H1, RAISED), (H2, "F1: open — two branches alike\n"), (HEAD, "F1: open — two classes alike\n"))


class Count(unittest.TestCase):
    def due(self, *rounds, limit=None, entry=None):
        from diaktoros import repeat_findings
        rounds = rounds or TWICE
        return repeat_findings.due({"finding_fix_cap": limit}, entry or record(*rounds), rounds[-1][0])

    def test_after_two_fixes_and_not_after_one(self):
        self.assertEqual(self.due(), {"F1": 2})
        self.assertEqual(self.due(*TWICE[:2]), {})
        self.assertEqual(self.due(TWICE[0]), {})

    def test_the_same_head_reviewed_twice_counts_once(self):
        self.assertEqual(self.due((H1, RAISED), (H2, "F1: open\n"), (H2, "F1: open — again\n")), {})

    def test_a_new_finding_starts_its_own_count(self):
        self.assertEqual(self.due((H1, RAISED), (H2, "F1: fixed\nF2 [test]: a.py:1: none\n"),
                                  (HEAD, "F2: open\n")), {})

    def test_a_finding_fixed_and_raised_again_starts_again(self):
        again = ((H1, RAISED), (H2, "F1: fixed\n"), (H3, "F1: open — it is back\n"),
                 (HEAD, "F1: open\n"))
        self.assertEqual(self.due(*again), {})
        self.assertEqual(self.due(*again, ("5" * 40, "F1: open\n")), {"F1": 2})

    def test_the_setting_moves_the_limit_and_zero_turns_it_off(self):
        self.assertEqual(self.due(limit=0), {})
        self.assertEqual(self.due(limit=3), {})
        self.assertEqual(self.due(*TWICE[:2], limit=1), {"F1": 1})

    def test_the_highest_limit_still_asks_for_a_ruling(self):
        """Every limit the setting takes is reached, and after a ruling reached again (#3402 F1)."""
        from diaktoros import repeat_findings
        most = lists.FINDING_FIX_CAP_MAX
        entry, loop = record((f"{0:040x}", RAISED)), {"finding_fix_cap": most}
        ruled = []
        for n in range(1, 2 * most + 1):
            head = f"{n:040x}"
            entry = findings.apply(entry, head, "F1: open\n")
            if repeat_findings.due(loop, entry, head):
                ruled.append(n)
                entry["findings"]["F1"]["asked"] = [head]          # ``mark``
        self.assertEqual(ruled, [most, 2 * most])

    def test_a_record_from_before_rounds_were_kept_counts_from_where_it_was_raised(self):
        old = record((H1, RAISED))
        del old["findings"]["F1"]["rounds"], old["last_review"]
        self.assertEqual(self.due(*TWICE, entry=record(*TWICE[1:], entry=old)), {"F1": 2})


class Gate(te.Base):
    def verdict(self, rounds=TWICE, pr=None, recorded=True):
        self.reviews = [te.verdict(6)]
        self.st.findings_put(7, record(*(rounds if recorded else rounds[:-1])))
        return self.fixer_gate(te.verdict(6) | {"state": "changes_requested", "body": rounds[-1][1]},
                               self.reviews, pr=pr, real_breach=True)

    def assert_ruled(self, **kw):
        err, enqueue, breach, notify = self.verdict(**kw)
        enqueue.assert_not_called()                              # no fix turn
        breach.assert_called_once()                              # one escalation
        marker = self.st.breach_get(7)
        self.assertEqual((marker["head"], marker["escalated"]["by"]), (HEAD, "repeat"))
        self.assertIn("F1 is still open after 2 fixes", marker["reason"])
        self.assertIn("handed to adjudication instead of a fix", err)
        return marker, notify

    def set_loop(self, adjudicator=True, **extra):
        self.configure(adjudicator=adjudicator)
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **extra}))
        self.loop = config.load_id("one")

    def test_open_after_two_fixes_is_ruled_on_once_and_after_one_goes_to_the_fixer(self):
        self.assert_ruled()
        _, enqueue, breach, _ = self.verdict()                   # redelivered
        breach.assert_not_called()
        self.st.breach.unlink()
        _, enqueue, breach, _ = self.verdict(((H1, RAISED), (HEAD, "F1: open\n")))
        breach.assert_not_called()
        enqueue.assert_called_once()

    def test_the_brief_has_each_rounds_whole_text(self):
        """The case that is left can be at the end of a long line (#3402 F3)."""
        long = " and so on" * 60
        rounds = [(H1, RAISED.rstrip() + f"{long}: case one\n"),
                  (H2, f"F1: open — still{long}: case two\n"),
                  (HEAD, f"F1: open — still{long}: case three\n")]
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                self.st.breach.unlink(missing_ok=True)
                marker, _ = self.assert_ruled(rounds=rounds, recorded=recorded)
                latest = {**self.reviews[0], "body": rounds[-1][1]}
                text = turn_prompts._ruled_on_sections(self.loop, {"pr": 7, "head": HEAD}, marker,
                                                       None, [latest])
                for case in ("case one", "case two", "case three"):
                    self.assertIn(f"{long}: {case}\n", text)

    def test_the_brief_has_the_evidence_under_a_findings_line_too(self):
        """Paragraphs, lists and code under the line are the finding's; the review's next section
        is not (#3402 F3)."""
        proof = ("\n\nEvidence:\n- ran `probe.py`\n```\n# two lines alike\nassert dup == {n}\n```\n\n"
                 "**The case that is left:** number {n}\n")
        rounds = [(H1, RAISED.rstrip() + proof.format(n=1) + "\nRequirements\n- a: met — t\n"),
                  (H2, "F1: open — still" + proof.format(n=2) + "F2 [test]: src/a.py:1: none\n"),
                  (HEAD, "F1: open — still" + proof.format(n=3) + "F2: fixed\nNot verified: x\n")]
        marker, _ = self.assert_ruled(rounds=rounds)
        text = turn_prompts._ruled_on_sections(self.loop, {"pr": 7, "head": HEAD}, marker, None, [])
        for n in (1, 2, 3):
            self.assertIn(f">   assert dup == {n}\n", text)
            self.assertIn(f">   **The case that is left:** number {n}\n", text)
        for other in ("Requirements", "Not verified", "none"):
            self.assertNotIn(other, text.split("For each, decide")[0])
        self.assertTrue(all(line.startswith(">") for line in text.split("oldest first:\n\n")[1]
                            .split("\n\nFor each")[0].splitlines()))         # quoted, every line

    def test_the_brief_has_the_output_a_finding_shows_whatever_its_lines_look_like(self):
        """A section's name, a finding's id or a verdict in code or a quote ends nothing: what
        follows it is the finding's still (#3402 F3)."""
        looks = "Not verified: sample output\nF2: open\nF9 [test]: b.py:1: x\nREQUEST_CHANGES"
        shown = {"fence": f"```\n{looks}\n```", "long fence": f"~~~~text\n~~~\n{looks}\n~~~~",
                 "in a list": "- ran it:\n  ```\n  " + looks.replace("\n", "\n  ") + "\n  ```",
                 "indented": "\n    " + looks.replace("\n", "\n    ") + "\n",
                 "quoted": "> Not verified: sample output\n> REQUEST_CHANGES"}
        for name, code in shown.items():
            with self.subTest(name):
                body = (f"F1 [correctness]: a.py:3: dup\nEvidence:\n{code}\nthe deciding line\n\n"
                        "F3 [test]: a.py:4: none\nits own\nNot verified: the live run\nREQUEST_CHANGES\n")
                self.assertEqual(findings.check({"repo": "o/r"}, {}, 7, HEAD, body), "")
                entry = findings.apply({}, HEAD, body)["findings"]
                self.assertEqual(list(entry), ["F1", "F3"])
                text = entry["F1"]["rounds"][0]["text"]
                self.assertTrue(text.endswith(code + "\nthe deciding line"), text)
                self.assertEqual(entry["F3"]["rounds"][0]["text"],
                                 "[test]: a.py:4: none\nits own")

    def test_a_finding_after_a_block_that_never_closes_is_still_one(self):
        """Nothing tells where its code ends, so no finding is lost to it."""
        for opened in ("```", "<!-- note", "~~~~"):
            with self.subTest(opened):
                body = f"F1: a.py:3: dup\n{opened}\noutput\nF2: a.py:9: leak\n"
                self.assertEqual([fid for fid, _, _ in findings.parse(body)], ["F1", "F2"])
        for body in ("F1: a.py:3: prints <!-- a mark\nF2: a.py:9: leak\n\nNot verified: x\n",
                     "F1: a.py:3: prints <b\nF2: a.py:9: x>\n\nNot verified: x\n"):     # nor within a line
            self.assertEqual([fid for fid, _, _ in findings.parse(body)], ["F1", "F2"])

    def test_a_block_that_never_closes_leaves_every_closed_one_code(self):
        """Before it, after it, in a list or on a list marker's line (review of #3402, F5)."""
        code = "```\nF8: open\n```\n"
        for opened in ("```", "~~~", "<!-- note", "<pre>"):
            after = code if opened != "```" else code.replace("```", "~~~")
            for body in (f"{code}{opened}\nF2: a.py:9: leak\n", f"{opened}\n{after}F2: a.py:9: leak\n",
                         f"- it prints\n\n  {code.replace(chr(10), chr(10) + '  ')}\n{opened}\nF2: a.py:9: leak\n",
                         f"- ```\n  F8: open\n  ```\n\n{opened}\nF2: a.py:9: leak\n"):
                with self.subTest(body):
                    self.assertEqual([fid for fid, _, _ in findings.parse("F1: a.py:3: dup\n" + body)],
                                     ["F1", "F2"])
        for opened in ("~~~a\n" * 99, "<!-- a\n" * 99, "".join(f"{'~' * n}\n<pre>\n" for n in range(99, 3, -1))):
            many = f"F1: a.py:3: dup\n{code}{opened}{code}F2: a.py:9: leak\n"          # however many
            self.assertEqual([fid for fid, _, _ in findings.parse(many)], ["F1", "F2"])

    def test_the_brief_has_what_a_second_review_of_a_head_says(self):
        rounds = (*TWICE, (HEAD, "F1: open — two modules alike\n"))
        marker, _ = self.assert_ruled(rounds=rounds)             # no round of its own: 2 fixes
        text = turn_prompts._ruled_on_sections(self.loop, {"pr": 7, "head": HEAD}, marker, None, [])
        self.assertIn("> - at `aaaaaaa`: two classes alike\n"
                      ">   A later review of this head: two modules alike", text)

    def test_the_count_starts_again_though_the_broker_never_recorded_the_verdict(self):
        """Parking the head records the verdict it is about, once (#3402 F4)."""
        from diaktoros import repeat_findings
        self.assert_ruled(recorded=False)
        entry = self.st.findings_get(7)
        self.assertEqual([r["head"] for r in entry["findings"]["F1"]["rounds"]], [H1, H2, HEAD])
        findings.record(self.loop, 7, HEAD, TWICE[2][1], review=6)         # the broker, late
        self.assertEqual(self.st.findings_get(7), entry)
        latest = {**te.verdict(6), "body": TWICE[2][1]}                    # recorded: as it is
        self.assertEqual(findings.including(entry, latest, HEAD), entry)
        for n, want in ((4, {}), (5, {"F1": 2})):
            entry = findings.apply(entry, str(n) * 40, "F1: open\n", review=n + 10)
            self.assertEqual(repeat_findings.due(self.loop, entry, str(n) * 40), want)

    def test_the_gate_does_not_wait_for_the_brokers_record(self):
        """GitHub's event can come before the broker has recorded the verdict (#3401 F2)."""
        self.assert_ruled(recorded=False)
        entry = findings.apply(self.st.findings_get(7), HEAD, TWICE[2][1], review=6)
        entry = findings.apply(entry, "4" * 40, "F1: open\n")
        from diaktoros import repeat_findings
        self.assertEqual(repeat_findings.due(self.loop, entry, "4" * 40), {})   # counted anew

    def test_off_it_goes_to_the_fixer_as_today(self):
        self.set_loop(finding_fix_cap=0)
        _, enqueue, breach, _ = self.verdict()
        breach.assert_not_called()
        enqueue.assert_called_once()

    def test_after_the_ruling_the_count_starts_again(self):
        from diaktoros import repeat_findings
        self.assert_ruled()
        entry = self.st.findings_get(7)
        for n, want in ((4, {}), (5, {"F1": 2})):
            entry = findings.apply(entry, str(n) * 40, "F1: open — yet another\n")
            self.assertEqual(repeat_findings.due(self.loop, entry, str(n) * 40), want)

    def test_a_review_only_authors_pr_goes_too_and_the_worker_takes_it(self):
        self.set_loop(review_only=["opus"])
        self.live = {**fg.LIVE, "user": {"login": "Opus"}}
        self.assert_ruled(pr=self.live)
        row = {"repo": fg.REPO, "pr": 7, "head": HEAD, "seat": "adjudicator",
               "turn_key": "breach:1", "id": "r", "created": time.time()}
        with mock.patch.object(gh, "api", return_value={**self.live, "head": {"sha": HEAD}}), \
                mock.patch.object(gh, "reviews", return_value=self.reviews), \
                mock.patch.object(pr_facts, "effective_reviews", return_value=self.reviews):
            self.assertEqual(pr_facts.adjudication_state(self.loop, row)[0], "ok")

    def test_with_no_adjudicator_explain_says_for_how_many_fixes_and_a_person_decides(self):
        self.set_loop(adjudicator=False)
        _, notify = self.assert_ruled()
        sent = [c.kwargs for c in notify.call_args_list if c.args[2] == "escalation"]
        self.assertEqual([c["next_turn"] for c in sent], ["you"])
        self.assertIn("F1 is still open after 2 fixes", sent[0]["outcome"])
        facts = {"pr": self.live, "reviews": self.reviews, "armed": True, "read_at": time.time()}
        with mock.patch.object(explain, "_ruled", return_value=None):
            report = explain.explain(self.loop, self.st, 7, facts)
        self.assertIn("F1 is still open after 2 fixes", report["escalation"])
        self.assertIn("this loop has no adjudicator route", report["next"]["action"])

    def test_the_brief_has_the_text_of_every_round_after_the_ruling_was_asked_for(self):
        last = TWICE[2][1] + "F2 [test]: src/a.py:1: none\n"
        marker, _ = self.assert_ruled(rounds=(*TWICE[:2], (HEAD, last)))
        self.assertIn("still open after several fixes", turn_prompts.adjudication_situation(marker))
        latest = {**self.reviews[0], "body": last}       # the verdict that is on record, read again
        text = turn_prompts._ruled_on_sections(self.loop, {"pr": 7, "head": HEAD}, marker, None,
                                               [latest])
        self.assertIn("> F1 [correctness], still open after 2 fixes:\n"
                      "> - at `1111111`: [correctness]: src/a.py:3: two lines alike in one function\n"
                      "> - at `2222222`: two branches alike\n"
                      "> - at `aaaaaaa`: two classes alike", text)
        self.assertIn("also leaves F2 open", text)
        for words in ("it blocks this PR: REJECT", "say in the ruling what a person should file"):
            self.assertIn(words, text)


class Blocks(trr.Base):
    """A ruling below the cap that the case blocks: the fixer's next, ordinary, round."""

    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "cap": 6}

    def parked(self, by):
        self.st.breach_set(7, {"pr": 7, "head": HEAD, "rounds": 3, "status": "adjudicating",
                               "escalated": {"by": by}})

    def test_it_owes_a_round_and_an_operators_early_ruling_still_does_not(self):
        self.parked("repeat")
        self.rejected()
        found = ruled_round.ruling(self.loop, 7, HEAD, db=self.db)
        self.assertTrue(found["early"])
        self.assertIn("in its next fix round:", ruled_round.line(HEAD, found))
        with mock.patch.object(ruled_round, "_on_a_repeat", return_value=False):
            self.assertIsNone(ruled_round.ruling(self.loop, 7, HEAD, db=self.db))

    def test_it_is_an_ordinary_round(self):
        """It raises no cap, scopes no review and leaves the PR's one ruled round unspent."""
        self.parked("repeat")
        self.rejected()
        self.grant(key="ruled:r1")
        self.assertIsNone(ruled_round.granted(self.loop, 7, db=self.db))
        self.assertEqual(ruled_round.cap(self.loop, 7, trr.NEXT, db=self.db), 6)
        self.assertIsNone(ruled_round.after(self.loop, 7, trr.NEXT, db=self.db))
        self.rejected(rounds=6)
        self.grant(key="ruled:r2")
        self.assertEqual(ruled_round.granted(self.loop, 7, db=self.db)["turn_key"], "ruled:r2")

    def test_the_fixers_work_order_says_so(self):
        self.parked("repeat")
        self.rejected()
        with mock.patch.object(ruled_round, "_connect", side_effect=lambda db=None, real=ruled_round._connect: real(self.db)):
            text = turn_prompts.ruled_round_section(self.loop, {"pr": 7, "head": HEAD,
                                                                "turn_key": "ruled:r1"})
        self.assertIn("A finding was still open after several fixes", text)
        self.assertIn("granted its next fix round to do them", text)
        self.assertIn("reviewed as usual", text)
        self.assertNotIn("a second REJECT goes to a person", text)


for _name in [n for n in dir(trr.Base) if n.startswith("test_")]:
    setattr(Blocks, _name, None)                 # the fixture's own tests are not ours


class EveryPath(unittest.TestCase):
    """init (form and flag), show, set and apply (#323); test_every_key_init_set covers setup."""
    import test_shadow as _shadow
    setUpClass = classmethod(_shadow.Cli.setUpClass.__func__)
    tearDownClass = classmethod(_shadow.Cli.tearDownClass.__func__)
    setUp, cli, init = _shadow.Cli.setUp, _shadow.Cli.cli, _shadow.Cli.init

    def test_every_path(self):
        def value():
            return json.loads(self.file.read_text()).get("finding_fix_cap")
        rc, out = self.init("--finding-fix-cap", "0", settings={"finding_fix_cap": "5"})
        self.assertEqual((rc, value()), (0, 0), out)
        loop = ("--loop", self.file.stem)
        rc, out = self.cli("show", *loop)
        self.assertIn(" off ", next(x for x in out.splitlines() if x.strip().startswith("finding_fix")))
        for verb, extra, want in (("set", ("--finding-fix-cap", "4"), 4),
                                  ("set", ("--finding-fix-cap", "21"), 4),      # refused
                                  ("set", ("--finding-fix-cap", ""), None),
                                  ("set", ("--finding-fix-cap", "0"), 0)):
            with self.subTest(extra=extra):
                _, out = self.cli(verb, *loop, *extra)
                self.assertEqual(value(), want, out)
        rc, out = self.cli("apply", *loop, settings={"finding_fix_cap": "6"})
        self.assertEqual((rc, value()), (0, 6), out)


if __name__ == "__main__":
    unittest.main()
