"""#2621: a behind PR the host will not bring up to date, because the base changed workflow files,
says so in ``ready`` (and so the merge check), in ``explain`` and in one notice per head and tip."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from types import SimpleNamespace
import unittest
from unittest import mock

from test_base_merge import Base, git
from diaktoros import base_merge, behind_declined, config, explain, observer, ready  # noqa: E402
from diaktoros import review_only_conflict, safe_push, watch_conflicts  # noqa: E402


class Workflows(Base):
    """``update_behind`` meets a base that changed ``.github/workflows``."""

    def setUp(self):
        super().setUp()
        flows = self.src / ".github" / "workflows"
        flows.mkdir(parents=True)
        (flows / "ci.yml").write_text("on: push\n")
        git("-C", str(self.src), "add", "-A")
        git("-C", str(self.src), "commit", "-qm", "CI (#2570)")
        self.tip = git("-C", str(self.src), "rev-parse", "HEAD")
        git("-C", str(self.src), "push", "-q", self.remote, "main")

    def held(self):
        return [kw for args, kw in self.notices if args[2] == "held"]

    def test_the_decline_is_recorded_and_said_once_per_head_and_tip(self):
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)
        why = behind_declined.reason(self.st, 7, self.head)
        self.assertIn(safe_push.WORKFLOWS, why)
        [notice] = self.held()
        self.assertEqual(notice["identity"], f"behind:{self.head}:{self.tip}")
        self.assertIn("update-branch", notice["next_turn"])
        self.update()                         # the same pair is not tried, nor said, again
        self.assertEqual(len(self.held()), 1)

    def test_ready_names_it_and_a_new_head_clears_it(self):
        self.update()
        live = dict(self.live)
        [(kind, said)] = ready._mergeability(self.loop, self.st, live, live)
        self.assertEqual(kind, ready.FAILURE)
        self.assertTrue(said.startswith(ready.BEHIND + "; behind main, and the host cannot"))
        self.assertIn(safe_push.WORKFLOWS, said)
        self.assertIn("pulls/7/update-branch", said)
        moved = {**live, "head": {**live["head"], "sha": "f" * 40}}
        self.assertEqual(ready._mergeability(self.loop, self.st, moved, moved),
                         [(ready.FAILURE, ready.BEHIND)])

    def test_explain_names_it_as_a_blocker(self):
        self.update()
        c = SimpleNamespace(loop=self.loop, st=self.st, number=7, head=self.head,
                            short=self.head[:7], repo=self.loop["repo"], pr=self.live,
                            pr_error="", state="open", blockers=[])
        with mock.patch.object(explain, "_read_blockers"), \
                mock.patch.object(explain, "_gate_blockers"), \
                mock.patch.object(explain, "_run_blockers"), \
                mock.patch("diaktoros.ci_decline.line", return_value=""):
            explain._blockers(c)
            self.assertEqual(len(c.blockers), 1)
            self.assertIn("the host cannot bring it up to date", c.blockers[0])
            c.blockers, c.pr = [], {**self.live, "mergeable_state": "clean"}
            explain._blockers(c)
            self.assertEqual(c.blockers, [])


class Ordinary(Base):
    def test_a_behind_pr_the_host_updates_says_nothing_new(self):
        self.assertTrue(self.update())
        self.assertEqual(behind_declined.reason(self.st, 7, self.head), "")
        self.assertEqual(ready._mergeability(self.loop, self.st, self.live, self.live),
                         [(ready.FAILURE, ready.BEHIND)])
        self.assertNotIn("held", [args[2] for args, _kw in self.notices])

    def test_the_carry_still_reads_a_declined_head_as_only_behind(self):
        said = ready.BEHIND + "; behind main, and the host cannot bring it up to date: ..."
        with mock.patch.object(ready, "assess_kinds", return_value=[(ready.FAILURE, said)]), \
                mock.patch("diaktoros.ci.read"):
            review, why = base_merge.source(self.loop, self.st, self.head, self.live,
                                            self.reviews, self.reviews)
        self.assertEqual((review["id"], why), (11, ""))


class ReviewOnly(Base):
    """``review_only_update`` meets the same base."""

    def next(self, facts, live_state="behind"):
        notices = []
        with mock.patch.object(config, "review_only_update", return_value=True), \
                mock.patch.object(base_merge, "in_flight", return_value=""), \
                mock.patch.object(review_only_conflict, "assess", return_value=facts), \
                mock.patch.object(review_only_conflict, "update",
                                  return_value=("", "the base changed workflow files")), \
                mock.patch.object(observer, "notify",
                                  side_effect=lambda *a, **kw: notices.append((a, kw))):
            watch_conflicts._review_only_next(self.loop, self.st, 7, self.head, "owner", "t" * 40,
                                              {7: {"mergeable_state": live_state}})
        return [kw for args, kw in notices if args[2] == "held"]

    FACTS = {"fork": False, "clean": True, "merged": [], "conflicted": [], "workflows": True,
             "error": ""}

    def test_a_behind_review_only_pr_records_it_and_says_so(self):
        [notice] = self.next(dict(self.FACTS))
        self.assertEqual(notice["identity"], f"behind:{self.head}:{'t' * 40}")
        self.assertIn(safe_push.WORKFLOWS, behind_declined.reason(self.st, 7, self.head))

    def test_a_conflicted_one_goes_to_the_conflict_notice_instead(self):
        self.assertEqual(self.next(dict(self.FACTS), live_state="dirty"), [])
        self.assertEqual(behind_declined.reason(self.st, 7, self.head), "")


if __name__ == "__main__":
    unittest.main()
