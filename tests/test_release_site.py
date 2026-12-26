#!/usr/bin/env python3
"""``hermes dk release --format site``: the data of the website's "New in" section (#3438)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import importlib.util
import io
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History, sha  # noqa: E402
from diaktoros import gh, release_notes, run_supervisor, selftest  # noqa: E402
from diaktoros.cli import release_command  # noqa: E402
from diaktoros.release_notes_entry import NOTE_MAX  # noqa: E402

LOOP = {"repo": REPO, "id": "w", "read_token": "reader-bot"}
HIGH = ["release-highlight", "enhancement"]
TOKEN = "ghp_" + "a1B2" * 9
LEDGER_GAP = "no run ledger"


class Site(unittest.TestCase):
    def setUp(self):
        self.h, self.methods = History(), set()

    def request(self, loop, path, method="GET", body=None, login=None):
        self.methods.add((method, body))
        data, error = self.h.get(path)
        return mock.Mock(data=data, error=error)

    def run_cli(self, *argv) -> str:
        parser, out = argparse.ArgumentParser(), io.StringIO()
        release_command.add_release(parser.add_subparsers())
        args = parser.parse_args(["release", "--since", TAG, "--format", "site", *argv])
        with mock.patch.object(release_command, "_one_loop", return_value=LOOP), \
                mock.patch.object(gh, "request", self.request), \
                mock.patch.object(run_supervisor, "production_ledger", return_value=None), \
                contextlib.redirect_stdout(out):
            self.assertEqual(args.func(args), 0)
        return out.getvalue()

    def site(self, *argv) -> dict:
        data = json.loads(self.run_cli(*argv))
        data["gaps"] = [gap for gap in data["gaps"] if not gap.startswith(LEDGER_GAP)]
        return data

    def note(self, body: str) -> tuple:
        """The note read from one highlight's description, and the gaps about it."""
        self.h = History()
        self.h.pull(1, "try: a step", labels=HIGH, body=body)
        data = self.site()
        return data["highlights"][0]["note"], data["gaps"]

    def test_the_file_for_a_range_with_highlights(self):
        self.h.pull(3, "try: no loop needed", labels=HIGH, author="Acme",
                    body="Release note: Try it on one pull request first.\n\nCloses #2.")
        self.h.pull(1, "gate: a rule", labels=["release-highlight", "bug"])
        self.h.pull(4, "fix: a bug", labels=["bug"], body="Release note: not a highlight")
        self.h.pull(5, "docs: a page")
        data = self.site()
        self.assertEqual(data.pop("highlights"), [
            {"number": 1, "url": f"https://github.com/{REPO}/pull/1", "title": "gate: a rule",
             "note": None, "by": {"login": "alice", "who": "outside",
                                  "why": "the author is neither the loop's account nor a maintainer's"}},
            {"number": 3, "url": f"https://github.com/{REPO}/pull/3", "title": "try: no loop needed",
             "note": "Try it on one pull request first.",
             "by": {"login": "Acme", "who": "maintainer", "why": "the author is a maintainer's "
                    "account: the maintainer, or an agent working as them"}}])
        head = self.h.commits[-1]["sha"]
        self.assertEqual(data, {
            "version": None, "headline": "", "since": TAG, "released": None, "url": None,
            "notes_url": f"https://github.com/{REPO}/compare/{TAG}...{head}", "cards": 4,
            "counts": {"feature": 1, "fix": 2, "docs": 1}, "gaps": []})
        self.assertEqual(self.methods, {("GET", None)})
        text = self.run_cli()
        self.h.listing_order = [4, 1, 5, 3]                  # GitHub lists them another way
        self.assertEqual(self.run_cli(), text)

    def test_a_tag_to_end_at_is_the_version(self):
        self.h.pull(1, "a", labels=HIGH)
        self.h.releases["v1.1.0"] = {"published_at": "2026-12-10T00:00:00Z"}
        self.h.tags = dict.fromkeys(("v1.1.0", "v1.2.0", "v1.2.0-rc1"))
        page = f"https://github.com/{REPO}/releases/tag/"
        for ref, version, released in (("v1.1.0", "v1.1.0", "2026-12-10"), ("v1.2.0", "v1.2.0", None),
                                       ("v1.2.0-rc1", None, None), ("main", None, None),
                                       ("v1.3.0", None, None)):        # a branch of that name (#3450)
            data = self.site("--to", ref)
            self.assertEqual((data["version"], data["released"], data["url"]),
                             (version, released, page + ref if version else None), ref)

    def test_a_branch_with_the_name_of_a_tag_elsewhere_is_not_the_version(self):
        # Review of #3439, F3: v1.2.0 is a tag at the range's start and a branch that went on.
        self.h.pull(1, "a", labels=HIGH)
        self.h.tags = {"v1.2.0": sha(1)}
        self.h.releases["v1.2.0"] = {"published_at": "2026-12-10T00:00:00Z"}
        self.h.default_branch = "v1.2.0"
        for argv in ((), ("--to", "v1.2.0")):
            data = self.site(*argv)
            self.assertEqual((data["version"], data["released"], data["url"]), (None, None, None))
            self.assertIn(f"/compare/{TAG}...{self.h.commits[-1]['sha']}", data["notes_url"])
            self.assertEqual(len(data["gaps"]), 1)
            self.assertIn("do not end at the tag v1.2.0 but at", data["gaps"][0])

    def test_a_default_branch_at_the_tag_of_its_name_has_that_releases_date(self):
        # #3476: with no `--to` the version was given and its published release was not read.
        self.h.pull(1, "a", labels=HIGH)
        self.h.default_branch, self.h.tags = "v1.2.0", {"v1.2.0": self.h.commits[-1]["sha"]}
        for release, released in (({"published_at": "2026-12-10T00:00:00Z"}, "2026-12-10"),
                                  ({"published_at": "2026-12-10T00:00:00Z", "prerelease": True}, None),
                                  (None, None)):             # a tag with no release is no gap
            self.h.releases = {**self.h.releases, "v1.2.0": release}
            if release is None:
                del self.h.releases["v1.2.0"]
            for argv in ((), ("--to", "v1.2.0")):
                data = self.site(*argv)
                self.assertEqual((data["version"], data["released"], data["gaps"]),
                                 ("v1.2.0", released, []), (release, argv))
        self.h.fail = {"/releases/tags/v1.2.0": f"HTTP 502 {TOKEN}"}
        for argv in ((), ("--to", "v1.2.0")):
            data = self.site(*argv)
            self.assertEqual((data["version"], data["released"], data["gaps"]), ("v1.2.0", None, [
                "the release for v1.2.0 could not be read (HTTP 502 [REDACTED]): whether it is "
                "published is not known"]), argv)

    def test_a_target_that_could_not_be_asked_about_is_a_gap(self):
        self.h.fail = {"/commits/tags/v1.2.0": f"HTTP 502 {TOKEN}"}
        data = self.site("--to", "v1.2.0")
        self.assertEqual((data["version"], data["gaps"]),
                         (None, ["whether v1.2.0 is a tag could not be read (HTTP 502 [REDACTED])"]))

    def test_no_other_format_asks_whether_the_target_is_a_tag(self):
        # Review of #3439, F2: that read failing put a gap in the Markdown draft.
        for flags in (("--format", "markdown"), ("--format", "release"), ("--format", "json"),
                      ("--format", "markdown", "--announce")):
            self.h.fail, self.h.asked = {}, []
            sound = self.run_cli("--to", "v1.2.0", *flags)
            self.assertNotIn(f"/repos/{REPO}/commits/tags/v1.2.0", self.h.asked)
            self.h.fail = {"/commits/tags/v1.2.0": "HTTP 502"}
            self.assertEqual(self.run_cli("--to", "v1.2.0", *flags), sound, flags)
        self.h.fail, self.h.asked = {}, []
        self.site("--to", "main")                            # nor for a name like no version
        self.assertNotIn(f"/repos/{REPO}/commits/tags/main", self.h.asked)

    def test_no_highlight_is_an_empty_list_and_no_gap(self):
        self.h.pull(1, "a", body="Release note: x")
        data = self.site("--site-cards", "2")
        self.assertEqual((data["highlights"], data["gaps"], data["cards"]), ([], [], 2))
        for cards in ("-1", "5", "x"):
            with self.subTest(cards=cards), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.run_cli("--site-cards", cards)

    def test_a_reverted_highlight_is_not_in_the_file(self):
        self.h.pull(1, "a", labels=HIGH, body="Release note: gone")
        self.h.pull(2, "b", body="Reverts #1")
        data = self.site()
        self.assertEqual((data["highlights"], data["counts"]), ([], {}))

    def test_250_pull_requests_leave_every_highlight_in_the_file(self):
        for n in range(1, 251):
            self.h.pull(n, f"fix: {n}", labels=["bug", "release-highlight"] if n <= 12 else ["bug"],
                        body="Release note: why.")
        data = self.site()
        self.assertEqual(([e["number"] for e in data["highlights"]], data["counts"], data["gaps"]),
                         (list(range(1, 13)), {"fix": 250}, []))

    def test_the_launch_page_renders_the_file(self):
        path = pathlib.Path(__file__).resolve().parents[1] / "docs/site/render-release.py"
        spec = importlib.util.spec_from_file_location("render_release_for_site", path)
        page = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(page)
        for n in range(1, 13):
            self.h.pull(n, f"fix: {n}", labels=["bug", "release-highlight"], body="Release note: <b>why</b>.")
        self.h.tags["v1.1.0"] = None
        with mock.patch.object(page, "REPO_URL", f"https://github.com/{REPO}"):
            html = page.section(self.site("--to", "v1.1.0"))
        self.assertEqual((html.count("<article"), html.count("&lt;b&gt;why&lt;/b&gt;.")), (4, 4))
        self.assertIn("New in v1.1.0", html)
        self.assertIn("12 fixes.", html)
        self.assertIn(">and 2 more</a>", html)

    def test_where_a_note_is_read(self):
        for body in ("Release note: One  line.", "Closes #9.\n\nRelease note:One line.\nMore.",
                     "**Release note:** One line.", "release note: One line.\n\nRelease note: two.",
                     "a `span`\nRelease note: One line.\n```\nx\n```", "> q\n\nRelease note: One line.",
                     "- a\n- b\n\nRelease note: One line.", "-not a list\nRelease note: One line."):
            with self.subTest(body=body):
                self.assertEqual(self.note(body), ("One line.", []))
        for body in ("", "Nothing here.", "See the release note: it is long.", "- the release note: x",
                     "1. Release note:", "The release note is long.", "Release note:\n\nx"):
            with self.subTest(body=body):
                self.assertEqual(self.note(body), (None, []))

    def test_a_line_that_may_be_an_example_is_not_read_and_the_gaps_say_so(self):
        for body in ("> Release note: x", "> quoted\nRelease note: x", "```\nRelease note: x\n```",
                     "~~~\ncode\n~~~\nRelease note: x", "    Release note: x", "\tRelease note: x",
                     "<!--\nRelease note: x\n-->", "a `span\nRelease note: x`", "- Release note: x",
                     "- item\n  Release note: x", "1. item\nmore\nRelease note: x",
                     "- item\n\n  Release note: x", " Release note: x", "1. Release note: x", "12) Release note: x", "- [x] Release note: x",
                     "a. Release note: x", "> 1. Release note: x", "**Release note**: x",
                     "<b>Release note:</b> x", "<p class=note>Release note: x", "Release notes: x",
                     "<details>\nRelease note: x\n</details>"):
            with self.subTest(body=body):
                note, gaps = self.note(body)
                self.assertIsNone(note)
                self.assertEqual(len(gaps), 1, gaps)
                self.assertTrue(gaps[0].startswith("#1 has a `Release note:` line that was not read"))

    def test_a_long_note_is_cut_and_one_that_goes_on_below_is_named(self):
        word = "word "
        exact = (word * 60)[:NOTE_MAX - 1].rstrip()
        self.assertEqual(self.note(f"Release note: {exact}")[1], [])
        note, gaps = self.note("Release note: " + word * 60)
        self.assertLessEqual(len(note), NOTE_MAX)
        self.assertTrue(note.endswith(" word\u2026"))
        self.assertIn("over 280 characters and was cut", gaps[0])
        note, gaps = self.note("Release note: " + "x" * 400)         # nowhere to cut (#3451)
        self.assertEqual((len(note), note[-2:], len(gaps)), (NOTE_MAX, "x\u2026", 1))
        note, gaps = self.note("Release note: it goes\non below.")
        self.assertEqual(note, "it goes")
        self.assertIn("may go on below", gaps[0])
        self.assertEqual(self.note("Release note: no stop\n\nMore.")[1], [])

    def test_markup_is_kept_as_typed_and_a_secret_is_not(self):
        self.assertEqual(self.note('Release note: <b>x</b> & "y" `z`.')[0], '<b>x</b> & "y" `z`.')
        # Where the cut falls inside it, half a secret must not be left.
        for lead in (0, NOTE_MAX - 20):
            note = self.note("Release note: " + "x" * lead + " " + TOKEN + " end.")[0]
            self.assertNotIn(TOKEN[:12], note)

    def test_the_whole_changelog_does_not_change_for_a_note(self):
        from diaktoros import release_notes_public, release_notes_text
        made = []
        for body in ("", "Release note: x " + "y" * 400, "> Release note: x"):
            self.h = History()
            self.h.pull(1, "a", labels=HIGH, body=body)
            data = release_notes.collect(LOOP, None, TAG, None, self.h.get, selftest.Redactor())
            made.append((release_notes_text.markdown(data), release_notes_public.release(data)))
        self.assertEqual(made[0], made[1])
        self.assertEqual(made[0], made[2])


if __name__ == "__main__":
    unittest.main()
