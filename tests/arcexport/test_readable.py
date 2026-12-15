#!/usr/bin/env python3
"""Synthetic tests for arc_readable.py. Run: python3 -I -B -m unittest discover -s tests -t .

Every fixture is built here from the two module test suites' builders; no real data is read. The page-behaviour
test drives find.html's own script in Node with a tiny fake DOM (skipped when node is not installed).
"""

import contextlib
import html.parser
import io
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arc2cra.arcexport import arc_readable as AR  # noqa: E402
from tests.arcexport import test_chromium as TC  # noqa: E402
from tests.arcexport import test_sidebar as TS  # noqa: E402

XSS2 = '<script>alert("MARKER-xss2")</script> tail'


def build_run(root: pathlib.Path) -> pathlib.Path:
    run = root / "arc-export" / "2030-01-02"
    run.mkdir(parents=True)
    TC.build_raw(run)                       # run/raw/Arc/User Data/... (Chromium side)
    arc = run / "raw" / "Arc"
    spaces, items, top = TS.rich_items()
    for it in items:
        if it["id"] == "U1":
            it["childrenIds"].append("XS")
    items.append(TS.tab("XS", "U1", 'https://xss.example/?a=<b>&c="d"', XSS2, last=TS.T0 + 200))
    (arc / "StorableSidebar.json").write_text(json.dumps(TS.sidebar_doc(spaces, items, top)), encoding="utf-8")
    (arc / "StorableArchiveItems.json").write_text(json.dumps({"version": 1, "items": [
        "A1", {"sidebarItem": TS.tab("A1", None, "https://archived.example/", "Archived page"), "reason": "manual",
               "archivedAt": TS.T0 + 86400, "source": {"space": {"_0": "S1"}}}]}), encoding="utf-8")
    q = {
        "gh": {"archetype": {"type": "chromiumArchetype", "associatedValues": {"associatedValue0": {
            "type": "chromiumHistory", "associatedValues": {"url": "https://codehub.example/", "query": "gh",
                                                             "title": "CodeHub MARKER-typed"}}}}, "selectedAt": TS.T0},
        "weather": {"archetype": {"type": "searchWhatYouTyped", "associatedValues": {"search": "weather"}},
                    "selectedAt": TS.T0},
    }
    (arc / "StorableCommandBarAdditionalRanking.json").write_text(json.dumps(
        {"version": 2, "dataByProfile": {"Default": {"queriesToSelectedArchetype": q}}}), encoding="utf-8")
    (run / "raw" / "COPY-LOG.txt").write_text("Arc copy made: 2030-01-02 16:30:00 GMT\nArc version: 1.176.1\n",
                                              encoding="utf-8")
    return run


def find_data(text: str):
    m = re.search(r'<script type="application/json" id="find-data">(.*?)</script>', text, re.S)
    return m.group(1)


class DLCheck(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.max = 0
        self.bad = 0
        self.links = 0

    def handle_starttag(self, tag, attrs):
        if tag == "dl":
            self.depth += 1
            self.max = max(self.max, self.depth)
        elif tag == "a":
            self.links += 1

    def handle_endtag(self, tag):
        if tag == "dl":
            self.depth -= 1
            if self.depth < 0:
                self.bad += 1


def dl_balanced(path):
    p = DLCheck()
    p.feed(pathlib.Path(path).read_text(encoding="utf-8"))
    p.close()
    return p.depth == 0 and p.bad == 0, p.links


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="arc-readable-test-"))
        cls.run_dir = build_run(cls.tmp)
        cls.raw = cls.run_dir / "raw"
        TC.set_writable(cls.raw, False)
        cls.before = TC.snapshot(cls.raw)
        cls.scratch_root = cls.tmp / "scratch-root"
        cls.scratch_root.mkdir(mode=0o700)
        old = tempfile.tempdir
        tempfile.tempdir = str(cls.scratch_root)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cls.rc = AR.main(["arc_readable.py", str(cls.run_dir)])
            cls.stdout = buf.getvalue()
        finally:
            tempfile.tempdir = old
        cls.out = cls.run_dir / "readable"

    @classmethod
    def tearDownClass(cls):
        TC.set_writable(cls.tmp, True)
        shutil.rmtree(cls.tmp)

    def test_exit_and_stdout_counts_only(self):
        self.assertEqual(self.rc, 0)
        printed = json.loads(self.stdout)
        self.assertTrue(printed["raw_unchanged"])
        self.assertEqual(printed["problems"], 0)
        for marker in ("MARKER", "example", "codehub", "<script"):
            self.assertNotIn(marker, self.stdout)

    def test_raw_unchanged_and_scratch_removed(self):
        self.assertEqual(TC.snapshot(self.raw), self.before)
        self.assertEqual(list(self.scratch_root.iterdir()), [])     # nothing in the system's temp folder
        left = [p.name for p in self.run_dir.iterdir() if p.name.startswith(AR.arc_chromium.SCRATCH_PREFIX)]
        self.assertEqual(left, [])                                  # nor in the dated folder, once done

    def test_outputs_private(self):
        for p in self.out.rglob("*"):
            mode = stat.S_IMODE(p.stat().st_mode)
            self.assertEqual(mode, 0o700 if p.is_dir() else 0o600, str(p.relative_to(self.out)))

    def test_expected_files(self):
        for name in ("find.html", "bookmarks.html", "spaces.json", "tabs.csv", "archive.csv", "history.csv",
                     "searches.csv", "README.md", "counts.json", "for-safari.zip", "for-safari/History.json",
                     "for-safari/Bookmarks.html", "cmdt-arc-ranking.json"):
            self.assertTrue((self.out / name).is_file(), name)

    def test_find_html(self):
        text = (self.out / "find.html").read_text(encoding="utf-8")
        self.assertIn('<meta http-equiv="Content-Security-Policy" content="%s">' % AR.CSP, text)
        self.assertNotIn("innerHTML", text)
        self.assertNotIn('<script>alert(', text)
        self.assertEqual(text.count("<script"), 2)          # the JSON block and the app, nothing else
        self.assertNotIn(" ", text)
        for bad in ("<link", " src=", "@import", "url("):
            self.assertNotIn(bad, text)
        data = find_data(text)
        for ch in "<>&":
            self.assertNotIn(ch, data)
        d = json.loads(data)
        counts = json.loads((self.out / "counts.json").read_text())
        self.assertEqual(len(d["r"]), counts["find_html"]["records"])
        self.assertEqual(sum(d["m"]["counts"]), len(d["r"]))
        kinds = {d["k"][r[0]] for r in d["r"]}
        for k in ("favorite", "pinned", "today", "history", "search", "archive", "typed"):
            self.assertIn(k, kinds)
        titles = [r[1] for r in d["r"]]
        self.assertIn(XSS2.replace(" ", " "), titles)   # kept as text, line separator flattened
        typed = [r for r in d["r"] if d["k"][r[0]] == "typed"]
        arc_picks = [r for r in typed if len(r) > 6]            # Arc Cmd+T picks carry the typed text
        self.assertEqual([(r[2], r[6]) for r in arc_picks], [("https://codehub.example/", "gh")])
        self.assertGreater(len(typed), len(arc_picks))          # Chromium Shortcuts rows are 'typed' too
        self.assertEqual(counts["find_html"]["typed_picks_without_url"], 1)
        self.assertEqual(counts["find_html"]["dropped_history_records"], 0)

    def test_for_safari(self):
        self.assertEqual((self.out / "for-safari" / "Bookmarks.html").read_bytes(), (self.out / "bookmarks.html").read_bytes())
        with zipfile.ZipFile(self.out / "for-safari.zip") as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(sorted(z.namelist()), ["Bookmarks.html", "History - Profile 2.json", "History.json"])
            j = json.loads(z.read("History.json"))
        self.assertEqual(j["metadata"]["data_type"], "history")

    def test_bookmark_files_balanced(self):
        for name in ("bookmarks.html", "archive-bookmarks.html", "chromium-bookmarks.html"):
            ok, links = dl_balanced(self.out / name)
            self.assertTrue(ok, name)
            self.assertGreater(links, 0, name)

    def test_readmes(self):
        text = (self.out / "README.md").read_text(encoding="utf-8")
        for head in ("## What's in this folder", "## Find anything", "## Moving to Cra",
                     "## Safari", "## Chrome, Zen, Firefox", "## Passwords", "## Sign-ins (cookies)",
                     "## Not here, and why", "## Sensitive files", "## A newer copy"):
            self.assertIn(head, text)
        self.assertIn("copy --readable", text)
        self.assertNotIn("MARKER", text)
        self.assertIn("| find.html |", text)
        top = (self.run_dir.parent / "README.md").read_text(encoding="utf-8")
        self.assertTrue(top.startswith(AR.README_MARK))
        self.assertIn("`2030-01-02`", top)
        self.assertIn("**newest**", top)

    def test_counts_json(self):
        c = json.loads((self.out / "counts.json").read_text())
        self.assertTrue(c["raw_check"]["unchanged"])
        self.assertEqual(c["run_stats"]["sidebar_stdout_chars"], 0)
        self.assertEqual(c["run_stats"]["chromium_stdout_chars"], 0)
        self.assertEqual(c["run_stats"]["scratch_removed"], 1)
        self.assertEqual(c["sidebar"]["spaces"], 3)
        self.assertGreater(c["chromium"]["history_urls"], 0)
        self.assertTrue(all(isinstance(x, str) for x in c["notes"]))


class RerunAndGuards(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="arc-readable-test-"))
        self.run_dir = build_run(self.tmp)
        TC.set_writable(self.run_dir / "raw", False)

    def tearDown(self):
        TC.set_writable(self.tmp, True)
        shutil.rmtree(self.tmp)

    def quiet(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            return AR.main(["arc_readable.py", str(self.run_dir)])

    def test_rerun_replaces_only_readable(self):
        self.assertEqual(self.quiet(), 0)
        (self.run_dir / "readable" / "stray.txt").write_text("x")
        before = TC.snapshot(self.run_dir / "raw")
        self.assertEqual(self.quiet(), 0)
        self.assertFalse((self.run_dir / "readable" / "stray.txt").exists())
        self.assertEqual(TC.snapshot(self.run_dir / "raw"), before)

    def test_scratch_lives_in_the_copy_folder(self):
        """The database copies go to a scratch folder inside the dated folder, never the system's temp
        folder, and one a stopped run left behind is removed."""
        old = self.run_dir / (AR.arc_chromium.SCRATCH_PREFIX + "old")
        (old / "db-1").mkdir(parents=True)
        (old / "db-1" / "db.sqlite").write_bytes(b"x")
        mine = self.run_dir / "my-notes"
        mine.mkdir()
        seen = []
        real_run = AR.arc_chromium.run

        def spy(raw, scratch, out):
            seen.append((pathlib.Path(scratch).parent, pathlib.Path(scratch).name, sorted(os.listdir(scratch))))
            return real_run(raw, scratch, out)
        AR.arc_chromium.run = spy
        try:
            self.assertEqual(self.quiet(), 0)
        finally:
            AR.arc_chromium.run = real_run
        (parent, name, contents), = seen
        self.assertEqual(parent, self.run_dir.resolve())
        self.assertTrue(name.startswith(AR.arc_chromium.SCRATCH_PREFIX))
        self.assertEqual(contents, [])
        names = sorted(p.name for p in self.run_dir.iterdir())
        self.assertIn("my-notes", names)                            # other folders are left alone
        self.assertEqual([n for n in names if n.startswith(AR.arc_chromium.SCRATCH_PREFIX)], [])
        c = json.loads((self.run_dir / "readable" / "counts.json").read_text())
        self.assertEqual((c["run_stats"]["old_scratch_removed"], c["run_stats"]["scratch_removed"]), (1, 1))

    def test_refuses_symlinked_readable(self):
        target = self.tmp / "elsewhere"
        target.mkdir()
        (target / "keep.txt").write_text("keep")
        os.symlink(target, self.run_dir / "readable")
        with self.assertRaises(SystemExit):
            self.quiet()
        self.assertTrue((target / "keep.txt").exists())

    def test_foreign_top_readme_left_alone(self):
        top = self.run_dir.parent / "README.md"
        top.write_text("my own notes\n")
        self.assertEqual(self.quiet(), 0)
        self.assertEqual(top.read_text(), "my own notes\n")

    def test_missing_raw_stops(self):
        with self.assertRaises(SystemExit):
            AR.export(self.tmp / "nothing-here")


def synthetic_finds():
    f = [
        {"kind": "today", "title": "Project board", "url": "https://board.example/", "where": "Work › Today",
         "when": "2026-12-01T10:00:00+00:00", "score": 1000},
        {"kind": "history", "title": "Project board", "url": "https://board.example/", "where": "Arc history (Default)",
         "when": "2026-12-02T10:00:00+00:00", "score": 5000},
        {"kind": "archive", "title": "Project board", "url": "https://board.example/", "where": "Work",
         "when": "2026-11-01T10:00:00+00:00", "score": 100},
        {"kind": "history", "title": "CodeHub", "url": "https://codehub.example/", "where": "Arc history (Default)",
         "when": "2025-01-01T10:00:00+00:00", "score": 3},
        {"kind": "history", "title": "Why digits matter", "url": "https://blog.example/codehub-tips", "where": "Arc history (Default)",
         "when": "2026-01-01T10:00:00+00:00", "score": 900},
        {"kind": "pinned", "title": "Пример — Википедия", "url": "https://wiki.example/wiki/%D0%9F%D1%80%D0%B8%D0%BC%D0%B5%D1%80",
         "where": "Read › Pinned", "when": "", "score": 1000},
        {"kind": "archive", "title": "Café Résumé", "url": "https://cafe.example/", "where": "Food",
         "when": "2024-05-05T10:00:00+02:00", "score": 100},
        {"kind": "lost", "title": "Ёлка и йогурт", "url": "https://tree.example/", "where": "Old",
         "when": "2023-01-01T00:00:00", "score": 10},
        {"kind": "history", "title": "Bookmarklet", "url": "javascript:alert(1)", "where": "Arc history (Default)",
         "when": "", "score": 50},
        {"kind": "search", "title": "weather example", "url": "https://www.search.example/search?q=weather+example",
         "where": "Search on Searcher (Default)", "when": "2026-11-11T09:00:00+01:00", "score": 3},
        {"kind": "typed", "title": "Mail", "url": "https://mail.example/", "where": "Arc Cmd+T",
         "when": "2026-10-10T00:00:00+00:00", "score": 500, "typed": "zq"},
    ]
    for i in range(450):
        f.append({"kind": "history", "title": "Bulk page %d" % i, "url": "https://bulk.example/%d" % i,
                  "where": "Arc history (Default)", "when": "2020-01-01T00:00:00+00:00", "score": i})
    return f


class FindPage(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="arc-find-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_size_cap_drops_oldest_least_visited_history_only(self):
        finds = synthetic_finds()
        full = AR.write_find_html(self.tmp, finds, {}, {}, limit=10 ** 9)
        limit = full["bytes"] - 3000
        info = AR.write_find_html(self.tmp, finds, {}, {}, limit=limit)
        self.assertGreater(info["dropped_history_records"], 0)
        self.assertLessEqual(info["bytes"], limit)
        d = json.loads(find_data((self.tmp / "find.html").read_text(encoding="utf-8")))
        self.assertEqual(d["m"]["dropped"], info["dropped_history_records"])
        kinds = [d["k"][r[0]] for r in d["r"]]
        for k in ("today", "pinned", "archive", "lost", "search", "typed"):
            self.assertIn(k, kinds)
        kept_bulk = {int(r[1].split()[-1]) for r in d["r"] if r[1].startswith("Bulk page")}
        self.assertTrue(kept_bulk)
        self.assertEqual(min(kept_bulk), 450 - len(kept_bulk))   # lowest scores went first

    def test_js_json_escaping(self):
        s = AR.js_json({"a": "</script><b>&  "})
        self.assertNotRegex(s, "[<>&  ]")
        self.assertEqual(json.loads(s), {"a": "</script><b>&  "})

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_page_behaviour_in_node(self):
        AR.write_find_html(self.tmp, synthetic_finds(), {"copy_made": "2030-01-02"}, {})
        text = (self.tmp / "find.html").read_text(encoding="utf-8")
        data = find_data(text)
        script = text.rsplit("<script>", 1)[1].rsplit("</script>", 1)[0]
        (self.tmp / "data.json").write_text(data, encoding="utf-8")
        (self.tmp / "app.js").write_text(script, encoding="utf-8")
        (self.tmp / "harness.js").write_text(HARNESS, encoding="utf-8")
        r = subprocess.run([shutil.which("node"), str(self.tmp / "harness.js"), str(self.tmp)],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        res = json.loads(r.stdout)
        # Empty query: sidebar tabs first, at most 200 rows.
        self.assertEqual(res["empty"]["titles"][0], "Пример — Википедия")
        self.assertEqual(len(res["bulk"]["titles"]), 200)
        # Prefix of the address beats a mid-word hit with a higher score.
        self.assertEqual(res["code"]["titles"][0], "CodeHub")
        # Case, accents, Cyrillic, yo -> ye, percent-encoded Cyrillic addresses.
        self.assertIn("Café Résumé", res["cafe resume"]["titles"])
        self.assertIn("Пример — Википедия", res["ПРИМЕР"]["titles"])
        self.assertIn("Пример — Википедия", res["wiki/пример"]["titles"])
        self.assertIn("Ёлка и йогурт", res["елка"]["titles"])
        self.assertNotIn("Ёлка и йогурт", res["иогурт"]["titles"])   # short i stays distinct
        # Typed text matches; a repeat of an address already shown is hidden unless it is a sidebar tab.
        self.assertEqual(res["zq"]["titles"], ["Mail"])
        self.assertEqual(res["project"]["titles"].count("Project board"), 2)
        self.assertEqual(sorted(res["project"]["kinds"]), ["History", "Today"])   # the archive repeat is hidden
        self.assertEqual(res["board history"]["titles"], ["Project board"])
        # Chips filter; javascript: is copied, never opened; Enter opens the selected http(s) row.
        self.assertTrue(all(k == "Search" for k in res["chip_search"]["kinds"]))
        self.assertEqual(res["js_enter"]["opened"], [])
        self.assertEqual(res["js_enter"]["copied"], ["javascript:alert(1)"])
        self.assertEqual(res["down_enter"]["opened"][-1], "https://blog.example/codehub-tips")
        self.assertEqual(res["typed_url"]["opened"][-1], "https://nothing-matches-this.example")


HARNESS = r"""
const fs = require('fs'), path = require('path');
const dir = process.argv[2];
const data = fs.readFileSync(path.join(dir, 'data.json'), 'utf8');
const app = fs.readFileSync(path.join(dir, 'app.js'), 'utf8');
const queue = [];
function El(tag) {
  this.tagName = String(tag).toUpperCase(); this.children = []; this.attrs = {}; this.listeners = {};
  this._text = ''; this.className = ''; this.value = ''; this.id = ''; this.title = ''; this.scrollTop = 0;
  const self = this;
  this.classList = {
    toggle(c, on) { const s = new Set(self.className.split(' ').filter(Boolean)); if (on) s.add(c); else s.delete(c); self.className = [...s].join(' '); },
    contains(c) { return self.className.split(' ').includes(c); }
  };
}
El.prototype.appendChild = function (c) { if (c.isFrag) { for (const x of c.children) this.children.push(x); c.children = []; } else this.children.push(c); return c; };
Object.defineProperty(El.prototype, 'textContent', {
  get() { return this._text + this.children.map(c => c.textContent).join(''); },
  set(v) { this._text = String(v); this.children = []; }
});
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
El.prototype.removeAttribute = function (k) { delete this.attrs[k]; };
El.prototype.addEventListener = function (t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); };
El.prototype.scrollIntoView = function () {};
El.prototype.focus = function () { document.activeElement = this; };
const byId = {};
for (const id of ['find-data', 'q', 'list', 'status', 'chips', 'about']) { byId[id] = new El(id === 'q' ? 'input' : 'div'); byId[id].id = id; }
byId['find-data']._text = data;
const docListeners = {};
global.document = {
  activeElement: null,
  getElementById: id => byId[id] || null,
  createElement: t => new El(t),
  createTextNode: s => ({ textContent: String(s), children: [] }),
  createDocumentFragment: () => { const f = new El('#frag'); f.isFrag = true; return f; },
  addEventListener: (t, f) => { (docListeners[t] = docListeners[t] || []).push(f); }
};
const opened = [], copied = [];
global.window = { open: (u) => { opened.push(u); return null; } };
Object.defineProperty(global, 'navigator', { value: { clipboard: { writeText: (t) => { copied.push(t); return Promise.resolve(); } } }, configurable: true });
global.setTimeout = (f) => { queue.push(f); return queue.length; };
global.clearTimeout = () => {};
function drain() { while (queue.length) queue.shift()(); }
eval(app);
drain();
const q = byId.q, list = byId.list, chips = byId.chips;
const LABELS = JSON.parse(data).l;
function rows() {
  const rs = list.children.filter(c => c.className.split(' ').includes('row'));
  return {
    titles: rs.map(r => r.children[0].children[0].textContent),
    kinds: rs.map(r => r.children[1].children[0].textContent)
  };
}
function type(s) { q.value = s; for (const f of q.listeners.input) f({}); drain(); return rows(); }
function key(k) { for (const f of q.listeners.keydown) f({ key: k, preventDefault() {} }); }
const out = {};
out.empty = type('');
for (const s of ['code', 'cafe resume', 'ПРИМЕР', 'wiki/пример', 'елка', 'иогурт', 'zq', 'project', 'board history']) out[s] = type(s);
out.bulk = type('bulk page');
const searchChip = chips.children.find(b => b.children[0].textContent === 'Search');
for (const f of searchChip.listeners.click) f({}); drain();
out.chip_search = type('');
for (const f of searchChip.listeners.click) f({}); drain();
type('bookmarklet'); key('Enter');
out.js_enter = { opened: opened.slice(), copied: copied.slice() };
type('codehub'); key('ArrowDown'); key('Enter');
out.down_enter = { opened: opened.slice() };
type('nothing-matches-this.example'); key('Enter');
out.typed_url = { opened: opened.slice() };
process.stdout.write(JSON.stringify(out));
"""


if __name__ == "__main__":
    unittest.main(verbosity=1)
