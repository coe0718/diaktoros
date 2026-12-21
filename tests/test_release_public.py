#!/usr/bin/env python3
"""``hermes dk release --format release``: the draft in the shape a release page wants (#3154,
third cut). The same data as the Markdown format, with each kind folded shut."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History  # noqa: E402
from diaktoros import release_notes, release_notes_public, release_notes_text  # noqa: E402

LOOP = {"repo": REPO, "id": "w", "maintainers": ["acme"]}


def both(h: History, to=None) -> tuple:
    data = release_notes.collect(LOOP, None, TAG, to, h.get)
    data["gaps"] = [gap for gap in data["gaps"] if not gap.startswith("no run ledger")]
    return data, release_notes_public.release(data), release_notes_text.markdown(data)


class Public(unittest.TestCase):
    def test_the_whole_text_of_a_small_release(self):
        h = History()
        h.pull(1, "wizard: a first run", labels=["enhancement", "release-highlight"], author="acme")
        h.pull(2, "wizard: resume", labels=["enhancement"], author="acme")
        h.pull(3, "a crash on start", labels=["bug"], author="carol")
        h.pull(4, "tests: tidy", author="acme")
        h.commit("pushed with no pull request")
        direct, tip = h.commits[-1]["sha"][:7], h.commits[-1]["sha"][:7]
        link = f"https://github.com/{REPO}/pull"
        _data, text, markdown = both(h)
        self.assertIn("\n## Features (2)\n\n### wizard\n- wizard: a first run", markdown,
                      "in the changelog a kind's first area keeps its blank line")
        self.assertEqual(text, f"""# Draft: {REPO}, what changed since {TAG}

4 pull requests · 1 outside contributor

From `{TAG}`, a published release (2026-11-24) to `main` at `{tip}`, not a published release: \
this is a draft, and nothing was tagged or published.

Thank you to @carol.

## Highlights

- wizard: a first run ([#1]({link}/1)) · @acme

<details><summary>Features (2)</summary>

### wizard
- wizard: a first run ([#1]({link}/1)) · @acme
- wizard: resume ([#2]({link}/2)) · @acme

</details>

<details><summary>Fixes (1)</summary>

- a crash on start ([#3]({link}/3)) · @carol

</details>

<details><summary>Internal changes (1)</summary>

- tests: tidy ([#4]({link}/4)) · @acme · kind from its title

</details>

<details><summary>Direct commits (1)</summary>

- `{direct}` pushed with no pull request · @bob

</details>
""")

    def test_every_line_of_the_changelog_is_in_it_and_gaps_are_said(self):
        h = History()
        for n in range(1, 8):
            h.pull(n, f"{'gate' if n % 2 else 'sweep'}: change {n}",
                   labels=[("enhancement", "bug", "documentation")[n % 3]], author="acme")
        h.pull(8, "undone", labels=["enhancement"], author="acme")
        h.pull(9, "Revert it", body="Reverts #8", author="acme")
        h.pull(10, "no mark at all", author="acme")
        h.fail = {"/releases/tags/": "HTTP 502"}
        h.commit("a change (#1)")                 # names #1 and is not its merge commit
        h.commit("pushed, and its pull requests cannot be asked for")
        h.fail[f"/commits/{h.commits[-1]['sha']}/pulls"] = "HTTP 502"
        data, text, markdown = both(h)
        # Every line of the changelog that is a pull request or a commit, whole: what a direct
        # commit belongs to and whether it was checked are part of its line (review F1).
        entries = [line for line in markdown.split("\n## Who made")[0].splitlines()
                   if line.startswith("- ") and ("](" in line or line.startswith("- `"))]
        self.assertEqual(len(entries), 12)
        self.assertIn(" · part of or names #1, not its merge commit", "".join(entries))
        self.assertIn(" · not checked for a pull request", "".join(entries))
        for line in entries:
            self.assertIn(line + "\n", text)
        self.assertIn("8 pull requests\n", text, "no turns and nobody outside: neither is said")
        self.assertNotIn("Thank you", text)
        self.assertNotIn("## Highlights", text)
        self.assertIn("<details><summary>Reverted within the range (2)</summary>", text)
        self.assertGreaterEqual(len(data["gaps"]), 2)
        self.assertTrue(text.endswith("\n## Gaps in what was read\n" + "".join(
            f"- {gap}\n" for gap in data["gaps"])))
        self.assertEqual(text.count("<details>"), text.count("</details>"))

    def test_an_empty_range_says_no_count(self):
        # #3277: the pull request count is left out at zero like the others, and with no
        # count at all there is no counts line, only the range under the title.
        _data, text, _markdown = both(History())
        self.assertNotIn("pull request", text)
        self.assertEqual(text.splitlines()[:3],
                         [f"# Draft: {REPO}, what changed since {TAG}", "", text.splitlines()[2]])
        self.assertTrue(text.splitlines()[2].startswith("From "), text)

    def test_it_is_a_draft_whatever_the_target_is(self):
        # Review F2: notes drafted for a tag that is already a published release, or one whose
        # release could not be read, are still a draft and say so.
        h = History()
        h.pull(1, "a change", author="acme")
        h.releases["v1.1.0"] = {"published_at": "2026-12-10T00:00:00Z"}
        for fail, said in (({}, "to `v1.1.0` at `"), ({"/releases/tags/v1.1.0": "HTTP 502"},
                                                      "whether it is a published release could")):
            h.fail = fail
            _data, text, markdown = both(h, to="v1.1.0")
            self.assertEqual(text.splitlines()[0], f"# Draft: {REPO}, what changed since {TAG}")
            self.assertIn(said, text)
            self.assertNotIn("this is a draft", text, "the target's line does not say it here")
            self.assertTrue(markdown.startswith("# Draft release notes: "))


if __name__ == "__main__":
    unittest.main()
