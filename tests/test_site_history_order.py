"""#3045: the run viewer shows only the newest selection, and nothing of an older one.

Each fetch is held until the test settles it, so a slow earlier cycle can answer after a later
one. Only the newest request may change the page; while a cycle loads, or after it fails, no
timeline, findings or Markdown download of the cycle shown before stays on the page.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SITE = Path(__file__).resolve().parents[1] / "docs" / "site"

HARNESS = r"""
const fs = require('fs');
const [script, scenario] = process.argv.slice(2);
function node(tag) {
  const n = { tag, children: [], hidden: false, className: '', _text: '', listeners: {},
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(k, f) { this.listeners[k] = f; },
    querySelector(sel) { return find(this, (c) => c.tag === sel); },
    remove() {}, click() { saved.push(this.download); },
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); },
    set textContent(v) { this._text = String(v); this.children = []; } };
  return n;
}
function find(n, test) {
  for (const c of n.children) { if (test(c)) return c; const d = find(c, test); if (d) return d; }
  return null;
}
const ids = {}, saved = [], blobs = [], held = {};
for (const id of ['history-viewer', 'history-pick', 'history-meta', 'history-gaps',
                  'history-findings', 'history-rounds', 'history-md']) ids[id] = node('div');
ids['history-viewer'].hidden = true;
ids['history-findings'].appendChild(node('tbody'));
global.document = { getElementById: (id) => ids[id] || null, createElement: node,
  createTextNode: (t) => { const n = node('#text'); n._text = String(t); return n; },
  body: node('body') };
global.window = global;
global.Blob = function (parts) { this.text = parts.join(''); };
global.URL = { createObjectURL: (b) => { blobs.push(b.text); return 'blob:x'; }, revokeObjectURL() {} };
const cycle = (pr, markdown) => ({ repo: 'acme/widgets', pr, state: 'merged', merged: null,
  published: '2026-12-01', gaps: ['gap of ' + pr], findings: [{ id: 'F' + pr, outcome: 'fixed', settled: 1 }],
  rounds: [{ round: 1, head: 'aaaaaaa', events: [{ who: 'reviewer', at: 1, text: 'cycle ' + pr + ' says' }] }],
  markdown });
const CYCLES = { 1: cycle(1, '# one'), 2: cycle(2, '# two'), 3: cycle(3, '') };
// Every fetch waits until the scenario answers it: ok with its cycle, or a failure.
global.fetch = (url) => new Promise((resolve) => { (held[url] = held[url] || []).push(resolve); });
const answer = (url, ok = true) => {
  const resolve = held[url].shift();
  const pr = (/history\/(\d+)\.json/.exec(url) || [])[1];
  const body = url === 'history/index.json'
    ? { schema: 1, cycles: [1, 2, 3].map((n) => ({ pr: n, state: 'merged', rounds: 1, findings: 1 })) }
    : CYCLES[pr];
  resolve(ok ? { ok: true, json: () => Promise.resolve(body) } : { ok: false, status: 503 });
  return tick();
};
const tick = () => new Promise((r) => setImmediate(r));
const pick = (pr) => { ids['history-pick'].value = String(pr); ids['history-pick'].listeners.change(); };
const state = () => ({ hidden: ids['history-viewer'].hidden, meta: ids['history-meta'].textContent,
  gaps: ids['history-gaps'].textContent, findings: ids['history-findings'].textContent,
  findingsHidden: ids['history-findings'].hidden, rounds: ids['history-rounds'].textContent,
  md: !ids['history-md'].hidden });
const download = () => { ids['history-md'].listeners.click(); return { saved: saved.slice(), blobs: blobs.slice() }; };
const out = {};
eval(fs.readFileSync(script, 'utf8'));
const scenarios = {
  async slowFirst(fail) {
    await answer('history/index.json');
    pick(2);                                              // 1 is still loading
    out.loading = state();
    await answer('history/2.json');
    await answer('history/1.json', !fail);                // the older one answers last
    out.after = state();
    out.download = download();
  },
  async failAfterSuccess() {
    await answer('history/index.json');
    await answer('history/1.json');
    out.first = state();
    pick(2);
    out.loading = state();
    out.loadingDownload = download();
    await answer('history/2.json', false);
    out.failed = state();
    out.failedDownload = download();
    pick(1);
    await answer('history/1.json');
    out.recovered = state();
    out.download = download();
  },
  async noMarkdown() {
    await answer('history/index.json');
    await answer('history/1.json');
    pick(3);
    await answer('history/3.json');
    out.after = state();
  },
  async rapid() {
    await answer('history/index.json');
    pick(2); pick(3); pick(2);
    await answer('history/2.json');                       // the first pick of 2: stale now
    out.middle = state();
    await answer('history/3.json');
    await answer('history/1.json');
    await answer('history/2.json');
    out.after = state();
  },
  slowFirstFails() { return scenarios.slowFirst(true); },
  async missingIndex() {
    await answer('history/index.json', false);
    out.after = state();
  },
};
scenarios[scenario]().then(() => console.log(JSON.stringify(out)));
"""


@unittest.skipUnless(shutil.which("node"), "node unavailable")
class NewestSelectionOnly(unittest.TestCase):
    def run_page(self, scenario: str) -> dict:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "h.js").write_text(HARNESS)
        proc = subprocess.run(["node", str(tmp / "h.js"), str(SITE / "history.js"), scenario],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def assertShows(self, state: dict, pr: int, md: bool = True):
        self.assertIn(f"PR #{pr} · 1 rounds", state["meta"])
        self.assertIn(f"cycle {pr} says", state["rounds"])
        self.assertIn(f"gap of {pr}", state["gaps"])
        self.assertIn(f"F{pr}", state["findings"])
        self.assertEqual(state["md"], md)

    def assertEmpty(self, state: dict, meta: str):
        self.assertEqual(state["meta"], meta)
        self.assertEqual((state["rounds"], state["gaps"], state["findings"]), ("", "", ""))
        self.assertTrue(state["findingsHidden"])
        self.assertFalse(state["md"])

    def test_a_slow_earlier_cycle_does_not_replace_the_later_one(self):
        for fail in (False, True):
            with self.subTest(earlier_fails=fail):
                shown = self.run_page("slowFirstFails" if fail else "slowFirst")
                self.assertEmpty(shown["loading"], "Loading PR #2…")
                self.assertShows(shown["after"], 2)
                self.assertEqual(shown["download"], {"saved": ["diaktoros-pr-2-history.md"],
                                                     "blobs": ["# two"]})

    def test_loading_and_failure_leave_nothing_of_the_last_cycle(self):
        shown = self.run_page("failAfterSuccess")
        self.assertShows(shown["first"], 1)
        self.assertEmpty(shown["loading"], "Loading PR #2…")
        self.assertEqual(shown["loadingDownload"], {"saved": [], "blobs": []})
        self.assertEmpty(shown["failed"], "PR #2 could not be loaded.")
        self.assertEqual(shown["failedDownload"], {"saved": [], "blobs": []})
        self.assertShows(shown["recovered"], 1)
        self.assertEqual(shown["download"], {"saved": ["diaktoros-pr-1-history.md"],
                                             "blobs": ["# one"]})

    def test_a_cycle_without_markdown_offers_no_download(self):
        shown = self.run_page("noMarkdown")
        self.assertShows(shown["after"], 3, md=False)

    def test_rapid_picks_end_on_the_last_one(self):
        shown = self.run_page("rapid")
        self.assertEmpty(shown["middle"], "Loading PR #2…")
        self.assertShows(shown["after"], 2)

    def test_the_picker_and_download_are_keyboard_controls(self):
        # #3045: a native, labelled select reports a keyboard choice with "change", the one event
        # the viewer listens for on it; the download is a real button and the status line is
        # announced. A click- or mouse-only handler on the picker would leave the keyboard out.
        page = (SITE / "index.html").read_text()
        self.assertIn('<label for="history-pick">', page)
        self.assertIn('<select id="history-pick">', page)
        self.assertIn('<button type="button" class="button" id="history-md" hidden>', page)
        self.assertIn('id="history-meta" aria-live="polite"', page)
        script = (SITE / "history.js").read_text()
        self.assertEqual(re.findall(r'(\w+)\.addEventListener\("(\w+)"', script),
                         [("download", "click"), ("pick", "change")])

    def test_a_missing_index_keeps_the_viewer_hidden(self):
        self.assertTrue(self.run_page("missingIndex")["after"]["hidden"])


if __name__ == "__main__":
    unittest.main()
