"""The Pages deploy refreshes the launch page's snapshot itself, on every push to main and every
published release, so a release never needs data.json edited by hand.

docs/site/build-data.py's docstring long said the deploy ran it while deploy-site.yml never did,
so the fallback version only moved when someone ran the script. Read as text: the tests are
stdlib-only, so no YAML parser.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import base64
import hashlib
import pathlib
import re
import unittest

from test_ci_timeouts import jobs

WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows" / "deploy-site.yml"


def top(text: str, key: str) -> list[str]:
    """The lines under one top-level key, comments dropped."""
    out: list[str] = []
    inside = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            inside = line.split("#")[0].rstrip() == key + ":"
            continue
        if inside:
            out.append(line.split(" #")[0].rstrip())
    return out


def step(job: str, name: str) -> str:
    """One step of a job, from its ``- name:`` line to the next step."""
    out: list[str] = []
    for line in job.splitlines():
        if re.match(r"\s+- ", line):
            if out:
                break
            if line.strip() == "- name: " + name:
                out.append(line)
        elif out:
            out.append(line)
    return "\n".join(out)


# The payload docs/site/poster.js held before #3044 (tools/site_artifact.py pins the same).
POSTER_SHA256 = "c6bf9b937be8d94c70c960f54194984d91bdfd315dea49fa334214418abec5cf"
REFRESH = "Refresh the launch page's release and statistics snapshot"
RENDER = "Render the snapshot into the launch page"


class DeploySite(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text()
        self.jobs = {name: "\n".join(lines) for name, lines in jobs(self.text).items()}

    def test_every_job_is_one_this_reader_understands(self):
        self.assertEqual(sorted(self.jobs), ["build", "deploy", "redeploy"])

    def test_build_refreshes_the_snapshot_before_the_page_is_copied(self):
        build = self.jobs["build"]
        refresh = build.find("python3 docs/site/build-data.py")
        copy = build.find("cp -R docs/site/. site/")
        self.assertNotEqual(refresh, -1, "the build never runs build-data.py")
        self.assertNotEqual(copy, -1)
        self.assertLess(refresh, copy, "data.json must be refreshed before it is copied")
        # Authenticated, so the search counts do not hit the anonymous rate limit.
        self.assertIn("GITHUB_TOKEN: ${{ github.token }}", step(build, REFRESH))

    def test_build_renders_the_snapshot_into_the_page_before_it_is_copied(self):
        # Vex, PR #3119 r1 F1: the HTML a visitor sees before (or without) the page's script is
        # the snapshot this deploy keeps, so the render runs after the refresh and the cache
        # copy, before the page is laid into site/, and can never fail the deploy.
        build = self.jobs["build"]
        render = step(build, RENDER)
        self.assertIn("run: python3 docs/site/render-stats.py", render)
        self.assertRegex(render, r"\n        timeout-minutes: [1-5]\n")
        self.assertRegex(render, r"\n        continue-on-error: true(\n|$)")
        order = [build.find("python3 docs/site/build-data.py"),
                 build.find("- name: Keep this snapshot for the next deploy"),
                 build.find("- name: " + RENDER), build.find("cp -R docs/site/. site/")]
        self.assertTrue(-1 < order[0] < order[1] < order[2] < order[3], order)
        self.assertEqual(build.count("render-stats.py"), 1)

    def test_a_published_release_redeploys_main(self):
        on = "\n".join(top(self.text, "on"))
        self.assertRegex(on, r"\n  release:\n    types: \[published\]")
        self.assertRegex(on, r"^  push:\n    branches: \[main\]")
        # The release run never builds from the tag: github-pages accepts main only.
        self.assertIn("if: github.event_name != 'release'", self.jobs["build"])
        self.assertIn("needs: build", self.jobs["deploy"])
        redeploy = self.jobs["redeploy"]
        self.assertIn("if: github.event_name == 'release'", redeploy)
        self.assertRegex(redeploy, r"permissions:\n\s+actions: write")
        self.assertRegex(redeploy, r'--ref "\$DEFAULT_BRANCH"')
        self.assertIn("DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}", redeploy)

    def test_the_refresh_is_bounded_and_never_fatal(self):
        # Vex, PR #2570 r1 F2: a hung refresh must not stall the deploy, and a timed-out or
        # crashed one must not fail the build.
        refresh = step(self.jobs["build"], REFRESH)
        self.assertRegex(refresh, r"\n        timeout-minutes: [1-9]\d?\n")
        self.assertRegex(refresh, r"\n        continue-on-error: true\n")

    def test_the_refresh_starts_from_the_published_snapshot(self):
        # Vex, PR #2570 r1 F1: the refresh is artifact-only, so an outage must fall back to
        # what the site last published, not the older checked-in file.
        refresh = step(self.jobs["build"], REFRESH)
        self.assertRegex(refresh, r'curl -fsS .*"\$PAGES_URL/data\.json" -o "\$RUNNER_TEMP/deployed-data\.json" \\\n\s+\|\| ')
        self.assertIn('build-data.py --previous "$RUNNER_TEMP/deployed-data.json"', refresh)
        self.assertIn("PAGES_URL: ${{ steps.pages.outputs.base_url }}", refresh)
        self.assertRegex(self.jobs["build"], r"- id: pages\n\s+uses: actions/configure-pages@")

    def test_the_last_snapshot_is_cached_for_the_next_deploy(self):
        # Vex, PR #2570 r3: when the published file cannot be fetched either, the build cache's
        # copy is what keeps an outage from publishing the older checked-in file.
        build = self.jobs["build"]
        key = r"key: site-data-\$\{\{ github\.run_id \}\}-\$\{\{ github\.run_attempt \}\}"
        restore = build.find("uses: actions/cache/restore@")
        save = build.find("uses: actions/cache/save@")
        refresh, keep = build.find("- name: " + REFRESH), build.find("- name: Keep this snapshot")
        self.assertTrue(-1 < restore < refresh < keep < save, (restore, refresh, keep, save))
        self.assertEqual(len(re.findall(key, build)), 2)
        self.assertRegex(build[restore:refresh], r"\n\s+restore-keys: site-data-\n")
        self.assertEqual(re.findall(r"path: (.*site-data)\n", build),
                         ["${{ runner.temp }}/site-data"] * 2)
        self.assertIn('--previous "$RUNNER_TEMP/site-data/data.json"', step(build, REFRESH))
        self.assertIn('cp docs/site/data.json "$RUNNER_TEMP/site-data/"',
                      step(build, "Keep this snapshot for the next deploy"))

    def test_the_dispatch_carries_a_token(self):
        # gh refuses to run without one; the release redeploy would quietly never happen.
        dispatch = step(self.jobs["redeploy"], "Deploy main again for the new release")
        self.assertIn("GH_TOKEN: ${{ github.token }}", dispatch)

    def test_redeploy_dispatches_this_very_workflow(self):
        named = re.findall(r"gh workflow run (\S+)", self.jobs["redeploy"])
        self.assertEqual(named, [WORKFLOW.name])

    def test_nothing_is_committed_back(self):
        # The refreshed data.json goes into the artifact only.
        self.assertNotRegex(self.text, r"git (commit|push)")
        self.assertNotIn("contents: write", self.text)
        self.assertIn("  contents: read", top(self.text, "permissions"))

    def test_one_deploy_at_a_time(self):
        self.assertEqual(top(self.text, "concurrency"),
                         ["  group: pages", "  cancel-in-progress: false"])

    def test_the_poster_is_a_plain_webp_the_artifact_requires(self):
        # #3044: the image the page used to unpack from base64 in poster.js, byte for byte. The
        # pinned hash is that payload's, at this PR's base; this prints it:
        # git show 3d47ca4d4d9a:docs/site/poster.js | python3 -c 'import sys, re, base64, hashlib;
        # print(hashlib.sha256(base64.b64decode(re.search("base64,([A-Za-z0-9+/=]+)",
        # sys.stdin.read())[1])).hexdigest())'
        site = WORKFLOW.parents[2] / "docs" / "site"
        webp = (site.parent / "assets" / "diaktoros-poster.webp").read_bytes()
        self.assertEqual((webp[:4], webp[8:12], len(webp)), (b"RIFF", b"WEBP", 90072))
        self.assertEqual(hashlib.sha256(webp).hexdigest(), POSTER_SHA256)
        page = (site / "index.html").read_text()
        self.assertRegex(page, r'<img src="docs/assets/diaktoros-poster\.webp" width="1206" height="603" [^>]*alt="Diaktoros poster')
        self.assertIn("test -f site/docs/assets/diaktoros-poster.webp",
                      step(self.jobs["build"], "Lay the launch page over the docs"))
        self.assertFalse((site / "poster.js").exists())
        for text in (page, self.text):
            self.assertNotRegex(text, r'poster\.js|DIAKTOROS_POSTER|id="diaktoros-poster"')

    def test_the_pinned_hash_is_the_old_posters_payload(self):
        # #3044, checked where poster.js still exists: the change proof runs this test on the
        # PR's base, which still has it, so the base run itself shows the pin is that payload's.
        # At head and later poster.js is gone, and there is nothing left to compare.
        old = WORKFLOW.parents[2] / "docs" / "site" / "poster.js"
        if not old.exists():
            self.skipTest("poster.js is gone here; the base run compares its payload to the pin")
        payload = base64.b64decode(re.search(r"base64,([A-Za-z0-9+/=]+)", old.read_text())[1])
        self.assertEqual(hashlib.sha256(payload).hexdigest(), POSTER_SHA256)

    def test_the_launch_page_is_published_once_and_its_docs_links_have_a_page(self):
        # Jekyll copies docs/site/ too. That copy at /docs/site/ is a folder off from its own links.
        lay = "cp -R _jekyll/. site/", "rm -rf site/docs/site ", "cp -R docs/site/. site/"
        for text in (self.text, (WORKFLOW.parent / "ci.yml").read_text()):
            at = [text.find(line) for line in lay]
            self.assertTrue(-1 < at[0] < at[1] < at[2], at)
        root = WORKFLOW.parents[2]
        linked = re.findall(r'href="(docs/[\w-]+)\.html', (root / "docs/site/index.html").read_text())
        self.assertTrue(linked)
        self.assertEqual([page for page in linked if not (root / f"{page}.md").is_file()], [])

    def test_ci_checks_the_artifact_the_deploy_builds(self):
        # #3044: CI's site-artifact job builds and lays over exactly as the deploy does, then
        # fetches the poster under /diaktoros/; the deploy runs the same check before uploading.
        ci = {name: "\n".join(lines)
              for name, lines in jobs((WORKFLOW.parent / "ci.yml").read_text()).items()}["site-artifact"]
        lay, check = "Lay the launch page over the docs", "The artifact serves the poster under /diaktoros/"
        self.assertEqual(step(ci, lay), step(self.jobs["build"], lay))
        for job in (ci, self.jobs["build"]):
            self.assertIn("run: python3 tools/site_artifact.py site", step(job, check))
            self.assertLess(job.find("- name: " + lay), job.find("- name: " + check))
        self.assertLess(ci.find("uses: actions/jekyll-build-pages@v1"), ci.find("- name: " + lay))

    def test_both_builds_point_the_docs_source_links_at_github(self):
        # #3431: after the lay-over and before the check, in the deploy and in CI alike.
        ci = {name: "\n".join(lines)
              for name, lines in jobs((WORKFLOW.parent / "ci.yml").read_text()).items()}["site-artifact"]
        links = "Point the docs' source links at GitHub"
        for job in (ci, self.jobs["build"]):
            self.assertIn("run: python3 tools/site_links.py site", step(job, links))
            self.assertNotIn("continue-on-error", step(job, links))
            order = [job.find("- name: " + name) for name in (
                "Lay the launch page over the docs", links, "The artifact serves the poster under /diaktoros/")]
            self.assertTrue(-1 < order[0] < order[1] < order[2], order)

    def test_the_poster_holds_its_space_without_script_or_a_fast_connection(self):
        # #3044: the size attributes give the box its 2:1 shape before a byte arrives; CSS only
        # scales it (width 100%, height auto), so nothing moves when it loads, and no script is
        # needed to show it, its alt text or its caption.
        page = (WORKFLOW.parents[2] / "docs" / "site" / "index.html").read_text()
        figure = re.search(r'<figure class="shell poster-wrap">(.*?)</figure>', page, re.S)[1]
        img = re.search(r"<img [^>]*>", figure)[0]
        self.assertIn('width="1206" height="603"', img)
        self.assertNotIn("loading=", img)                 # never deferred past the first view
        self.assertRegex(img, r'alt="Diaktoros poster: [^"]+"')
        self.assertIn('<figcaption class="poster-caption">', figure)
        self.assertNotIn("<script", figure)
        css = (WORKFLOW.parents[2] / "docs" / "site" / "css" / "home.css").read_text()
        rule = re.search(r"\.poster-wrap img \{([^}]*)\}", css)[1]
        self.assertIn("width: 100%;", rule)
        self.assertIn("height: auto;", rule)


if __name__ == "__main__":
    unittest.main()
