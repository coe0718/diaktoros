"""What a recorded decline reads as: ``explain``, the supervisor's write record, the notice's label.

#1526 and #2034: a declined CI fix or conflict resolution is named at its head by ``explain``.
#2670: a decline counts only once its answers comment was or may have been posted (a
``fixer_answers`` row that is not 'denied'), so a row a failed withdrawal left behind counts for
nothing. #2667, #2669, #2671: a conflict decline is labelled and recorded as one, not as a CI fix.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from diaktoros import ci_decline, explain, observer, prompts, routes, run_supervisor
from diaktoros.run_supervisor import Supervisor
from diaktoros.state import LoopState, ledger

import _ledger_guard

setUpModule, tearDownModule = _ledger_guard.module_home()

REPO, HEAD = "acme/widgets", "a" * 40
WHY = "`tests/file_sizes.py` fails: one file is over its limit, and nothing else fails.\n"


def declined(db, kind, answers="posted"):
    """A fixer run at HEAD with a recorded decline of ``kind`` and, unless ``answers`` is None,
    its answers comment's record in that state. Returns the run id."""
    sup = Supervisor(db)
    sup.enqueue("fix", REPO, 7, HEAD, "fixer")
    run_id = sup.get("fix")["id"]
    ci_decline.record(db, run_id, REPO, 7, HEAD, kind, WHY)
    if answers is not None:
        with ledger.connect(db) as con:
            con.execute("INSERT INTO fixer_answers(run_id,repo,pr,base,head,body,state,created,"
                        "updated) VALUES(?,?,7,?,?,'x',?,0,0)", (run_id, REPO, HEAD, HEAD, answers))
    return run_id


def explained(db, head=HEAD):
    """``explain``'s blockers for #7 at ``head``, read from the ledger ``db``."""
    c = types.SimpleNamespace(pr={}, state="open", repo=REPO, number=7, head=head,
                              short=head[:7], blockers=[])
    with mock.patch.object(explain.config, "host_path", return_value=db), \
            mock.patch.multiple(explain, _read_blockers=mock.DEFAULT,
                                _gate_blockers=mock.DEFAULT, _run_blockers=mock.DEFAULT):
        explain._blockers(c)
    return c.blockers


def records(db, run_id):
    with Supervisor(db)._connect() as con:
        return run_supervisor.write_records(con, run_id)


class Reports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "runs.sqlite"

    def test_explain_names_the_decline_at_its_head_only(self):
        declined(self.db, "size-limit")
        [line] = explained(self.db)
        self.assertIn(f"the CI fix at head {HEAD[:7]} was declined (size-limit)", line)
        self.assertIn(ci_decline.KINDS["size-limit"], line)
        self.assertEqual(explained(self.db, "b" * 40), [])     # a new head: nothing declined
        self.assertIsNone(ci_decline.at_head(self.db.parent / "gone.sqlite", REPO, 7, HEAD))

    def test_explain_names_a_conflict_decline_at_its_head_only(self):
        declined(self.db, "needs-a-person")
        [line] = explained(self.db)
        self.assertIn(f"the conflict resolution at head {HEAD[:7]} was declined "
                      "(needs-a-person)", line)
        self.assertIn(ci_decline.KINDS["needs-a-person"], line)
        self.assertIn("waits for a person to merge the base", line)
        self.assertEqual(explained(self.db, "b" * 40), [])

    def test_a_decline_never_posted_is_no_decline_even_with_its_row_left(self):
        # #2670: 'denied' (authorization refused) or no answers row at all ('unrecorded') means
        # no POST was made. A row ``forget`` could not delete must not read as a decline.
        for answers in ("denied", None):
            for kind in ("size-limit", "needs-a-person"):
                with self.subTest(answers=answers, kind=kind):
                    self.setUp()
                    run_id = declined(self.db, kind, answers)
                    self.assertIsNone(ci_decline.at_head(self.db, REPO, 7, HEAD))
                    self.assertEqual(explained(self.db), [])
                    self.assertIsNone(records(self.db, run_id))

    def test_the_write_record_names_the_kind_of_decline(self):
        # #2671: a conflict decline is not a CI-fix decline, and an unknown POST outcome is
        # still one (#2036).
        for kind, said in (("size-limit", "CI-fix decline recorded"),
                           ("not-this-pr", "CI-fix decline recorded"),
                           ("needs-a-person", "conflict-resolution decline recorded")):
            for answers in ("posting", "posted", "uncertain"):
                with self.subTest(kind=kind, answers=answers):
                    self.setUp()
                    self.assertEqual(records(self.db, declined(self.db, kind, answers)), said)

    def test_a_decline_left_unposted_is_replaced_by_the_runs_next_one(self):
        # #2670: a re-armed run (or a retried request) declines again after a withdrawal failed.
        run_id = declined(self.db, "size-limit", None)
        ci_decline.record(self.db, run_id, REPO, 7, HEAD, "not-this-pr", WHY)
        with ledger.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT kind FROM declines").fetchall(),
                             [("not-this-pr",)])
            con.execute("INSERT INTO fixer_answers(run_id,repo,pr,base,head,body,state,created,"
                        "updated) VALUES(?,?,7,?,?,'x','posted',0,0)", (run_id, REPO, HEAD, HEAD))
        with self.assertRaises(sqlite3.IntegrityError):  # one that may have posted is never replaced
            ci_decline.record(self.db, run_id, REPO, 7, HEAD, "size-limit", WHY)

    def test_the_notice_is_urgent_and_labelled(self):
        self.assertIn("ci_declined", observer.EVENTS)
        self.assertTrue(observer.is_urgent("ci_declined"))
        self.assertIn("ci_declined", observer.LABEL)
        self.assertIn("ci_declined", observer.EMOJI)

    def test_the_ci_fix_prompt_says_how_to_decline_and_no_longer_to_just_say_so(self):
        text = prompts.ISOLATED_CI_FIX
        for kind in ci_decline.KINDS:
            if kind in ci_decline.CONFLICT_KINDS:     # a conflict turn's only (#2034)
                self.assertNotIn(f"--decline {kind}`", " ".join(text.split()))
                continue
            self.assertIn(f"--decline {kind}`", " ".join(text.split()))
        self.assertNotIn("do not push: say so in your summary", text)
        self.assertNotIn("do not push: say in your summary", " ".join(text.split()))
        check = prompts.fixer_check_section({"fixer_check": "make check"}, ci_fix=True)
        self.assertIn("don't publish: decline it (step 2 above)", check)


class Label(unittest.TestCase):
    """#2667, #2669, #2671: the notice's label says which kind of turn declined, from the kind."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        subs = pathlib.Path(tmp.name) / "subscriptions.json"
        env = mock.patch.dict("os.environ", {"DIAKTOROS_SUBS": str(subs)})
        env.start()
        self.addCleanup(env.stop)
        self.loop = {"id": "feed", "repo": REPO, "state_dir": tmp.name,
                     "host": "https://owner.example",
                     "observer": {"route": "feed-observe", "profile": "default",
                                  "deliver": "telegram"}}
        subs.write_text(json.dumps({"feed-observe": {"host": "https://owner.example",
                                                     "secret": "s",
                                                     **observer.route_contract(self.loop)}}))

    def sent(self, kind, run_id):
        with mock.patch.object(routes, "fire", return_value=True) as fire:
            ci_decline.notify(self.loop, 7, HEAD, run_id, kind, WHY)
        (call,) = fire.call_args_list
        return call.args[2]["_observer"]["message"].splitlines()[0]

    def test_each_kind_is_labelled_as_what_it_declined(self):
        for kind, label in (("size-limit", "CI fix declined, no push"),
                            ("not-this-pr", "CI fix declined, no push"),
                            ("needs-a-person", "conflict resolution declined, no push")):
            with self.subTest(kind=kind):
                line = self.sent(kind, f"run-{kind}")
                self.assertIn(f"`{HEAD[:7]}` {label} — declined ({kind}): ", line)
        entries = json.loads(LoopState(self.loop).observations.read_text())["entries"]
        self.assertEqual(sorted(e["outcome_kind"] for e in entries.values()),
                         ["ci", "ci", "conflict"])

    def test_the_kind_is_required_and_only_ci_or_conflict(self):
        key = lambda kind: observer.key_for(self.loop, 7, HEAD, "ci_declined", "r", kind)  # noqa: E731
        self.assertNotEqual(key("ci"), key("conflict"))
        for bad in ("", "needs-a-person"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                key(bad)


if __name__ == "__main__":
    unittest.main()
