"""The line ``hermes dk try`` prints on the head's CI before a turn warns of every head the
reviewer is told it cannot approve (#2912), and docs/commands.md states how many names it shows
and how long each may be (#2910)."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from diaktoros import ci, try_turn  # noqa: E402

DOCS = pathlib.Path(__file__).resolve().parents[1] / "docs" / "commands.md"


class RefusedHead(unittest.TestCase):
    def test_a_cancelled_unread_or_missing_head_says_no_approval_is_coming(self):
        for state in (None, ci.CIState(cancelled=["build"]), ci.CIState(missing=["required"]),
                      ci.CIState(passed=["a"], pending=["p"], cancelled=["c"])):
            note = try_turn.ci_note(state)
            self.assertTrue(note.endswith(" " + try_turn.REFUSED_HEAD), note)
            self.assertNotIn(try_turn.FAILED_HEAD, note)

    def test_the_warning_follows_the_brokers_refusal_for_every_kind(self):
        kinds = ("passed", "failed", "cancelled", "pending", "missing")
        states = [None, ci.CIState()] + [ci.CIState(**{kind: ["x"]}) for kind in kinds] + [
            ci.CIState(**{kind: ["x"] for kind in pair}) for pair in
            (("passed", "pending"), ("cancelled", "missing"), ("failed", "cancelled"))]
        for state in states:
            note = try_turn.ci_note(state)
            warned = try_turn.FAILED_HEAD in note or try_turn.REFUSED_HEAD in note
            self.assertEqual(warned, bool(ci.approval_refusal(state)), (state, note))

    def test_a_failed_check_keeps_the_block_warning_alone(self):
        note = try_turn.ci_note(ci.CIState(failed=["f"], cancelled=["c"], missing=["m"]))
        self.assertTrue(note.endswith(" " + try_turn.FAILED_HEAD))
        self.assertNotIn(try_turn.REFUSED_HEAD, note)


class ListingLimits(unittest.TestCase):
    def test_the_docs_state_the_limits_the_line_applies(self):
        text = " ".join(DOCS.read_text().split())
        self.assertIn(f"naming the first {('one', 'two', 'three')[try_turn.LISTED - 1]} of each "
                      f"of those kinds, each cut to {try_turn.NAME_MAX} characters", text)
        # #2918: passed checks are counted, never named.
        self.assertIn("how many checks passed, by count only,", text)
        self.assertEqual(try_turn.ci_note(ci.CIState(passed=["alpha", "beta", "gamma", "delta"])),
                         "CI at head: 4 passed.")
        note = try_turn.ci_note(ci.CIState(failed=["a", "b", "c", "d" * 99]))
        self.assertIn("4 failed (a, b, c, and 1 more)", note)
        self.assertEqual(try_turn.ci_note(ci.CIState(pending=["n" * 99])),
                         f"CI at head: 1 still running ({'n' * try_turn.NAME_MAX}).")

    def test_the_docs_say_which_heads_get_which_warning(self):
        text = " ".join(DOCS.read_text().split())
        self.assertIn("the line says so when a check has failed", text)
        self.assertIn("cancelled, CI could not be read or a required check never reported", text)


if __name__ == "__main__":
    unittest.main()
