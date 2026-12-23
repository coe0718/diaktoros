"""#3194: with ``kind_labels`` on, a review names the pull request's kind and the host labels it,
through the live ``RunBroker``. The host adds a kind label and never removes one."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import doctor, gh, kind_label, prompts, release_notes_entry  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.doctor import identity_checks  # noqa: E402
from diaktoros.run_supervisor import turn_prompts  # noqa: E402
from test_reviewer_verdict_only import VerdictOnlyBrokerTests as Base, HEAD, REPO  # noqa: E402

BODY = "looks fine\nNot verified: nothing"
LABELS = f"/repos/{REPO}/issues/7/labels"
COMMENTS = f"/repos/{REPO}/issues/7/comments"
EVERY = ("breaking", "enhancement", "Bug", "documentation", "internal", "P2")


class Line(unittest.TestCase):
    def test_the_line_is_read_and_taken_out(self):
        for line in ("Kind: fix", "**Kind:** fix", "- Kind: `fix`", "kind: Fix.", "## Kind: fix"):
            with self.subTest(line):
                self.assertEqual(kind_label.take(f"{BODY}\n{line}"), ("fix", BODY))
        self.assertEqual(kind_label.take(f"Kind: docs\n{BODY}\nKind: docs"), ("docs", BODY))

    def test_anything_else_names_none_and_changes_nothing(self):
        for extra in ("", "Kind:", "Kind: chore", "Kind: fix and docs", "What Kind: fix is this",
                      "Kind: fix\nKind: docs", "F1 [docs]: x.py:1: Kind: fix"):
            with self.subTest(extra):
                self.assertEqual(kind_label.take(f"{BODY}\n{extra}"), ("", f"{BODY}\n{extra}"))

    def test_the_labels_are_the_ones_release_notes_read(self):
        # Each kind's labels, read back by `hermes dk release`, are that kind.
        known = {label: kind for kind, labels in kind_label.LABELS.items() for label in labels}
        self.assertEqual(known, release_notes_entry._LABEL_KIND)

    def test_the_seat_is_told_every_kind_and_only_when_it_is_on(self):
        for kind in kind_label.LABELS:
            self.assertIn(f"`{kind}`", kind_label.PROMPT)
            self.assertIn(f"`{kind}`", kind_label.REFUSAL)
        self.assertNotIn("Kind:", prompts.ISOLATED_REVIEWER)
        for value, told in ((True, True), (False, False), (None, False), ("yes", False)):
            text = turn_prompts._standing_section({"kind_labels": value}, "reviewer", 50)
            self.assertIs(kind_label.PROMPT in text, told)
            self.assertIn("Your step budget", text)


class Broker(Base):
    """The base's tests run again here with the setting on and a kind in every review."""

    def setUp(self):
        super().setUp()
        self.loop["kind_labels"] = True
        self.on_pr, self.in_repo = [], list(EVERY)
        self.label_writes, self.read_fails, self.write = [], False, "ok"
        self.logged, self.comments, self.race = [], [], None
        for patch in (mock.patch.object(gh, "labels_read", side_effect=self.labels_read),
                      mock.patch.object(kind_label, "log", side_effect=self.logged.append)):
            patch.start()
            self.addCleanup(patch.stop)

    def arrives(self, when):
        """The moment ``when``: a person's label comes now, if ``race`` says so."""
        if self.race and self.race[0] == when:
            self.on_pr = [self.race[1]]

    def labels_read(self, loop):
        self.arrives("repository read")
        if self.in_repo is None:
            return None, "HTTP 500"
        return [{"name": name} for name in self.in_repo], ""

    def api(self, loop, path, method="GET", body=None, login=None):
        if method == "POST" and "/reviews" in path:
            self.arrives("review")
        if path == COMMENTS:
            self.comments.append((login, body["body"]))
            return None if self.write == "refused" else {"id": 5}
        if path.partition("?")[0] != LABELS:
            return super().api(loop, path, method, body, login)
        if method == "GET":
            if isinstance(self.read_fails, BaseException):
                raise self.read_fails
            return None if self.read_fails else [{"name": name} for name in self.on_pr]
        self.arrives("write")
        self.label_writes.append((login, body, len(self.posts)))
        if self.write == "budget":
            raise gh.GateBudgetExceeded("POST")
        if self.write == "refused":
            return None
        self.on_pr += body["labels"] if self.write == "ok" else []
        return [{"name": name} for name in self.on_pr]

    def send(self, server, verdict, body="reviewed\nNot verified: nothing"):
        return super().send(server, verdict, body if "Kind:" in body or body is BODY
                            else body + "\nKind: fix")

    def review(self, kind="fix", verdict="APPROVE"):
        server = self.start(broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"))
        return server, super().send(server, verdict, f"{BODY}\nKind: {kind}")

    def audited(self):
        path = self.root / "broker-audit.jsonl"
        return [json.loads(line)["operation"] for line in path.read_text().splitlines()]

    def test_a_pull_request_with_no_kind_label_gets_the_reviewers(self):
        for kind, label in (("fix", "Bug"), ("feature", "enhancement"), ("internal", "internal"),
                            ("docs", "documentation"), ("breaking", "breaking")):
            with self.subTest(kind):
                self.on_pr, self.label_writes = ["P2"], []
                self.posts.clear()
                _, got = self.review(kind)
                self.assertTrue(got["ok"], got)
                # As the reviewer, after the review, under the repository's own spelling.
                self.assertEqual(self.label_writes, [("review", {"labels": [label]}, 1)])
                self.assertIn("looks fine", self.posts[0]["body"])
                self.assertNotIn("Kind", self.posts[0]["body"])
        self.assertEqual(self.audited()[-2:], ["review", "labels"])

    def test_a_change_request_labels_it_too(self):
        server = self.start(broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"))
        got = super().send(server, "REQUEST_CHANGES",
                           "F1: src/lib.rs:2: wrong\nNot verified: nothing\nKind: fix")
        self.assertTrue(got["ok"], got)
        self.assertEqual(len(self.label_writes), 1)

    def test_a_kind_label_is_never_changed_and_a_disagreement_is_said(self):
        for there, kind, said in ((["bug"], "fix", None), (["Enhancement"], "internal", "`Enhancement`"),
                                  # Of several, the one the release notes sort by counts, though
                                  # another matches.
                                  (["bug", "internal"], "fix", "`internal`"),
                                  (["bug", "internal"], "internal", None),
                                  (["bug", "enhancement"], "fix", "`enhancement`"),
                                  (["docs", "bug"], "breaking", "`bug`")):
            with self.subTest(there=there, kind=kind):
                self.on_pr, self.label_writes = list(there), []
                self.posts.clear()
                _, got = self.review(kind)
                self.assertTrue(got["ok"], got)
                self.assertEqual((self.label_writes, self.on_pr), ([], there))
                body = self.posts[0]["body"]
                self.assertEqual("Kind" in body, said is not None)
                self.assertEqual(self.comments, [])                      # said once
                counted = release_notes_entry.entry(REPO, {"number": 7, "title": "x", "labels": [
                    {"name": name} for name in there]}, "")["kind"]
                self.assertEqual(said is None, counted == kind)
                if said:
                    self.assertIn(f"calls this pull request `{kind}`, and its label says {said}. "
                                  "The host never removes a kind label", body)
        gh.labels_read.assert_not_called()      # nothing to add: the repository's are not read

    def test_a_review_that_names_no_kind_is_refused_and_can_be_sent_again(self):
        server = self.start(broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"))
        for body in (BODY, BODY + "\nKind: chore", BODY + "\nKind: fix\nKind: docs"):
            refused = super().send(server, "APPROVE", body)
            self.assertFalse(refused["ok"])
            self.assertIn("one `Kind:` line", refused["error"])
        self.assertEqual((self.posts, self.label_writes), ([], []))
        self.assertTrue(super().send(server, "APPROVE", BODY + "\nKind: fix")["ok"])
        self.assertEqual(len(self.label_writes), 1)

    def test_nothing_about_a_label_stops_the_review(self):
        def no_label():
            self.in_repo = ["P2"]

        def unread_repo():
            self.in_repo = None

        def unread_pr():
            self.read_fails = True
        for name, make, writes, said in (
                ("the repository has no such label", no_label, 0, "has no bug label"),
                ("its labels can't be read", unread_repo, 0, "HTTP 500"),
                ("the pull request's can't be read", unread_pr, 0, "could not be read"),
                ("reading them raises", lambda: setattr(self, "read_fails", TimeoutError("slow")),
                 0, "not checked before the review: TimeoutError"),
                ("reading them spends the time budget", lambda: setattr(
                    self, "read_fails", gh.GateBudgetExceeded("GET")), 0, "GateBudgetExceeded"),
                ("refused", lambda: setattr(self, "write", "refused"), 1, "not labelled"),
                ("dropped", lambda: setattr(self, "write", "dropped"), 1, "did not keep the label"),
                ("out of time", lambda: setattr(self, "write", "budget"), 1, "GateBudget")):
            with self.subTest(name):
                self.on_pr, self.in_repo, self.read_fails, self.write = [], list(EVERY), False, "ok"
                self.posts.clear()
                self.logged.clear()
                self.label_writes = []
                make()
                server, got = self.review()
                self.assertEqual(got, {"ok": True, "result": {"accepted": True}})
                self.assertTrue(server.completed)
                self.assertEqual((len(self.posts), len(self.label_writes)), (1, writes))
                self.assertIn(said, " ".join(self.logged))
        self.assertEqual(self.audited()[-1], "labels_failed")

    def racing(self, theirs, when):
        """A review during which a person labels the pull request ``theirs``: while it is posted,
        while the host reads the repository's labels, or as the host's own write arrives."""
        self.on_pr, self.comments, self.label_writes = [], [], []
        self.posts.clear()
        self.race = (when, theirs)
        _, got = self.review()
        self.race = None
        self.assertTrue(got["ok"], got)
        self.assertNotIn("**Kind:**", self.posts[0]["body"])

    def test_a_label_that_comes_before_the_hosts_last_read_stops_its_write_and_is_told(self):
        for when in ("review", "repository read"):                  # #3369 review, F3 and F6
            for theirs, told in (("enhancement", True), ("bug", False)):
                with self.subTest(when=when, theirs=theirs):
                    self.racing(theirs, when)
                    self.assertEqual((self.on_pr, self.label_writes), ([theirs], []))
                    self.assertEqual(len(self.comments), int(told))
                    if told:
                        login, text = self.comments[0]
                        self.assertEqual(login, "review")
                        self.assertIn("calls this pull request `fix`, and its label says "
                                      "`enhancement`", text)
                        self.assertEqual(self.audited()[-1], "comment")

    def test_a_label_that_comes_as_the_host_writes_stands_beside_its_own_and_is_told(self):
        # GitHub has no "add only if none": the maintainer accepted this gap on #3194. Neither
        # label is removed, and it is said whichever of the two the release notes would count.
        for theirs in ("enhancement", "documentation"):
            with self.subTest(theirs):
                self.racing(theirs, "write")
                self.assertEqual(self.on_pr, [theirs, "Bug"])
                self.assertEqual((len(self.label_writes), len(self.comments)), (1, 1))
                self.assertIn(f"calls this pull request `fix`, and the host labelled it `Bug`. "
                              f"`{theirs}` was added at the same moment, so it has both.",
                              self.comments[0][1])
                self.assertEqual(self.audited()[-2:], ["labels", "comment"])
        self.racing("P2", "write")                                  # not a kind: nothing to say
        self.assertEqual((self.on_pr, self.comments), (["P2", "Bug"], []))

    def test_a_comment_that_is_refused_is_logged_and_the_review_stands(self):
        with mock.patch.object(kind_label, "note", return_value=""):
            self.on_pr, self.write = ["enhancement"], "refused"
            _, got = self.review()
        self.assertTrue(got["ok"], got)
        self.assertEqual((len(self.comments), len(self.posts)), (1, 1))
        self.assertIn("the comment on its kind was not posted", " ".join(self.logged))
        self.assertNotIn("comment", self.audited())

    def test_off_nothing_is_asked_read_or_written(self):
        self.loop["kind_labels"] = False
        self.read_fails = True
        server = self.start(broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"))
        self.assertTrue(super().send(server, "APPROVE", BODY)["ok"])
        _, got = self.review()
        self.assertTrue(got["ok"], got)
        self.assertIn("Kind: fix", self.posts[-1]["body"])                  # the seat's own words
        self.assertEqual((self.label_writes, self.logged), ([], []))

    def test_a_confirmed_receipt_is_labelled_and_an_unconfirmed_one_is_not(self):
        _, scope = self.receipt_scope()
        self.assertTrue(super().send(self.start(scope), "APPROVE", BODY + "\nKind: fix")["ok"])
        self.assertEqual(len(self.label_writes), 1)

    def test_an_unconfirmed_review_is_not_labelled(self):
        self.mode = "readback-mismatch"
        _, scope = self.receipt_scope()
        self.assertFalse(super().send(self.start(scope), "APPROVE", BODY + "\nKind: fix")["ok"])
        self.assertEqual(self.label_writes, [])

    def test_a_no_write_review_names_it_and_writes_nothing(self):
        server = broker_ipc.RunBroker(self.loop, broker_ipc.RunScope(
            REPO, 7, HEAD, "reviewer", "fix-7"), self.root, no_write=True)
        server.__enter__()
        thread = broker_ipc.serve_in_thread(server)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.close)
        self.assertFalse(super().send(server, "APPROVE", BODY)["ok"])
        self.assertTrue(super().send(server, "APPROVE", BODY + "\nKind: fix")["ok"])
        self.assertEqual((self.posts, self.label_writes), ([], []))
        self.assertEqual(server.recorded[-1]["body"], BODY)


class Doctor(unittest.TestCase):
    def check(self, names, offline=False, **loop):
        answer = (None, "HTTP 500") if names is None else ([{"name": n} for n in names], "")
        with mock.patch.object(gh, "labels_read", return_value=answer):
            return identity_checks.check_kind_labels({"repo": REPO, "kind_labels": True, **loop},
                                                     offline)

    def test_a_label_the_repository_lacks_is_named(self):
        self.assertIsNone(self.check([], kind_labels=False))
        self.assertEqual(self.check(EVERY).status, doctor.VERIFIED)
        self.assertEqual(self.check(["breaking-change", "feature", "bug", "docs", "internal"]).status,
                         doctor.VERIFIED)
        got = self.check(["bug", "documentation", "enhancement"])
        self.assertEqual(got.status, doctor.MISMATCH)
        self.assertIn("has no breaking, internal label", got.detail)
        for unknown in (self.check(None), self.check(EVERY, offline=True)):
            self.assertEqual(unknown.status, doctor.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
