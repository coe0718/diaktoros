"""A loop that hears about pull requests from the watchdog's sweep, with no webhook (#2991).

``ingress: sweep``: no repo hooks and nothing GitHub has to reach. The sweep delivers a review
to the reviewer gate for what a webhook loop would have reviewed and no more: a pull request
the reviewer is requested on, or one opened after the loop was armed (once). The sweep is
``test_review_follows_head``'s real one, with GitHub's answers and the delivery stood in.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_review_follows_head as base  # noqa: E402
from diaktoros import arm_action, config, gate, gh, state as state_mod  # noqa: E402
from diaktoros import watch_conflicts, watch_mode, watch_sweep_ingress  # noqa: E402
from diaktoros.run_supervisor import views  # noqa: E402
from scripts import watchdog  # noqa: E402

HOUR = 3600
LATER = "2999-01-01T00:00:00Z"          # opened after any arming this test can do
NEW_HEAD = "d" * 40


def pr(number=7, head=fg.HEAD, opened=fg.LIVE["created_at"], requested=False, **more) -> dict:
    """A pull request as the listing gives it: ``fg.LIVE``, opened when, the reviewer asked or not."""
    return {**fg.LIVE, "number": number, "head": {**fg.LIVE["head"], "sha": head},
            "created_at": opened,
            "requested_reviewers": [{"login": "reviewer"}] if requested else [], **more}


class Sweep(base.SweepDeliversIt):
    def setUp(self):
        super().setUp()
        self.ingress("sweep")

    def ingress(self, mode: str) -> None:
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "ingress": mode}))
        self.loop = config.load_id("one")
        self.st = state_mod.state_for(self.loop)
        self.assertEqual(config.sweep_ingress(self.loop), mode == "sweep")

    def sweep(self, prs, reviews=(), armed=True, fire=None):
        """One real sweep over ``prs``, outside test mode (so arming and cooldown decide as they
        do live), but with GitHub's mergeability wait at zero (#3243): the fixture answers the
        same on the re-read, so the five seconds proved nothing. The re-read itself still runs,
        and ``test_conflict_speed`` checks the real wait. ``armed``:
        what the hook read says, or ``None`` for the loop's real armed state. ``prs`` of ``None``:
        GitHub refused the listing. ``fire``, when
        given, stands in for the gateway and the real ``review_kick.kick`` runs."""
        def kick(_loop, found, head, sender, tag, recovered=False):
            self.kicks.append((found["number"], head))
            return True
        with contextlib.ExitStack() as stack:
            for patch in (
                    mock.patch.object(watch_mode, "TEST", False),
                    mock.patch.object(watch_conflicts, "MERGEABILITY_WAIT_S", 0),
                    mock.patch.object(watchdog.config, "stall_grace_s", return_value=HOUR),
                    mock.patch.object(watchdog.route_intent, "heal", return_value=[]),
                    mock.patch.object(gh, "open_prs",
                                      return_value=None if prs is None else list(prs)),
                    mock.patch.object(gh, "pr", side_effect=lambda _l, n: next(
                        p for p in prs if p["number"] == n)),
                    mock.patch.object(gh, "reviews", return_value=list(reviews)),
                    mock.patch.object(views, "turn_state", return_value=None),
                    mock.patch.object(views, "moved_review", return_value=None),
                    (mock.patch.object(watchdog.routes, "fire", side_effect=fire) if fire else
                     mock.patch.object(watchdog.review_kick, "kick", side_effect=kick)),
                    mock.patch.object(watchdog, "retry_pending_breaches"),
                    mock.patch.object(watchdog.observer, "notify"),
                    mock.patch.object(watchdog.observer, "retry", return_value=0),
                    mock.patch.object(watchdog.observer, "flush")):
                stack.enter_context(patch)
            if armed is not None:
                stack.enter_context(mock.patch.object(gate, "hooks_armed", return_value=armed))
                stack.enter_context(mock.patch.object(gate, "hooks_read",
                                                      return_value=(armed, "")))
            return "\n".join(watchdog.sweep_loop(self.loop, self.st))

    def test_a_sweep_rereads_unknown_mergeability_without_a_real_wait(self):
        """#3243: the fixture's mergeability is never computed, so each sweep takes the re-read
        path; it still does, but asks ``time.sleep`` for nothing (it once asked five seconds)."""
        with mock.patch.object(watch_conflicts, "time") as clock:
            self.sweep([pr(7)])
        self.assertEqual(clock.sleep.call_args_list, [mock.call(0)], "one re-read, no wait")

    def test_a_pull_request_older_than_the_loop_is_reviewed_only_when_the_reviewer_is_asked(self):
        """No burst: a loop armed on a repository with open pull requests reviews none of
        them, sweep after sweep, until someone requests the reviewer on one. Then at once."""
        old = [pr(7), pr(8, head=NEW_HEAD)]
        for _sweep in range(3):
            self.sweep(old)
        self.assertEqual(self.kicks, [])
        self.sweep([pr(7), pr(8, head=NEW_HEAD, requested=True)])
        self.assertEqual(self.kicks, [(8, NEW_HEAD)])
        self.sweep([pr(7), pr(8, head=NEW_HEAD, requested=True)])
        self.assertEqual(len(self.kicks), 1, "once per head")

    def test_a_pull_request_opened_after_arming_is_reviewed_at_first_sight_and_only_once(self):
        """What ``opened`` does for a webhook loop: with no request (an author cannot be a
        requested reviewer on their own pull request), and with no fifteen-minute wait."""
        self.sweep([])                                    # armed, nothing open yet
        self.sweep([pr(7, opened=LATER)])
        self.assertEqual(self.kicks, [(7, fg.HEAD)])
        self.sweep([pr(7, opened=LATER)])
        self.assertEqual(len(self.kicks), 1)
        # A push is not a review trigger, here as with webhooks: the next head waits to be asked.
        self.sweep([pr(7, head=NEW_HEAD, opened=LATER)])
        self.assertEqual(len(self.kicks), 1)
        self.sweep([pr(7, head=NEW_HEAD, opened=LATER, requested=True)])
        self.assertEqual(self.kicks, [(7, fg.HEAD), (7, NEW_HEAD)])

    def test_a_webhook_loop_is_unchanged_it_waits_for_githubs_own_event(self):
        self.ingress("repo-hooks")
        self.sweep([])
        self.sweep([pr(7, opened=LATER)])                 # GitHub announces an opened one itself
        self.sweep([pr(7, opened=LATER, requested=True)])
        self.assertEqual(self.kicks, [], "a pending request gets one sweep interval first")
        watch = self.st.watch()
        watch["heads"]["7"]["observed_at"] = time.time() - (watchdog.KICK_AFTER_MIN + 1) * 60
        self.st.watch_save(watch)
        self.sweep([pr(7, opened=LATER, requested=True)])
        self.assertEqual(self.kicks, [(7, fg.HEAD)])

    def test_what_the_gate_would_not_review_is_not_delivered(self):
        self.sweep([])
        theirs = pr(7, opened=LATER, user={"login": "someone-else"})
        self.sweep([pr(8, opened=LATER, draft=True), theirs])
        self.assertEqual(self.kicks, [], "a draft, and an author the loop does not review")
        self.sweep([pr(9, opened=LATER)], reviews=[{**fg.verdict(), "state": "APPROVED",
                                                    "commit_id": fg.HEAD}])
        self.assertEqual(self.kicks, [], "a head that already has its verdict")

    def test_paused_is_the_loops_own_flag_and_a_paused_loop_is_delivered_nothing(self):
        """No hooks to remove: ``arm --pause`` sets a flag in the loop's state, the sweep reads
        it, and ``arm`` clears it."""
        self.assertEqual(gate.hooks_read(self.loop), (True, ""))
        lines, ok = arm_action.perform(self.loop, False)
        self.assertEqual((ok, lines), (True, [
            "paused: this loop hears from the watchdog's sweep, which delivers nothing for it "
            "(read back)"]))
        self.assertEqual(gate.hooks_read(self.loop), (False, "paused (the sweep delivers nothing)"))
        self.assertEqual(arm_action.plan(self.loop)["state"], "paused")
        for _sweep in range(3):
            self.sweep([pr(7, requested=True)], armed=None)
        self.assertEqual(self.kicks, [])
        lines, ok = arm_action.perform(self.loop, True)
        self.assertEqual((ok, lines), (True, [
            "armed: this loop hears from the watchdog's sweep, which delivers its pull requests "
            "(read back)"]))
        self.assertEqual(arm_action.plan(self.loop)["state"], "armed")
        asked = [pr(7, requested=True)]
        self.sweep(asked, armed=None)         # the first armed sweep delivers: it is the ears
        self.assertEqual(self.kicks, [(7, fg.HEAD)])
        self.sweep(asked, armed=None)
        self.assertEqual(len(self.kicks), 1)

    def test_a_flag_that_cannot_be_read_is_unknown_and_starts_nothing(self):
        from diaktoros import app_ingress
        flag = self.st.dir / app_ingress.FILE
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("{not json")
        armed, why = gate.hooks_read(self.loop)
        self.assertIsNone(armed)
        self.assertIn("the sweep delivers nothing until `arm` rewrites it", why)
        out = self.sweep([pr(7, opened=LATER, requested=True)], armed=None)
        self.assertEqual(self.kicks, [])
        self.assertIn("armed state unknown", out)

    def test_it_has_no_hooks_and_every_reader_says_so(self):
        from diaktoros import explain, show
        from diaktoros.doctor import hook_checks
        self.assertEqual(config.hook_roles(self.loop), ())
        self.assertTrue(config.hookless(self.loop) and not config.app_ingress(self.loop))
        checks = hook_checks.check_hooks(self.loop, offline=True)
        self.assertEqual([(c.name, c.status) for c in checks], [("hooks", hook_checks.doctor.VERIFIED)])
        self.assertIn("none needed: the watchdog's sweep delivers", checks[0].detail)
        self.assertTrue(explain._explain_app_ingress(self.loop, True).startswith(
            "armed — pull requests are delivered by the watchdog's sweep, not by a webhook"))
        self.assertTrue(explain._explain_app_ingress(self.loop, False).startswith("PAUSED — "))
        self.assertIn("unknown — ", explain._explain_app_ingress(self.loop, None))
        raw = json.loads((config.config_dir() / "one.json").read_text())
        self.assertIn("the watchdog's sweep delivers pull requests; no repo hooks",
                      show.render("one", show.collect(self.loop, raw)))

    def test_opened_since_arming_needs_both_clocks(self):
        now = time.time()
        self.assertTrue(watch_sweep_ingress.opened_since({"created_at": LATER}, now - 10))
        for opened, armed in (("2001-01-01T00:00:00Z", now), ("not a date", now - 10), ("", now),
                              (LATER, None), (LATER, "yesterday"), (LATER, True),
                              (LATER, now + 3600)):
            self.assertFalse(watch_sweep_ingress.opened_since({"created_at": opened}, armed),
                             (opened, armed))


for _name in dir(base.SweepDeliversIt):   # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Sweep):
        setattr(Sweep, _name, None)

if __name__ == "__main__":
    unittest.main()
