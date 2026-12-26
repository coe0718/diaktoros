"""tools/site_launch.py: the redesigned page waits for Hermes's catalog, launches once, stays.

Every answer from outside is faked at ``fetch``; git is a real repository in a temp folder.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import site_launch as sl  # noqa: E402

LIVE, SITE = "https://site.test/launch.json", "https://site.test/"
STATE = {"version": "0.8.0", "launched": False}
OLD = '<article id="panel-triage"></article>'
NEW = ('<section id="try" data-launch hidden></section><p id="try-link" data-launch hidden>x</p>'
       '<div id="history-viewer" hidden></div>')


def feed(version, repo=sl.REPO, name=sl.NAME):
    return json.dumps({"entries": [{"name": "other", "version": "9.9.9", "repo": "https://x.test/y"},
                                   {"name": name, "version": version, "repo": repo}],
                       "removed": []}).encode()


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "docs/site").mkdir(parents=True)
        self.asked = []
        self.answers = {LIVE: None, SITE: OLD.encode(), sl.ENTRY: b'version: "0.7.0"\n', sl.FEEDS[0]: feed("0.7.0"),
                        sl.FEEDS[1]: feed("0.7.0")}
        self.enterContext(mock.patch.object(sl, "fetch", self.fetch))

    def fetch(self, url):
        self.asked.append(url)
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.test", "-c",
                        "commit.gpgsign=false", *args], cwd=self.root, check=True, capture_output=True)

    def put(self, message, **files):
        for name, text in files.items():
            (self.root / "docs/site" / name.replace("_", ".")).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def history(self, merge=True):
        """main with the old page, then the redesign as a merge commit (or a squash), then more."""
        self.git("init", "-q", "-b", "main")
        self.put("old", index_html=OLD, history_js="old", stats_js="v1")
        if merge:
            self.git("checkout", "-q", "-b", "redesign")
        self.put("new", index_html="half", history_js="new")
        self.put("new, done", index_html=NEW, launch_json=json.dumps(STATE), home_js="new")
        if merge:
            self.git("checkout", "-q", "main")
            self.put("meanwhile", index_html=OLD + "fixed")
            self.git("merge", "-q", "--no-ff", "-X", "theirs", "redesign", "-m", "merge")
        self.put("later", stats_js="v2")

    def page(self):
        return (self.root / sl.PAGE).read_text()

    def stage(self, now=False):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            sl.stage(self.root, dict(STATE), LIVE, now)
        return said.getvalue()

    def launched(self):
        return json.loads((self.root / sl.STATE).read_text())["launched"]


class Stage(Case):
    def test_held_it_publishes_the_page_main_had_just_before_the_merge(self):
        self.history()
        self.stage()
        self.assertEqual(self.page(), OLD + "fixed")
        self.assertEqual((self.root / "docs/site/history.js").read_text(), "old")
        self.assertEqual((self.root / "docs/site/stats.js").read_text(), "v2")   # not rolled back
        self.assertFalse(self.launched())

    def test_the_catalog_serving_the_release_launches_and_unhides_only_what_is_marked(self):
        for version in ("0.8.0", "v0.8.0", "0.8.1", "0.10.0"):
            with self.subTest(version):
                (self.root / sl.PAGE).write_text(NEW)
                self.answers[sl.FEEDS[0]] = feed(version)
                self.stage()
                self.assertTrue(self.launched())
                self.assertEqual(re.findall(r'id="([\w-]+)"[^>]* hidden', self.page()), ["history-viewer"])
                self.assertIn('id="try" data-launch>', self.page())

    def test_once_published_as_launched_it_stays_whatever_the_catalog_says(self):
        (self.root / sl.PAGE).write_text(NEW)
        self.answers[LIVE] = json.dumps({**STATE, "launched": True}).encode()
        self.answers[sl.FEEDS[0]] = self.answers[sl.FEEDS[1]] = sl.Unknown("down")
        self.stage()
        self.assertTrue(self.launched())
        self.assertEqual(self.asked, [LIVE])

    def test_a_person_can_launch_without_the_catalog(self):
        (self.root / sl.PAGE).write_text(NEW)
        self.stage(now=True)
        self.assertTrue(self.launched())
        self.assertEqual(self.asked, [])

    def test_an_unreadable_catalog_holds_and_an_unreadable_site_changes_nothing(self):
        self.history()
        self.answers[sl.FEEDS[0]] = self.answers[sl.FEEDS[1]] = sl.Unknown("down")
        self.assertIn("::warning::", self.stage())
        self.assertEqual(self.page(), OLD + "fixed")
        broken = (sl.Unknown("503"), b"<html>", b"{}", b"[]", b'{"launched": null}',
                  b'{"launched": "true"}', b'{"launched": 1}', b'{"launched": 0}')
        for state, live in [(answer, OLD.encode()) for answer in broken] + [
                (state, live) for state in (None, json.dumps(STATE).encode())
                for live in (None, sl.Unknown("503"), b"", b"<h1>Down for maintenance</h1>",
                             (OLD + NEW).encode())]:
            self.answers.update({LIVE: state, SITE: live})
            (self.root / sl.PAGE).write_text(NEW)
            with self.assertRaises(sl.Unknown):
                self.stage()
            self.assertEqual(self.page(), NEW)

    def test_a_launched_page_stays_when_the_published_state_is_lost_or_wrong(self):
        # Launched by hand, so the catalog is still behind (#3435 review F1).
        (self.root / sl.PAGE).write_text(NEW)
        self.stage(now=True)
        live = self.page().encode()
        for state in (None, json.dumps(STATE).encode()):
            with self.subTest(state=state):
                (self.root / sl.PAGE).write_text(NEW)
                (self.root / sl.STATE).write_text(json.dumps(STATE))
                self.answers.update({LIVE: state, SITE: live})
                self.stage()
                self.assertTrue(self.launched())
                self.assertEqual(self.page().encode(), live)
                self.assertIn("launched already", sl.watch(STATE, LIVE))

    def test_a_page_it_could_not_recognize_next_time_is_not_held(self):
        self.git("init", "-q", "-b", "main")
        self.put("no mark", index_html="something else", history_js="old")
        self.put("redesign", index_html=NEW, history_js="new", launch_json=json.dumps(STATE))
        with self.assertRaisesRegex(SystemExit, "not the page from before the redesign"):
            self.stage()

    def test_a_squash_merge_holds_too(self):
        self.git("init", "-q", "-b", "main")
        self.put("old", index_html=OLD, history_js="old")
        self.put("redesign", index_html=NEW, history_js="new", launch_json=json.dumps(STATE))
        self.stage()
        self.assertEqual(self.page(), OLD)

    def test_the_repositorys_own_page_has_both_marked_parts(self):
        (self.root / sl.PAGE).write_text((ROOT / sl.PAGE).read_text())
        self.assertIn("launched: 2 parts", self.stage(now=True))
        self.assertIn(sl.NEW_MARK, self.page().encode())           # launched, it is told by its mark
        self.assertNotIn(sl.OLD_MARK, self.page().encode())
        for part in ("try", "try-link"):
            self.assertRegex(self.page(), rf'id="{part}"[^>]* data-launch>')
        self.assertEqual(json.loads((ROOT / sl.STATE).read_text())["launched"], False)


class Catalog(Case):
    def test_versions_compare_as_numbers_and_a_prerelease_is_not_the_release(self):
        for version, want in (("0.8.0", True), ("0.10.0", True), ("1.0.0", True), ("0.7.9", False),
                              ("0.8.0-rc1", False), ("", False), (None, False), (8, False)):
            self.assertEqual(sl.reached(version, "0.8.0"), want, version)

    def test_only_this_repositorys_entry_counts(self):
        for answer, want in ((feed("0.8.0"), True), (feed("0.8.0", repo=sl.REPO + ".git"), True),
                             (feed("0.8.0", repo="https://github.com/x/diaktoros"), False),
                             (feed("0.8.0", name="diaktoros2"), False)):
            self.answers[sl.FEEDS[0]] = answer
            self.assertEqual(sl.served("0.8.0"), want)

    def test_the_second_feed_answers_when_the_first_cannot(self):
        self.answers[sl.FEEDS[1]] = feed("0.8.0")
        for first in (sl.Unknown("503"), None, b"not json", b"[]"):
            self.answers[sl.FEEDS[0]] = first
            self.assertTrue(sl.served("0.8.0"), first)

    def test_watch_says_ready_only_when_the_feed_serves_it_and_the_site_is_held(self):
        self.assertIn("not at 0.8.0 yet", sl.watch(STATE, LIVE))
        self.assertNotIn(sl.FEEDS[0], self.asked)                 # the large file is not asked for
        self.answers[sl.ENTRY] = b"name: diaktoros\nversion: '0.8.0'\n"
        self.assertIn("live feed does not serve it yet", sl.watch(STATE, LIVE))
        self.answers[sl.FEEDS[0]] = feed("0.8.0")
        self.assertEqual(sl.watch(STATE, LIVE), "ready")
        self.answers[LIVE] = b'{"launched": true}'
        self.assertIn("launched already", sl.watch(STATE, LIVE))
        self.answers[LIVE] = sl.Unknown("503")
        self.assertIn("not now", sl.watch(STATE, LIVE))


class Workflows(unittest.TestCase):
    def test_the_deploy_stages_before_it_renders_and_may_fail(self):
        text = (ROOT / ".github/workflows/deploy-site.yml").read_text()
        stage = text.index("tools/site_launch.py stage")
        self.assertLess(text.index("docs/site/build-data.py --previous"), stage)
        self.assertLess(stage, text.index("run: python3 docs/site/render-stats.py"))
        self.assertIn("fetch-depth: 0", text)
        step = text[text.rindex("- name:", 0, stage):text.index("- name:", stage)]
        self.assertNotIn("continue-on-error", step)

    def test_the_watch_only_starts_the_deploy(self):
        text = (ROOT / ".github/workflows/site-launch.yml").read_text()
        self.assertEqual(re.findall(r"gh workflow run (\S+)", text), ["deploy-site.yml"])
        self.assertNotRegex(text, r"contents: write|pull-requests|git push|gh pr")
        self.assertIn('[ "$said" = ready ]', text)


if __name__ == "__main__":
    unittest.main()
