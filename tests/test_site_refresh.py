"""Regression tests for the launch page's repository statistics (#3040).

docs/site/index.html shows the snapshot the last deploy took (data.json,
refreshed by docs/site/build-data.py) and makes no GitHub request of its own:
one local read, dated figures, and the checked-in values wherever the
snapshot can't supply one. These tests run the page's own script under node
with a mocked fetch and document, and fail if it reaches GitHub, recomputes
a figure, shows a relative time or today's date, or presents a snapshot
without its date.
"""
import _home_guard  # noqa: F401  # first import: temp HOME/HERMES_HOME
import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser

ROOT = pathlib.Path(__file__).resolve().parents[1]
SITE = ROOT / "docs" / "site"
NODE = shutil.which("node")

HARNESS = r"""
const fs = require('fs');
const pageScript = fs.readFileSync(process.argv[2], 'utf8');
const mode = process.argv[3];
const body = JSON.parse(process.argv[4]);
const wait = Number(process.argv[5]);
// The harness clock: noon UTC on the given day, or the real clock when none is given.
const today = process.argv[6];
if (today) {
  const RealDate = Date;
  const fixed = RealDate.parse(today + 'T12:00:00Z');
  global.Date = class extends RealDate {
    constructor(...args) { if (args.length) super(...args); else super(fixed); }
    static now() { return fixed; }
  };
}
// Stand-ins for the checked-in values baked into the HTML.
const HARDCODED = { version: 'v0.0.0-test', loop_prs_merged: '0-test',
                    issues_closed: '0-test', generated: '1970-01-01-test',
                    prs_merged: '0-test', loop_share: '0-test',
                    prs_open: '0-test', issues_open: '0-test',
                    commits_year: '0-test', last_activity: '0-test',
                    stars: '0-test', forks: '0-test' };
// The note the HTML holds: the harness's stand-in, or the one given (a rendered page's).
const STATIC_NOTE = process.argv[7] || 'static-note-test';
const elements = {};
// Real DOM textContent coerces assigned values to strings; mirror that.
function makeEl(v) {
  let t = String(v);
  return { set textContent(x) { t = String(x); }, get textContent() { return t; } };
}
for (const [k, v] of Object.entries(HARDCODED)) elements[k] = [makeEl(v)];
const noteEl = makeEl(STATIC_NOTE);
const staleBox = { added: [] };
const staleEl = { classList: { add: (c) => staleBox.added.push(c) } };
global.document = {
  querySelectorAll: (sel) => {
    const m = /^\[data-site="([^"]+)"\]$/.exec(sel);
    if (m) return elements[m[1]] || [];
    if (sel === '.stats-freshness-text') return [noteEl];
    if (sel === '.stats, .strip-stats') return [staleEl];
    return [];
  },
};
// Every request the page makes, so a test can prove none reaches GitHub.
const calls = [];
global.fetch = (url, opts) => {
  calls.push({ url: String(url), cache: opts && opts.cache });
  if (mode === 'ok') return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  if (mode === 'http-error') return Promise.resolve({ ok: false, status: 404 });
  if (mode === 'offline') return Promise.reject(new TypeError('Failed to fetch'));
  if (mode === 'bad-json')
    return Promise.resolve({ ok: true, json: () => Promise.reject(new SyntaxError('bad json')) });
  if (mode === 'hang-headers') return new Promise(() => {});
  if (mode === 'hang-body') return Promise.resolve({ ok: true, json: () => new Promise(() => {}) });
  return Promise.reject(new Error('unknown mode ' + mode));
};
function dump() {
  const out = {};
  for (const [k, v] of Object.entries(elements)) out[k] = v[0].textContent;
  out.__note = noteEl.textContent;
  out.__stale = staleBox.added.indexOf('stats-stale') !== -1;
  out.__calls = calls.slice();
  out.__today = new Date().toISOString().slice(0, 10);
  return out;
}
eval(pageScript);
// Before any answer: the checked-in values and the static note are on screen.
const early = dump();
setTimeout(() => {
  const out = dump();
  out.__early = early;
  console.log(JSON.stringify(out));
  process.exit(0);
}, wait);
"""

# A full, dated snapshot as build-data.py writes it.
SNAPSHOT = {
    "version": "v1.2.3-test", "version_url": "https://example.test/v1.2.3",
    "released": "2026-01-01", "prs_merged": 2100, "loop_prs_merged": 700,
    "issues_closed": 8000, "generated": "2026-01-02", "stars": 5, "forks": 2,
    "open_issues_count": 11, "pushed_at": "2026-01-01T23:59:00Z", "prs_open": 3,
    "commits_year": 345, "loop_share": "33%", "issues_open": 8,
    "last_activity": "2026-01-01", "refreshed_at": "2026-01-02T08:00:00Z",
}
# What the page must show for SNAPSHOT.
SHOWN = {"version": "v1.2.3-test", "prs_merged": "2,100", "loop_prs_merged": "700",
         "issues_closed": "8,000", "stars": "5", "forks": "2", "prs_open": "3",
         "commits_year": "345", "loop_share": "33%", "issues_open": "8",
         "last_activity": "2026-01-01", "generated": "2026-01-02"}
HARDCODED_KEYS = ["version", "loop_prs_merged", "issues_closed", "generated", "prs_merged",
                  "loop_share", "prs_open", "issues_open", "commits_year", "last_activity",
                  "stars", "forks"]
UNAVAILABLE = "Statistics unavailable — showing the figures this page was built with"
HARDCODED_GENERATED = "1970-01-01-test"  # the harness's stand-in for the page's own date
SOME_MISSING = " · some figures are the last checked-in values"


_spec = importlib.util.spec_from_file_location("site_render_stats", SITE / "render-stats.py")
render_stats = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render_stats)


def extract_refresh_script():
    html = (SITE / "index.html").read_text()
    marker = "// Repository statistics from the snapshot"
    idx = html.find(marker)
    if idx == -1:
        raise AssertionError("statistics script marker not found in index.html")
    start = html.rfind("<script>", 0, idx) + len("<script>")
    end = html.find("</script>", idx)
    return html[start:end]


class _FallbackParser(HTMLParser):
    """Collect (key, text) for every element carrying a data-site
    attribute, wherever that attribute sits among the element's others.

    It keeps a stack of open elements and closes them the way a browser's
    tree builder does in the cases a page can rely on: a void element never
    opens, `<x/>` on a non-void element still opens it, an end tag closes
    the nearest matching open element in scope (and everything opened
    inside it), an end tag with no match closes nothing, HTML's optional
    end tags (`li`, `dd`/`dt`, `p`, `option`, table rows and cells,
    headings) are implied by the start tags that imply them, and whatever
    is still open when the document ends is closed there. Not modelled:
    the adoption agency algorithm (misnested formatting tags such as
    `<b><i></b></i>`) and foster parenting of text misplaced in a table."""

    # Elements with no end tag; they never open an element.
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "source", "track", "wbr"}
    # The spec's "has an element in scope" boundaries.
    SCOPE = {"applet", "caption", "html", "table", "td", "th", "marquee",
             "object", "template"}
    # The spec's "special" elements: an li/dd/dt start tag stops looking
    # for an open li/dd/dt to close at any of these but address, div, p.
    SPECIAL = {"address", "applet", "area", "article", "aside", "base",
               "basefont", "bgsound", "blockquote", "body", "br", "button",
               "caption", "center", "col", "colgroup", "dd", "details",
               "dir", "div", "dl", "dt", "embed", "fieldset", "figcaption",
               "figure", "footer", "form", "frame", "frameset", "h1", "h2",
               "h3", "h4", "h5", "h6", "head", "header", "hgroup", "hr",
               "html", "iframe", "img", "input", "keygen", "li", "link",
               "listing", "main", "marquee", "menu", "meta", "nav",
               "noembed", "noframes", "noscript", "object", "ol", "p",
               "param", "plaintext", "pre", "script", "search", "section",
               "select", "source", "style", "summary", "table", "tbody",
               "td", "template", "textarea", "tfoot", "th", "thead",
               "title", "tr", "track", "ul", "wbr", "xmp"}
    HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
    # Start tags that close an open <p> (in button scope).
    CLOSES_P = {"address", "article", "aside", "blockquote", "center",
                "details", "dialog", "dir", "div", "dl", "fieldset",
                "figcaption", "figure", "footer", "form", "header",
                "hgroup", "hr", "li", "dd", "dt", "listing", "main", "menu",
                "nav", "ol", "p", "pre", "search", "section", "summary",
                "table", "ul", "xmp", "plaintext"} | HEADINGS
    # Table start tags: the open elements each one closes, and the
    # elements at which the search for one stops. The outermost match
    # before the stop is closed, which closes everything inside it too:
    # a new row closes the open row (and its open cell), and a new
    # section closes the open section, or the open row if there is none.
    # Cells stay in the row and section sets for a cell with no open row
    # around it (`<table><td>1<tr>`): a browser inserts the missing row,
    # and the new row or section closes that row together with the cell.
    TABLE_CLOSES = {
        "td": ({"td", "th"}, {"tr", "table", "template", "html"}),
        "th": ({"td", "th"}, {"tr", "table", "template", "html"}),
        "tr": ({"tr", "td", "th"}, {"tbody", "thead", "tfoot", "table",
                                    "template", "html"}),
        "tbody": ({"tbody", "thead", "tfoot", "tr", "td", "th"},
                  {"table", "template", "html"}),
        "thead": ({"tbody", "thead", "tfoot", "tr", "td", "th"},
                  {"table", "template", "html"}),
        "tfoot": ({"tbody", "thead", "tfoot", "tr", "td", "th"},
                  {"table", "template", "html"}),
    }
    # End tags that close nothing here: content can follow them, and the
    # end of the document closes whatever is left.
    NO_CLOSE = {"body", "html"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pairs = []
        self._stack = []  # [tag, data-site key or None, text parts]

    def _pop_to(self, index):
        """Close the element at `index` and everything opened inside it,
        recording each data-site element's collected text."""
        while len(self._stack) > index:
            _, key, parts = self._stack.pop()
            if key is not None:
                self.pairs.append((key, "".join(parts)))

    def _find(self, wanted, stop, outermost=False):
        """Index of the innermost open element in `wanted`, searching
        outwards and giving up at an element in `stop`; None if absent.
        With `outermost`, the search runs on to the stop (or the bottom of
        the stack) and returns the outermost match it passed instead."""
        found = None
        for index in range(len(self._stack) - 1, -1, -1):
            tag = self._stack[index][0]
            if tag in wanted:
                found = index
                if not outermost:
                    return found
            elif tag in stop:
                return found
        return found

    def _close_found(self, wanted, stop, outermost=False):
        """Close the innermost (or, with `outermost`, the outermost) open
        element in `wanted` (see `_find`), and everything inside it."""
        index = self._find(wanted, stop, outermost)
        if index is not None:
            self._pop_to(index)

    def _close_implied(self, tag):
        """Close the elements whose end tag HTML lets this start tag imply."""
        if tag in self.CLOSES_P:
            self._close_found({"p"}, self.SCOPE | {"button"})
        if tag in ("li", "dd", "dt"):
            wanted = {"li"} if tag == "li" else {"dd", "dt"}
            self._close_found(wanted, self.SPECIAL - {"address", "div", "p"} - wanted)
        elif tag in self.HEADINGS:
            if self._stack and self._stack[-1][0] in self.HEADINGS:
                self._pop_to(len(self._stack) - 1)
        elif tag in ("option", "optgroup"):
            closes = {"option"} if tag == "option" else {"option", "optgroup"}
            while self._stack and self._stack[-1][0] in closes:
                self._pop_to(len(self._stack) - 1)
        elif tag in self.TABLE_CLOSES:
            self._close_found(*self.TABLE_CLOSES[tag], outermost=True)

    def handle_starttag(self, tag, attrs):
        key = dict(attrs).get("data-site")
        self._close_implied(tag)
        if tag in self.VOID:
            # A void element has no content, so it shows no fallback
            # text (None); its key still counts, as the page's selector
            # finds it and the snapshot must cover it.
            if key is not None:
                self.pairs.append((key, None))
            return
        self._stack.append([tag, key, []])

    def handle_startendtag(self, tag, attrs):
        """Treat `<x/>` as a start tag only. `<br/>` is one void tag, and
        HTML ignores the slash on a non-void `<span/>` (it still opens an
        element), so the default start-plus-end would close it at once."""
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        """Close the nearest open `tag` in scope. A void end tag (`</br>`)
        or one with no open match finds nothing and closes nothing."""
        if tag in self.NO_CLOSE:
            return
        self._close_found({tag}, self.SCOPE - {tag})

    def handle_data(self, data):
        for _, key, parts in self._stack:
            if key is not None:
                parts.append(data)

    def close(self):
        """The end of the document closes every element still open."""
        super().close()
        self._pop_to(0)


def hardcoded_fallbacks(html):
    """Return [(data-site key, hardcoded text)] for every data-site
    element in the page, parsed as HTML so attribute order doesn't matter."""
    parser = _FallbackParser()
    parser.feed(html)
    parser.close()
    return parser.pairs


def missing_snapshot_keys(html, data):
    """Return the set of data-site keys the page uses (on any element,
    void ones included) that data.json does not provide."""
    return {key for key, _ in hardcoded_fallbacks(html)} - set(data)


def stale_fallbacks(html, data):
    """List every hardcoded data-site value that differs from data.json,
    formatted as the page's num() would show it."""
    stale = []
    for key, shown in hardcoded_fallbacks(html):
        if shown is None:
            continue  # a void element shows no text to go stale
        want = data.get(key)
        if isinstance(want, int) and not isinstance(want, bool):
            want = f"{want:,}"
        if shown != want:
            stale.append(f"{key}: html {shown!r} != data.json {want!r}")
    return stale


class SiteRefreshTests(unittest.TestCase):
    def run_scenario(self, mode="ok", snapshot=None, wait=200, today="", built_note=""):
        """The page's own script against one answer for data.json; the shown
        values, the note, the dimming, and every request the page made.
        ``today`` (YYYY-MM-DD) sets the harness clock, which is real otherwise;
        ``built_note`` is the note the HTML holds, as the deploy rendered it."""
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        script_path = pathlib.Path(tmpdir) / "page.js"
        script_path.write_text(extract_refresh_script())
        harness_path = pathlib.Path(tmpdir) / "harness.js"
        harness_path.write_text(HARNESS)
        proc = subprocess.run(
            [NODE, str(harness_path), str(script_path), mode,
             json.dumps(snapshot), str(wait), today, built_note],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"node harness failed: {proc.stderr}")
        out = json.loads(proc.stdout)
        # The one request any visit makes: the local snapshot, uncached.
        # Nothing reaches api.github.com, whatever data.json answers.
        self.assertEqual(out["__calls"], [{"url": "data.json", "cache": "no-store"}])
        if today:
            self.assertEqual(out["__today"], today, "the harness clock was not set")
        # A snapshot is dated, never live, and dated by itself: the date shown
        # is the snapshot's own (or "unknown"), never the clock's (Vex, PR #3119
        # r1 F2: asserting "not today" failed on the day a snapshot was taken).
        # The script and the deploy's render-stats.py date and note it alike,
        # a commit count of another day included (r2 F4).
        self.assertNotIn("live", out["__note"].lower())
        if out["__note"].startswith(UNAVAILABLE):
            self.assertEqual(out["generated"], HARDCODED_GENERATED)
        else:
            texts, note = render_stats.figures(snapshot)
            self.assertEqual((out["generated"], out["__note"]), (texts["generated"], note))
        return out

    def assertCheckedIn(self, out, keys):
        for key in keys:
            self.assertRegex(out[key], r"-test$", f"{key} should keep its checked-in value")

    @unittest.skipUnless(NODE, "node unavailable")
    def test_snapshot_fills_every_figure_with_its_date(self):
        out = self.run_scenario(snapshot=SNAPSHOT)
        for key, want in SHOWN.items():
            self.assertEqual(out[key], want, key)
        self.assertEqual(out["__note"], "Snapshot of 2026-01-02")
        self.assertFalse(out["__stale"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_the_shipped_snapshot_is_shown_as_checked_in(self):
        """The real data.json, as the page formats it: the release comes from the
        snapshot, so every release redeploy moves it (Vex F1, PR #2485)."""
        data = json.loads((SITE / "data.json").read_text())
        out = self.run_scenario(snapshot=data)
        for key, _ in hardcoded_fallbacks((SITE / "index.html").read_text()):
            want = data[key]
            self.assertEqual(out[key], f"{want:,}" if isinstance(want, int) else want, key)
        self.assertEqual(out["version"], "v0.6.1")
        self.assertEqual(out["__note"], "Snapshot of " + data["generated"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_a_snapshot_shown_on_its_own_day_passes(self):
        """Vex, PR #3119 r1 F2: on the day a snapshot was taken (every January 2
        for SNAPSHOT, and the day a deploy refreshes data.json), its date is
        today's, and the page is still right to show it."""
        shipped = json.loads((SITE / "data.json").read_text())
        for snap in (SNAPSHOT, shipped):
            with self.subTest(generated=snap["generated"]):
                out = self.run_scenario(snapshot=snap, today=snap["generated"])
                self.assertEqual(out["__today"], snap["generated"])
                self.assertEqual(out["generated"], snap["generated"])
                self.assertEqual(out["__note"], "Snapshot of " + snap["generated"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_derived_values_are_the_snapshots_not_recomputed(self):
        # build-data.py derives the share, the open issues and the push day; the
        # page shows them as stored, even where its inputs would say otherwise.
        snap = dict(SNAPSHOT, loop_share="99%", issues_open=1234, open_issues_count=0,
                    last_activity="2025-06-30", pushed_at="2026-01-01T23:59:00Z")
        out = self.run_scenario(snapshot=snap)
        self.assertEqual((out["loop_share"], out["issues_open"], out["last_activity"]),
                         ("99%", "1,234", "2025-06-30"))
        script = extract_refresh_script()
        for computed in ("Date", "pushed_at", "open_issues_count", "Math.round"):
            self.assertNotIn(computed, script)

    @unittest.skipUnless(NODE, "node unavailable")
    def test_missing_figures_keep_their_checked_in_values(self):
        # Commit activity unavailable at build time with nothing to keep, and a
        # snapshot written before the stars were recorded: the rest still shows.
        snap = {k: v for k, v in SNAPSHOT.items() if k not in ("commits_year", "stars")}
        out = self.run_scenario(snapshot=snap)
        self.assertCheckedIn(out, ["commits_year", "stars"])
        self.assertEqual((out["prs_merged"], out["version"]), ("2,100", "v1.2.3-test"))
        self.assertEqual(out["__note"], "Snapshot of 2026-01-02" + SOME_MISSING)
        self.assertFalse(out["__stale"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_values_the_page_cannot_show_keep_their_checked_in_values(self):
        # A stored relative time ("just now" from before #3040) would stay on
        # screen as long as the snapshot is served; a count must be a number.
        snap = dict(SNAPSHOT, last_activity="just now", stars="11", prs_open=None,
                    forks=[3], version="")
        out = self.run_scenario(snapshot=snap)
        self.assertCheckedIn(out, ["last_activity", "stars", "prs_open", "forks", "version"])
        self.assertEqual(out["commits_year"], "345")
        self.assertEqual(out["__note"], "Snapshot of 2026-01-02" + SOME_MISSING)

    @unittest.skipUnless(NODE, "node unavailable")
    def test_an_undated_snapshot_says_its_date_is_unknown(self):
        # Vex round 4, shadow #1775: never a blank date, and never the date
        # baked into the page for figures it did not supply.
        for generated in (None, "yesterday", "", 20260102):
            snap = {k: v for k, v in SNAPSHOT.items() if k not in ("generated", "refreshed_at")}
            if generated is not None:
                snap["generated"] = generated
            with self.subTest(generated=generated):
                out = self.run_scenario(snapshot=snap)
                self.assertEqual(out["prs_merged"], "2,100")
                self.assertEqual(out["generated"], "unknown")
                self.assertEqual(out["__note"], "Snapshot date unknown")
                self.assertFalse(out["__stale"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_a_kept_commit_count_says_its_own_date(self):
        # Vex, PR #3119 r2 F4: build-data.py keeps the last commit count, with
        # its own ``generated`` day, when GitHub can't count commits, and reads
        # every other figure anew (``refreshed_at``). The snapshot is dated by
        # that read; the count's older day is named, never passed off as the
        # snapshot's, nor the newer figures as the count's.
        snap = dict(SNAPSHOT, generated="2020-01-01", refreshed_at="2026-12-01T00:00:00Z",
                    released="2026-02-03", last_activity="2026-02-01")
        out = self.run_scenario(snapshot=snap)
        self.assertEqual(out["generated"], "2026-12-01")
        self.assertEqual(out["__note"], "Snapshot of 2026-12-01 · commit count as of 2020-01-01")
        self.assertEqual((out["commits_year"], out["last_activity"]), ("345", "2026-02-01"))
        # A count kept with no date of its own says so; a snapshot read whole
        # on one day, or one with no refresh stamp, has one date.
        undated = {k: v for k, v in snap.items() if k != "generated"}
        whole = dict(snap, generated="2026-12-01")
        unstamped = {k: v for k, v in snap.items() if k != "refreshed_at"}
        notes = [self.run_scenario(snapshot=s)["__note"] for s in (undated, whole, unstamped)]
        self.assertEqual(notes, ["Snapshot of 2026-12-01 · commit count undated",
                                 "Snapshot of 2026-12-01", "Snapshot of 2020-01-01"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_no_snapshot_dims_the_checked_in_values(self):
        cases = [("http-error", None), ("offline", None), ("bad-json", None),
                 ("ok", None), ("ok", [1, 2]), ("ok", "data"), ("ok", {}),
                 ("ok", {"generated": "2026-01-02", "error": "x"})]
        for mode, snap in cases:
            with self.subTest(mode=mode, snapshot=snap):
                out = self.run_scenario(mode, snap)
                self.assertCheckedIn(out, HARDCODED_KEYS)
                self.assertEqual(out["__note"], UNAVAILABLE)
                self.assertTrue(out["__stale"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_a_stalled_snapshot_never_holds_the_page(self):
        # Vex, PR #1750 round 2: one deadline bounds headers and body alike.
        # Until it passes, the checked-in values and the static note are what
        # the visitor sees; after it, the note says the figures are unavailable.
        deadline = int(re.search(r"DEADLINE_MS = (\d+);", extract_refresh_script())[1])
        self.assertLessEqual(deadline, 5000)
        for mode in ("hang-headers", "hang-body"):
            with self.subTest(mode=mode):
                out = self.run_scenario(mode, SNAPSHOT, wait=deadline + 500)
                early = out["__early"]
                self.assertCheckedIn(early, HARDCODED_KEYS)
                self.assertEqual((early["__note"], early["__stale"]), ("static-note-test", False))
                self.assertCheckedIn(out, HARDCODED_KEYS)
                self.assertEqual(out["__note"], UNAVAILABLE)
                self.assertTrue(out["__stale"])

    @unittest.skipUnless(NODE, "node unavailable")
    def test_a_failed_read_keeps_the_rendered_snapshots_dates(self):
        # Vex, PR #3119 r3 F4: the deploy rendered a mixed-age snapshot into the
        # page; a data.json that fails or stalls leaves those figures on screen,
        # so their note, the kept commit count's own day included, stays with them.
        mixed = render_stats.figures(dict(SNAPSHOT, generated="2020-01-01",
                                          refreshed_at="2026-12-01T00:00:00Z"))[1]
        self.assertEqual(mixed, "Snapshot of 2026-12-01 · commit count as of 2020-01-01")
        notes = {}
        for mode, wait in (("offline", 200), ("http-error", 200), ("hang-body", 5500)):
            for built in (mixed, "Figures checked in with this page"):
                notes[mode, built] = self.run_scenario(mode, SNAPSHOT, wait, built_note=built)["__note"]
        self.assertEqual(notes, {(mode, built): UNAVAILABLE + (": " + mixed if built == mixed else "")
                                 for mode, built in notes})

    def test_the_page_never_calls_the_github_api(self):
        html = (SITE / "index.html").read_text()
        self.assertNotIn("api.github.com", html)
        script = extract_refresh_script()
        self.assertEqual(re.findall(r"fetch\(([^,)]*)", script), ["'data.json'"])
        for gone in ("relTime", "timedJson", "Live from GitHub", "Mixed sources", "live refresh"):
            self.assertNotIn(gone, html)

    def test_the_script_fills_every_key_the_page_shows(self):
        html = (SITE / "index.html").read_text()
        script = extract_refresh_script()
        listed = re.search(r"var DISPLAY_KEYS = \[([^\]]*)\]", script)[1]
        keys = set(re.findall(r"'(\w+)'", listed)) | {"generated"}
        self.assertEqual(keys, {key for key, _ in hardcoded_fallbacks(html)})
        self.assertEqual(keys, set(HARDCODED_KEYS))

    def test_every_figure_holds_its_space_before_the_snapshot(self):
        """Without JavaScript, or before data.json answers, every figure and the
        note already show text, so loading the snapshot moves nothing; digits
        are tabular, so a count of the same length keeps its width."""
        html = (SITE / "index.html").read_text()
        for key, text in hardcoded_fallbacks(html):
            self.assertTrue(text and text.strip(), f"{key} has no checked-in text")
        notes = re.findall(r'<p class="stats-freshness">(.*?)</p>', html)
        self.assertEqual(len(notes), 2)
        for note in notes:
            self.assertRegex(note, r'<span class="stats-freshness-text">[^<]+</span>')
            self.assertIn('<a href="https://github.com/coe0718/diaktoros">', note)
        css = (SITE / "css" / "home.css").read_text()
        for rule in (".stat-num", ".strip-num"):
            body = re.search(re.escape(rule) + r" \{([^}]*)\}", css)[1]
            self.assertIn("font-variant-numeric: tabular-nums;", body)

    def test_the_freshness_note_is_written_by_the_script(self):
        self.assertIn("stats-freshness-text", extract_refresh_script())
        self.assertIn("stats-stale", extract_refresh_script())

    def test_snapshot_covers_every_page_key(self):
        """Every data-site key in the HTML must exist in data.json,
        or the snapshot fallback silently misses it."""
        html = (SITE / "index.html").read_text()
        keys = {key for key, _ in hardcoded_fallbacks(html)}
        self.assertTrue(keys, "no data-site keys found in index.html")
        data = json.loads((SITE / "data.json").read_text())
        missing = missing_snapshot_keys(html, data)
        self.assertFalse(missing, f"data.json missing keys used by the page: {missing}")

    def test_hardcoded_fallbacks_match_snapshot(self):
        """Every hardcoded data-site value in the HTML must equal the
        checked-in data.json value, formatted as the page's num() would
        show it, so a release stamp that regenerates data.json can't
        leave the last-resort tier a release behind (#2345)."""
        html = (SITE / "index.html").read_text()
        data = json.loads((SITE / "data.json").read_text())
        self.assertTrue(hardcoded_fallbacks(html), "no hardcoded data-site values found in index.html")
        stale = stale_fallbacks(html, data)
        self.assertFalse(stale, "hardcoded fallbacks disagree with data.json:\n" + "\n".join(stale))

    def test_shipped_snapshot_pins_current_release(self):
        """The checked-in snapshot and both pre-JS version displays must
        name the current release (v0.6.1, released 2026-11-12). The
        consistency guard above only checks the HTML and JSON agree with
        each other, so a snapshot left at the previous release passes it
        — this test pins the release itself, and moves with each release
        bump (Vex F1, PR #2485)."""
        data = json.loads((SITE / "data.json").read_text())
        self.assertEqual(data["version"], "v0.6.1")
        self.assertEqual(data["version_url"],
                         "https://github.com/coe0718/diaktoros/releases/tag/v0.6.1")
        self.assertEqual(data["released"], "2026-11-12")
        html = (SITE / "index.html").read_text()
        versions = [text for key, text in hardcoded_fallbacks(html)
                    if key == "version"]
        self.assertEqual(versions, ["v0.6.1", "v0.6.1"],
                         "both pre-JS version displays (hero, stats) must read v0.6.1")

    def test_fallback_check_sees_attributes_after_data_site(self):
        """An element whose data-site is followed by another attribute must
        still be checked, so a stale value there fails the check (#2349)."""
        html = (SITE / "index.html").read_text()
        data = json.loads((SITE / "data.json").read_text())
        original = f'data-site="stars">{data["stars"]:,}<'
        self.assertIn(original, html)
        mutated = html.replace(original, 'data-site="stars" title="stars">999<')
        self.assertIn(("stars", "999"), hardcoded_fallbacks(mutated))
        self.assertTrue(any(line.startswith("stars:") for line in stale_fallbacks(mutated, data)),
                        "stale stars value after a later attribute was not reported")

    def test_snapshot_key_check_sees_void_elements(self):
        """A data-site key on a void element (an input) is still found by
        the page's selector, so the key coverage check must see it."""
        html = (SITE / "index.html").read_text()
        data = json.loads((SITE / "data.json").read_text())
        anchor = f'data-site="stars">{data["stars"]:,}</div>'
        self.assertIn(anchor, html)
        mutated = html.replace(anchor, anchor + '<input data-site="ghost" title="x">', 1)
        self.assertIn(("ghost", None), hardcoded_fallbacks(mutated))
        self.assertEqual(missing_snapshot_keys(mutated, data), {"ghost"})
        self.assertEqual(stale_fallbacks(mutated, data), stale_fallbacks(html, data))

    def test_fallback_check_reads_past_self_closing_void_tag(self):
        """A self-closing `<br/>` inside a data-site element must not end
        that element early and hide the text after it."""
        self.assertEqual(hardcoded_fallbacks('<span data-site="stars">11<br/>999</span>'),
                         [("stars", "11999")])
        html = (SITE / "index.html").read_text()
        data = json.loads((SITE / "data.json").read_text())
        original = f'data-site="stars">{data["stars"]:,}<'
        mutated = html.replace(original, f'data-site="stars" title="stars">{data["stars"]:,}<br/>999<')
        self.assertTrue(any(line.startswith("stars:") for line in stale_fallbacks(mutated, data)),
                        "text after a self-closing <br/> was not checked")

    def test_fallback_check_sees_elements_with_implied_end_tags(self):
        """HTML lets `</li>` (and `</p>`, `</td>`, `</dd>`, `</option>`)
        be omitted. A data-site element whose end tag is implied must
        still be found by both guards, with only its own text."""
        html = (SITE / "index.html").read_text()
        data = json.loads((SITE / "data.json").read_text())
        lists = ('<ul><li data-site="ghost" title="x">x<li>y<li>z<li>w</ul>'
                 '<ul><li data-site="stars" title="x">999<li>y<li>z<li>w</ul>')
        self.assertIn("</body>", html)
        mutated = html.replace("</body>", lists + "</body>", 1)
        found = hardcoded_fallbacks(mutated)
        self.assertIn(("ghost", "x"), found)
        self.assertIn(("stars", "999"), found)
        self.assertEqual(missing_snapshot_keys(mutated, data), {"ghost"})
        stale = stale_fallbacks(mutated, data)
        self.assertTrue(any(line.startswith("stars: html '999'") for line in stale), stale)
        for snippet, want in [
            ('<p data-site="k">1<p>2', ("k", "1")),
            ('<p data-site="k">1<div>2</div>', ("k", "1")),
            ('<table><tr><td data-site="k">1<td>2</table>', ("k", "1")),
            ('<table><tr><td data-site="k">1<tr><td>2</table>', ("k", "1")),
            ('<dl><dt>a<dd data-site="k">1<dt>b<dd>2</dl>', ("k", "1")),
            ('<select><option data-site="k">1<option>2</select>', ("k", "1")),
            ('<ul><li data-site="k">1<ul><li>2</ul>3<li>4</ul>', ("k", "123")),
            ('<div data-site="k">1', ("k", "1")),  # closed by end of document
        ]:
            with self.subTest(snippet=snippet):
                self.assertEqual(hardcoded_fallbacks(snippet), [want])

    def test_fallback_check_closes_row_and_section_with_implied_end_tags(self):
        """A `<tr>` or `<tbody>` start tag that arrives while a cell is open
        closes the open row (or section), not only the cell, as a browser
        does, so a data-site row or section holds only its own text (#2378)."""
        for snippet, want in [
            ('<table><tr data-site="k"><td>1<tr><td>2</table>', ("k", "1")),
            ('<table><tr data-site="k"><th>1<tr><td>2</table>', ("k", "1")),
            ('<table><tr data-site="k"><td>1<tbody><tr><td>2</table>', ("k", "1")),
            ('<table><tbody data-site="k"><tr><td>1<tbody><tr><td>2</table>', ("k", "1")),
            ('<table><thead data-site="k"><tr><td>1<tfoot><tr><td>2</table>', ("k", "1")),
            ('<table><tr data-site="k"><td>1</td><tr><td>2</table>', ("k", "1")),
            # The snippets of #2366 and #2368 (duplicates of #2378), as filed.
            ('<table><tr data-site="stars" title="x"><td>1<tr><td>1</td></tr></table>',
             ("stars", "1")),
            ('<table><tbody data-site="s"><tr><td>1<tbody><tr><td>2</table>', ("s", "1")),
            # A row inside a nested table closes only the nested row.
            ('<table><tr data-site="k"><td>1<table><tr><td>2<tr><td>3</table>4</table>',
             ("k", "1234")),
        ]:
            with self.subTest(snippet=snippet):
                self.assertEqual(hardcoded_fallbacks(snippet), [want])
        html = (SITE / "index.html").read_text()
        data = json.loads((SITE / "data.json").read_text())
        stars = f'{data["stars"]:,}'
        self.assertIn("</body>", html)
        # The row's own text is 999; the next row's text would make it
        # 999<stars>, and the section's would read as the snapshot value.
        for table in (f'<table><tr data-site="stars"><td>999<tr><td>{stars}</table>',
                      f'<table><tbody data-site="stars"><tr><td>999<tbody><tr><td>{stars}</table>'):
            with self.subTest(table=table):
                mutated = html.replace("</body>", table + "</body>", 1)
                stale = stale_fallbacks(mutated, data)
                self.assertIn(f"stars: html '999' != data.json {stars!r}", stale)

    def test_fallback_check_closes_cell_of_implied_row(self):
        """A cell with no open row around it sits in a row the browser
        inserts; a later `<tr>` or section start tag closes that row and
        the cell with it, so the cell holds only its own text."""
        for snippet in ('<table><td data-site="k">1<tr><td>2</table>',
                        '<table><th data-site="k">1<tr><td>2</table>',
                        '<table><td data-site="k">1<tbody><tr><td>2</table>',
                        '<table><td data-site="k">1<thead><tr><td>2</table>',
                        '<table><td data-site="k">1<tfoot><tr><td>2</table>'):
            with self.subTest(snippet=snippet):
                self.assertEqual(hardcoded_fallbacks(snippet), [("k", "1")])
        html = (SITE / "index.html").read_text()
        data = json.loads((SITE / "data.json").read_text())
        stars = f'{data["stars"]:,}'
        self.assertIn("</body>", html)
        # The cell's own text is 999; a cell that kept collecting would
        # read 999 plus the next row's snapshot value instead.
        for after in ("<tr>", "<tbody><tr>"):
            table = f'<table><td data-site="stars">999{after}<td>{stars}</table>'
            with self.subTest(table=table):
                mutated = html.replace("</body>", table + "</body>", 1)
                self.assertIn(f"stars: html '999' != data.json {stars!r}",
                              stale_fallbacks(mutated, data))

    def test_fallback_check_keeps_self_closed_non_void_open(self):
        """HTML ignores the slash on a non-void `<span/>`: the span stays
        open and the text after it is its content, so it must be checked."""
        self.assertEqual(hardcoded_fallbacks('<span data-site="stars"/>999</span>'),
                         [("stars", "999")])
        self.assertEqual(hardcoded_fallbacks('<div data-site="stars">11<span/>999</div>'),
                         [("stars", "11999")])

    def test_fallback_check_ignores_unmatched_end_tags(self):
        """A void end tag (`</br>`, `</img>`) or any end tag with no open
        element to match closes nothing, so it can't hide later text."""
        for stray in ("</br>", "</img>", "</input>", "</div>", "</p>"):
            with self.subTest(stray=stray):
                self.assertEqual(
                    hardcoded_fallbacks(f'<span data-site="stars">11{stray}999</span>'),
                    [("stars", "11999")])


if __name__ == "__main__":
    unittest.main()
