"""The site's run viewer (#1749): docs/site/publish-history.py and docs/site/history.js.

The publisher is fed the real ``hermes dk history --format json`` output, built from
test_history's fixture ledger, so a change to the command's JSON that the viewer cannot read
fails here. The viewer runs under node against a small DOM stand-in.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_history as th  # noqa: E402

SITE = Path(__file__).resolve().parents[1] / "docs" / "site"
spec = importlib.util.spec_from_file_location("publish_history", SITE / "publish-history.py")
pub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pub)
def pub_util():
    from diaktoros import util
    return util


TAIL = "push said /home/jeremy/.hermes/state boom"


class Fixture(fg.Base):
    """test_history's fixture ledger and faked GitHub, without its tests."""
    run_row, insert, cycle, github, collect = (
        th.History.run_row, th.History.insert, th.History.cycle, th.History.github,
        th.History.collect)

    def setUp(self):
        super().setUp()
        self.db = th.run_supervisor.production_ledger()
        self.sup = th.run_supervisor.Supervisor(self.db)
        self.reads = []

    def out(self) -> Path:
        path = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def exported(self) -> dict:
        self.cycle()
        self.run_row("fixer", th.B, th.T + 200, state="failed", detail=TAIL)
        return json.loads(json.dumps(self.collect()))      # what --format json prints


class Publish(Fixture):
    def test_the_command_s_real_export_publishes_without_host_only_text(self):
        out = self.out()
        path = pub.publish(self.exported(), out)
        data = json.loads(path.read_text())
        index = json.loads((out / "index.json").read_text())
        self.assertEqual(index["cycles"], [{"pr": 7, "repo": fg.REPO, "state": "merged",
                                            "merged_at": th.T + 600, "rounds": 2,
                                            "findings": 2, "rulings": 1}])
        events = [e for r in data["rounds"] for e in r["events"]]
        text = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("boom", text)                     # a failed turn's tail
        self.assertNotIn("F1 agreed", text)                # the shadow's own text
        self.assertNotIn("/home/", text)
        self.assertNotIn("example.test", text)             # links off GitHub are dropped
        self.assertNotIn("run", events[0])                 # ledger ids stay on the host
        failed = next(e for e in events if e["text"].startswith("turn failed"))
        shadow = next(e for e in events if e["kind"] == "shadow")
        self.assertTrue(failed["withheld"] and shadow["withheld"])
        self.assertIn("answers (posted): F1 fixed — loop bounded", text)   # posted on GitHub
        self.assertIn(f"https://github.com/{fg.REPO}/pull/7#issuecomment-55", data["markdown"])
        self.assertIn("## Round 2 @", data["markdown"])
        self.assertEqual([f["outcome"] for f in data["findings"]], ["fixed", "overruled"])

    def test_republishing_a_pr_replaces_its_index_line(self):
        out = self.out()
        export = self.exported()
        pub.publish(export, out)
        pub.publish(export, out)
        self.assertEqual(len(json.loads((out / "index.json").read_text())["cycles"]), 1)

    def test_an_unknown_schema_or_a_credential_refuses_with_nothing_written(self):
        out = self.out()
        export = self.exported()
        for bad in ({**export, "schema": 2},
                    {**export, "gaps": ["key ghp_" + "Q" * 30 + " leaked"]}, ["not", "a", "dict"]):
            with self.assertRaises(pub.Refused):
                pub.publish(bad, out)
        self.assertEqual(list(out.iterdir()), [])

    def test_a_local_path_in_public_text_is_replaced(self):
        export = self.exported()
        export["rounds"][0]["events"][0]["text"] = "see ~/.hermes/loops/x.json and C:\\Users\\j"
        export["gaps"] = ["broker-audit at /var/lib/hermes/a.jsonl is unreadable"]
        data = pub.sanitize(export)
        self.assertEqual(data["rounds"][0]["events"][0]["text"], "see [path] and [path]")
        self.assertEqual(data["gaps"], ["broker-audit at [path] is unreadable"])

    def test_a_value_of_the_wrong_type_refuses_cleanly(self):
        """#2158: a bad ``merged``, time or finding is refused, not a TypeError traceback."""
        out = self.out()
        export = self.exported()
        bad_event = json.loads(json.dumps(export))
        bad_event["rounds"][0]["events"][0]["at"] = "soon"
        for bad in ({**export, "merged": "yes"}, {**export, "merged": {"at": "soon"}},
                    {**export, "merged": {"at": True, "by": "x"}},
                    {**export, "findings": ["F1"]}, bad_event):
            with self.assertRaises(pub.Refused):
                pub.publish(bad, out)
        self.assertEqual(list(out.iterdir()), [])
        cycle = out / "c.json"
        cycle.write_text(json.dumps({**export, "merged": "yes"}))
        proc = subprocess.run([sys.executable, str(SITE / "publish-history.py"), str(cycle)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(proc.stderr.startswith("refused: "), proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_an_index_of_the_wrong_shape_refuses_cleanly(self):
        """#2198: a hand-edited index is refused, never a traceback, and left as it was."""
        out = self.out()
        export = self.exported()
        for bad in ([], {"cycles": "oops"}, {"cycles": [7]}, {"cycles": [{"pr": "7"}]},
                    {"cycles": [{}]}, {"cycles": ""}, {"cycles": 0}, {"cycles": None}):
            (out / "index.json").write_text(json.dumps(bad))
            with self.assertRaises(pub.Refused):
                pub.publish(export, out)
            self.assertEqual(json.loads((out / "index.json").read_text()), bad)
            self.assertFalse((out / "7.json").exists())

    def test_both_files_go_through_atomic_write_index_last(self):
        """#2159: a failed index write leaves the old index whole and the cycle published."""
        out = self.out()
        export = self.exported()
        pub.publish(export, out)
        before = (out / "index.json").read_text()
        real, calls = pub_util().atomic_write, []

        def fail_on_index(path, data, **kw):
            calls.append(Path(path).name)
            if Path(path).name == "index.json":
                raise OSError("disk full")
            return real(path, data, **kw)

        with mock.patch.object(pub_util(), "atomic_write", fail_on_index):
            with self.assertRaises(OSError):
                pub.publish({**export, "pr": 8}, out)
        self.assertEqual(calls, ["8.json", "index.json"])
        self.assertEqual((out / "index.json").read_text(), before)
        self.assertTrue((out / "8.json").exists())


HARNESS = r"""
const fs = require('fs');
const [script, scenario, cyclePath] = process.argv.slice(2);
function node(tag) {
  const n = { tag, children: [], attrs: {}, hidden: false, className: '', _text: '',
    listeners: {},
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(k, f) { this.listeners[k] = f; },
    querySelector(sel) { return find(this, (c) => c.tag === sel); },
    remove() {}, click() {},
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); },
    set textContent(v) { this._text = String(v); this.children = []; } };
  return n;
}
function find(n, test) {
  for (const c of n.children) { if (test(c)) return c; const d = find(c, test); if (d) return d; }
  return null;
}
const ids = {};
for (const id of ['history-viewer', 'history-pick', 'history-meta', 'history-gaps',
                  'history-findings', 'history-rounds', 'history-md']) ids[id] = node('div');
ids['history-viewer'].hidden = true;
ids['history-findings'].appendChild(node('tbody'));
global.document = { getElementById: (id) => ids[id] || null, createElement: node,
  createTextNode: (t) => { const n = node('#text'); n._text = String(t); return n; },
  body: node('body') };
global.window = global;
const cycle = cyclePath ? JSON.parse(fs.readFileSync(cyclePath, 'utf8')) : null;
global.fetch = (url) => {
  if (url === 'history/index.json') return Promise.resolve(scenario === 'empty'
    ? { ok: true, json: () => Promise.resolve({ schema: 1, cycles: [] }) }
    : { ok: true, json: () => Promise.resolve({ schema: 1, cycles: [{ pr: cycle.pr,
        state: cycle.state, rounds: cycle.rounds.length, findings: 2, rulings: 1 }] }) });
  if (url === 'history/' + (cycle && cycle.pr) + '.json')
    return Promise.resolve({ ok: true, json: () => Promise.resolve(cycle) });
  return Promise.resolve({ ok: false, status: 404 });
};
eval(fs.readFileSync(script, 'utf8'));
Promise.resolve(window.DIAKTOROS_HISTORY).then(() => {
  const links = [];
  (function walk(n) { if (n.href) links.push(n.href); n.children.forEach(walk); })(ids['history-rounds']);
  console.log(JSON.stringify({ hidden: ids['history-viewer'].hidden,
    pick: ids['history-pick'].textContent, meta: ids['history-meta'].textContent,
    findings: ids['history-findings'].textContent, rounds: ids['history-rounds'].textContent,
    md: !ids['history-md'].hidden, links }));
});
"""


# #3045: every fetch is deferred until a step settles it, so a test can pick A then B and
# resolve them in any order. Steps: ["index", cycles|null], ["pick", pr], ["resolve", pr],
# ["reject", pr], ["click"], ["key", name], ["snap"]. Each snap and click records what the
# page shows. A PR picked twice has two requests pending; "resolve"/"reject" settle the newer
# one first. "key" presses a key as a browser does on the page's native controls, in the
# order of index.html (the <select>, then the <button>): Tab moves focus to the next control
# that is not hidden; ArrowDown/ArrowUp on the focused <select> moves to the next or previous
# option (none chosen yet means the first, as in a browser) and fires input and change; Enter
# or Space on the focused <button> fires click. A keydown listener that calls
# preventDefault() stops the native action, as in a browser.
DEFERRED = r"""
const fs = require('fs');
const [script, stepsPath] = process.argv.slice(2);
const { steps, cycles } = JSON.parse(fs.readFileSync(stepsPath, 'utf8'));
const out = [];
function node(tag) {
  const n = { tag, children: [], attrs: {}, hidden: false, className: '', _text: '',
    listeners: {}, value: '',
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(k, f) { this.listeners[k] = f; },
    querySelector(sel) { return find(this, (c) => c.tag === sel); },
    remove() {},
    click() { out.push({ click: this.download, contents: blobs[this.href] }); },
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); },
    set textContent(v) { this._text = String(v); this.children = []; } };
  return n;
}
function find(n, test) {
  for (const c of n.children) { if (test(c)) return c; const d = find(c, test); if (d) return d; }
  return null;
}
const blobs = {};
global.Blob = class { constructor(parts) { this.text = parts.join(''); } };
global.URL = { createObjectURL(b) { const u = 'blob:' + Object.keys(blobs).length; blobs[u] = b.text; return u; },
  revokeObjectURL() {} };
global.setTimeout = () => 0;
const ids = {};
for (const id of ['history-viewer', 'history-pick', 'history-meta', 'history-gaps',
                  'history-findings', 'history-rounds', 'history-md']) ids[id] = node('div');
ids['history-viewer'].hidden = true;
ids['history-findings'].appendChild(node('tbody'));
global.document = { getElementById: (id) => ids[id] || null, createElement: node,
  createTextNode: (t) => { const n = node('#text'); n._text = String(t); return n; },
  body: node('body') };
global.window = global;
const pending = {};
global.fetch = (url) => new Promise((resolve, reject) => {
  (pending[url] = pending[url] || []).push({ resolve, reject });
});
function settle(url, ok, body) {
  const p = pending[url].pop();          // the newest request for that file settles first
  if (ok) p.resolve({ ok: true, json: () => Promise.resolve(body) });
  else p.reject(new Error('network'));
}
const order = [ids['history-pick'], ids['history-md']];
let focused = null;
function press(key) {
  let prevented = false;
  const ev = { key, preventDefault() { prevented = true; } };
  if (focused && focused.listeners.keydown) focused.listeners.keydown(ev);
  if (prevented) return;
  if (key === 'Tab') {
    const from = order.indexOf(focused);
    focused = order.slice(from + 1).find((c) => !c.hidden) || null;
  } else if (focused === ids['history-pick'] && (key === 'ArrowDown' || key === 'ArrowUp')) {
    const opts = focused.children;
    const at = Math.max(0, opts.findIndex((o) => o.value === focused.value));
    const to = at + (key === 'ArrowDown' ? 1 : -1);
    if (to < 0 || to >= opts.length) return;
    focused.value = opts[to].value;
    for (const kind of ['input', 'change']) if (focused.listeners[kind]) focused.listeners[kind]();
  } else if (focused === ids['history-md'] && (key === 'Enter' || key === ' ')) {
    if (!focused.hidden && focused.listeners.click) focused.listeners.click();
  }
}
const flush = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r)); };
eval(fs.readFileSync(script, 'utf8'));
(async () => {
  for (const [op, arg] of steps) {
    if (op === 'index') settle('history/index.json', arg !== null,
                               { schema: 1, cycles: arg || [] });
    if (op === 'pick') { ids['history-pick'].value = String(arg);
                         ids['history-pick'].listeners.change(); }
    if (op === 'resolve') settle('history/' + arg + '.json', true, cycles[arg]);
    if (op === 'reject') settle('history/' + arg + '.json', false);
    if (op === 'click') ids['history-md'].listeners.click();
    if (op === 'key') press(arg);
    await flush();
    if (op === 'snap') out.push({ hidden: ids['history-viewer'].hidden,
      meta: ids['history-meta'].textContent, gaps: ids['history-gaps'].textContent,
      findings: ids['history-findings'].hidden ? '' : ids['history-findings'].textContent,
      rounds: ids['history-rounds'].textContent, md: !ids['history-md'].hidden });
  }
  console.log(JSON.stringify(out));
})();
"""


@unittest.skipUnless(shutil.which("node"), "node unavailable")
class Selection(Fixture):
    """#3045: the selected PR, its timeline and its Markdown download stay in step."""

    def setUp(self):
        super().setUp()
        base = json.loads(pub.publish(self.exported(), self.out()).read_text())
        self.cycles = {}
        for pr, md in ((7, "# history of seven\n"), (8, "# history of eight\n"), (9, "")):
            cycle = json.loads(json.dumps(base))
            cycle["pr"], cycle["markdown"] = pr, md
            cycle["gaps"] = [f"gap of {pr}"]
            cycle["rounds"][0]["events"][0]["text"] = f"timeline of {pr}"
            for n, item in enumerate(cycle["findings"], 1):
                item["id"] = f"F{n} of {pr}"          # each cycle's findings are its own
            self.cycles[str(pr)] = cycle
        self.index = [{"pr": pr, "state": "merged", "rounds": 2, "findings": 2, "rulings": 1}
                      for pr in (7, 8, 9)]

    def run_steps(self, steps: list) -> list:
        tmp = self.out()
        (tmp / "h.js").write_text(DEFERRED)
        (tmp / "s.json").write_text(json.dumps({"steps": steps, "cycles": self.cycles}))
        proc = subprocess.run(["node", str(tmp / "h.js"), str(SITE / "history.js"),
                               str(tmp / "s.json")], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def assertShows(self, snap: dict, pr: int, md: bool = True):
        self.assertIn(f"PR #{pr} ·", snap["meta"])
        self.assertIn(f"timeline of {pr}", snap["rounds"])
        self.assertIn(f"gap of {pr}", snap["gaps"])
        for n in (1, 2):
            self.assertIn(f"F{n} of {pr}", snap["findings"])
        others = {"7", "8", "9"} - {str(pr)}
        for other in others:
            for part in ("meta", "rounds", "gaps", "findings"):
                self.assertNotIn(f"of {other}", snap[part])
        self.assertEqual(snap["md"], md)

    def assertBlank(self, snap: dict, status: str):
        self.assertEqual(snap["meta"], status)
        self.assertEqual((snap["gaps"], snap["findings"], snap["rounds"], snap["md"]),
                         ("", "", "", False))

    def test_a_slow_earlier_pick_never_replaces_the_later_one(self):
        for late in ("resolve", "reject"):
            with self.subTest(late=late):
                out = self.run_steps([
                    ["index", self.index], ["resolve", 7],
                    ["pick", 8], ["pick", 7], ["snap"],      # A=8 then B=7, both pending
                    ["resolve", 7], [late, 8], ["snap"], ["click"]])
                loading, done, click = out
                self.assertBlank(loading, "Loading PR #7…")
                self.assertShows(done, 7)
                self.assertEqual(click, {"click": "diaktoros-pr-7-history.md",
                                         "contents": "# history of seven\n"})

    def test_a_failed_pick_clears_the_previous_cycle_and_a_retry_recovers(self):
        out = self.run_steps([
            ["index", self.index], ["resolve", 7], ["snap"],
            ["pick", 8], ["snap"], ["reject", 8], ["snap"], ["click"],
            ["pick", 8], ["resolve", 8], ["snap"], ["click"]])
        first, loading, failed, recovered, click = out
        self.assertShows(first, 7)
        self.assertBlank(loading, "Loading PR #8…")
        self.assertBlank(failed, "PR #8 could not be loaded.")     # the click did nothing
        self.assertShows(recovered, 8)
        self.assertEqual(click, {"click": "diaktoros-pr-8-history.md",
                                 "contents": "# history of eight\n"})

    def test_a_cycle_without_markdown_offers_no_download(self):
        out = self.run_steps([["index", self.index], ["resolve", 7],
                              ["pick", 9], ["resolve", 9], ["snap"], ["click"]])
        self.assertEqual(len(out), 1)                               # no download happened
        self.assertShows(out[0], 9, md=False)

    def test_rapid_picks_settle_on_the_last_one_whatever_the_order(self):
        out = self.run_steps([
            ["index", self.index], ["pick", 8], ["pick", 9], ["pick", 8], ["pick", 9],
            ["resolve", 9], ["snap"], ["resolve", 8], ["resolve", 8], ["resolve", 7],
            ["reject", 9], ["snap"]])
        # The initial load (7) and the first three picks are stale; the last pick of 9 won,
        # and the earlier pick of 9 failing later does not touch it.
        for snap in out:
            self.assertShows(snap, 9, md=False)

    def test_an_empty_or_missing_index_keeps_the_viewer_hidden(self):
        for index in ([], None):
            with self.subTest(index=index):
                (snap,) = self.run_steps([["index", index], ["snap"]])
                self.assertTrue(snap["hidden"])

    def test_the_keyboard_alone_changes_the_pr_and_downloads_its_markdown(self):
        """Tab to the picker, arrow to another PR, Tab to the button, Enter/Space: no pointer."""
        out = self.run_steps([
            ["index", self.index], ["resolve", 7],
            ["key", "Tab"], ["key", "ArrowDown"], ["key", "ArrowDown"], ["snap"],  # 7 → 8 → 9
            ["key", "ArrowUp"], ["snap"],                             # back to 8, still loading
            ["key", "Enter"],                          # on the picker: Enter downloads nothing
            ["resolve", 8], ["resolve", 9], ["snap"],                 # 9 answers late: stale
            ["key", "Tab"], ["key", "Enter"], ["key", " "]])          # the button, twice
        to_nine, to_eight, done, enter, space = out
        self.assertBlank(to_nine, "Loading PR #9…")
        self.assertBlank(to_eight, "Loading PR #8…")
        self.assertShows(done, 8)
        want = {"click": "diaktoros-pr-8-history.md", "contents": "# history of eight\n"}
        self.assertEqual((enter, space), (want, want))

    def test_the_status_is_announced_and_the_controls_are_native(self):
        """Loading and failure go to the aria-live line; the keyboard test above relies on the
        picker and the download being a native select and button, which this pins."""
        page = (SITE / "index.html").read_text()
        self.assertIn('id="history-meta" aria-live="polite"', page)
        self.assertIn('<select id="history-pick">', page)
        self.assertIn('<button type="button" class="button" id="history-md" hidden>', page)


@unittest.skipUnless(shutil.which("node"), "node unavailable")
class Viewer(Fixture):
    def page(self, scenario: str, cycle: dict | None = None) -> dict:
        tmp = self.out()
        (tmp / "h.js").write_text(HARNESS)
        args = ["node", str(tmp / "h.js"), str(SITE / "history.js"), scenario]
        if cycle is not None:
            (tmp / "c.json").write_text(json.dumps(cycle))
            args.append(str(tmp / "c.json"))
        proc = subprocess.run(args, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_no_published_cycle_keeps_the_viewer_hidden(self):
        self.assertTrue(self.page("empty")["hidden"])

    def test_a_published_cycle_shows_its_rounds_findings_and_github_evidence(self):
        data = json.loads(pub.publish(self.exported(), self.out()).read_text())
        data["rounds"][0]["events"][0]["link"] = "https://evil.test/x"   # never followed
        shown = self.page("one", data)
        self.assertFalse(shown["hidden"])
        self.assertIn("PR #7 · merged · 2 rounds", shown["pick"])
        self.assertIn("Merged 2026-09-21 14:23 UTC by coe0718", shown["meta"])
        self.assertIn("overruled by a ruling ACCEPT (breach:3) at round 2", shown["findings"])
        for want in ("Round 1 @ aaaaaaa", "Round 2 @ bbbbbbb", "ruling ACCEPT (breach:3)",
                     "not published", "fixer · drey"):
            self.assertIn(want, shown["rounds"])
        self.assertIn(f"https://github.com/{fg.REPO}/pull/7#issuecomment-55", shown["links"])
        self.assertTrue(all(link.startswith("https://github.com/") for link in shown["links"]))
        self.assertTrue(shown["md"])

    def test_the_viewer_never_parses_data_as_html(self):
        script = (SITE / "history.js").read_text()
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(sink, script)


if __name__ == "__main__":
    unittest.main()
