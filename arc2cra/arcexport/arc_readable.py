#!/usr/bin/env python3
"""Arc export, last step: RUN/raw -> RUN/readable.

Part of arc2cra. Usually run by `arc2cra copy --readable`. RUN is a dated copy folder made by `copy`.

What it does
  1. Makes a private scratch folder (0700) inside <RUN>, next to raw/, and removes it at the end. A scratch
     folder an earlier run left there (it stopped half way) is removed first. Nothing goes to the system's
     temporary folder, so even a crash leaves no copy of your data outside <RUN>.
  2. Removes <RUN>/readable if it exists (that folder only; raw/ is never touched), then makes it again (0700).
  3. Runs arc_sidebar.run and arc_chromium.run into <RUN>/readable.
  4. Builds find.html (one offline page to find anything again), for-safari/Bookmarks.html, for-safari.zip,
     README.md and counts.json, and a short README.md one level up (in the folder that holds the dated copies).
  5. Re-checks that every file and folder under raw/ has the same size, mode and modification time as before.
  6. Prints counts only. Never a URL, title, search term or any other value from your data.

Python standard library only. No network, no subprocess.
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import pathlib
import re
import shutil
import sys
import time
import zipfile

from . import arc_chromium, arc_sidebar

FIND_MAX_BYTES = 100 * 1000 * 1000   # "about 100 MB": above this, the oldest, least-visited history records go
FIND_ROWS = 200                      # rows rendered at most
TYPED_SCORE = 500                    # Arc Cmd+T picks: between current tabs (1000) and archive (100). Assumed.
KINDS = [("favorite", "Favorite"), ("pinned", "Pinned"), ("today", "Today"), ("typed", "Typed"),
         ("history", "History"), ("search", "Search"), ("archive", "Archive"), ("lost", "Lost")]
SIDEBAR_KINDS = ("favorite", "pinned", "today")
RUN_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(-\d{6})?$")
README_MARK = "<!-- arc-export: written by arc2cra copy --readable; safe to delete -->"
TOOL_DIR = pathlib.Path(os.path.abspath(__file__)).parent.parent   # the arc2cra package folder
EXPORT_CMD = "python3 -I \"%s\" copy --readable" % TOOL_DIR
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
       "base-uri 'none'; form-action 'none'")


# ----------------------------------------------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------------------------------------------

def clean(s) -> str:
    """One-line text with no control characters and no lone surrogates."""
    s = arc_sidebar.clean(s if isinstance(s, str) else ("" if s is None else str(s)))
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        s = s.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    return s


def unix_of(iso) -> int:
    """ISO 8601 (with or without offset; naive = local time) -> Unix seconds, 0 when empty or unreadable."""
    if not iso or not isinstance(iso, str):
        return 0
    try:
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        v = int(dt.timestamp())
    except (ValueError, OverflowError, OSError):
        return 0
    return v if v > 0 else 0


def js_json(obj) -> str:
    """JSON that is safe inside an HTML <script> element: <, >, & and U+2028/U+2029 escaped (rule 8)."""
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def utf8(s: str) -> bytes:
    try:
        return s.encode("utf-8")
    except UnicodeEncodeError:
        return s.encode("utf-8", "surrogatepass").decode("utf-8", "replace").encode("utf-8")


def human(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "bytes" else ("%.1f %s" % (n, unit))
        n /= 1000.0
    return str(n)


def fmt(n) -> str:
    return "{:,}".format(n) if isinstance(n, int) else str(n)


def nof(n, one, many=None) -> str:
    """'1 folder', '2 folders'."""
    return "%s %s" % (fmt(n), one if n == 1 else (many or one + "s"))


def raw_snapshot(raw: pathlib.Path) -> dict:
    """path -> (mode, size, mtime_ns) for every entry under raw, links not followed."""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(raw):
        for nm in dirnames + filenames:
            p = os.path.join(dirpath, nm)
            st = os.lstat(p)
            snap[p] = (st.st_mode, st.st_size, st.st_mtime_ns)
    st = os.lstat(raw)
    snap[str(raw)] = (st.st_mode, st.st_size, st.st_mtime_ns)
    return snap


def copy_log_facts(raw: pathlib.Path) -> dict:
    """'Arc copy made:' and 'Arc version:' lines of raw/COPY-LOG.txt (written by arc2cra copy)."""
    facts = {}
    p = raw / "COPY-LOG.txt"
    try:
        if p.is_file() and not p.is_symlink():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[:20]:
                for key, label in (("made", "Arc copy made:"), ("arc_version", "Arc version:")):
                    if line.startswith(label) and key not in facts:
                        facts[key] = clean(line[len(label):])[:60]
    except OSError:
        pass
    return facts


# ----------------------------------------------------------------------------------------------------------------
# find.html
# ----------------------------------------------------------------------------------------------------------------

def ranking_finds(out: pathlib.Path, stats: dict) -> list:
    """Arc's Cmd+T picks (cmdt-arc-ranking.json, written by arc_sidebar) as 'typed' find records."""
    recs = []
    stats.setdefault("typed_picks_added", 0)
    stats.setdefault("typed_picks_without_url", 0)
    p = out / "cmdt-arc-ranking.json"
    if not p.is_file():
        return recs
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stats["typed_picks_unreadable_file"] = 1
        return recs
    profiles = data.get("profiles") if isinstance(data, dict) else None
    for prof in profiles if isinstance(profiles, list) else []:
        queries = prof.get("queries") if isinstance(prof, dict) else None
        for q in queries if isinstance(queries, list) else []:
            if not isinstance(q, dict):
                continue
            res = q.get("resolved") if isinstance(q.get("resolved"), dict) else {}
            url = q.get("url") if isinstance(q.get("url"), str) and q.get("url") else res.get("url")
            title = q.get("title") if isinstance(q.get("title"), str) and q.get("title") else res.get("title")
            typed = q.get("typed") if isinstance(q.get("typed"), str) else ""
            if not isinstance(url, str) or not url:
                stats["typed_picks_without_url"] += 1
                continue
            recs.append({"kind": "typed", "title": title if isinstance(title, str) else "", "url": url,
                         "where": "Arc Cmd+T", "when": q.get("selected_at") if isinstance(q.get("selected_at"), str) else "",
                         "score": TYPED_SCORE, "typed": typed})
            stats["typed_picks_added"] += 1
    return recs


def encode_finds(finds: list, stats: dict):
    """-> (kinds, labels, wheres, records) where each record is (kind index, bytes of its JSON array, score, time)."""
    kinds = [k for k, _ in KINDS]
    labels = [l for _, l in KINDS]
    kidx = {k: i for i, k in enumerate(kinds)}
    wheres, widx = [], {}
    recs = []
    for f in finds:
        if not isinstance(f, dict):
            continue
        kind = f.get("kind") if isinstance(f.get("kind"), str) else "other"
        if kind not in kidx:
            kidx[kind] = len(kinds)
            kinds.append(kind)
            labels.append(clean(kind).title()[:20] or "Other")
            stats["find_unknown_kinds"] = stats.get("find_unknown_kinds", 0) + 1
        url = f.get("url") if isinstance(f.get("url"), str) else ""
        url = clean(url) if url else ""
        title = clean(f.get("title"))
        if title == url:
            title = ""
        if not url and not title:
            stats["find_skipped_empty"] = stats.get("find_skipped_empty", 0) + 1
            continue
        where = clean(f.get("where"))
        w = widx.get(where)
        if w is None:
            w = widx[where] = len(wheres)
            wheres.append(where)
        t = unix_of(f.get("when"))
        score = f.get("score")
        score = int(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else 0
        row = [kidx[kind], title, url, w, t, score]
        typed = clean(f.get("typed")) if f.get("typed") else ""
        if typed:
            row.append(typed)
        recs.append((kidx[kind], utf8(js_json(row)), score, t))
    return kinds, labels, wheres, recs


def drop_for_size(recs: list, kinds: list, fixed_bytes: int, limit: int) -> tuple:
    """Drops the oldest, least-visited history records until the page fits. -> (kept records, dropped count)."""
    total = fixed_bytes + sum(len(r[1]) + 1 for r in recs)
    if total <= limit:
        return recs, 0
    hist = kinds.index("history") if "history" in kinds else -1
    order = sorted((i for i, r in enumerate(recs) if r[0] == hist), key=lambda i: (recs[i][2], recs[i][3]))
    drop = set()
    for i in order:
        if total <= limit:
            break
        drop.add(i)
        total -= len(recs[i][1]) + 1
    return [r for i, r in enumerate(recs) if i not in drop], len(drop)


def write_find_html(out: pathlib.Path, finds: list, meta_in: dict, stats: dict, limit: int = FIND_MAX_BYTES) -> dict:
    kinds, labels, wheres, recs = encode_finds(finds, stats)
    head, tail = FIND_HEAD.replace("@@CSP@@", CSP).encode("utf-8"), FIND_TAIL.encode("utf-8")

    def prefix_bytes(meta):
        return utf8('{"k":%s,"l":%s,"w":%s,"m":%s,"r":[' % (js_json(kinds), js_json(labels), js_json(wheres),
                                                            js_json(meta)))

    # The meta block changes size by a few bytes once the counts are known; leave room for that.
    fixed = len(head) + len(tail) + len(prefix_bytes(dict(meta_in, total=len(recs), dropped=len(recs),
                                                          counts=[len(recs)] * len(kinds)))) + 2 + 64
    recs, dropped = drop_for_size(recs, kinds, fixed, limit)
    counts = [0] * len(kinds)
    for r in recs:
        counts[r[0]] += 1
    meta = dict(meta_in, total=len(recs), dropped=dropped, counts=counts, rows=FIND_ROWS,
                sidebar=[kinds.index(k) for k in SIDEBAR_KINDS])
    path = out / "find.html"
    with open(path, "wb") as f:
        f.write(head)
        f.write(prefix_bytes(meta))
        for i, r in enumerate(recs):
            if i:
                f.write(b",")
            f.write(r[1])
        f.write(b"]}")
        f.write(tail)
    size = path.stat().st_size
    by_kind = {kinds[i]: counts[i] for i in range(len(kinds)) if counts[i]}
    return {"records": len(recs), "dropped_history_records": dropped, "bytes": size, "where_strings": len(wheres),
            "by_kind": by_kind, "limit_bytes": limit}


FIND_HEAD = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="@@CSP@@">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Find in your Arc data</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%}
body{background:#121116 radial-gradient(1100px 650px at 50% -12%,#352c55 0%,#19171f 55%,#111015 100%) fixed;color:#f2f2f7;
 font:14px/1.35 -apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",Helvetica,Arial,"Segoe UI",sans-serif;
 -webkit-font-smoothing:antialiased}
.wrap{display:flex;flex-direction:column;align-items:center;padding:9vh 16px 24px}
.panel{width:min(760px,100%);background:rgba(37,36,43,.95);border:1px solid rgba(255,255,255,.09);border-radius:14px;
 box-shadow:0 24px 70px rgba(0,0,0,.55),0 0 0 .5px rgba(0,0,0,.6);overflow:hidden;display:flex;flex-direction:column;max-height:80vh}
.bar{display:flex;align-items:center;gap:10px;padding:14px 18px 12px;color:#8e8e96}
.bar svg{flex:none}
#q{flex:1;min-width:0;background:transparent;border:0;outline:0;color:#f5f5f7;font:inherit;font-size:20px;letter-spacing:-.01em;padding:4px 0}
#q::placeholder{color:#7d7d86}
.chips{display:flex;flex-wrap:wrap;gap:6px;padding:0 14px 12px;border-bottom:1px solid rgba(255,255,255,.07)}
.chip{appearance:none;-webkit-appearance:none;border:1px solid rgba(255,255,255,.08);background:rgba(255,255,255,.05);color:#c7c7cc;
 font:inherit;font-size:12px;padding:3px 10px;border-radius:999px;cursor:pointer}
.chip:hover{background:rgba(255,255,255,.1)}
.chip:focus-visible{outline:2px solid #8f7bff;outline-offset:1px}
.chip[aria-pressed="true"]{background:#f2f2f7;color:#17161c;border-color:transparent}
.chip .n{opacity:.6;margin-left:5px;font-variant-numeric:tabular-nums}
#list{overflow-y:auto;padding:6px;flex:1;min-height:0}
.row{display:flex;align-items:center;gap:12px;padding:8px 10px;border-radius:9px;cursor:pointer}
.row.sel{background:rgba(255,255,255,.1)}
.main{flex:1;min-width:0}
.t,.u,.w{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.t{color:#f5f5f7}
.u{color:#8e8e96;font-size:12px;margin-top:1px}
.side{flex:none;max-width:42%;min-width:0;display:flex;flex-direction:column;align-items:flex-end;gap:3px}
.kind{font-size:10.5px;font-weight:600;letter-spacing:.02em;padding:1px 7px;border-radius:5px;background:rgba(255,255,255,.08);color:#d1d1d6}
.k0{background:rgba(255,214,10,.15);color:#ffd84d}.k1{background:rgba(10,132,255,.2);color:#7cc0ff}
.k2{background:rgba(48,209,88,.16);color:#6fdc8c}.k3{background:rgba(191,90,242,.2);color:#d9a6f7}
.k5{background:rgba(100,210,255,.15);color:#8fdcff}.k6{background:rgba(255,159,10,.16);color:#ffb84d}
.k7{background:rgba(255,69,58,.17);color:#ff8a80}
.w{font-size:11px;color:#8e8e96;max-width:100%}
.foot{display:flex;justify-content:space-between;gap:12px;padding:8px 16px;border-top:1px solid rgba(255,255,255,.07);color:#8e8e96;font-size:11.5px}
.foot span:last-child{text-align:right}
.empty{padding:28px 16px;color:#8e8e96;text-align:center}
kbd{font:inherit;font-size:11px;padding:0 5px;border-radius:4px;background:rgba(255,255,255,.08);color:#c7c7cc}
.about{width:min(760px,100%);color:#7d7d86;font-size:11.5px;padding:10px 6px 0;line-height:1.5}
@media (max-width:600px){
 .wrap{padding:0}.panel{border-radius:0;border:0;max-height:none;min-height:100vh}
 .row{flex-direction:column;align-items:stretch;gap:4px}
 .side{max-width:100%;flex-direction:row-reverse;justify-content:space-between;align-items:center}
 .foot span:last-child{display:none}.about{padding:10px 14px 24px}
}
</style>
</head>
<body>
<div class="wrap">
<div class="panel">
<div class="bar"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.6-3.6"/></svg>
<input id="q" type="search" placeholder="Search or Enter URL&#8230;" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" autofocus aria-label="Search your Arc data" role="combobox" aria-controls="list" aria-expanded="true" aria-autocomplete="list"></div>
<div class="chips" id="chips" role="toolbar" aria-label="Filter by kind"></div>
<div id="list" role="listbox" aria-label="Results"><div class="empty">Loading&#8230;</div></div>
<div class="foot"><span id="status" role="status">Loading&#8230;</span><span><kbd>&#8593;</kbd> <kbd>&#8595;</kbd> move &#183; <kbd>Enter</kbd> open &#183; <kbd>Esc</kbd> clear</span></div>
</div>
<div class="about" id="about"></div>
<noscript><p class="about">This page needs JavaScript to search. The same data is in the CSV files next to it.</p></noscript>
</div>
<script type="application/json" id="find-data">"""

FIND_TAIL = r"""</script>
<script>
(function () {
  'use strict';
  var D = JSON.parse(document.getElementById('find-data').textContent);
  var R = D.r, W = D.w, LABEL = D.l, META = D.m, N = R.length;
  var LIMIT = META.rows || 200, KEEP = LIMIT * 3;
  var SIDEBAR = {};
  (META.sidebar || []).forEach(function (k) { SIDEBAR[k] = true; });

  var q = document.getElementById('q'), list = document.getElementById('list');
  var statusEl = document.getElementById('status'), chipsEl = document.getElementById('chips');
  var about = document.getElementById('about');

  function fmt(n) { try { return n.toLocaleString(); } catch (e) { return String(n); } }

  // ---- normalising: case- and accent-insensitive; Cyrillic yo folds to ye, short i stays itself
  var MARKS = /[\u0300-\u036f]/g, NONASCII = /[^\x00-\x7f]/, CTRL = /[\u0000-\u001f\u007f]/g;
  function norm(s) {
    if (!s) return '';
    s = String(s).toLowerCase();
    if (NONASCII.test(s)) {
      s = s.replace(/\u0451/g, '\u0435').replace(/\u0439/g, '\ue000')
           .normalize('NFD').replace(MARKS, '').replace(/\ue000/g, '\u0439').replace(/\u00df/g, 'ss');
    }
    return s;
  }
  var SCHEME = /^[a-z][a-z0-9+.\-]*:(\/\/)?/;
  function normUrl(u) {
    if (!u) return '';
    var s = String(u);
    if (s.indexOf('%') >= 0) { try { s = decodeURI(s); } catch (e) { /* keep as is */ } }
    s = norm(s).replace(SCHEME, '');
    if (s.lastIndexOf('www.', 0) === 0) s = s.slice(4);
    return s;
  }

  // ---- index: one string per record: typed \u0001 title \u0001 url \u0001 where
  var WN = W.map(norm);
  var HAY = new Array(N), O1 = new Int32Array(N), O2 = new Int32Array(N), O3 = new Int32Array(N);
  var TIER = new Uint8Array(N), built = 0, ready = false;
  function buildChunk() {
    var end = Math.min(N, built + 15000);
    for (var i = built; i < end; i++) {
      var r = R[i], ty = r.length > 6 ? norm(r[6]) : '', ti = norm(r[1]), ur = normUrl(r[2]);
      O1[i] = ty.length + 1;
      O2[i] = O1[i] + ti.length + 1;
      O3[i] = O2[i] + ur.length + 1;
      HAY[i] = ty + '\u0001' + ti + '\u0001' + ur + '\u0001' + (WN[r[3]] || '');
    }
    built = end;
    if (built < N) {
      statusEl.textContent = 'Preparing search\u2026 ' + fmt(built) + ' of ' + fmt(N);
      setTimeout(buildChunk, 0);
    } else {
      ready = true;
      search();
    }
  }

  function isWord(c) {
    if (c < 48) return false;
    if (c < 58) return true;
    if (c < 65) return false;
    if (c < 91) return true;
    if (c < 97) return false;
    if (c < 123) return true;
    return c > 127;
  }
  // Match quality, lower is better; -1 = no match.
  // 0 starts the typed text, title or address; 1 starts a word in the title; 2 starts a word in the typed text
  // or address; 3 inside the title; 4 inside the typed text or address; 5/6 only in where.
  function tierOf(i, n) {
    var h = HAY[i], p = h.indexOf(n);
    if (p < 0) return -1;
    var a = O1[i], b = O2[i], c = O3[i], best = 9, guard = 0, t, start, word;
    while (p >= 0 && guard++ < 24) {
      start = (p === 0 && a > 1) || p === a || p === b || p === c;
      word = start || !isWord(h.charCodeAt(p - 1));
      if (p < a) t = start ? 0 : (word ? 2 : 4);
      else if (p < b) t = start ? 0 : (word ? 1 : 3);
      else if (p < c) t = start ? 0 : (word ? 2 : 4);
      else t = word ? 5 : 6;
      if (t < best) { best = t; if (t === 0) break; }
      p = h.indexOf(n, p + 1);
    }
    return best;
  }
  function quality(i, phrase, toks) {
    var t = tierOf(i, phrase);
    if (t >= 0 || toks.length < 2) return t;
    var worst = 0;
    for (var j = 0; j < toks.length; j++) {
      var u = tierOf(i, toks[j]);
      if (u < 0) return -1;
      if (u > worst) worst = u;
    }
    return 10 + worst;
  }

  // ---- ranking: match quality, then score, then recency
  function better(i, j) {
    if (TIER[i] !== TIER[j]) return TIER[i] < TIER[j];
    if (R[i][5] !== R[j][5]) return R[i][5] > R[j][5];
    if (R[i][4] !== R[j][4]) return R[i][4] > R[j][4];
    return i < j;
  }
  // empty search: Favorites, Pinned, Today first (like Arc's open tabs), then newest first
  function betterEmpty(i, j) {
    if (R[i][0] !== R[j][0]) return R[i][0] < R[j][0];
    if (R[i][4] !== R[j][4]) return R[i][4] > R[j][4];
    if (R[i][5] !== R[j][5]) return R[i][5] > R[j][5];
    return i < j;
  }
  function topK(cands, count, k, cmp) {
    var h = [], x, i, n, p, w, l, r, tmp;
    for (x = 0; x < count; x++) {
      i = cands ? cands[x] : x;
      if (h.length < k) {
        h.push(i); n = h.length - 1;
        while (n > 0) { p = (n - 1) >> 1; if (cmp(h[p], h[n])) { tmp = h[p]; h[p] = h[n]; h[n] = tmp; n = p; } else break; }
      } else if (cmp(i, h[0])) {
        h[0] = i; n = 0;
        for (;;) {
          w = n; l = 2 * n + 1; r = l + 1;
          if (l < h.length && cmp(h[w], h[l])) w = l;
          if (r < h.length && cmp(h[w], h[r])) w = r;
          if (w === n) break;
          tmp = h[w]; h[w] = h[n]; h[n] = tmp; n = w;
        }
      }
    }
    h.sort(function (a, b) { return cmp(a, b) ? -1 : (cmp(b, a) ? 1 : 0); });
    return h;
  }

  // ---- state
  var chip = -1, shown = [], sel = -1, timer = 0;
  var last = { q: '', chip: -2, list: null, n: 0 };
  var chipButtons = [];

  function parseQuery(s) {
    var n = norm(String(s).replace(CTRL, ' ')).replace(/\s+/g, ' ').trim();
    if (/^[a-z][a-z0-9+.\-]*:\/\//.test(n)) n = n.replace(SCHEME, '');
    if (n.lastIndexOf('www.', 0) === 0) n = n.slice(4);
    return n;
  }

  function search() {
    if (!ready) return;
    var phrase = parseQuery(q.value), res, total;
    if (!phrase) {
      var cand = null, cn = N;
      if (chip >= 0) {
        cand = new Int32Array(META.counts[chip] || 0); cn = 0;
        for (var i = 0; i < N; i++) if (R[i][0] === chip) cand[cn++] = i;
      }
      res = topK(cand, cn, KEEP, betterEmpty);
      total = cn;
      last = { q: '', chip: chip, list: null, n: 0 };
    } else {
      var toks = phrase.split(' '), base = last.list && last.chip === chip && last.q && phrase.indexOf(last.q) === 0;
      var src = base ? last.list : null, sn = base ? last.n : N, outl = new Int32Array(sn), m = 0, x, j, t;
      for (x = 0; x < sn; x++) {
        j = src ? src[x] : x;
        if (chip >= 0 && R[j][0] !== chip) continue;
        t = quality(j, phrase, toks);
        if (t >= 0) { TIER[j] = t; outl[m++] = j; }
      }
      last = { q: phrase, chip: chip, list: outl, n: m };
      res = topK(outl, m, KEEP, better);
      total = m;
    }
    render(res, total, phrase);
  }

  var DF = null;
  try { DF = new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric' }); } catch (e) { DF = null; }
  function day(t) {
    if (!t) return '';
    var d = new Date(t * 1000);
    try { return DF ? DF.format(d) : d.toISOString().slice(0, 10); } catch (e) { return ''; }
  }
  function full(t) {
    if (!t) return '';
    try { return new Date(t * 1000).toLocaleString(); } catch (e) { return ''; }
  }

  function rowEl(i, pos) {
    var r = R[i];
    var el = document.createElement('div');
    el.className = 'row'; el.id = 'o' + pos; el.setAttribute('role', 'option');
    var main = document.createElement('div'); main.className = 'main';
    var t = document.createElement('div'); t.className = 't';
    t.textContent = r[1] || r[2] || '(no title)';
    main.appendChild(t);
    if (r[1] && r[2]) {
      var u = document.createElement('div'); u.className = 'u'; u.textContent = r[2]; main.appendChild(u);
    }
    var side = document.createElement('div'); side.className = 'side';
    var k = document.createElement('span'); k.className = 'kind k' + r[0]; k.textContent = LABEL[r[0]] || '';
    var where = W[r[3]] || '';
    if (r.length > 6 && r[6]) where = 'typed \u201c' + r[6] + '\u201d \u00b7 ' + where;
    var w = document.createElement('div'); w.className = 'w';
    w.textContent = [where, day(r[4])].filter(Boolean).join(' \u00b7 ');
    side.appendChild(k); side.appendChild(w);
    el.appendChild(main); el.appendChild(side);
    el.title = [where, full(r[4])].filter(Boolean).join('\n');
    el.addEventListener('click', function () { openRec(i); });
    el.addEventListener('mousemove', function () { if (sel !== pos) { sel = pos; highlight(false); } });
    return el;
  }

  function render(res, total, phrase) {
    list.textContent = '';
    shown = [];
    var seen = new Set(), hidden = 0, frag = document.createDocumentFragment();
    for (var x = 0; x < res.length && shown.length < LIMIT; x++) {
      var i = res[x], url = R[i][2];
      if (url && !SIDEBAR[R[i][0]] && seen.has(url)) { hidden++; continue; }
      if (url) seen.add(url);
      frag.appendChild(rowEl(i, shown.length));
      shown.push(i);
    }
    if (!shown.length) {
      var e = document.createElement('div'); e.className = 'empty';
      e.textContent = phrase ? (looksLikeUrl(q.value) ? 'No matches. Press Enter to open ' + q.value.trim() + ' in a new tab.'
                                                      : 'No matches.') : 'Nothing here.';
      frag.appendChild(e);
    }
    list.appendChild(frag);
    sel = shown.length ? 0 : -1;
    highlight(true);
    var s = phrase ? fmt(total) + (total === 1 ? ' match' : ' matches') : fmt(total) + ' items';
    if (shown.length < total) s += ', showing the top ' + fmt(shown.length);
    if (hidden) s += ' (' + fmt(hidden) + ' repeat' + (hidden === 1 ? '' : 's') + ' of an address above hidden)';
    statusEl.textContent = s;
  }

  function highlight(reset) {
    var rows = list.children;
    for (var x = 0; x < rows.length; x++) {
      var on = x === sel;
      if (rows[x].classList.contains('row')) {
        rows[x].classList.toggle('sel', on);
        rows[x].setAttribute('aria-selected', on ? 'true' : 'false');
      }
    }
    if (sel >= 0) {
      q.setAttribute('aria-activedescendant', 'o' + sel);
      if (!reset && rows[sel]) rows[sel].scrollIntoView({ block: 'nearest' });
    } else q.removeAttribute('aria-activedescendant');
    if (reset) list.scrollTop = 0;
  }
  function move(d) {
    if (!shown.length) return;
    sel = Math.max(0, Math.min(shown.length - 1, sel + d));
    highlight(false);
  }

  var OPENABLE = /^(https?|ftp|file|mailto):/i;
  function note(msg) { statusEl.textContent = msg; }
  function openUrl(url) {
    var w = window.open(url, '_blank', 'noopener,noreferrer');
    if (w) { try { w.opener = null; } catch (e) { /* ignore */ } }
  }
  function openRec(i) {
    var url = R[i][2];
    if (!url) { note('This item has no address to open.'); return; }
    if (OPENABLE.test(url)) { openUrl(url); return; }
    // javascript:, data:, arc:, chrome: and the like are never opened from this page; copy instead
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(url).then(function () {
          note('This kind of address cannot be opened from a file, so it was copied. Paste it into a browser\u2019s address bar.');
        }, function () { note('This kind of address cannot be opened from here. Select the grey address and copy it.'); });
        return;
      }
    } catch (e) { /* fall through */ }
    note('This kind of address cannot be opened from here. Select the grey address and copy it.');
  }
  function looksLikeUrl(s) {
    s = String(s).trim();
    return /^(https?:\/\/)?[^\s\/]+\.[a-z]{2,}(\/\S*)?$/i.test(s);
  }

  q.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown') { move(1); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { move(-1); e.preventDefault(); }
    else if (e.key === 'PageDown') { move(8); e.preventDefault(); }
    else if (e.key === 'PageUp') { move(-8); e.preventDefault(); }
    else if (e.key === 'Enter') {
      e.preventDefault();
      if (sel >= 0 && shown[sel] !== undefined) openRec(shown[sel]);
      else if (ready && looksLikeUrl(q.value)) {
        var v = q.value.trim();
        openUrl(/^https?:\/\//i.test(v) ? v : 'https://' + v);
      }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      if (q.value) { q.value = ''; search(); }
    }
  });
  q.addEventListener('input', function () {
    if (timer) clearTimeout(timer);
    timer = setTimeout(search, N > 50000 ? 60 : 15);
  });
  document.addEventListener('keydown', function (e) {
    var a = document.activeElement;
    if (a === q || e.metaKey || e.ctrlKey || e.altKey) return;
    if (a && a.tagName === 'BUTTON' && (e.key === 'Enter' || e.key === ' ')) return;
    if (e.key.length === 1 || e.key === 'ArrowDown' || e.key === 'ArrowUp') q.focus();
  });

  function setChip(k) {
    chip = (chip === k) ? -1 : k;
    chipButtons.forEach(function (b) { b.el.setAttribute('aria-pressed', b.k === chip ? 'true' : 'false'); });
    last = { q: '', chip: -2, list: null, n: 0 };
    search();
    q.focus();
  }
  function addChip(label, n, k) {
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'chip';
    b.setAttribute('aria-pressed', k === chip ? 'true' : 'false');
    b.appendChild(document.createTextNode(label));
    var c = document.createElement('span'); c.className = 'n'; c.textContent = fmt(n); b.appendChild(c);
    b.addEventListener('click', function () { setChip(k); });
    chipsEl.appendChild(b);
    chipButtons.push({ el: b, k: k });
  }
  addChip('All', N, -1);
  LABEL.forEach(function (l, k) { if (META.counts[k]) addChip(l, META.counts[k], k); });

  var lines = [fmt(N) + ' items from your Arc data, searched on this computer only; nothing is sent anywhere.'];
  if (META.copy_made) lines.push('Arc copy made ' + META.copy_made + '.');
  if (META.dropped) lines.push(fmt(META.dropped) + ' of the oldest, least-visited history pages were left out to keep this page small; every page is in history.csv.');
  lines.push('Kinds: Favorite, Pinned and Today are your sidebar tabs now; Typed is what you typed in Arc\u2019s Cmd+T and the page you chose; Archive is Arc\u2019s archive; Lost is a tab seen in an older sidebar backup that is no longer in the sidebar or the archive.');
  about.textContent = lines.join(' ');

  buildChunk();
})();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------------------------------------------------
# for-safari
# ----------------------------------------------------------------------------------------------------------------

def build_for_safari(out: pathlib.Path, stats: dict):
    folder = out / "for-safari"
    folder.mkdir(mode=0o700, exist_ok=True)
    if (out / "bookmarks.html").is_file():
        shutil.copyfile(out / "bookmarks.html", folder / "Bookmarks.html")
        stats["for_safari_bookmarks"] = 1
    files = sorted(p for p in folder.iterdir() if p.is_file() and not p.is_symlink())
    zpath = out / "for-safari.zip"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in files:
            z.write(p, arcname=p.name)   # files at the top level, as Apple lists the files of Safari's own export
    stats["for_safari_files"] = len(files)
    stats["for_safari_zip_bytes"] = zpath.stat().st_size


# ----------------------------------------------------------------------------------------------------------------
# README files
# ----------------------------------------------------------------------------------------------------------------

FILE_INFO = [
    ("README.md", "This guide."),
    ("find.html", "Search everything here, like Arc's Cmd+T. Open it in any browser; it works offline."),
    ("bookmarks.html", "Your Spaces with Favorites, pinned tabs, folders and Today tabs, as bookmarks any browser imports."),
    ("spaces.json", "The full sidebar tree with every detail (icons, colours, profiles, Spaces Arc keeps but hides)."),
    ("tabs.csv", "One row per tab in Favorites, Pinned and Today: Space, folder, title, address, dates."),
    ("archive.csv", "Every tab in Arc's archive, by Space, newest first."),
    ("archive-bookmarks.html", "The archive as bookmarks, in folders by Space and month."),
    ("sidebar-history.csv", "Every tab and folder seen in your sidebar across Arc's own backups, with first and last seen."),
    ("air-traffic-control.csv", "Your Air Traffic Control rules (which links open in which Space)."),
    ("cmdt-arc-ranking.csv", "Arc's Cmd+T memory: what you typed and what you picked, tabs you switched to, commands you used."),
    ("cmdt-arc-ranking.json", "The same Cmd+T memory with every detail."),
    ("boosts/", "Your Boosts: boosts.json plus one folder per Boost (settings, zaps, CSS, JS, HTML when present)."),
    ("history.csv", "Every page in Arc's history, one row per address, with visit and typed counts and last visit."),
    ("visits.csv.gz", "Every single visit, newest first. Compressed: double-click to unpack."),
    ("visits.csv", "Every single visit, newest first."),
    ("searches.csv", "Everything you searched for, with the search engine and when."),
    ("cmd-t.csv", "Addresses you typed into Arc, most-typed first (from Arc's Chromium history)."),
    ("top-sites.csv", "Arc's most-visited sites list."),
    ("search-engines.csv", "Search engines and site searches, including the shortcuts Arc set up."),
    ("extensions.csv", "Your extensions, with Chrome Web Store links to reinstall them."),
    ("chromium-bookmarks.html", "Arc's hidden Chromium bookmarks (most likely a copy of the sidebar kept for extensions)."),
    ("downloads.csv", "Your download history: file, where it came from, where it was saved."),
    ("autofill.csv", "Form entries Arc remembered. Sensitive."),
    ("addresses.csv", "Addresses Arc saved for forms. Sensitive."),
    ("captures/", "Screenshots you took with Arc's capture tool, copied as they are."),
    ("custom-dictionary.txt", "Words you added to Arc's spell-check dictionary."),
    ("arc-settings.plist", "Arc's own app settings, as Arc stored them."),
    ("for-safari/", "History.json and Bookmarks.html in the format Safari's import reads."),
    ("for-safari.zip", "The same two files as one ZIP."),
    ("counts.json", "Every count from this export, plus the technical notes (each marked Verified, Assumed or Needs the app)."),
]
SENSITIVE = ["history.csv", "visits.csv.gz", "visits.csv", "searches.csv", "downloads.csv", "autofill.csv",
             "addresses.csv", "find.html", "for-safari/", "for-safari.zip", "cmd-t.csv", "cmdt-arc-ranking.csv",
             "captures/"]


def copy_plain_extras(raw: pathlib.Path, out: pathlib.Path, stats: dict) -> dict:
    """Copy your content that needs no conversion: Arc's screenshots, the spell-check words, Arc's settings.
    Regular files only (symlinks skipped); folders 0700, files 0600 so a rerun can remove readable/."""
    info = {"captures_files": 0, "captures_bytes": 0, "captures_skipped_links": 0}
    src = raw / "Arc" / "Captures"
    if src.is_dir() and not src.is_symlink():
        dst = out / "captures"
        dst.mkdir(mode=0o700)
        for dirpath, dirnames, filenames in os.walk(src):
            rel = pathlib.Path(dirpath).relative_to(src)
            for d in list(dirnames):
                if os.path.islink(os.path.join(dirpath, d)):
                    dirnames.remove(d)
                    info["captures_skipped_links"] += 1
                else:
                    (dst / rel / d).mkdir(mode=0o700, exist_ok=True)
            for nm in filenames:
                p = os.path.join(dirpath, nm)
                if os.path.islink(p) or not os.path.isfile(p):
                    info["captures_skipped_links"] += 1
                    continue
                target = dst / rel / nm
                shutil.copyfile(p, target)
                os.chmod(target, 0o600)
                info["captures_files"] += 1
                info["captures_bytes"] += target.stat().st_size
    for src_rel, name in (("Arc/User Data/Default/Custom Dictionary.txt", "custom-dictionary.txt"),
                          ("company.thebrowser.Browser.plist", "arc-settings.plist")):
        p = raw / src_rel
        if p.is_file() and not p.is_symlink():
            shutil.copyfile(p, out / name)
            os.chmod(out / name, 0o600)
            info[name] = 1
    stats.update(info)
    return info


def tree_size(p: pathlib.Path) -> int:
    if p.is_file():
        return p.stat().st_size
    total = 0
    for dirpath, _, filenames in os.walk(p):
        for nm in filenames:
            total += os.lstat(os.path.join(dirpath, nm)).st_size
    return total


def listing(out: pathlib.Path) -> list:
    """[(display name, description, bytes)] for every top-level entry of readable/."""
    info = dict(FILE_INFO)
    names = {(p.name + "/" if p.is_dir() else p.name): p for p in out.iterdir()}
    rows = []
    for name, desc in FILE_INFO:
        if name in names or name == "README.md":
            rows.append((name, desc, tree_size(names[name]) if name in names else 0))
    for name in sorted(names):
        if name in info:
            continue
        m = re.fullmatch(r"chromium-bookmarks-(.+)\.html", name)
        desc = ("Arc's hidden Chromium bookmarks for the profile %s." % m.group(1)) if m else "Other output."
        rows.append((name, desc, tree_size(names[name])))
    return rows


def md_cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def readme_text(run: pathlib.Path, out: pathlib.Path, s: dict, c: dict, find: dict, copy: dict,
                not_exported: list, problems: list, files: list) -> str:
    g = lambda d, k: d.get(k, 0) or 0
    L = []
    L.append("# Your Arc data, readable")
    L.append("")
    made = copy.get("made")
    L.append("Made %s from the read-only copy of Arc's data in `%s`%s%s." % (
        datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M"), run / "raw",
        (", copied " + made) if made else "", (" (Arc " + copy["arc_version"] + ")") if copy.get("arc_version") else ""))
    L.append("Nothing here was sent anywhere. Arc stops working on 22 December 2026; these files keep working.")
    L.append("")
    if problems:
        L.append("**Something went wrong in this run:** " + "; ".join(problems) + ". Some files may be missing; "
                 "run the export again (see A newer copy).")
        L.append("")
    L.append("## What's in this folder")
    L.append("")
    L.append("| File | What it is | Size |")
    L.append("|---|---|---|")
    for name, desc, size in files:
        if name == "sidebar-history.csv":
            desc = "Every tab and folder seen in your sidebar across Arc's %d backups, with first and last seen." % g(s, "backups_read")
        shown = "" if name in ("README.md", "counts.json") or not size else human(size)
        L.append("| %s | %s | %s |" % (md_cell(name), md_cell(desc), shown))
    L.append("")
    L.append("Headline counts:")
    L.append("")
    L.append("- Sidebar: %s, %s, %s in %s, %s." % (
        nof(g(s, "spaces"), "Space"), nof(g(s, "favorites"), "Favorite"), nof(g(s, "pinned_tabs"), "pinned tab"),
        nof(g(s, "pinned_folders") + g(s, "today_folders") + g(s, "favorite_folders"), "folder"),
        nof(g(s, "today_tabs"), "Today tab")))
    L.append("- Archive: %s. Older sidebar tabs found only in Arc's backups: %s." % (
        nof(g(s, "archive_items"), "tab"), fmt(g(s, "lost_find_records"))))
    L.append("- History: %s, %s, %s. Arc's Cmd+T memory: %s." % (
        nof(g(c, "history_urls"), "page"), nof(g(c, "visits"), "visit"), nof(g(c, "searches"), "search", "searches"),
        nof(g(s, "ranking_queries"), "typed pick")))
    L.append("- Also: %s, %s, %s, %s." % (
        nof(g(s, "boosts"), "Boost"), nof(g(c, "extensions"), "extension"),
        nof(g(s, "atc_rules"), "Air Traffic Control rule"), nof(g(c, "downloads"), "download")))
    L.append("- Counted but not in these files: %s, %s (sign-ins) on %s." % (
        nof(g(c, "saved_logins"), "saved password"), nof(g(c, "cookies"), "cookie"), nof(g(c, "cookie_sites"), "site")))
    L.append("")
    L.append("CSV files open in Numbers or Excel. A cell that starts with `=` may be read as a formula; if one looks odd, "
             "import the file as text.")
    L.append("")
    L.append("## Find anything")
    L.append("")
    L.append("Open **find.html** (double-click it). It works like Arc's Cmd+T: start typing and it finds tabs, "
             "the archive, history, searches and what you picked in Cmd+T. Use the chips to show one kind only. "
             "Up and down arrows move, Enter opens the page in a new tab, Esc clears.")
    L.append("")
    L.append("It holds %s items (%s MB), so it takes a few seconds to open, and it is happier on a laptop than on a phone." % (
        fmt(find.get("records", 0)), "%.0f" % (find.get("bytes", 0) / 1e6)))
    if find.get("dropped_history_records"):
        L.append("To keep it under about %d MB, %s of the oldest, least-visited history pages were left out of find.html "
                 "only. Every page is still in history.csv." % (find.get("limit_bytes", FIND_MAX_BYTES) // 1000000,
                                                               fmt(find["dropped_history_records"])))
    L.append("")
    L.append("## Moving to Cra")
    L.append("")
    L.append("1. Make a last copy with Arc quit (see A newer copy), so this folder is up to date.")
    L.append("2. Run Cra's own **Import from Arc** once (Settings › Your data › Import from another browser). It brings "
             "your spaces and tabs, the newest 1,500 archived tabs, passwords, cookies, the extensions you tick and the "
             "addresses you typed. Passwords and cookies need the **Arc Safe Storage** item in your login Keychain, so "
             "keep it until that import is done.")
    L.append("3. Then run `arc2cra check`: it counts what Cra's import left out (full history, the older archive, the "
             "Cmd+T memory, site icons, a few habits). Each arc2cra writing step brings one of those over.")
    L.append("")
    L.append("## Safari")
    L.append("")
    L.append("- Bookmarks: in Safari choose **File › Import From › Bookmarks HTML File** and pick bookmarks.html. They arrive "
             "in a folder whose name starts with \"Imported\" at the bottom of the sidebar (Verified: Safari User Guide).")
    L.append("- History: choose **File › Import Browsing Data from File or Folder** and pick the for-safari folder or "
             "for-safari.zip (menu Verified: Safari User Guide). The files follow the format Apple documents for "
             "Safari's own export, and Apple says another browser may write that format for Safari to import (Verified: "
             "Apple developer documentation, \"Importing data exported from Safari\"). **Untested:** no import into "
             "Safari has been tried with these files yet (Needs the app). Each page comes over once, with its last visit "
             "and visit count, not every visit.")
    L.append("")
    L.append("## Chrome, Zen, Firefox")
    L.append("")
    L.append("All three take **bookmarks.html** (and archive-bookmarks.html, if you want the archive as bookmarks). "
             "None of them takes history from a file.")
    L.append("")
    L.append("- Chrome: ⋮ menu › Bookmarks and lists › Import bookmarks and settings › Bookmarks HTML File › Choose file. "
             "Chrome imports history, passwords and search engines only straight from another browser installed on the "
             "same Mac, and from a file only bookmarks (Verified: Google Chrome Help, \"Import Chrome bookmarks & settings\").")
    L.append("- Firefox: Bookmarks › Manage Bookmarks › Import and Backup › Import Bookmarks from HTML, or Settings › General "
             "› Import Data › Bookmarks from HTML file (Verified: Mozilla Support, \"Import Bookmarks from an HTML file\"). "
             "History cannot come from a file: Firefox's file imports are bookmarks (HTML) and passwords (CSV) (Assumed: "
             "Mozilla documents no history file import).")
    L.append("- Zen: built on Firefox, so the same Import and Backup › Import Bookmarks from HTML route (Assumed: Zen's own "
             "documentation does not describe importing).")
    L.append("- Your history stays searchable in find.html and history.csv whichever browser you choose.")
    L.append("")
    L.append("## Passwords")
    L.append("")
    L.append("Not in these files. Arc holds %s saved passwords, encrypted with the **Arc Safe Storage** key in your login "
             "Keychain; this export only counted them. To move them to Apple's Passwords app:" % fmt(g(c, "saved_logins")))
    L.append("")
    L.append("1. Make a safe place first: Disk Utility › File › New Image › Blank Image, Encryption: 256-bit AES. Open it. "
             "(A RAM disk works too.)")
    L.append("2. In Arc: Settings › Passwords › export. Save the CSV straight into that encrypted disk image, nowhere else.")
    L.append("3. Open the Passwords app › File › Import Passwords, and choose that CSV.")
    L.append("4. Destroy the CSV: delete it, eject the disk image and delete the image file.")
    L.append("")
    L.append("If you also keep passwords in another browser, import the browser with the newest passwords first: Apple's "
             "import never replaces a password you already have (Verified: Apple Support, \"The passwords you import won't "
             "replace passwords you already have\"). Cra's own Import from Arc also carries passwords.")
    L.append("")
    L.append("## Sign-ins (cookies)")
    L.append("")
    L.append("Arc has %s cookies on %s sites. They cannot be moved through these files. Cra's own Import from Arc carries them. "
             "The copy keeps them encrypted, readable only with the Arc Safe Storage item in your login Keychain, so do not "
             "uninstall Arc or delete that Keychain item until every import is done." % (
                 fmt(g(c, "cookies")), fmt(g(c, "cookie_sites"))))
    L.append("")
    L.append("## Not here, and why")
    L.append("")
    L.append("- Easels and Notes live on Arc's servers, not on this Mac, and cannot be exported from these files. "
             "Look at them in Arc while it still works.")
    L.append("- Arc's learned Cmd+T ranking: its raw data is here (cmd-t.csv and cmdt-arc-ranking.csv). arc2cra's cmdt "
             "step brings the page picks into Cra.")
    if find.get("typed_picks_without_url"):
        L.append("- %s of Arc's Cmd+T picks have no address (most are searches of what you typed), so they are in "
                 "cmdt-arc-ranking.csv but not in find.html." % fmt(find["typed_picks_without_url"]))
    if find.get("dropped_history_records"):
        L.append("- find.html leaves out %s old, rarely visited history pages (they are in history.csv)."
                 % fmt(find["dropped_history_records"]))
    gz = (out / "visits.csv.gz").exists()
    for x in not_exported:
        x = clean(x)
        if gz:
            x = re.sub(r"\bvisits\.csv\b(?!\.gz)", "visits.csv.gz", x)
        L.append("- " + x)
    L.append("")
    L.append("## Sensitive files")
    L.append("")
    present = [n for n in SENSITIVE if (out / n.rstrip("/")).exists()]
    L.append("%s say a lot about you. Keep this whole folder off iCloud Drive, Dropbox, Google Drive and any shared "
             "folder, and delete it once you no longer need it." % ", ".join(present))
    absent = [n for n in ("autofill.csv", "addresses.csv") if not (out / n).exists()]
    if absent:
        L.append("")
        L.append("%s %s not written: Arc had %s saved (%s)." % (
            " and ".join(absent), "was" if len(absent) == 1 else "were",
            "no form entries or addresses" if len(absent) == 2 else
            ("no form entries" if absent[0] == "autofill.csv" else "no addresses"),
            ", ".join("%s %s" % (fmt(g(c, k)), k.replace("_", " ")) for k in ("autofill_entries", "addresses"))))
    L.append("")
    L.append("## A newer copy")
    L.append("")
    L.append("Quit Arc (Cmd+Q), then paste this into Terminal:")
    L.append("")
    L.append("    %s" % EXPORT_CMD)
    L.append("")
    L.append("It makes a new dated folder next to this one, with its own readable folder. Use the newest folder.")
    L.append("")
    return "\n".join(L)


def top_readme(root: pathlib.Path, current: pathlib.Path) -> str:
    runs = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink() and RUN_NAME_RE.match(p.name))
    newest = runs[-1] if runs else current.name
    L = [README_MARK, "# Arc export", "",
         "Each dated folder here is one copy of Arc's data, made with Arc quit:", "",
         "- `raw/`: the untouched, read-only copy of Arc's own files. Do not edit, move or open them in Arc.",
         "- `readable/`: files made from that copy, to read, search and import into another browser.", "",
         "Copies (newest last):", ""]
    for name in runs:
        has = (root / name / "readable" / "README.md").is_file()
        L.append("- `%s`%s%s" % (name, "" if has else " (no readable folder yet)", "  **newest**" if name == newest else ""))
    L += ["", "Start with `%s/readable/README.md`, and open `%s/readable/find.html` to find anything." % (newest, newest), "",
          "A newer copy: quit Arc (Cmd+Q), then run in Terminal:", "",
          "    %s" % EXPORT_CMD, "",
          "It adds a new dated folder here. Use the newest one.", "",
          "Keep this folder off cloud drives and shared folders: it holds your history and searches.", ""]
    return "\n".join(L)


def write_top_readme(run: pathlib.Path, stats: dict):
    root = run.parent
    if not RUN_NAME_RE.match(run.name):
        stats["top_readme"] = "skipped (run folder name is not a date)"
        return
    p = root / "README.md"
    if p.is_symlink() or (p.exists() and not p.is_file()):
        stats["top_readme"] = "skipped (not a plain file)"
        return
    if p.is_file():
        try:
            first = p.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0]
        except OSError:
            first = ""
        if first.strip() != README_MARK:
            stats["top_readme"] = "skipped (an existing README.md not written by this tool)"
            return
    p.write_text(top_readme(root, run), encoding="utf-8")
    stats["top_readme"] = "written"


# ----------------------------------------------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------------------------------------------

def run_module(name, fn, raw, scratch, out, problems, stats):
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            res = fn(raw, scratch, out)
    except Exception as e:  # keep going: the other module's files are still worth having
        problems.append("%s failed (%s)" % (name, type(e).__name__))
        res = {"counts": {}, "find": [], "not_exported": ["%s did not finish (%s); its files may be missing or partial."
                                                          % (name, type(e).__name__)], "notes": []}
    stats["%s_stdout_chars" % name] = len(buf.getvalue())   # modules print nothing; anything printed is dropped
    if not isinstance(res, dict):
        res = {}
    return {k: res.get(k) or ({} if k == "counts" else []) for k in ("counts", "find", "not_exported", "notes")}


def remove_old_scratch(run: pathlib.Path) -> int:
    """Delete scratch folders an earlier run left in <RUN> when it stopped half way (they hold database
    copies). Only plain folders with the scratch name, directly in <RUN>. Returns how many went."""
    n = 0
    for p in sorted(run.iterdir()):
        if p.name.startswith(arc_chromium.SCRATCH_PREFIX) and p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
            n += int(not p.exists())
    return n


def export(run: pathlib.Path, find_limit: int = FIND_MAX_BYTES) -> dict:
    old_umask = os.umask(0o077)   # every output file 0600, every folder 0700
    try:
        return _export(run, find_limit)
    finally:
        os.umask(old_umask)


def _export(run: pathlib.Path, find_limit: int) -> dict:
    t0 = time.time()
    run = pathlib.Path(run).resolve()
    raw = run / "raw"
    if not (raw / "Arc").is_dir() or raw.is_symlink():
        raise SystemExit("STOP: %s has no raw/Arc folder." % run)
    out = run / "readable"
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise SystemExit("STOP: %s exists but is not a plain folder; not touching it." % out)
    if out.resolve().parent != run or raw.resolve() in out.resolve().parents:
        raise SystemExit("STOP: unexpected readable path.")

    before = raw_snapshot(raw)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(mode=0o700)
    os.chmod(out, 0o700)

    stats = {}
    problems = []
    stats["old_scratch_removed"] = remove_old_scratch(run)
    scratch = arc_chromium.make_scratch(run)
    try:
        side = run_module("sidebar", arc_sidebar.run, raw, scratch, out, problems, stats)
        chrom = run_module("chromium", arc_chromium.run, raw, scratch, out, problems, stats)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    stats["scratch_removed"] = int(not scratch.exists())

    copy = copy_log_facts(raw)
    finds = list(side["find"]) + list(chrom["find"])
    side["find"] = chrom["find"] = None
    find_stats = {}
    finds += ranking_finds(out, find_stats)
    meta = {"copy_made": copy.get("made", "")}
    find_info = write_find_html(out, finds, meta, find_stats, find_limit)
    del finds
    find_info.update(find_stats)

    safari_stats = {}
    build_for_safari(out, safari_stats)
    extras = copy_plain_extras(raw, out, stats)

    after = raw_snapshot(raw)
    raw_check = {"entries_checked": len(before), "unchanged": before == after,
                 "changed_or_added_or_removed": len(set(before.items()) ^ set(after.items()))}
    if not raw_check["unchanged"]:
        problems.append("raw/ changed during the run")

    s, c = side["counts"], chrom["counts"]
    not_exported = list(side["not_exported"]) + list(chrom["not_exported"])
    not_exported.append(
        "Kept only in raw/Arc (no browser can import them from a file): site data (User Data/Default/Local Storage, "
        "IndexedDB, Session Storage), Chromium's own session files (Sessions), and Arc's caches (ArchiveSnapshotCache, "
        "ArchiveItemsFaviconCache, SidebarItemsFaviconCache, BoostsImageCache, RemoteAssetDirectory). Keep raw/ for "
        "these.")
    if c.get("searches", 0) > find_info.get("by_kind", {}).get("search", c.get("searches", 0)):
        not_exported.append(
            "A few searches whose result page Chromium marks hidden are in searches.csv but not in find.html.")
    if not extras.get("captures_files"):
        not_exported.append("Arc screenshots (raw/Arc/Captures): none found in this copy.")
    my_notes = [
        "Verified (this run): raw/ was re-checked after the run; %d files and folders have the same size, mode and "
        "modification time as before: %s." % (raw_check["entries_checked"], "yes" if raw_check["unchanged"] else "NO"),
        "find.html holds the find records of both modules plus %d of Arc's Cmd+T picks (cmdt-arc-ranking.json queries "
        "with an address) as kind 'typed', score %d. Assumed: that score, placed between current tabs (1000) and the "
        "archive (100)." % (find_info.get("typed_picks_added", 0), TYPED_SCORE),
        "find.html ranks by match quality (start of title, address or typed text; start of a word; anywhere; only in "
        "'where'), then score, then recency; it renders at most %d rows and hides a row whose address already appears "
        "higher up, unless it is a Favorite, Pinned or Today tab. Matching ignores case and accents; Cyrillic yo matches "
        "ye; short i stays distinct." % FIND_ROWS,
        "find.html opens only http, https, ftp, file and mailto addresses; any other address (javascript:, data:, arc:, "
        "chrome:) is copied instead, so a stored address can never run script in the page. Data is embedded as JSON with "
        "<, >, & and U+2028/U+2029 escaped and rendered with textContent only.",
        "for-safari.zip holds its files at the top level, as Apple lists the files of Safari's own export (Verified: "
        "file names, Apple developer documentation). Whether Safari wants them in a folder inside the ZIP: Needs the app.",
    ]
    if find_info.get("dropped_history_records"):
        my_notes.append("find.html would exceed %d bytes, so %d history records (lowest score first, then oldest) were "
                        "left out of find.html only; history.csv has them all." % (find_limit, find_info["dropped_history_records"]))

    # README first, so the file table includes it with its size; counts.json last.
    (out / "README.md").write_text("", encoding="utf-8")
    (out / "counts.json").write_text("{}", encoding="utf-8")
    files = listing(out)
    readme = readme_text(run, out, s, c, find_info, copy, not_exported, problems, files)
    (out / "README.md").write_text(readme, encoding="utf-8")

    top_stats = {}
    try:
        write_top_readme(run, top_stats)
    except OSError as e:
        top_stats["top_readme"] = "failed (%s)" % type(e).__name__

    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak_mb = int(peak / (1024 * 1024)) if sys.platform == "darwin" else int(peak / 1024)
    except (ImportError, OSError, ValueError):
        peak_mb = 0

    summary = {
        "format": "arc-readable-counts/1",
        "made": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "run": run.name,
        "arc_copy": copy,
        "sidebar": s,
        "chromium": c,
        "find_html": find_info,
        "for_safari": safari_stats,
        "raw_check": raw_check,
        "run_stats": dict(stats, **top_stats, seconds=round(time.time() - t0, 1), peak_memory_mb=peak_mb),
        "problems": problems,
        "not_exported": not_exported,
        "notes": my_notes + list(side["notes"]) + list(chrom["notes"]),
    }
    entries = [p for p in out.rglob("*") if p.is_file()]
    summary["readable"] = {"files": len(entries),
                           "bytes_excluding_counts_json": sum(p.stat().st_size for p in entries if p.name != "counts.json" or p.parent != out)}
    with open(out / "counts.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
        f.write("\n")
    return summary


def summary_counts(summary: dict) -> dict:
    """The counts of one export, as `copy --readable` reports them. Counts only."""
    s, c, f = summary["sidebar"], summary["chromium"], summary["find_html"]
    keys_s = ("spaces", "favorites", "pinned_tabs", "today_tabs", "archive_items", "boosts", "ranking_queries",
              "lost_find_records", "backups_read", "backups_failed")
    keys_c = ("history_urls", "visits", "searches", "typed_urls", "extensions", "downloads", "saved_logins",
              "cookies", "safari_history_entries")
    return {
        "sidebar": {k: s.get(k, 0) for k in keys_s},
        "chromium": {k: c.get(k, 0) for k in keys_c},
        "find_html": {k: f.get(k) for k in ("records", "dropped_history_records", "bytes", "typed_picks_added",
                                             "typed_picks_without_url")},
        "readable_files": summary["readable"]["files"],
        "raw_unchanged": summary["raw_check"]["unchanged"],
        "problems": len(summary["problems"]),
        "seconds": summary["run_stats"]["seconds"],
    }


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    if len(argv) != 2:
        print("usage: arc_readable <RUN dir, a dated folder made by arc2cra copy>", file=sys.stderr)
        return 2
    os.umask(0o077)
    summary = export(pathlib.Path(argv[1]).expanduser())
    print(json.dumps(summary_counts(summary), indent=1, sort_keys=True))
    return 0 if not summary["problems"] and summary["raw_check"]["unchanged"] else 1


if __name__ == "__main__":
    sys.exit(main())
