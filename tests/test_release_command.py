#!/usr/bin/env python3
"""``hermes dk release``: the draft as text, and that making it writes nothing (#3154)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import hashlib
import io
import json
import pathlib
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_stats as ts  # noqa: E402
from release_fixture import REPO, TAG, History  # noqa: E402
from diaktoros import gh, release_notes_text, run_supervisor, selftest  # noqa: E402
from diaktoros.cli import release_command  # noqa: E402
from diaktoros.release_notes_public import release as public  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

LOOP = {"repo": REPO, "id": "w", "fixers": ["fix-bot"], "operator_agents": ["drey-agent"],
        "read_token": "reader-bot"}
PRIVATE = "a finding's text that stays in the ledger"
TOKEN = "ghp_" + "a1B2" * 9

EXPECTED = f"""# Draft release notes: {REPO} since {TAG}

- Since: `{TAG}`, a published release (2026-11-24).
- To: `main` at `0000000`, not a published release: this is a draft, and nothing was tagged or published.
- 5 pull requests, 2 more reverted within the range, 1 direct commit.
- By kind: 1 breaking change, 2 features, 1 fix, 1 other change.
- Loop turns on these: 2 review, 1 fix.
- Outside contributors: @alice.

## Breaking changes (1)
- config!: rename a key ([#6](https://github.com/{REPO}/pull/6)) · @alice

## Features (2)
- wizard: a step ([#1](https://github.com/{REPO}/pull/1)) · @alice
- report: a new section ([#2](https://github.com/{REPO}/pull/2)) · @drey-agent · loop turns: 2 review, 1 fix

## Fixes (1)
- [backport] gate: hold ([#5](https://github.com/{REPO}/pull/5)) · @alice · backport of #90

## Other changes (1)
- [REDACTED] in a title ([#7](https://github.com/{REPO}/pull/7)) · author not read

## Reverted within the range (2)
- fix: a bug ([#3](https://github.com/{REPO}/pull/3)) · @alice · reverted by #4
- Revert "fix: a bug" ([#4](https://github.com/{REPO}/pull/4)) · @alice · reverts #3

## Direct commits (1)
- `0000000` typo fix · @bob

## Who made the changes
- The loop's agents: 1 (@drey-agent 1). Told by: the author is one of the loop's agent accounts.
- Outside contributors: 3 (@alice 3). Told by: the author is neither the loop's account nor a maintainer's.
- Unattributed: 1 (@? 1). Told by: no author was read.

## Gaps
- none: everything in the range was read
"""


class Command(ts.Ledger):
    for _name in [n for n in dir(ts.Ledger) if n.startswith("test")]:      # not its base's
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.h, self.methods = History(), []
        self.h.pull(1, "wizard: a step", labels=["enhancement"])
        self.h.pull(2, "report: a new section", author="drey-agent", labels=["enhancement"],
                    merge=True)
        self.h.pull(3, "fix: a bug", labels=["bug"])
        self.h.pull(4, 'Revert "fix: a bug"', body="Reverts #3")
        self.h.pull(5, "[backport] gate: hold", labels=["bug", "backport"], body="Backport of #90")
        self.h.pull(6, "config!: rename a key")
        self.h.pull(7, f"token {TOKEN} in a title", author="")
        self.h.commit("typo fix")
        for seat in ("reviewer", "reviewer", "fixer"):
            run_id = self.turn(2, seat, ts.NOW)
        with ledger.connect(self.db) as con:               # text the notes must not carry
            con.execute("INSERT INTO shadow_reviews(run_id,repo,pr,head,model,verdict,body,"
                        "authorized,created) VALUES(?,?,?,?,?,?,?,?,?)",
                        (run_id, REPO, 2, "a" * 40, "m", "REQUEST_CHANGES", PRIVATE, 0, ts.NOW))

    def request(self, loop, path, method="GET", body=None, login=None):
        self.methods.append((method, body, login))
        data, error = self.h.get(path)
        return mock.Mock(data=data, error=error)

    def run_cli(self, *argv) -> tuple[int, str]:
        parser = argparse.ArgumentParser()
        release_command.add_release(parser.add_subparsers())
        args = parser.parse_args(["release", *argv])
        out = io.StringIO()
        with mock.patch.object(release_command, "_one_loop", return_value=LOOP), \
                mock.patch.object(gh, "request", self.request), \
                mock.patch.object(run_supervisor, "production_ledger", return_value=self.db), \
                contextlib.redirect_stdout(out):
            rc = args.func(args)
        return rc, out.getvalue()

    def on_disk(self) -> dict:
        """Every file beside the ledger and its bytes. SQLite's own -wal and -shm are left out:
        closing the last connection removes them when the log is empty, whoever it was."""
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.db.parent.iterdir())
                if not p.name.endswith(("-wal", "-shm"))}

    def test_the_draft_is_the_same_text_for_the_same_history(self):
        rc, text = self.run_cli("--since", TAG)
        self.assertEqual(rc, 0)
        self.maxDiff = None
        self.assertEqual(re.sub(r"`[0-9a-f]{7}`", "`0000000`", text), EXPECTED)
        self.h.listing_order = [3, 7, 1, 6, 2, 5, 4]         # GitHub lists them another way
        self.assertEqual(self.run_cli("--since", TAG)[1], text)
        self.assertNotIn(PRIVATE, text)

    def test_no_format_carries_a_secret_github_supplied(self):
        # Review of #3179, F3: the JSON, an area's sub-heading, a commit's subject, an author
        # and a failed read's error are redacted as a title is, whatever the format.
        secret = "Hunter2-Configured-Credential"      # lower-cased, the redactor would miss it
        self.h.pull(21, f"{TOKEN}: one of two that share a prefix", labels=["bug"])
        self.h.pull(22, f"{TOKEN}: the other", labels=["bug"])
        self.h.pull(23, f"{secret}: a prefix that is a configured secret", labels=["docs"])
        self.h.pull(24, f"{secret}: and its pair", labels=["docs"], author=TOKEN)
        # Round 2: a label is redacted as GitHub spells it, before its case is changed to
        # read a mark from it. A reference's repository likewise.
        self.h.pull(25, "labelled with secrets", labels=[secret, TOKEN, "Bug"],
                    body=f"Reverts {secret}/repo#1")
        self.h.pull(26, "a backport", labels=["Backport"], body=f"Backport of {secret}/x#2")
        self.h.commit(f"pushed with {TOKEN} in the subject", login=TOKEN)
        self.h.unlisted, self.h.unreadable = {1}, {1}
        self.h.fail = {f"/commits/{self.h.pulls[1]['merge_commit_sha']}/pulls": f"HTTP 502 {TOKEN}"}
        redactor = selftest.Redactor()
        redactor.add(secret)
        with mock.patch.object(selftest, "redactor_for", return_value=redactor):
            outputs = {flags: self.run_cli("--since", TAG, *flags)[1]
                       for flags in ((), ("--format", "json"), ("--announce",), ("--format", "release"))}
        for flags, text in outputs.items():
            with self.subTest(flags=flags):
                self.assertNotIn(TOKEN, text)
                self.assertNotIn(secret, text)
                self.assertNotIn(secret.lower(), text.lower())
        self.assertGreaterEqual(outputs[()].count("[REDACTED]"), 8)
        self.assertGreaterEqual(outputs[("--format", "json")].count("[REDACTED]"), 8)
        self.assertNotRegex(outputs[()], r"(?m)^### (?!other$)")    # no secret became a heading
        data = json.loads(outputs[("--format", "json")])
        self.assertEqual(len(data["pulls"]), 12)
        by_number = {e["number"]: e for e in data["pulls"]}
        self.assertEqual((by_number[25]["labels"], by_number[25]["kind"]),
                         (["Bug", "[REDACTED]", "[REDACTED]"], "fix"))     # the mark still read
        self.assertEqual((by_number[25]["reverts_ref"], by_number[26]["backport_of"],
                          by_number[26]["backport"]), ("[REDACTED]/repo#1", "[REDACTED]/x#2", True))
        self.assertTrue(all(len(e["sha"]) == 40 and e["url"].endswith(f"/pull/{e['number']}")
                            for e in data["pulls"]))                # ours: left as they are

    def test_every_number_is_a_count_of_the_lines_under_it_and_every_link_is_the_repositorys(self):
        text = self.run_cli("--since", TAG)[1]
        sections = re.split(r"\n## ", text)
        for section in sections[1:]:
            counted = re.match(r".*\((\d+)\)\n", section)
            if counted:
                self.assertEqual(int(counted.group(1)), section.count("\n- "), section)
        changes = sum(s.count("\n- ") for s in sections[1:] if re.match(
            r"(Breaking|Features|Fixes|Documentation|Other)", s))
        self.assertIn(f"- {changes} pull requests, 2 more reverted", text)
        links = re.findall(r"\]\((\S+?)\)", text)
        self.assertEqual(len(links), 7)
        self.assertTrue(all(link.startswith(f"https://github.com/{REPO}/pull/") for link in links))
        self.assertEqual(len(set(links)), 7)                 # no pull request twice

    def test_making_the_draft_only_reads(self):
        before = self.on_disk()
        for argv in (("--since", TAG), ("--since", TAG, "--announce"),
                     ("--since", TAG, "--format", "json"), ("--since", TAG, "--to", "v1.1.0")):
            self.assertEqual(self.run_cli(*argv)[0], 0)
        self.assertEqual(self.on_disk(), before)             # the ledger, and nothing beside it
        self.assertEqual({(method, body) for method, body, _login in self.methods},
                         {("GET", None)})
        self.assertEqual({login for _m, _b, login in self.methods}, {"reader-bot"})

    def test_the_announcement_and_the_json_are_the_same_facts(self):
        rc, said = self.run_cli("--since", TAG, "--announce")
        self.assertEqual((rc, said.splitlines()[:2]), (0, [
            f"{REPO}: 5 pull requests since {TAG} (1 breaking change, 2 features, 1 fix, "
            "1 other change).",
            "Made: 1 by the loop's agents, 3 by outside contributors, 1 unattributed."]))
        self.assertRegex(said.splitlines()[2], rf"^https://github.com/{REPO}/compare/{TAG}\.\.\.[0-9a-f]{{7}}$")
        self.assertNotIn("Draft:", said)
        data = json.loads(self.run_cli("--since", TAG, "--format", "json")[1])
        self.assertEqual(release_notes_text.announce(data), said)
        self.assertEqual(public(data), self.run_cli("--since", TAG, "--format", "release")[1])
        self.assertEqual(sorted(e["number"] for e in data["pulls"]), [1, 2, 3, 4, 5, 6, 7])
        self.h.unlisted, self.h.unreadable = {1}, {1}
        gapped = self.run_cli("--since", TAG, "--announce")[1]
        self.assertIn("Draft: 1 gap in what was read; see the notes.", gapped)
        self.assertIn("4 pull requests since", gapped)

    def test_a_tag_github_does_not_have_and_a_tag_with_no_release(self):
        rc, said = self.run_cli("--since", "v9.9.9")
        self.assertEqual((rc, said), (2, f"no tag 'v9.9.9' in {REPO} (HTTP 404)\n"))
        self.h.fail = {"/git/ref/tags/": f"HTTP 502 {TOKEN}"}
        self.assertEqual(self.run_cli("--since", TAG),
                         (2, f"no tag '{TAG}' in {REPO} (HTTP 502 [REDACTED])\n"))
        self.h.fail = {}
        self.h.release = None
        self.assertIn(f"- Since: `{TAG}`, a tag with no release on GitHub.",
                      self.run_cli("--since", TAG)[1])
        self.h.release = {"prerelease": True, "published_at": "2026-11-01T00:00:00Z"}
        self.assertIn(f"- Since: `{TAG}`, a prerelease release (2026-11-01).",
                      self.run_cli("--since", TAG)[1])
        self.h.releases["v1.1.0"] = {"published_at": "2026-12-10T00:00:00Z"}
        self.assertRegex(self.run_cli("--since", TAG, "--to", "v1.1.0")[1],
                         r"- To: `v1\.1\.0` at `\w{7}`, a published release\.")
        with mock.patch.object(release_command, "_one_loop", return_value=None):
            parser = argparse.ArgumentParser()
            release_command.add_release(parser.add_subparsers())
            args = parser.parse_args(["release", "--since", TAG])
            self.assertEqual(args.func(args), 2)

    def test_an_area_is_a_sub_heading_only_when_pull_requests_share_it(self):
        for number, title in ((11, "wizard: b"), (12, "gate: one of a kind"), (13, "wizard: c"),
                              (14, "no prefix")):
            self.h.pull(number, title, labels=["enhancement"])
        text = self.run_cli("--since", TAG)[1]
        features = text.split("## Features (6)\n")[1].split("\n## ")[0]
        self.assertEqual(re.findall(r"^### .*|#\d+(?=\])", features, re.M),
                         ["### wizard", "#1", "#11", "#13", "### (no shared area)", "#2", "#12",
                          "#14"])

    def test_gaps_and_unmatched_commits_are_in_the_text(self):
        self.h.unlisted, self.h.unreadable = {1}, {1}
        text = self.run_cli("--since", TAG)[1]
        self.assertRegex(text, r"## Gaps\n- \w{7}: its pull request, if it has one, could not be "
                               r"read \(HTTP 502\)\n\Z")
        self.assertRegex(text, r"- `\w{7}` wizard: a step \(#1\) · @alice · part of or names #1, "
                               r"not its merge commit · not checked for a pull request\n")
        self.assertIn("- 4 pull requests, 2 more reverted within the range, 2 direct commits.", text)


if __name__ == "__main__":
    unittest.main()
