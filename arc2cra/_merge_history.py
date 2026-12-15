"""Merge Arc's browsing history into a copy of Cra's Default History. Internal to arc2cra.

The `history` step (arc2cra/history.py) calls these functions; it does the backup, the browser
checks and the swap. Nothing here writes outside the paths it is given, and nothing here prints.

    build(arc, cra, out, ...)      writes `out` (a new file, never in place) and returns a log
    plan(arc, cra, ...)            counts only, writes nothing
    check(db, arc, cra, ...)       PRAGMA integrity_check plus every count and hash check of `db`
                                   against the inputs; returns a counts-only report
    unmerge(cra, out, boundary)    removes the marker visits and the URLs the merge added that are
                                   left with no visits; keeps Cra's own rows. Writes a new file.
    selftest()                     synthetic rows in a temporary folder

Route: Arc's urls and visits are inserted into a copy of Cra's own History (both Chromium 159,
History schema 70). Imported visits get a visit_source row with source = 4 (SOURCE_IE_IMPORTED),
or 5 (SOURCE_SAFARI_IMPORTED) if asked. keyword_search_terms, Favicons, visited_links, segments,
clusters, annotations and downloads are not merged.

The merge rules come from reading Chromium's BSD-3 source at tag 159.0.8154.74 (how visits are
counted, typed_count, the visit_source values, the meta versions) and Cra's MIT source (what Cmd-T
reads, the no-expiry patch). No code was copied; column names and constants are facts.

Privacy: everything returned is counts, hashes, schema names and timings. Error messages never
carry a row value (no URL, title, term or domain).
"""

import calendar
import collections
import datetime
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import stat
import tempfile
import time
import urllib.parse

TOOL_VERSION = "1.0"
SCHEMA_VERSION = 70          # Cr: history_database.cc kCurrentVersionNumber at 159
MAX_COMPATIBLE = 70          # Chromium refuses a file whose last_compatible_version > 70
MARKER_DEFAULT = 4           # SOURCE_IE_IMPORTED
MARKER_CHOICES = (4, 5)      # 5 = SOURCE_SAFARI_IMPORTED, the alternative
TIME_MIN_US = 13_000_000_000_000_000          # late 2012, µs since 1601-01-01 UTC
DAY_US = 86_400 * 1_000_000
UNIX_EPOCH_DELTA_US = 11_644_473_600 * 1_000_000
CORE_MASK = 0xFF
CORE_RELOAD = 8
SQLITE_READONLY_ROLLBACK = 776
SKIP_SCHEMES = ("javascript:", "chrome:", "chrome-untrusted:", "devtools:", "view-source:")

URL_COLS = ("id", "url", "title", "visit_count", "typed_count", "last_visit_time", "hidden")
# The 18 columns of a v70 `visits` table, in the order Chrome 159 creates them.
VISIT_COLS = ("id", "url", "visit_time", "from_visit", "external_referrer_url", "transition",
              "segment_id", "visit_duration", "incremented_omnibox_typed_score", "opener_visit",
              "originator_cache_guid", "originator_visit_id", "originator_from_visit",
              "originator_opener_visit", "is_known_to_sync", "consider_for_ntp_most_visited",
              "visited_link_id", "app_id")
VS_COLS = ("id", "source")
REQUIRED = (("urls", URL_COLS), ("visits", VISIT_COLS), ("visit_source", VS_COLS))
MERGED_TABLES = ("urls", "visits", "visit_source", "sqlite_sequence")

# Tables that reference visit ids / url ids; unmerge removes rows left dangling.
VISIT_REF_TABLES = (("content_annotations", "visit_id"), ("context_annotations", "visit_id"),
                    ("clusters_and_visits", "visit_id"), ("cluster_visit_duplicates", "visit_id"),
                    ("cluster_visit_duplicates", "duplicate_visit_id"))
URL_REF_TABLES = (("keyword_search_terms", "url_id"), ("visited_links", "link_url_id"))

INSERT_URL_SQL = ("INSERT INTO urls (id, url, title, visit_count, typed_count, last_visit_time, hidden) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?)")
INSERT_VISIT_SQL = ("INSERT INTO visits (" + ", ".join(VISIT_COLS) + ") VALUES ("
                    + ", ".join("?" * len(VISIT_COLS)) + ")")
INSERT_VS_SQL = "INSERT INTO visit_source (id, source) VALUES (?, ?)"
UPDATE_URL_SQL = ("UPDATE urls SET title = ?, visit_count = ?, typed_count = ?, last_visit_time = ?, "
                  "hidden = ? WHERE id = ?")

_STAGE = ["start"]
_EPOCH_1601 = datetime.datetime(1601, 1, 1)


class MergeError(Exception):
    """A refusal or failed precondition. Messages are fixed text, labels, schema names and counts."""


class HotJournal(MergeError):
    pass


class ChecksFailed(MergeError):
    """A check of the output failed; the output was deleted. `checks` lists every check (counts only)."""

    def __init__(self, message, checks=None):
        MergeError.__init__(self, message)
        self.checks = checks or []


def stage(name):
    _STAGE[0] = name


def current_stage():
    """The stage the last call reached (for error messages: a fixed name)."""
    return _STAGE[0]


# --------------------------------------------------------------------------- paths
# Where inputs may be read from and outputs written to is the caller's business: the history step
# builds inside its private run folder and never points an output into Cra's or Arc's folders.

def prepare_out(out):
    """The output's folder must be private (0700); the output and its partial files must not exist."""
    out_dir = os.path.dirname(out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir, mode=0o700)
    mode = stat.S_IMODE(os.stat(out_dir).st_mode)
    if mode & 0o077:
        raise MergeError("refusing: the output folder must be private (0700), it is %o" % mode)
    for p, what in ((out, "the output"), (out + ".partial", "the output's .partial"),
                    (out + ".partial-journal", "the output's .partial-journal")):
        if os.path.lexists(p):
            raise MergeError("refusing: %s already exists" % what)
    return out_dir


# --------------------------------------------------------------------------- sqlite helpers

def journal_state(db_path):
    j = db_path + "-journal"
    if not os.path.lexists(j):
        return "absent"
    size = os.path.getsize(j)
    if size == 0:
        return "empty"
    with open(j, "rb") as f:
        head = f.read(8)
    return "cold" if not any(head) else "hot"


def wal_state(db_path):
    w = db_path + "-wal"
    if os.path.lexists(w) and os.path.getsize(w) > 0:
        return "present"
    return "absent"


def open_ro(path):
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA cell_size_check=ON")
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as e:
        con.close()
        if getattr(e, "sqlite_errorcode", None) == SQLITE_READONLY_ROLLBACK:
            raise HotJournal("hot journal: SQLite needs to roll it back")
        raise
    return con


def open_input(path, label, allow_rollback_copy=False, tmp_parent=None, cleanup=None):
    """Open an input read-only. A hot journal stops the run, except for Arc, where the file
    and its journal are copied into a private temp folder and rolled back there."""
    info = {"journal": journal_state(path), "wal": wal_state(path), "rolled_back_copy": False}
    if info["wal"] == "present":
        raise MergeError("%s: a non-empty -wal file exists; refusing" % label)
    try:
        if info["journal"] == "hot":
            raise HotJournal("hot journal header")
        return open_ro(path), info
    except HotJournal:
        if not allow_rollback_copy:
            raise MergeError("%s: hot journal; refusing (start and quit the browser, then copy again)"
                             % label)
    tmp = tempfile.mkdtemp(prefix=".%s-rollback-" % label, dir=tmp_parent)
    if cleanup is not None:
        cleanup.append(tmp)
    db = os.path.join(tmp, "History")
    shutil.copyfile(path, db)
    shutil.copyfile(path + "-journal", db + "-journal")
    rw = sqlite3.connect(db, isolation_level=None)
    rw.execute("PRAGMA trusted_schema=OFF")
    rw.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()   # plays the journal back
    rw.close()
    if journal_state(db) == "hot":
        raise MergeError("%s: rollback copy still has a hot journal" % label)
    info["rolled_back_copy"] = True
    return open_ro(db), info


def table_columns(con, table):
    """[(name, type, notnull, dflt_value, pk)]"""
    return [(r[1], r[2], r[3], r[4], r[5])
            for r in con.execute('PRAGMA table_info("%s")' % table.replace('"', '""'))]


def tables(con):
    return [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]


def table_counts(con):
    return {t: con.execute('SELECT COUNT(*) FROM "%s"' % t.replace('"', '""')).fetchone()[0]
            for t in tables(con)}


def has_table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                       (name,)).fetchone() is not None


def sequence(con, name):
    if not has_table(con, "sqlite_sequence"):
        return 0
    r = con.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (name,)).fetchone()
    return int(r[0]) if r and r[0] is not None else 0


def max_id(con, table):
    return con.execute('SELECT COALESCE(MAX(id), 0) FROM "%s"' % table).fetchone()[0]


def qcols(names):
    return ", ".join('"%s"' % n.replace('"', '""') for n in names)


def sorted_cols(con, table):
    return sorted(c[0] for c in table_columns(con, table))


def digest_rows(rows, skip_first_in=None):
    h = hashlib.sha256()
    n = 0
    for row in rows:
        if skip_first_in is not None and row[0] in skip_first_in:
            continue
        h.update(repr(tuple(row)).encode("utf-8", "surrogatepass"))
        h.update(b"\n")
        n += 1
    return {"sha256": h.hexdigest(), "rows": n}


def digest_sql(con, sql, params=(), skip_first_in=None):
    return digest_rows(con.execute(sql, params), skip_first_in)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def file_info(path):
    return {"bytes": os.path.getsize(path), "sha256": sha256_file(path)}


def now_us():
    return time.time_ns() // 1000 + UNIX_EPOCH_DELTA_US


def date_to_us(text):
    d = datetime.datetime.strptime(text, "%Y-%m-%d")
    return calendar.timegm(d.timetuple()) * 1_000_000 + UNIX_EPOCH_DELTA_US


def year_key(t):
    if not isinstance(t, int):
        return "invalid"
    try:
        return str((_EPOCH_1601 + datetime.timedelta(microseconds=t)).year)
    except (OverflowError, ValueError):
        return "invalid"


def sort_years(counter):
    return {k: counter[k] for k in sorted(counter)}


# --------------------------------------------------------------------------- preflight

def preflight(con, label, role, check_versions=True):
    """Structural checks (always) and the known meta versions (unless check_versions is False: the
    caller's version gate was overridden with --allow-untested-versions)."""
    names = dict(con.execute("SELECT name, type FROM sqlite_master"))
    for t in ("meta", "urls", "visits", "visit_source"):
        if names.get(t) != "table":
            raise MergeError("%s: missing table %s" % (label, t))
    meta = dict(con.execute("SELECT key, value FROM meta WHERE key IN ('version', 'last_compatible_version')"))
    try:
        version = int(meta["version"])
        compat = int(meta["last_compatible_version"])
    except (KeyError, TypeError, ValueError):
        raise MergeError("%s: meta version unreadable" % label)
    if check_versions and version != SCHEMA_VERSION:
        raise MergeError("%s: meta.version is %d, expected %d" % (label, version, SCHEMA_VERSION))
    if check_versions and compat > MAX_COMPATIBLE:
        raise MergeError("%s: last_compatible_version %d is above %d" % (label, compat, MAX_COMPATIBLE))
    qc = [r[0] for r in con.execute("PRAGMA quick_check")]
    if qc != ["ok"]:
        raise MergeError("%s: quick_check failed (%d messages)" % (label, len(qc)))
    for table, req in REQUIRED:
        cols = table_columns(con, table)
        have = {c[0] for c in cols}
        missing = [c for c in req if c not in have]
        if missing:
            raise MergeError("%s: %s lacks columns %s" % (label, table, ",".join(missing)))
        if role == "cra":
            drift = [c[0] for c in cols if c[0] not in req and c[2] and c[3] is None and not c[4]]
            if drift:
                raise MergeError("%s: schema drift, extra NOT NULL column without default in %s: %s"
                                 % (label, table, ",".join(drift)))
    tv = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone()[0]
    if role == "cra" and tv:
        raise MergeError("%s: has %d triggers/views; Chromium creates none" % (label, tv))
    return {"version": version, "last_compatible_version": compat, "quick_check": "ok",
            "triggers_views": tv}


# --------------------------------------------------------------------------- Arc data and plan

class ArcData(object):
    """Arc's urls and visits, read once into memory."""

    def __init__(self, con):
        self.urls = {}
        for r in con.execute("SELECT id, url, title, visit_count, typed_count, last_visit_time, hidden "
                             "FROM urls"):
            self.urls[r[0]] = r[1:]
        self.visits = con.execute(
            "SELECT id, url, visit_time, from_visit, opener_visit, transition, visit_duration, "
            "incremented_omnibox_typed_score, consider_for_ntp_most_visited, external_referrer_url "
            "FROM visits ORDER BY visit_time, id").fetchall()
        self._by_id = None

    def visit_key(self, avid):
        """(url string, visit_time) of an Arc visit id, or None."""
        if self._by_id is None:
            self._by_id = {v[0]: (v[1], v[2]) for v in self.visits}
        r = self._by_id.get(avid)
        if r is None:
            return None
        u = self.urls.get(r[0])
        return (u[0] if u else None, r[1])


def _nz(v, default=0):
    return default if v is None else v


class Plan(object):
    def __init__(self):
        self.urls_base = 0
        self.visits_base = 0
        self.url_rows = []          # rows for INSERT_URL_SQL
        self.visit_rows = []        # rows for INSERT_VISIT_SQL (VISIT_COLS order)
        self.inserted_avids = []    # Arc visit ids, parallel to visit_rows
        self.url_updates = []       # rows for UPDATE_URL_SQL
        self.updated_ids = set()    # Cra url ids changed by url_updates
        self.visit_map = {}
        self.skipped_urls = collections.Counter()
        self.skipped_visits = collections.Counter()
        self.arc_per_year = collections.Counter()
        self.skipped_per_year = collections.Counter()
        self.inserted_per_year = collections.Counter()
        self.overlap_out_ids = set()
        self.overlap_arc_rows = 0
        self.new_arc_rows_used = 0
        self.arc_dup_url_strings_merged = 0
        self.arc_new_visit_count_sum = 0
        self.output_dup_url_strings = 0
        self.from_set = self.from_unresolved = self.opener_set = self.opener_unresolved = 0
        self.arc_urls = 0
        self.arc_visits = 0

    def is_empty(self):
        return not self.url_rows and not self.visit_rows and not self.url_updates

    def summary(self):
        skipped_u = sum(self.skipped_urls.values())
        skipped_v = sum(self.skipped_visits.values())
        return {
            "arc_urls": self.arc_urls,
            "arc_visits": self.arc_visits,
            "overlap_urls": len(self.overlap_out_ids),
            "overlap_arc_url_rows": self.overlap_arc_rows,
            "overlap_urls_updated": len(self.url_updates),
            "urls_inserted": len(self.url_rows),
            "arc_dup_url_strings_merged": self.arc_dup_url_strings_merged,
            "visits_inserted": len(self.visit_rows),
            "visit_source_inserted": len(self.visit_rows),
            "skipped_urls": dict(sorted(self.skipped_urls.items())),
            "skipped_visits": dict(sorted(self.skipped_visits.items())),
            "from_visit_set": self.from_set,
            "from_visit_unresolved_to_0": self.from_unresolved,
            "opener_visit_set": self.opener_set,
            "opener_visit_unresolved_to_0": self.opener_unresolved,
            "output_dup_url_strings_before": self.output_dup_url_strings,
            "arc_new_urls_visit_count_sum": self.arc_new_visit_count_sum,
            "identity_urls_ok": (self.arc_urls == self.overlap_arc_rows + skipped_u + self.new_arc_rows_used
                                 and len(self.url_rows) == self.new_arc_rows_used
                                 - self.arc_dup_url_strings_merged),
            "identity_visits_ok": self.arc_visits == len(self.visit_rows) + skipped_v,
        }


def compute_plan(arc, out, now=None, prune_before_us=None):
    """Plan the merge of `arc` (ArcData) into the database `out` (any connection to the
    Cra-side file). Reads `out`, never writes it."""
    p = Plan()
    now = now if now is not None else now_us()
    upper = now + DAY_US
    p.urls_base = max(sequence(out, "urls"), max_id(out, "urls"))
    p.visits_base = max(sequence(out, "visits"), max_id(out, "visits"), max_id(out, "visit_source"))

    out_urls, canon = {}, {}
    for oid, u in out.execute("SELECT id, url FROM urls ORDER BY id"):
        if u is None:
            continue
        if u in out_urls:
            canon[oid] = out_urls[u]
            p.output_dup_url_strings += 1
        else:
            out_urls[u] = oid
            canon[oid] = oid
    existing = {}
    for vid, uid, t in out.execute("SELECT id, url, visit_time FROM visits ORDER BY id"):
        k = (canon.get(uid, uid), t)
        if k not in existing:
            existing[k] = vid          # lowest id with this key

    p.arc_urls = len(arc.urls)
    p.arc_visits = len(arc.visits)
    state, skip_reason, new_groups = {}, {}, {}
    for aid in sorted(arc.urls):
        u, _title, vc, tc, lvt, _hidden = arc.urls[aid]
        reason = None
        if not isinstance(u, str) or u == "":
            reason = "null_or_non_text_url"
        elif u.lower().startswith(SKIP_SCHEMES):
            reason = "scheme"
        elif u in out_urls:
            state[aid] = ("overlap", out_urls[u])
            p.overlap_arc_rows += 1
            p.overlap_out_ids.add(out_urls[u])
            continue
        elif (prune_before_us is not None and _nz(tc) == 0 and _nz(vc) <= 1
              and _nz(lvt) < prune_before_us):
            reason = "pruned"
        if reason:
            skip_reason[aid] = reason
            p.skipped_urls[reason] += 1
            continue
        state[aid] = ("new", u)
        new_groups.setdefault(u, []).append(aid)

    cand = []
    for row in arc.visits:
        avid, aurl, t = row[0], row[1], row[2]
        y = year_key(t)
        p.arc_per_year[y] += 1
        st = state.get(aurl)
        reason = None
        if st is None:
            reason = ("url_" + skip_reason[aurl]) if aurl in skip_reason else "orphan_visit"
        elif not isinstance(t, int) or t < TIME_MIN_US or t > upper:
            reason = "time_window"
        elif st[0] == "overlap":
            ex = existing.get((st[1], t))
            if ex is not None:
                reason = "exists"
                p.visit_map[avid] = ex
        if reason:
            p.skipped_visits[reason] += 1
            p.skipped_per_year[y] += 1
            continue
        cand.append((row, st))

    used_new = {st[1] for _row, st in cand if st[0] == "new"}
    for u, aids in new_groups.items():
        if u not in used_new:
            p.skipped_urls["no_importable_visits"] += len(aids)
    new_url_id = {}
    order = sorted((aids[0], u) for u, aids in new_groups.items() if u in used_new)
    for i, (_first, u) in enumerate(order, 1):
        nid = p.urls_base + i
        new_url_id[u] = nid
        rows = [arc.urls[a] for a in new_groups[u]]
        p.new_arc_rows_used += len(rows)
        if len(rows) > 1:
            p.arc_dup_url_strings_merged += len(rows) - 1
        best = max(rows, key=lambda r: _nz(r[4]))
        title = best[1] if best[1] not in (None, "") else next((r[1] for r in rows if r[1]), "")
        vc = sum(_nz(r[2]) for r in rows)
        tc = sum(_nz(r[3]) for r in rows)
        lvt = max(_nz(r[4]) for r in rows)
        hidden = min(_nz(r[5]) for r in rows)
        p.url_rows.append((nid, u, title if title is not None else "", vc, tc, lvt, hidden))
        p.arc_new_visit_count_sum += vc

    for j, (row, _st) in enumerate(cand, 1):
        p.visit_map[row[0]] = p.visits_base + j

    acc = {}
    for j, (row, st) in enumerate(cand, 1):
        avid, _aurl, t, fv, ov, tr, dur, typed, ntp, ext = row
        vid = p.visits_base + j
        uid = st[1] if st[0] == "overlap" else new_url_id[st[1]]
        nfv = p.visit_map.get(fv, 0) if fv else 0
        nov = p.visit_map.get(ov, 0) if ov else 0
        if fv:
            p.from_set += 1 if nfv else 0
            p.from_unresolved += 0 if nfv else 1
        if ov:
            p.opener_set += 1 if nov else 0
            p.opener_unresolved += 0 if nov else 1
        tr, typed = _nz(tr), _nz(typed)
        p.visit_rows.append((vid, uid, t, nfv, _nz(ext, ""), tr, 0, _nz(dur), typed, nov,
                             "", 0, 0, 0, 0, _nz(ntp), 0, ""))
        p.inserted_avids.append(avid)
        p.inserted_per_year[year_key(t)] += 1
        if st[0] == "overlap":
            a = acc.setdefault(uid, [0, 0, None])
            if (tr & CORE_MASK) != CORE_RELOAD:
                a[0] += 1
            if typed == 1:
                a[1] += 1
            a[2] = t if a[2] is None or t > a[2] else a[2]

    if acc:
        arc_rows_for = {}
        for aid, st in state.items():
            if st[0] == "overlap" and st[1] in acc:
                arc_rows_for.setdefault(st[1], []).append(arc.urls[aid])
        for uid in sorted(acc):
            d_vc, d_tc, newest = acc[uid]
            title, vc, tc, lvt, hidden = out.execute(
                "SELECT title, visit_count, typed_count, last_visit_time, hidden FROM urls WHERE id = ?",
                (uid,)).fetchone()
            arows = arc_rows_for[uid]
            best = max(arows, key=lambda r: _nz(r[4]))
            a_title, a_lvt = best[1], _nz(best[4])
            new_title = title
            if a_title and (a_lvt > _nz(lvt) or not title):
                new_title = a_title
            new_hidden = 0 if any(_nz(r[5]) == 0 for r in arows) else hidden
            p.url_updates.append((new_title, _nz(vc) + d_vc, _nz(tc) + d_tc, max(_nz(lvt), newest),
                                  new_hidden, uid))
            p.updated_ids.add(uid)
    return p


def apply_plan(out, plan, marker):
    out.execute("BEGIN IMMEDIATE")
    try:
        out.executemany(INSERT_URL_SQL, plan.url_rows)
        out.executemany(INSERT_VISIT_SQL, plan.visit_rows)
        out.executemany(INSERT_VS_SQL, ((r[0], marker) for r in plan.visit_rows))
        out.executemany(UPDATE_URL_SQL, plan.url_updates)
        out.execute("COMMIT")
    except BaseException:
        out.execute("ROLLBACK")
        raise


# --------------------------------------------------------------------------- snapshots and checks

def snapshot(con, urls_base, visits_base, exclude_url_ids, marker):
    """Counts and hashes of the Cra-side rows that the merge must leave untouched."""
    s = {"counts": table_counts(con)}
    s["meta"] = digest_sql(con, "SELECT key, value FROM meta ORDER BY key")
    s["schema"] = digest_sql(con, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")
    vcols = sorted_cols(con, "visits")
    ucols = sorted_cols(con, "urls")
    s["visits_le_boundary"] = digest_sql(
        con, "SELECT id, %s FROM visits WHERE id <= ? ORDER BY id" % qcols(vcols), (visits_base,))
    s["visit_source_le_boundary"] = digest_sql(
        con, "SELECT id, source FROM visit_source WHERE id <= ? ORDER BY id", (visits_base,))
    s["urls_le_boundary_excl_updated"] = digest_sql(
        con, "SELECT id, %s FROM urls WHERE id <= ? ORDER BY id" % qcols(ucols), (urls_base,),
        skip_first_in=exclude_url_ids)
    ids = sorted(exclude_url_ids)
    s["updated_overlap_ident"] = digest_rows(
        con.execute("SELECT id, url FROM urls WHERE id = ?", (i,)).fetchone() for i in ids)
    s["updated_overlap_core"] = digest_rows(
        con.execute("SELECT id, url, visit_count, typed_count FROM urls WHERE id = ?", (i,)).fetchone()
        for i in ids)
    s["updated_overlap_full"] = digest_rows(
        con.execute("SELECT id, url, title, visit_count, typed_count, last_visit_time, hidden "
                    "FROM urls WHERE id = ?", (i,)).fetchone() for i in ids)
    s["other_tables"] = {}
    for t in tables(con):
        if t in MERGED_TABLES:
            continue
        cols = sorted_cols(con, t)
        n = len(cols)
        s["other_tables"][t] = digest_sql(
            con, 'SELECT %s FROM "%s" ORDER BY %s' % (qcols(cols), t, ", ".join(str(i) for i in range(1, n + 1))))
    s["sqlite_sequence_other"] = digest_sql(
        con, "SELECT name, seq FROM sqlite_sequence WHERE name NOT IN ('urls', 'visits') ORDER BY name") \
        if has_table(con, "sqlite_sequence") else {"sha256": "", "rows": 0}
    s["marker_rows"] = con.execute("SELECT COUNT(*) FROM visit_source WHERE source = ?", (marker,)).fetchone()[0]
    return s


class Checks(object):
    def __init__(self):
        self.items = []

    def add(self, num, name, ok, **counts):
        item = {"id": num, "name": name, "ok": bool(ok)}
        item.update(counts)
        self.items.append(item)

    def all_ok(self):
        return all(i["ok"] for i in self.items)

    def failed(self):
        return [i["id"] for i in self.items if not i["ok"]]


def file_checks(path):
    mode = stat.S_IMODE(os.stat(path).st_mode)
    return {"journal": journal_state(path), "wal": wal_state(path), "mode": "%o" % mode,
            "ok": journal_state(path) == "absent" and wal_state(path) == "absent" and mode == 0o600}


def expected_semantic_rows(arc, plan):
    """Per inserted visit, in id order: its URL string and time, and the URL string and time of
    the visits its from_visit / opener_visit point to (None when unresolved), all taken from Arc."""
    refs = {v[0]: (v[3], v[4]) for v in arc.visits}
    for avid in plan.inserted_avids:
        row = list(arc.visit_key(avid))
        for ref in refs[avid]:
            if ref and ref in plan.visit_map:
                row.extend(arc.visit_key(ref))
            else:
                row.extend((None, None))
        yield tuple(row)


def verify_output(path, cra_snap, plan, arc, marker, now=None, prune_before_us=None, expect_version=SCHEMA_VERSION):
    """Every check of the output `path`: integrity, the count equations, Cra's rows untouched, the
    inserted rows exactly as planned, and an idempotent re-plan. expect_version None: only "meta as
    Cra's" (the caller's version gate was overridden)."""
    c = Checks()
    con = open_ro(path)
    try:
        B_u, B_v = plan.urls_base, plan.visits_base
        n_u, n_v = len(plan.url_rows), len(plan.visit_rows)
        ic = [r[0] for r in con.execute("PRAGMA integrity_check")]
        c.add(1, "integrity_check", ic == ["ok"], messages=0 if ic == ["ok"] else len(ic))

        meta = digest_sql(con, "SELECT key, value FROM meta ORDER BY key")
        ver = con.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
        c.add(2, "meta_equal_and_version_known", meta == cra_snap["meta"] and ver is not None
              and (expect_version is None or str(ver[0]) == str(expect_version)), meta_rows=meta["rows"])

        counts = table_counts(con)
        cra_counts = cra_snap["counts"]
        summ = plan.summary()
        c.add(3, "urls_count", counts["urls"] == cra_counts["urls"] + n_u and summ["identity_urls_ok"],
              urls_out=counts["urls"], urls_cra=cra_counts["urls"], urls_inserted=n_u,
              arc_urls=plan.arc_urls, overlap_arc_url_rows=plan.overlap_arc_rows,
              skipped_urls=sum(plan.skipped_urls.values()),
              arc_dup_url_strings_merged=plan.arc_dup_url_strings_merged)

        dups = con.execute("SELECT COUNT(*) FROM (SELECT url FROM urls GROUP BY url HAVING COUNT(*) > 1)").fetchone()[0]
        c.add(4, "no_duplicate_url_strings", dups == plan.output_dup_url_strings == 0, duplicate_groups=dups)

        c.add(5, "visits_count", counts["visits"] == cra_counts["visits"] + n_v and summ["identity_visits_ok"],
              visits_out=counts["visits"], visits_cra=cra_counts["visits"], visits_inserted=n_v,
              arc_visits=plan.arc_visits, skipped_visits=sum(plan.skipped_visits.values()))

        markers = con.execute("SELECT COUNT(*) FROM visit_source WHERE source = ?", (marker,)).fetchone()[0]
        c.add(6, "visit_source_count_and_markers",
              counts["visit_source"] == cra_counts["visit_source"] + n_v
              and markers == cra_snap["marker_rows"] + n_v,
              visit_source_out=counts["visit_source"], visit_source_cra=cra_counts["visit_source"],
              marker_rows=markers)

        orphan_v = con.execute("SELECT COUNT(*) FROM visits v WHERE NOT EXISTS "
                               "(SELECT 1 FROM urls u WHERE u.id = v.url)").fetchone()[0]
        orphan_s = con.execute("SELECT COUNT(*) FROM visit_source s WHERE NOT EXISTS "
                               "(SELECT 1 FROM visits v WHERE v.id = s.id)").fetchone()[0]
        c.add(7, "no_orphans", orphan_v == 0 and orphan_s == 0,
              visits_without_url=orphan_v, visit_source_without_visit=orphan_s)

        bad_from = con.execute("SELECT COUNT(*) FROM visits v WHERE v.id > ? AND v.from_visit != 0 AND NOT EXISTS "
                               "(SELECT 1 FROM visits w WHERE w.id = v.from_visit)", (B_v,)).fetchone()[0]
        bad_open = con.execute("SELECT COUNT(*) FROM visits v WHERE v.id > ? AND v.opener_visit != 0 AND NOT EXISTS "
                               "(SELECT 1 FROM visits w WHERE w.id = v.opener_visit)", (B_v,)).fetchone()[0]
        c.add(8, "inserted_from_opener_resolve", bad_from == 0 and bad_open == 0,
              unresolved_from=bad_from, unresolved_opener=bad_open,
              from_set=plan.from_set, opener_set=plan.opener_set)

        vcols, ucols = sorted_cols(con, "visits"), sorted_cols(con, "urls")
        h_v = digest_sql(con, "SELECT id, %s FROM visits WHERE id <= ? ORDER BY id" % qcols(vcols), (B_v,))
        h_s = digest_sql(con, "SELECT id, source FROM visit_source WHERE id <= ? ORDER BY id", (B_v,))
        h_u = digest_sql(con, "SELECT id, %s FROM urls WHERE id <= ? ORDER BY id" % qcols(ucols), (B_u,),
                         skip_first_in=plan.updated_ids)
        h_id = digest_rows(con.execute("SELECT id, url FROM urls WHERE id = ?", (i,)).fetchone()
                           for i in sorted(plan.updated_ids))
        others_ok, others_n = True, 0
        for t, d in cra_snap["other_tables"].items():
            cols = sorted_cols(con, t)
            got = digest_sql(con, 'SELECT %s FROM "%s" ORDER BY %s'
                             % (qcols(cols), t, ", ".join(str(i) for i in range(1, len(cols) + 1))))
            others_ok = others_ok and got == d
            others_n += 1
        seq_other = digest_sql(con, "SELECT name, seq FROM sqlite_sequence WHERE name NOT IN ('urls', 'visits') "
                                    "ORDER BY name") if has_table(con, "sqlite_sequence") \
            else {"sha256": "", "rows": 0}
        c.add(9, "cra_rows_untouched",
              h_v == cra_snap["visits_le_boundary"] and h_s == cra_snap["visit_source_le_boundary"]
              and h_u == cra_snap["urls_le_boundary_excl_updated"] and h_id == cra_snap["updated_overlap_ident"]
              and others_ok and seq_other == cra_snap["sqlite_sequence_other"],
              cra_visits_hashed=h_v["rows"], cra_visits_sha256=h_v["sha256"],
              cra_urls_hashed=h_u["rows"], cra_urls_sha256=h_u["sha256"],
              overlap_rows_excluded=len(plan.updated_ids), other_tables_hashed=others_n,
              visits_hash_equal=h_v == cra_snap["visits_le_boundary"],
              urls_hash_equal=h_u == cra_snap["urls_le_boundary_excl_updated"],
              other_tables_equal=others_ok)

        seq_u, seq_v = sequence(con, "urls"), sequence(con, "visits")
        mx_u, mx_v = max_id(con, "urls"), max_id(con, "visits")
        c.add(10, "sqlite_sequence_ge_max_id", seq_u >= mx_u and seq_v >= mx_v,
              urls_seq=seq_u, urls_max_id=mx_u, visits_seq=seq_v, visits_max_id=mx_v)

        got_years = collections.Counter(year_key(r[0]) for r in
                                        con.execute("SELECT visit_time FROM visits WHERE id > ?", (B_v,)))
        want = collections.Counter(plan.arc_per_year)
        want.subtract(plan.skipped_per_year)
        want = {k: v for k, v in want.items() if v != 0}
        c.add(11, "inserted_per_year", dict(got_years) == want == dict(plan.inserted_per_year),
              arc=sort_years(plan.arc_per_year), skipped=sort_years(plan.skipped_per_year),
              inserted=sort_years(got_years))

        vsum = con.execute("SELECT COALESCE(SUM(visit_count), 0) FROM urls WHERE id > ?", (B_u,)).fetchone()[0]
        c.add(12, "new_urls_visit_count_sum", vsum == plan.arc_new_visit_count_sum,
              output_sum=vsum, arc_sum=plan.arc_new_visit_count_sum)

        replan = compute_plan(arc, con, now=now, prune_before_us=prune_before_us)
        c.add(13, "replan_is_zero", replan.is_empty(), urls=len(replan.url_rows),
              visits=len(replan.visit_rows), url_updates=len(replan.url_updates))
        del replan

        fc = file_checks(path)
        c.add(14, "no_journal_and_mode_0600", fc["ok"], journal=fc["journal"], wal=fc["wal"], mode=fc["mode"])

        vall = [x[0] for x in table_columns(con, "visits")]
        uall = [x[0] for x in table_columns(con, "urls")]
        null_v = con.execute("SELECT COUNT(*) FROM visits WHERE id > ? AND (%s)"
                             % " OR ".join('"%s" IS NULL' % x for x in vall), (B_v,)).fetchone()[0]
        null_u = con.execute("SELECT COUNT(*) FROM urls WHERE id > ? AND (%s)"
                             % " OR ".join('"%s" IS NULL' % x for x in uall), (B_u,)).fetchone()[0]
        c.add(16, "no_nulls_in_inserted_rows", null_v == 0 and null_u == 0,
              visits_with_null=null_v, urls_with_null=null_u)

        unmarked = con.execute("SELECT COUNT(*) FROM visits v WHERE v.id > ? AND NOT EXISTS (SELECT 1 FROM "
                               "visit_source s WHERE s.id = v.id AND s.source = ?)", (B_v, marker)).fetchone()[0]
        c.add(17, "every_inserted_visit_marked", unmarked == 0, unmarked=unmarked, marker=marker)

        exp_v = digest_rows(plan.visit_rows)
        got_v = digest_sql(con, "SELECT %s FROM visits WHERE id > ? ORDER BY id" % qcols(VISIT_COLS), (B_v,))
        exp_u = digest_rows(plan.url_rows)
        got_u = digest_sql(con, "SELECT %s FROM urls WHERE id > ? ORDER BY id" % qcols(URL_COLS), (B_u,))
        exp_up = digest_rows(sorted(((r[5],) + r[:5]) for r in plan.url_updates))
        got_up = digest_rows(con.execute("SELECT id, title, visit_count, typed_count, last_visit_time, hidden "
                                         "FROM urls WHERE id = ?", (i,)).fetchone()
                             for i in sorted(plan.updated_ids))
        c.add(18, "inserted_and_updated_rows_as_planned", exp_v == got_v and exp_u == got_u and exp_up == got_up,
              visits_rows=got_v["rows"], urls_rows=got_u["rows"], updated_rows=got_up["rows"])

        exp_sem = digest_rows(expected_semantic_rows(arc, plan))
        got_sem = digest_sql(
            con, "SELECT u.url, v.visit_time, fu.url, f.visit_time, ou.url, o.visit_time FROM visits v "
                 "JOIN urls u ON u.id = v.url "
                 "LEFT JOIN visits f ON f.id = v.from_visit AND v.from_visit != 0 "
                 "LEFT JOIN urls fu ON fu.id = f.url "
                 "LEFT JOIN visits o ON o.id = v.opener_visit AND v.opener_visit != 0 "
                 "LEFT JOIN urls ou ON ou.id = o.url "
                 "WHERE v.id > ? ORDER BY v.id", (B_v,))
        c.add(19, "url_and_from_opener_semantics_match_arc", exp_sem == got_sem, rows=got_sem["rows"])

        schema = digest_sql(con, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")
        tv = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone()[0]
        c.add(20, "schema_unchanged_no_triggers_views", schema == cra_snap["schema"] and tv == 0,
              schema_objects=schema["rows"], triggers_views=tv)
        return c, counts
    finally:
        con.close()


# --------------------------------------------------------------------------- commands

def _write_json_new(path, obj):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")


def _timer():
    t = [time.monotonic()]
    timings = collections.OrderedDict()

    def lap(name):
        n = time.monotonic()
        timings[name] = round(n - t[0], 3)
        t[0] = n
    return timings, lap


def _remove_partial(partial):
    for p in (partial, partial + "-journal", partial + "-wal", partial + "-shm"):
        if os.path.lexists(p):
            os.unlink(p)


def _cleanup_dirs(dirs):
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


def _close_all(cons):
    for c in cons:
        try:
            c.close()
        except sqlite3.Error:
            pass


def _utc_now_text():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_inputs(arc_path, cra_path, tmp_parent, cleanup, lap, opened, check_versions=True):
    """Open both inputs read-only and run the preflight. A hot journal on Arc's side is rolled back
    in a private copy inside tmp_parent (when given); on Cra's side it stops the run."""
    stage("open_inputs")
    arc_con, arc_info = open_input(arc_path, "arc", allow_rollback_copy=tmp_parent is not None,
                                   tmp_parent=tmp_parent, cleanup=cleanup)
    opened.append(arc_con)
    cra_con, cra_info = open_input(cra_path, "cra", allow_rollback_copy=False)
    opened.append(cra_con)
    stage("preflight")
    pre = {"arc": preflight(arc_con, "arc", "arc", check_versions),
           "cra": preflight(cra_con, "cra", "cra", check_versions)}
    pre["arc"].update(arc_info)
    pre["cra"].update(cra_info)
    lap("preflight")
    stage("load_arc")
    arc = ArcData(arc_con)
    lap("load_arc")
    return arc_con, cra_con, arc, pre


def _expect_version(check_versions, pre):
    return SCHEMA_VERSION if check_versions else None


def build(arc_path, cra_path, out, marker=MARKER_DEFAULT, prune=None, now=None, check_versions=True,
          tmp_parent=None):
    """Write `out`: Cra's History (from `cra_path`, read only) with Arc's history merged in. Runs every
    check and deletes the output if one fails (ChecksFailed carries the checks). Returns the merge log:
    counts, hashes, the boundary ids and the per-year counts."""
    if marker not in MARKER_CHOICES:
        raise MergeError("the marker must be 4 or 5")
    timings, lap = _timer()
    out_dir = prepare_out(out)
    partial = out + ".partial"
    cleanup, opened = [], []
    prune_us = date_to_us(prune) if prune else None
    now = now or now_us()
    try:
        arc_con, cra_con, arc, pre = load_inputs(arc_path, cra_path, tmp_parent or out_dir, cleanup, lap, opened,
                                                 check_versions)
        stage("plan")
        plan_ = compute_plan(arc, cra_con, now=now, prune_before_us=prune_us)
        lap("plan")
        stage("snapshot_cra")
        snap = snapshot(cra_con, plan_.urls_base, plan_.visits_base, plan_.updated_ids, marker)
        counts_before = {"cra": snap["counts"], "arc": table_counts(arc_con)}
        lap("snapshot_cra")

        stage("copy_cra_into_output")
        out_con = sqlite3.connect(partial, isolation_level=None)
        opened.append(out_con)
        cra_con.backup(out_con)
        os.chmod(partial, 0o600)
        out_con.execute("PRAGMA trusted_schema=OFF")
        jm = out_con.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        if str(jm).lower() != "delete":
            raise MergeError("output: could not set journal_mode=DELETE")
        tv = out_con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone()[0]
        if tv:
            raise MergeError("output: has triggers/views")
        out_con.execute("PRAGMA cache_size=-262144")
        lap("copy_cra")
        stage("insert")
        apply_plan(out_con, plan_, marker)
        out_con.close()
        lap("insert_commit")

        stage("checks")
        checks, counts_after = verify_output(partial, snap, plan_, arc, marker, now=now, prune_before_us=prune_us,
                                             expect_version=_expect_version(check_versions, pre))
        lap("checks")
        if not checks.all_ok():
            raise ChecksFailed("checks failed: %s; output deleted" % checks.failed(), checks.items)
        stage("finalize")
        os.link(partial, out)
        os.unlink(partial)
        fc = file_checks(out)
        if not fc["ok"]:
            raise MergeError("final file check failed")
        files = {"arc": file_info(arc_path), "cra": file_info(cra_path), "output": file_info(out)}
        files["arc"].update({k: pre["arc"][k] for k in ("journal", "wal", "rolled_back_copy")})
        files["cra"].update({k: pre["cra"][k] for k in ("journal", "wal", "rolled_back_copy")})
        lap("hash_files")
        _close_all(opened)
        summary = plan_.summary()
        return collections.OrderedDict([
            ("tool", "arc2cra history merge"), ("tool_version", TOOL_VERSION), ("mode", "build"),
            ("created_utc", _utc_now_text()),
            ("python", platform.python_version()), ("sqlite", sqlite3.sqlite_version),
            ("options", {"marker": marker, "prune_before": prune, "search_terms": "skipped",
                         "time_window_us": [TIME_MIN_US, now + DAY_US], "versions_checked": bool(check_versions)}),
            ("files", files),
            ("meta", {"arc": {k: pre["arc"][k] for k in ("version", "last_compatible_version")},
                      "cra": {k: pre["cra"][k] for k in ("version", "last_compatible_version")}}),
            ("tables_before", counts_before), ("tables_after", {"output": counts_after}),
            ("nothing_to_add", plan_.is_empty()),
            ("plan", summary),
            ("boundary", {"urls_max_id": plan_.urls_base, "visits_max_id": plan_.visits_base, "marker": marker}),
            ("per_year", {"arc": sort_years(plan_.arc_per_year), "skipped": sort_years(plan_.skipped_per_year),
                          "inserted": sort_years(plan_.inserted_per_year)}),
            ("cra_original", {"visits_le_boundary": snap["visits_le_boundary"],
                              "visit_source_le_boundary": snap["visit_source_le_boundary"],
                              "urls_le_boundary_excl_updated": snap["urls_le_boundary_excl_updated"],
                              "updated_overlap_core": snap["updated_overlap_core"],
                              "updated_overlap_full": snap["updated_overlap_full"],
                              "meta": snap["meta"], "schema": snap["schema"]}),
            ("checks", checks.items), ("all_checks_ok", True),
            ("timings_s", timings),
        ])
    except BaseException:
        _close_all(opened)
        _remove_partial(partial)
        raise
    finally:
        _close_all(opened)
        _cleanup_dirs(cleanup)


def plan(arc_path, cra_path, prune=None, now=None, check_versions=True, tmp_parent=None):
    """Counts only: what a build would add. Writes nothing (but a hot Arc journal's rollback copy in
    tmp_parent, removed again)."""
    timings, lap = _timer()
    cleanup, opened = [], []
    try:
        _a, cra_con, arc, pre = load_inputs(arc_path, cra_path, tmp_parent, cleanup, lap, opened, check_versions)
        stage("plan")
        p = compute_plan(arc, cra_con, now=now or None, prune_before_us=date_to_us(prune) if prune else None)
        lap("plan")
        return collections.OrderedDict([
            ("ok", True), ("mode", "plan"),
            ("meta", {k: {"version": v["version"], "last_compatible_version": v["last_compatible_version"]}
                      for k, v in pre.items()}),
            ("nothing_to_add", p.is_empty()), ("plan", p.summary()),
            ("boundary", {"urls_max_id": p.urls_base, "visits_max_id": p.visits_base}),
            ("per_year", {"arc": sort_years(p.arc_per_year), "skipped": sort_years(p.skipped_per_year),
                          "inserted": sort_years(p.inserted_per_year)}),
            ("timings_s", timings)])
    finally:
        _close_all(opened)
        _cleanup_dirs(cleanup)


def check(db, arc_path, cra_path, marker=MARKER_DEFAULT, prune=None, now=None, check_versions=True,
          tmp_parent=None):
    """Work the plan out again from the inputs and check `db` against it. Returns a report with "ok"."""
    timings, lap = _timer()
    cleanup, opened = [], []
    try:
        arc_con, cra_con, arc, pre = load_inputs(arc_path, cra_path, tmp_parent or os.path.dirname(db), cleanup,
                                                 lap, opened, check_versions)
        prune_us = date_to_us(prune) if prune else None
        now = now or now_us()
        stage("plan")
        p = compute_plan(arc, cra_con, now=now, prune_before_us=prune_us)
        lap("plan")
        stage("snapshot_cra")
        snap = snapshot(cra_con, p.urls_base, p.visits_base, p.updated_ids, marker)
        lap("snapshot_cra")
        stage("checks")
        checks, counts_after = verify_output(db, snap, p, arc, marker, now=now, prune_before_us=prune_us,
                                             expect_version=_expect_version(check_versions, pre))
        lap("checks")
        return collections.OrderedDict([
            ("ok", checks.all_ok()), ("mode", "check"),
            ("file", file_info(db)),
            ("plan", p.summary()),
            ("boundary", {"urls_max_id": p.urls_base, "visits_max_id": p.visits_base, "marker": marker}),
            ("tables", {"cra": {k: snap["counts"][k] for k in ("urls", "visits", "visit_source")},
                        "output": {k: counts_after[k] for k in ("urls", "visits", "visit_source")}}),
            ("cra_original_hashes", {"visits_le_boundary": snap["visits_le_boundary"],
                                     "urls_le_boundary_excl_updated": snap["urls_le_boundary_excl_updated"]}),
            ("checks", checks.items), ("failed", checks.failed()), ("timings_s", timings)])
    finally:
        _close_all(opened)
        _cleanup_dirs(cleanup)


def read_boundary(log):
    """(boundary urls id, boundary visits id, marker) from a build's merge log (a dict)."""
    try:
        b = log["boundary"]
        bu, bv, marker = int(b["urls_max_id"]), int(b["visits_max_id"]), int(b["marker"])
    except (KeyError, TypeError, ValueError):
        raise MergeError("the merge log lacks boundary.urls_max_id / visits_max_id / marker")
    if marker not in MARKER_CHOICES:
        raise MergeError("the merge log's marker is not 4 or 5")
    return bu, bv, marker


def _existing_cols(con, table, col):
    return has_table(con, table) and col in {c[0] for c in table_columns(con, table)}


def unmerge(cra_path, out, log, check_versions=True):
    """Write `out`: the History at `cra_path` without what the build of `log` (its merge log) added.

    Removes the marker visits above the boundary, their visit_source rows, references to them, and the
    URLs the merge added that are left with no visits. Keeps every visit made after the merge, and
    recomputes the counters of the URLs that had both. Titles and hidden flags of overlapping URLs stay
    as merged (the old values are not known). Returns a counts-only report."""
    timings, lap = _timer()
    B_u, B_v, marker = read_boundary(log)
    prepare_out(out)
    partial = out + ".partial"
    opened = []
    try:
        stage("open_input")
        src, info = open_input(cra_path, "cra", allow_rollback_copy=False)
        opened.append(src)
        pre = preflight(src, "cra", "cra", check_versions)
        in_file = file_info(cra_path)
        exact = in_file["sha256"] == log.get("files", {}).get("output", {}).get("sha256")
        counts_in = table_counts(src)
        meta_in = digest_sql(src, "SELECT key, value FROM meta ORDER BY key")
        schema_in = digest_sql(src, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")
        lap("preflight")
        stage("copy")
        con = sqlite3.connect(partial, isolation_level=None)
        opened.append(con)
        src.backup(con)
        src.close()
        os.chmod(partial, 0o600)
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA cache_size=-262144")
        lap("copy")
        stage("unmerge")
        r = collections.OrderedDict()
        con.execute("BEGIN IMMEDIATE")
        try:
            rm = con.execute("SELECT v.id, v.url, v.visit_time, v.transition, v.incremented_omnibox_typed_score "
                             "FROM visits v JOIN visit_source s ON s.id = v.id "
                             "WHERE s.source = ? AND v.id > ? ORDER BY v.id", (marker, B_v)).fetchall()
            r["marker_visits_below_boundary_kept"] = con.execute(
                "SELECT COUNT(*) FROM visit_source s JOIN visits v ON v.id = s.id WHERE s.source = ? AND v.id <= ?",
                (marker, B_v)).fetchone()[0]
            con.execute("CREATE TEMP TABLE rm_v(id INTEGER PRIMARY KEY)")
            con.executemany("INSERT INTO temp.rm_v(id) VALUES (?)", ((x[0],) for x in rm))
            agg = {}
            for _vid, uid, t, tr, typed in rm:
                a = agg.setdefault(uid, [0, 0, None])
                if (_nz(tr) & CORE_MASK) != CORE_RELOAD:
                    a[0] += 1
                if _nz(typed) == 1:
                    a[1] += 1
                a[2] = t if a[2] is None or t > a[2] else a[2]
            r["visits_removed"] = len(rm)
            r["visit_source_removed"] = con.execute(
                "DELETE FROM visit_source WHERE id IN (SELECT id FROM temp.rm_v)").rowcount
            con.execute("DELETE FROM visits WHERE id IN (SELECT id FROM temp.rm_v)")
            r["orphan_marker_rows_removed"] = con.execute(
                "DELETE FROM visit_source WHERE source = ? AND id > ? AND NOT EXISTS "
                "(SELECT 1 FROM visits v WHERE v.id = visit_source.id)", (marker, B_v)).rowcount
            r["from_visit_reset_to_0"] = con.execute(
                "UPDATE visits SET from_visit = 0 WHERE from_visit IN (SELECT id FROM temp.rm_v)").rowcount
            r["opener_visit_reset_to_0"] = con.execute(
                "UPDATE visits SET opener_visit = 0 WHERE opener_visit IN (SELECT id FROM temp.rm_v)").rowcount
            for table, col in VISIT_REF_TABLES:
                if _existing_cols(con, table, col):
                    n = con.execute('DELETE FROM "%s" WHERE "%s" IN (SELECT id FROM temp.rm_v)'
                                    % (table, col)).rowcount
                    r["dangling_%s_%s_removed" % (table, col)] = n
            deleted, cra_recomputed, kept_new, lvt_recomputed = [], 0, 0, 0
            for uid in sorted(agg):
                n_nr, n_ty, newest_rm = agg[uid]
                cnt, mx = con.execute("SELECT COUNT(*), MAX(visit_time) FROM visits WHERE url = ?",
                                      (uid,)).fetchone()
                if uid > B_u:
                    if cnt == 0:
                        deleted.append(uid)
                    else:
                        nr = con.execute("SELECT COUNT(*) FROM visits WHERE url = ? AND (transition & 255) != 8",
                                         (uid,)).fetchone()[0]
                        ty = con.execute("SELECT COUNT(*) FROM visits WHERE url = ? AND "
                                         "incremented_omnibox_typed_score = 1", (uid,)).fetchone()[0]
                        con.execute("UPDATE urls SET visit_count = ?, typed_count = ?, last_visit_time = ? "
                                    "WHERE id = ?", (nr, ty, mx, uid))
                        kept_new += 1
                else:
                    vc, tc, lvt = con.execute("SELECT visit_count, typed_count, last_visit_time FROM urls "
                                              "WHERE id = ?", (uid,)).fetchone()
                    new_lvt = lvt
                    if lvt == newest_rm and mx is not None:
                        new_lvt = mx
                        lvt_recomputed += 1
                    con.execute("UPDATE urls SET visit_count = ?, typed_count = ?, last_visit_time = ? "
                                "WHERE id = ?", (max(0, _nz(vc) - n_nr), max(0, _nz(tc) - n_ty), new_lvt, uid))
                    cra_recomputed += 1
            con.execute("CREATE TEMP TABLE rm_u(id INTEGER PRIMARY KEY)")
            con.executemany("INSERT INTO temp.rm_u(id) VALUES (?)", ((u,) for u in deleted))
            r["urls_removed"] = con.execute("DELETE FROM urls WHERE id IN (SELECT id FROM temp.rm_u)").rowcount
            r["imported_urls_kept_with_later_visits"] = kept_new
            r["cra_overlap_urls_recomputed"] = cra_recomputed
            r["cra_overlap_last_visit_time_recomputed"] = lvt_recomputed
            r["cra_overlap_title_hidden_left_as_merged"] = cra_recomputed   # unmerge cannot know the old title
            for table, col in URL_REF_TABLES:
                if _existing_cols(con, table, col):
                    r["dangling_%s_%s_removed" % (table, col)] = con.execute(
                        'DELETE FROM "%s" WHERE "%s" IN (SELECT id FROM temp.rm_u)' % (table, col)).rowcount
            if _existing_cols(con, "segments", "url_id"):
                seg = [x[0] for x in con.execute("SELECT id FROM segments WHERE url_id IN "
                                                 "(SELECT id FROM temp.rm_u)")]
                if seg and _existing_cols(con, "segment_usage", "segment_id"):
                    con.executemany("DELETE FROM segment_usage WHERE segment_id = ?", ((s_,) for s_ in seg))
                con.executemany("DELETE FROM segments WHERE id = ?", ((s_,) for s_ in seg))
                r["dangling_segments_removed"] = len(seg)
            con.execute("DROP TABLE temp.rm_v")
            con.execute("DROP TABLE temp.rm_u")
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.close()
        lap("unmerge_commit")

        stage("checks")
        c = Checks()
        ro = open_ro(partial)
        opened.append(ro)
        ic = [x[0] for x in ro.execute("PRAGMA integrity_check")]
        c.add(1, "integrity_check", ic == ["ok"], messages=0 if ic == ["ok"] else len(ic))
        c.add(2, "meta_unchanged", digest_sql(ro, "SELECT key, value FROM meta ORDER BY key") == meta_in)
        left = ro.execute("SELECT COUNT(*) FROM visit_source WHERE source = ? AND id > ?", (marker, B_v)).fetchone()[0]
        c.add(3, "no_marker_rows_above_boundary", left == 0, left=left)
        cnt = table_counts(ro)
        c.add(4, "visits_count", cnt["visits"] == counts_in["visits"] - r["visits_removed"],
              visits_in=counts_in["visits"], visits_out=cnt["visits"])
        c.add(5, "visit_source_count", cnt["visit_source"] == counts_in["visit_source"] - r["visit_source_removed"]
              - r["orphan_marker_rows_removed"], visit_source_in=counts_in["visit_source"],
              visit_source_out=cnt["visit_source"])
        c.add(6, "urls_count", cnt["urls"] == counts_in["urls"] - r["urls_removed"],
              urls_in=counts_in["urls"], urls_out=cnt["urls"])
        ov = ro.execute("SELECT COUNT(*) FROM visits v WHERE NOT EXISTS (SELECT 1 FROM urls u WHERE u.id = v.url)").fetchone()[0]
        os_ = ro.execute("SELECT COUNT(*) FROM visit_source s WHERE NOT EXISTS "
                         "(SELECT 1 FROM visits v WHERE v.id = s.id)").fetchone()[0]
        c.add(7, "no_orphans", ov == 0 and os_ == 0, visits_without_url=ov, visit_source_without_visit=os_)
        empty_new = sum(1 for uid in agg if uid > B_u and ro.execute(
            "SELECT 1 FROM urls u WHERE u.id = ? AND NOT EXISTS (SELECT 1 FROM visits v WHERE v.url = u.id)",
            (uid,)).fetchone())
        c.add(8, "no_imported_url_left_without_visits", empty_new == 0, left=empty_new)
        orig = log.get("cra_original", {})
        vcols, ucols = sorted_cols(ro, "visits"), sorted_cols(ro, "urls")
        h_v = digest_sql(ro, "SELECT id, %s FROM visits WHERE id <= ? ORDER BY id" % qcols(vcols), (B_v,))
        upd = {uid for uid in agg if uid <= B_u}
        h_u = digest_sql(ro, "SELECT id, %s FROM urls WHERE id <= ? ORDER BY id" % qcols(ucols), (B_u,),
                         skip_first_in=upd)
        h_core = digest_rows(ro.execute("SELECT id, url, visit_count, typed_count FROM urls WHERE id = ?",
                                        (i,)).fetchone() for i in sorted(upd))
        h_full = digest_rows(ro.execute("SELECT id, url, title, visit_count, typed_count, last_visit_time, hidden "
                                        "FROM urls WHERE id = ?", (i,)).fetchone() for i in sorted(upd))
        same_v = h_v == orig.get("visits_le_boundary")
        same_u = h_u == orig.get("urls_le_boundary_excl_updated")
        same_core = h_core == orig.get("updated_overlap_core")
        c.add(9, "cra_original_rows_match_merge_log", (same_v and same_u and same_core) if exact else True,
              enforced=exact, visits_hash_equal=same_v, urls_hash_equal=same_u, overlap_counts_equal=same_core,
              overlap_rows_fully_equal=h_full == orig.get("updated_overlap_full"))
        tv = ro.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone()[0]
        schema = digest_sql(ro, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")
        c.add(10, "schema_unchanged_no_triggers_views", tv == 0 and schema == schema_in)
        ro.close()
        fc = file_checks(partial)
        c.add(11, "no_journal_and_mode_0600", fc["ok"], journal=fc["journal"], mode=fc["mode"])
        lap("checks")
        if not c.all_ok():
            raise ChecksFailed("checks failed: %s; output deleted" % c.failed(), c.items)
        os.link(partial, out)
        os.unlink(partial)
        out_file = file_info(out)
        lap("finalize")
        return collections.OrderedDict([
            ("ok", True), ("tool", "arc2cra history merge"), ("tool_version", TOOL_VERSION), ("mode", "unmerge"),
            ("created_utc", _utc_now_text()),
            ("boundary", {"urls_max_id": B_u, "visits_max_id": B_v, "marker": marker}),
            ("input_is_merge_output", exact),
            ("files", {"input": in_file, "output": out_file}),
            ("meta", {"version": pre["version"], "last_compatible_version": pre["last_compatible_version"]}),
            ("tables_before", counts_in), ("tables_after", cnt),
            ("result", r), ("checks", c.items), ("all_checks_ok", True), ("timings_s", timings)])
    except BaseException:
        _close_all(opened)
        _remove_partial(partial)
        raise
    finally:
        _close_all(opened)


# --------------------------------------------------------------------------- self-test (synthetic rows only)

BUILTIN_CRA_DDL = [
    "CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR)",
    "CREATE TABLE urls(id INTEGER PRIMARY KEY AUTOINCREMENT,url LONGVARCHAR,title LONGVARCHAR,visit_count INTEGER "
    "DEFAULT 0 NOT NULL,typed_count INTEGER DEFAULT 0 NOT NULL,last_visit_time INTEGER NOT NULL,hidden INTEGER "
    "DEFAULT 0 NOT NULL)",
    "CREATE TABLE visits(id INTEGER PRIMARY KEY AUTOINCREMENT,url INTEGER NOT NULL,visit_time INTEGER NOT NULL,"
    "from_visit INTEGER,external_referrer_url TEXT,transition INTEGER DEFAULT 0 NOT NULL,segment_id INTEGER,"
    "visit_duration INTEGER DEFAULT 0 NOT NULL,incremented_omnibox_typed_score BOOLEAN DEFAULT FALSE NOT NULL,"
    "opener_visit INTEGER,originator_cache_guid TEXT,originator_visit_id INTEGER,originator_from_visit INTEGER,"
    "originator_opener_visit INTEGER,is_known_to_sync BOOLEAN DEFAULT FALSE NOT NULL,consider_for_ntp_most_visited "
    "BOOLEAN DEFAULT FALSE NOT NULL,visited_link_id INTEGER DEFAULT 0 NOT NULL,app_id TEXT)",
    "CREATE TABLE visit_source(id INTEGER PRIMARY KEY,source INTEGER NOT NULL)",
    "CREATE INDEX urls_url_index ON urls (url)",
    "CREATE INDEX visits_url_index ON visits (url)",
    "CREATE INDEX visits_time_index ON visits (visit_time)",
]
BUILTIN_ARC_DDL = BUILTIN_CRA_DDL[:2] + [
    "CREATE TABLE visits(id INTEGER PRIMARY KEY AUTOINCREMENT,url INTEGER NOT NULL,visit_time INTEGER NOT NULL,"
    "from_visit INTEGER,transition INTEGER DEFAULT 0 NOT NULL,segment_id INTEGER,visit_duration INTEGER DEFAULT 0 "
    "NOT NULL,incremented_omnibox_typed_score BOOLEAN DEFAULT FALSE NOT NULL,opener_visit INTEGER,"
    "originator_cache_guid TEXT,originator_visit_id INTEGER,originator_from_visit INTEGER,originator_opener_visit "
    "INTEGER,is_known_to_sync BOOLEAN DEFAULT FALSE NOT NULL, consider_for_ntp_most_visited BOOLEAN DEFAULT FALSE "
    "NOT NULL, external_referrer_url TEXT, visited_link_id INTEGER, app_id TEXT)"] + BUILTIN_CRA_DDL[3:]


def schema_statements(path):
    """CREATE statements of a database (schema text only, never rows)."""
    con = open_ro(path)
    try:
        return [r[0] for r in con.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
            "AND type IN ('table', 'index') ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name")]
    finally:
        con.close()


def create_db(path, statements, compat):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA journal_mode=DELETE")
    for s in statements:
        con.execute(s)
    con.executemany("INSERT INTO meta(key, value) VALUES (?, ?)",
                    [("version", "70"), ("last_compatible_version", str(compat)), ("mmap_status", "-1")])
    return con


def _t(year, n=0):
    return date_to_us("%04d-06-01" % year) + n * 1_000_000


def selftest(cra_schema_from=None, arc_schema_from=None):
    """Two tiny databases built from CREATE statements (the given files' schema text when given,
    otherwise the built-in v70 DDL), example.com rows: merge, merge again, check, unmerge."""
    tmp = tempfile.mkdtemp(prefix="arc2cra-merge-selftest-")
    try:
        cra_ddl = schema_statements(cra_schema_from) if cra_schema_from else BUILTIN_CRA_DDL
        arc_ddl = schema_statements(arc_schema_from) if arc_schema_from else BUILTIN_ARC_DDL
        for d in ("arc", "cra", "work"):
            os.mkdir(os.path.join(tmp, d), 0o700)
        cra_p, arc_p = os.path.join(tmp, "cra", "History"), os.path.join(tmp, "arc", "History")
        c = create_db(cra_p, cra_ddl, 16)
        c.execute("INSERT INTO urls(id, url, title, visit_count, typed_count, last_visit_time, hidden) VALUES "
                  "(1, 'https://example.com/', 'Example', 1, 0, ?, 0)", (_t(2026),))
        c.execute("INSERT INTO visits(id, url, visit_time, transition) VALUES (1, 1, ?, 1)", (_t(2026),))
        c.close()
        a = create_db(arc_p, arc_ddl, 69)
        a.executemany("INSERT INTO urls(id, url, title, visit_count, typed_count, last_visit_time, hidden) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)",
                      [(1, "https://example.com/", "Example", 2, 1, _t(2025), 0),
                       (2, "https://example.com/a", None, 1, 0, _t(2024), 0),
                       (3, "https://example.com/hidden", "", 1, 0, _t(2023), 1)])
        a.executemany("INSERT INTO visits(id, url, visit_time, from_visit, transition, opener_visit, "
                      "visited_link_id, app_id, external_referrer_url) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                      [(10, 1, _t(2025), 0, 1, None), (11, 2, _t(2024), 10, 0, 99), (12, 3, _t(2023), None, 0, 11)])
        a.close()
        work = os.path.join(tmp, "work")
        m1, m2, um = (os.path.join(work, d, "History") for d in ("m1", "m2", "um"))
        r1 = build(arc_p, cra_p, m1)
        r2 = build(arc_p, m1, m2)
        r3 = check(m1, arc_p, cra_p)
        r4 = unmerge(m1, um, r1)
        ro = open_ro(m1)
        nulls = ro.execute("SELECT COUNT(*) FROM visits WHERE id > ? AND (visited_link_id IS NULL OR app_id IS NULL "
                           "OR external_referrer_url IS NULL OR from_visit IS NULL OR opener_visit IS NULL)",
                           (r1["boundary"]["visits_max_id"],)).fetchone()[0]
        ro.close()
        ro = open_ro(um)
        after_unmerge = (ro.execute("SELECT COUNT(*) FROM urls").fetchone()[0],
                         ro.execute("SELECT COUNT(*) FROM visits").fetchone()[0])
        ro.close()
        ok = (r1["plan"]["visits_inserted"] == 3 and r1["plan"]["urls_inserted"] == 2
              and r2["nothing_to_add"] and r3["ok"] and nulls == 0 and r4["ok"] and after_unmerge == (1, 1))
        return collections.OrderedDict([
            ("ok", ok), ("mode", "selftest"), ("first_run_visits_inserted", r1["plan"]["visits_inserted"]),
            ("second_run_adds_nothing", bool(r2.get("nothing_to_add"))), ("check_ok", bool(r3.get("ok"))),
            ("nulls_in_output", nulls), ("unmerge_back_to_urls_visits", list(after_unmerge)),
            ("schema_from", {"cra": "input" if cra_schema_from else "builtin",
                             "arc": "input" if arc_schema_from else "builtin"})])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
