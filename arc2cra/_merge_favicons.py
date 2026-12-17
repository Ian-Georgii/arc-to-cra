"""Add Arc's site icons to a copy of Cra's Chromium Favicons database. Internal to arc2cra: the `icons`
step (arc2cra/icons.py) calls these functions; it does the backup and the swap.

Cra 0.1.71, 1.0.0 and 1.0.1 (all Chromium 159) and Arc keep Chromium's Favicons database at meta version 9,
last_compatible_version 9. Standard library only.

    build(arc, cra, history, out, ...)   writes `out` (never in place): Cra's own database with Arc's icons added
    plan(arc, cra, history, ...)         counts only, writes nothing
    check(db, arc, cra, history, ...)    works the plan out again from the inputs and checks `db` against it
                                         (PRAGMA integrity_check, dangling references, Cra's rows unchanged,
                                         every added row equal to Arc's); returns a counts-only report

What a build adds, and nothing else:
  icon_mapping     Arc's rows whose page_url Cra does not map yet AND that is a url in Cra's
                   History (urls table). Every column is copied (page_url_type included);
                   the id is new and icon_id points at the output icon.
  favicons         The Arc icons those rows use. An Arc icon whose (url, icon_type) Cra already
                   has is not added: its rows point at Cra's icon and Arc's bitmaps for it are
                   left out (Cra's rows always win). New ids continue after Cra's largest.
  favicon_bitmaps  Every bitmap of each added icon, every column as in Arc (last_updated and
                   last_requested unchanged), with new ids.
Rows already in Cra's database are never changed. One transaction, then VACUUM. Ids follow
Arc's id order, so a rerun on the same inputs gives the same rows and the same counts.

Refuses unless both databases have the same schema (sqlite_master text of every table and
index with whitespace normalised, plus PRAGMA table_info, index_list and index_xinfo) and the
same meta version and last_compatible_version (9 and 9; the version pin is skipped only when the
caller's gate was overridden). Schema facts are Chromium's (BSD-3); no code was copied.

Privacy: everything returned is counts, sizes, hashes, schema names and timings.
Error messages never carry a URL, a title or image data.
"""

import collections
import hashlib
import os
import platform
import re
import sqlite3
import stat
import time
import urllib.parse

TOOL_VERSION = "1.0"
EXPECTED_VERSION = 9          # Chromium 159 FaviconDatabase kCurrentVersionNumber, as both files say
ICON_TABLES = ("favicons", "favicon_bitmaps", "icon_mapping")
REQUIRED = collections.OrderedDict([
    ("meta", ("key", "value")),
    ("favicons", ("id", "url", "icon_type")),
    ("favicon_bitmaps", ("id", "icon_id", "last_updated", "image_data", "width", "height", "last_requested")),
    ("icon_mapping", ("id", "page_url", "icon_id")),
])
# Fields of the 100-byte SQLite file header that must match Cra's own file: (name, offset, length).
HEADER_FIELDS = (("page_size", 16, 2), ("write_version", 18, 1), ("read_version", 19, 1),
                 ("reserved_bytes", 20, 1), ("schema_format", 44, 4), ("auto_vacuum_root", 52, 4),
                 ("text_encoding", 56, 4), ("user_version", 60, 4), ("incremental_vacuum", 64, 4),
                 ("application_id", 68, 4))
SQLITE_READONLY_ROLLBACK = 776

_STAGE = ["start"]


class MergeError(Exception):
    """A refusal or failed precondition. Messages are fixed text, labels, schema names and counts."""


class ChecksFailed(MergeError):
    """A check of the output failed; the output was deleted. `checks` lists every check (counts only)."""

    def __init__(self, message, checks=None):
        MergeError.__init__(self, message)
        self.checks = checks or []


def stage(name):
    _STAGE[0] = name


def current_stage():
    return _STAGE[0]


# --------------------------------------------------------------------------- paths

def prepare_out(out):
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
    if os.path.getsize(j) == 0:
        return "empty"
    with open(j, "rb") as f:
        head = f.read(8)
    return "cold" if not any(head) else "hot"


def wal_state(db_path):
    w = db_path + "-wal"
    if os.path.lexists(w) and os.path.getsize(w) > 0:
        return "present"
    return "absent"


def _uri(path):
    return "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"


def open_ro(path):
    con = sqlite3.connect(_uri(path), uri=True, isolation_level=None)
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA cell_size_check=ON")
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as e:
        con.close()
        if getattr(e, "sqlite_errorcode", None) == SQLITE_READONLY_ROLLBACK:
            raise MergeError("hot journal: SQLite needs to roll it back; refusing")
        raise
    return con


def open_input(path, label):
    """Open an input read-only. A hot journal or a non-empty -wal stops the run."""
    info = {"journal": journal_state(path), "wal": wal_state(path)}
    if info["wal"] == "present":
        raise MergeError("%s: a non-empty -wal file exists; refusing" % label)
    if info["journal"] == "hot":
        raise MergeError("%s: hot journal; refusing (start and quit the browser, then copy again)" % label)
    return open_ro(path), info


def attach_ro(con, path, alias):
    con.execute("ATTACH DATABASE ? AS %s" % alias, (_uri(path),))


def qi(name):
    return '"%s"' % name.replace('"', '""')


def qcols(names):
    return ", ".join(qi(n) for n in names)


def table_columns(con, table):
    """[(name, TYPE, notnull, dflt_value, pk)] in table order."""
    return [(r[1], (r[2] or "").upper(), r[3], r[4], r[5])
            for r in con.execute("PRAGMA table_info(%s)" % qi(table))]


def column_names(con, table):
    return [c[0] for c in table_columns(con, table)]


def count(con, table):
    return con.execute("SELECT COUNT(*) FROM %s" % qi(table)).fetchone()[0]


def max_id(con, table):
    return con.execute("SELECT COALESCE(MAX(id), 0) FROM %s" % qi(table)).fetchone()[0]


def _cell(v):
    # Image data enters a digest as its length and hash, never as bytes in a message.
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        return ("blob", len(b), hashlib.sha256(b).hexdigest())
    return v


def digest_rows(rows):
    h = hashlib.sha256()
    n = 0
    for row in rows:
        h.update(repr(tuple(_cell(v) for v in row)).encode("utf-8", "surrogatepass"))
        h.update(b"\n")
        n += 1
    return {"sha256": h.hexdigest(), "rows": n}


def digest_sql(con, sql, params=()):
    return digest_rows(con.execute(sql, params))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def file_info(path):
    return {"bytes": os.path.getsize(path), "sha256": sha256_file(path)}


def header_fields(path):
    with open(path, "rb") as f:
        head = f.read(100)
    if len(head) < 100 or not head.startswith(b"SQLite format 3\x00"):
        raise MergeError("not an SQLite database file")
    return {name: int.from_bytes(head[o:o + n], "big") for name, o, n in HEADER_FIELDS}


# --------------------------------------------------------------------------- schema

def norm_sql(sql):
    """Whitespace-normalised CREATE text: runs of whitespace become one space and none is kept
    next to ( ) or a comma. Arc's icon_mapping (made by ALTER TABLE) differs from Cra's only so."""
    if sql is None:
        return None
    s = re.sub(r"\s+", " ", sql.strip())
    return re.sub(r"\s*([(),])\s*", r"\1", s)


def dump_schema(con):
    """The full schema: every sqlite_master object (normalised text), every table's columns,
    every index's list entry and columns. Names and DDL only, never a row."""
    objs = con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    out = {"objects": {}, "columns": {}, "indexes": {}, "raw": {}}
    for typ, name, tbl, sql in objs:
        out["objects"][name] = (typ, tbl, norm_sql(sql))
        out["raw"][name] = sql
        if typ == "table":
            out["columns"][name] = table_columns(con, name)
            for r in con.execute("PRAGMA index_list(%s)" % qi(name)):
                iname = r[1]
                cols = [tuple(x[1:]) for x in con.execute("PRAGMA index_xinfo(%s)" % qi(iname))]
                out["indexes"][iname] = (name, tuple(r[2:]), cols)
    return out


def compare_schemas(a, b):
    """Names of the schema objects that differ (after normalising whitespace), sorted."""
    diff = set()
    for part in ("objects", "columns", "indexes"):
        for name in set(a[part]) | set(b[part]):
            if a[part].get(name) != b[part].get(name):
                diff.add(name)
    return sorted(diff)


def whitespace_only(a, b):
    return sorted(n for n in set(a["raw"]) & set(b["raw"])
                  if a["raw"][n] != b["raw"][n] and a["objects"].get(n) == b["objects"].get(n))


def meta_versions(con, label):
    meta = dict(con.execute("SELECT key, value FROM meta WHERE key IN ('version', 'last_compatible_version')"))
    try:
        return int(meta["version"]), int(meta["last_compatible_version"])
    except (KeyError, TypeError, ValueError):
        raise MergeError("%s: meta version unreadable" % label)


def preflight(con, label):
    names = dict(con.execute("SELECT name, type FROM sqlite_master"))
    for t, req in REQUIRED.items():
        if names.get(t) != "table":
            raise MergeError("%s: missing table %s" % (label, t))
        have = set(column_names(con, t))
        missing = [c for c in req if c not in have]
        if missing:
            raise MergeError("%s: %s lacks columns %s" % (label, t, ",".join(missing)))
    tv = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone()[0]
    if tv:
        raise MergeError("%s: has %d triggers/views; Chromium creates none" % (label, tv))
    version, compat = meta_versions(con, label)
    qc = [r[0] for r in con.execute("PRAGMA quick_check")]
    if qc != ["ok"]:
        raise MergeError("%s: quick_check failed (%d messages)" % (label, len(qc)))
    return {"version": version, "last_compatible_version": compat, "quick_check": "ok"}


def schema_gate(arc_con, cra_con, pre, check_versions=True):
    """Refuse unless the two Favicons databases have the same schema and versions (the known version 9
    unless check_versions is False)."""
    va = (pre["arc"]["version"], pre["arc"]["last_compatible_version"])
    vc = (pre["cra"]["version"], pre["cra"]["last_compatible_version"])
    if va != vc:
        raise MergeError("meta versions differ: arc %d/%d, cra %d/%d" % (va + vc))
    if check_versions and vc[0] != EXPECTED_VERSION:
        raise MergeError("meta version is %d; this tool knows version %d only" % (vc[0], EXPECTED_VERSION))
    sa, sc = dump_schema(arc_con), dump_schema(cra_con)
    diff = compare_schemas(sa, sc)
    if diff:
        raise MergeError("schemas differ in: %s" % ", ".join(diff))
    return {"identical_after_normalising": True,
            "tables": sorted(n for n, o in sc["objects"].items() if o[0] == "table"),
            "indexes": sorted(n for n, o in sc["objects"].items() if o[0] == "index"),
            "columns": {t: [c[0] for c in cols] for t, cols in sorted(sc["columns"].items())},
            "whitespace_only_differences": whitespace_only(sa, sc),
            "version": vc[0], "last_compatible_version": vc[1]}


def history_preflight(con):
    names = dict(con.execute("SELECT name, type FROM sqlite_master"))
    if names.get("urls") != "table" or "url" not in column_names(con, "urls"):
        raise MergeError("history: no urls table with a url column")
    return {"urls": count(con, "urls")}


# --------------------------------------------------------------------------- plan

class Plan(object):
    def __init__(self):
        self.base = {}              # table -> Cra's largest id
        self.cra_counts = {}
        self.arc_counts = {}
        self.maps = []              # (arc mapping id, new id, output icon id), Arc id order
        self.map_keys = []          # (new mapping id, icon url, icon_type) from Arc's own rows
        self.icons = []             # (arc icon id, new id) for added icons, ascending
        self.icon_out = {}          # arc icon id (canonical) -> output icon id
        self.icon_key = {}          # arc icon id -> (url, icon_type)
        self.bitmaps = []           # (arc bitmap id, new id, output icon id)
        self.reused = 0             # Arc icons whose (url, icon_type) Cra has
        self.arc_dup_icons = 0      # Arc icons folded into an earlier Arc icon with the same key
        self.skips = collections.OrderedDict(
            (k, 0) for k in ("dangling_icon", "icon_without_bitmaps", "page_mapped_by_cra",
                             "page_not_in_history", "duplicate"))
        self.arc_in_history = 0
        self.arc_mappings = 0
        self.arc_pages = 0
        self.added_pages = 0
        self.added_bitmap_bytes = 0
        self.added_on_demand = 0
        self.added_last_updated_zero = 0
        self.added_put = collections.Counter()
        self.arc_on_demand = 0

    def summary(self):
        return collections.OrderedDict([
            ("arc_mappings", self.arc_mappings),
            ("arc_pages", self.arc_pages),
            ("arc_pages_in_cra_history", self.arc_in_history),
            ("skipped", dict(self.skips)),
            ("added", collections.OrderedDict([
                ("icon_mapping", len(self.maps)),
                ("pages", self.added_pages),
                ("favicons", len(self.icons)),
                ("favicon_bitmaps", len(self.bitmaps)),
                ("bitmap_bytes", self.added_bitmap_bytes),
                ("icons_reused_from_cra", self.reused),
                ("arc_duplicate_icons_folded", self.arc_dup_icons),
                ("page_url_type", {str(k): self.added_put[k] for k in sorted(self.added_put, key=str)}),
                ("bitmaps_last_requested_nonzero", self.added_on_demand),
                ("bitmaps_last_updated_zero", self.added_last_updated_zero),
            ])),
            ("arc_bitmaps_last_requested_nonzero", self.arc_on_demand),
            ("id_bases", dict(self.base)),
        ])

    def is_empty(self):
        return not self.maps


def compute_plan(arc, cra):
    """`arc` has Cra's History attached as `hist`. Deterministic: everything in Arc id order."""
    p = Plan()
    for t in ICON_TABLES:
        p.base[t] = max_id(cra, t)
        p.cra_counts[t] = count(cra, t)
        p.arc_counts[t] = count(arc, t)
    cra_pages = set(r[0] for r in cra.execute("SELECT page_url FROM icon_mapping"))
    cra_keys = {}
    for i, url, t in cra.execute("SELECT id, url, icon_type FROM favicons ORDER BY id"):
        cra_keys.setdefault((url, t), i)

    for i, url, t in arc.execute("SELECT id, url, icon_type FROM favicons ORDER BY id"):
        p.icon_key[i] = (url, t)
    bm_count = dict(arc.execute("SELECT icon_id, COUNT(*) FROM favicon_bitmaps GROUP BY icon_id"))
    canon = {}
    for i in sorted(p.icon_key):
        if bm_count.get(i):
            canon.setdefault(p.icon_key[i], i)
    p.arc_on_demand = arc.execute("SELECT COUNT(*) FROM favicon_bitmaps WHERE last_requested != 0").fetchone()[0]

    chosen, seen, pages, added_pages = [], set(), set(), set()
    rows = arc.execute(
        "SELECT m.id, m.page_url, m.icon_id, "
        "EXISTS (SELECT 1 FROM hist.urls u WHERE u.url = m.page_url) "
        "FROM icon_mapping m ORDER BY m.id")
    for mid, page, icon, in_hist in rows:
        p.arc_mappings += 1
        pages.add(page)
        if in_hist:
            p.arc_in_history += 1
        if icon is None or icon not in p.icon_key:
            p.skips["dangling_icon"] += 1
        elif not bm_count.get(icon):
            p.skips["icon_without_bitmaps"] += 1
        elif page in cra_pages:
            p.skips["page_mapped_by_cra"] += 1
        elif not in_hist:
            p.skips["page_not_in_history"] += 1
        else:
            c = canon[p.icon_key[icon]]
            if (page, c) in seen:
                p.skips["duplicate"] += 1
            else:
                seen.add((page, c))
                added_pages.add(page)
                chosen.append((mid, c, icon))
    p.arc_pages = len(pages)
    p.added_pages = len(added_pages)
    del pages, added_pages, seen

    used = sorted(set(c for _, c, _ in chosen))
    used_set = set(used)
    p.arc_dup_icons = sum(1 for i, k in p.icon_key.items()
                          if bm_count.get(i) and canon[k] != i and canon[k] in used_set)
    nxt = p.base["favicons"]
    for c in used:
        key = p.icon_key[c]
        if key in cra_keys:
            p.icon_out[c] = cra_keys[key]
            p.reused += 1
        else:
            nxt += 1
            p.icon_out[c] = nxt
            p.icons.append((c, nxt))
    base_m = p.base["icon_mapping"]
    p.maps = [(mid, base_m + k + 1, p.icon_out[c]) for k, (mid, c, _) in enumerate(chosen)]
    # (new mapping id, url and icon_type of the Arc icon the Arc row used), for check 13.
    p.map_keys = [(base_m + k + 1,) + p.icon_key[icon] for k, (_, _, icon) in enumerate(chosen)]
    new_icons = set(c for c, _ in p.icons)
    nxt = p.base["favicon_bitmaps"]
    for bid, iid, size, lr, lu in arc.execute(
            "SELECT id, icon_id, length(image_data), last_requested, last_updated "
            "FROM favicon_bitmaps ORDER BY icon_id, id"):
        if iid in new_icons:
            nxt += 1
            p.bitmaps.append((bid, nxt, p.icon_out[iid]))
            p.added_bitmap_bytes += size or 0
            p.added_on_demand += 1 if lr else 0
            p.added_last_updated_zero += 1 if not lu else 0
    if "page_url_type" in column_names(arc, "icon_mapping"):
        wanted = set(mid for mid, _, _ in p.maps)
        for mid, put in arc.execute("SELECT id, page_url_type FROM icon_mapping ORDER BY id"):
            if mid in wanted:
                p.added_put[put] += 1
    return p


# --------------------------------------------------------------------------- build

def planned_rows(arc, plan, cols_by_table):
    """The rows a build inserts, per table, as full tuples in Cra's column order, sorted by new id.
    Each is Arc's row with id (and icon_id) replaced; every other column is Arc's value as it is."""
    out = {}
    specs = (("favicons", [(a, n, None) for a, n in plan.icons], "id", None),
             ("favicon_bitmaps", plan.bitmaps, "icon_id, id", "icon_id"),
             ("icon_mapping", plan.maps, "id", "icon_id"))
    for table, plan_rows, order, fk in specs:
        cols = cols_by_table[table]
        new = {a: (n, icon) for a, n, icon in plan_rows}
        ix = cols.index("id")
        fx = cols.index(fk) if fk else None
        rows = []
        for r in arc.execute("SELECT %s FROM %s ORDER BY %s" % (qcols(cols), qi(table), order)):
            hit = new.get(r[ix])
            if hit is None:
                continue
            r = list(r)
            r[ix] = hit[0]
            if fx is not None:
                r[fx] = hit[1]
            rows.append(tuple(r))
        rows.sort(key=lambda r: r[ix])
        if len(rows) != len(plan_rows):
            raise MergeError("%s: %d planned rows, %d found in Arc" % (table, len(plan_rows), len(rows)))
        out[table] = rows
    return out


def apply_rows(out_con, rows, cols_by_table):
    out_con.execute("BEGIN IMMEDIATE")
    try:
        for table in ("favicons", "favicon_bitmaps", "icon_mapping"):
            cols = cols_by_table[table]
            out_con.executemany("INSERT INTO %s (%s) VALUES (%s)" % (qi(table), qcols(cols), ", ".join("?" * len(cols))),
                                rows[table])
        out_con.execute("COMMIT")
    except BaseException:
        out_con.execute("ROLLBACK")
        raise


# --------------------------------------------------------------------------- snapshot and checks

def snapshot(con, path):
    """What the build must keep of Cra's database: header fields, schema text, meta, every row."""
    s = {"header": header_fields(path), "versions": meta_versions(con, "cra"),
         "schema": digest_sql(con, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"),
         "meta": digest_sql(con, "SELECT key, value FROM meta ORDER BY key"),
         "cols": {t: column_names(con, t) for t in ICON_TABLES},
         "rows": {}, "counts": {}}
    for t in ICON_TABLES:
        s["rows"][t] = digest_sql(con, "SELECT %s FROM %s ORDER BY id" % (qcols(s["cols"][t]), qi(t)))
        s["counts"][t] = count(con, t)
    return s


class Checks(object):
    def __init__(self):
        self.items = []

    def add(self, num, name, ok, **counts):
        item = collections.OrderedDict([("id", num), ("name", name), ("ok", bool(ok))])
        item.update(counts)
        self.items.append(item)

    def all_ok(self):
        return all(i["ok"] for i in self.items)

    def failed(self):
        return [i["id"] for i in self.items if not i["ok"]]


def file_checks(path):
    mode = stat.S_IMODE(os.stat(path).st_mode)
    return {"journal": journal_state(path), "wal": wal_state(path), "mode": "%o" % mode,
            "ok": journal_state(path) in ("absent", "empty") and wal_state(path) == "absent" and mode == 0o600}


def verify_output(path, snap, plan, expected, hist_path, expect_version=EXPECTED_VERSION):
    """Checks of the output `path` against Cra's snapshot and the plan's expected rows."""
    c = Checks()
    con = open_ro(path)
    try:
        attach_ro(con, hist_path, "hist")
        ic = [r[0] for r in con.execute("PRAGMA integrity_check")]
        c.add(1, "integrity_check", ic == ["ok"], messages=0 if ic == ["ok"] else len(ic))
        hdr = header_fields(path)
        c.add(2, "file_header_as_cra", hdr == snap["header"], page_size=hdr["page_size"])
        schema = digest_sql(con, "SELECT type, name, tbl_name, sql FROM main.sqlite_master ORDER BY type, name")
        c.add(3, "schema_text_as_cra", schema == snap["schema"], objects=schema["rows"])
        meta = digest_sql(con, "SELECT key, value FROM meta ORDER BY key")
        c.add(4, "meta_as_cra", meta == snap["meta"], rows=meta["rows"])
        version = meta_versions(con, "output")
        want_v = (expect_version, expect_version) if expect_version is not None else (
            snap["versions"][0], snap["versions"][1])
        c.add(5, "meta_version_known", version == want_v)

        counts = {t: count(con, t) for t in ICON_TABLES}
        want = {"favicons": snap["counts"]["favicons"] + len(plan.icons),
                "favicon_bitmaps": snap["counts"]["favicon_bitmaps"] + len(plan.bitmaps),
                "icon_mapping": snap["counts"]["icon_mapping"] + len(plan.maps)}
        c.add(6, "counts_equal_cra_plus_plan", counts == want, **counts)

        kept_ok = True
        for t in ICON_TABLES:
            d = digest_sql(con, "SELECT %s FROM %s WHERE id <= ? ORDER BY id" % (qcols(snap["cols"][t]), qi(t)),
                           (plan.base[t],))
            kept_ok = kept_ok and d == snap["rows"][t]
        c.add(7, "cra_rows_unchanged", kept_ok)

        dm = con.execute("SELECT COUNT(*) FROM icon_mapping m WHERE m.icon_id IS NULL OR NOT EXISTS "
                         "(SELECT 1 FROM favicons f WHERE f.id = m.icon_id)").fetchone()[0]
        db = con.execute("SELECT COUNT(*) FROM favicon_bitmaps b WHERE NOT EXISTS "
                         "(SELECT 1 FROM favicons f WHERE f.id = b.icon_id)").fetchone()[0]
        c.add(8, "no_dangling_references", dm == 0 and db == 0, mappings=dm, bitmaps=db)

        b_fav = plan.base["favicons"]
        no_bm = con.execute("SELECT COUNT(*) FROM favicons f WHERE f.id > ? AND NOT EXISTS "
                            "(SELECT 1 FROM favicon_bitmaps b WHERE b.icon_id = f.id)", (b_fav,)).fetchone()[0]
        no_map = con.execute("SELECT COUNT(*) FROM favicons f WHERE f.id > ? AND NOT EXISTS "
                             "(SELECT 1 FROM icon_mapping m WHERE m.icon_id = f.id)", (b_fav,)).fetchone()[0]
        c.add(9, "added_icons_have_bitmaps_and_mappings", no_bm == 0 and no_map == 0,
              without_bitmaps=no_bm, without_mappings=no_map, cra_own_unmapped=_cra_unmapped(con, b_fav))

        dup = con.execute("SELECT COUNT(*) FROM favicons a WHERE a.id > ? AND EXISTS (SELECT 1 FROM favicons b "
                          "WHERE b.url = a.url AND b.icon_type IS a.icon_type AND b.id != a.id)", (b_fav,)).fetchone()[0]
        c.add(10, "added_icons_unique_by_url_and_type", dup == 0, duplicates=dup)

        b_map = plan.base["icon_mapping"]
        not_hist = con.execute("SELECT COUNT(*) FROM icon_mapping m WHERE m.id > ? AND NOT EXISTS "
                               "(SELECT 1 FROM hist.urls u WHERE u.url = m.page_url)", (b_map,)).fetchone()[0]
        cra_page = con.execute("SELECT COUNT(*) FROM icon_mapping m WHERE m.id > ? AND EXISTS "
                               "(SELECT 1 FROM icon_mapping o WHERE o.page_url = m.page_url AND o.id <= ?)",
                               (b_map, b_map)).fetchone()[0]
        c.add(11, "added_pages_in_history_and_not_mapped_by_cra", not_hist == 0 and cra_page == 0,
              not_in_history=not_hist, mapped_by_cra=cra_page)

        same = True
        for t in ICON_TABLES:
            got = digest_sql(con, "SELECT %s FROM %s WHERE id > ? ORDER BY id" % (qcols(snap["cols"][t]), qi(t)),
                             (plan.base[t],))
            same = same and got == digest_rows(expected[t])
        c.add(12, "added_rows_equal_arc_rows", same)

        keys = digest_sql(con, "SELECT m.id, f.url, f.icon_type FROM icon_mapping m JOIN favicons f ON f.id = m.icon_id "
                               "WHERE m.id > ? ORDER BY m.id", (b_map,))
        c.add(13, "added_mappings_point_at_arc_icon_url_and_type", keys == digest_rows(plan.map_keys))
        con.execute("DETACH DATABASE hist")
    finally:
        con.close()
    return c, counts


def _cra_unmapped(con, base):
    return con.execute("SELECT COUNT(*) FROM favicons f WHERE f.id <= ? AND NOT EXISTS "
                       "(SELECT 1 FROM icon_mapping m WHERE m.icon_id = f.id)", (base,)).fetchone()[0]


# --------------------------------------------------------------------------- commands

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


def _close_all(cons):
    for c in cons:
        try:
            c.close()
        except sqlite3.Error:
            pass


def load(arc_path, cra_path, history_path, opened, lap, check_versions=True):
    """Open the three inputs read-only, gate the schemas, snapshot Cra and work out the plan."""
    for a, b in ((arc_path, cra_path), (arc_path, history_path), (cra_path, history_path)):
        if os.path.realpath(a) == os.path.realpath(b):
            raise MergeError("refusing: two inputs are the same file")
    stage("open_inputs")
    arc, arc_info = open_input(arc_path, "arc")
    opened.append(arc)
    cra, cra_info = open_input(cra_path, "cra")
    opened.append(cra)
    hist, hist_info = open_input(history_path, "history")
    opened.append(hist)
    stage("preflight")
    pre = {"arc": preflight(arc, "arc"), "cra": preflight(cra, "cra")}
    pre["arc"].update(arc_info)
    pre["cra"].update(cra_info)
    pre["history"] = history_preflight(hist)
    pre["history"].update(hist_info)
    hist.close()
    opened.remove(hist)
    stage("schema")
    schema = schema_gate(arc, cra, pre, check_versions)
    lap("preflight_and_schema")
    stage("plan")
    attach_ro(arc, history_path, "hist")
    p = compute_plan(arc, cra)
    arc.execute("DETACH DATABASE hist")
    lap("plan")
    stage("snapshot_cra")
    snap = snapshot(cra, cra_path)
    stage("expected_rows")
    expected = planned_rows(arc, p, snap["cols"])
    lap("snapshot_and_rows")
    return arc, cra, pre, schema, p, snap, expected


def _inputs_report(pre, p):
    return collections.OrderedDict([
        ("arc", dict(p.arc_counts, **{k: pre["arc"][k] for k in ("journal", "wal")})),
        ("cra", dict(p.cra_counts, **{k: pre["cra"][k] for k in ("journal", "wal")})),
        ("history", {"urls": pre["history"]["urls"], "journal": pre["history"]["journal"],
                     "wal": pre["history"]["wal"]}),
    ])


def build(arc_path, cra_path, history_path, out, check_versions=True):
    """Write `out`: Cra's Favicons (from cra_path, read only) with Arc's icons added for pages in the
    History at history_path. Runs every check and deletes the output if one fails. Returns a report."""
    timings, lap = _timer()
    prepare_out(out)
    partial = out + ".partial"
    opened = []
    try:
        arc, cra, pre, schema, p, snap, expected = load(arc_path, cra_path, history_path, opened, lap,
                                                        check_versions)
        stage("copy_cra_into_output")
        out_con = sqlite3.connect(partial, isolation_level=None)
        opened.append(out_con)
        cra.backup(out_con)
        os.chmod(partial, 0o600)
        out_con.execute("PRAGMA trusted_schema=OFF")
        jm = out_con.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        if str(jm).lower() != "delete":
            raise MergeError("output: could not set journal_mode=DELETE")
        out_con.execute("PRAGMA cache_size=-131072")
        lap("copy_cra")
        stage("insert")
        apply_rows(out_con, expected, snap["cols"])
        lap("insert_commit")
        stage("vacuum")
        out_con.execute("VACUUM")
        out_con.close()
        opened.remove(out_con)
        lap("vacuum")

        stage("checks")
        checks, counts_after = verify_output(partial, snap, p, expected, history_path,
                                             EXPECTED_VERSION if check_versions else None)
        lap("checks")
        if not checks.all_ok():
            raise ChecksFailed("checks failed: %s; output deleted" % checks.failed(), checks.items)
        stage("finalize")
        os.link(partial, out)
        os.unlink(partial)
        fc = file_checks(out)
        if not fc["ok"]:
            raise MergeError("final file check failed")
        info = file_info(out)
        lap("hash_output")
        _close_all(opened)
        return collections.OrderedDict([
            ("ok", True), ("mode", "build"), ("tool_version", TOOL_VERSION),
            ("python", platform.python_version()), ("sqlite", sqlite3.sqlite_version),
            ("schema", schema), ("inputs", _inputs_report(pre, p)),
            ("nothing_to_add", p.is_empty()), ("plan", p.summary()),
            ("output", collections.OrderedDict([("favicons", counts_after["favicons"]),
                                                ("favicon_bitmaps", counts_after["favicon_bitmaps"]),
                                                ("icon_mapping", counts_after["icon_mapping"]),
                                                ("bytes", info["bytes"]), ("sha256", info["sha256"]),
                                                ("file", fc)])),
            ("checks_passed", len(checks.items)), ("checks_failed", 0), ("checks", checks.items),
            ("timings_s", timings),
        ])
    except BaseException:
        _close_all(opened)
        _remove_partial(partial)
        raise
    finally:
        _close_all(opened)


def plan(arc_path, cra_path, history_path, check_versions=True):
    """Counts only: what a build would add."""
    timings, lap = _timer()
    opened = []
    try:
        arc, cra, pre, schema, p, snap, expected = load(arc_path, cra_path, history_path, opened, lap,
                                                        check_versions)
        return collections.OrderedDict([
            ("ok", True), ("mode", "plan"), ("schema", schema), ("inputs", _inputs_report(pre, p)),
            ("nothing_to_add", p.is_empty()), ("plan", p.summary()), ("timings_s", timings)])
    finally:
        _close_all(opened)


def check(db, arc_path, cra_path, history_path, check_versions=True):
    """Work the plan out again from the inputs and check `db` against it. Returns a report with "ok"."""
    timings, lap = _timer()
    opened = []
    try:
        if os.path.realpath(db) in {os.path.realpath(x) for x in (arc_path, cra_path, history_path)}:
            raise MergeError("refusing: the checked file is one of the inputs")
        if wal_state(db) == "present" or journal_state(db) == "hot":
            raise MergeError("check: the file has a hot journal or a -wal; refusing")
        arc, cra, pre, schema, p, snap, expected = load(arc_path, cra_path, history_path, opened, lap,
                                                        check_versions)
        stage("checks")
        checks, counts_after = verify_output(db, snap, p, expected, history_path,
                                             EXPECTED_VERSION if check_versions else None)
        lap("checks")
        info = file_info(db)
        ok = checks.all_ok()
        return collections.OrderedDict([
            ("ok", ok), ("mode", "check"), ("schema", schema), ("plan", p.summary()),
            ("output", collections.OrderedDict([("favicons", counts_after["favicons"]),
                                                ("favicon_bitmaps", counts_after["favicon_bitmaps"]),
                                                ("icon_mapping", counts_after["icon_mapping"]),
                                                ("bytes", info["bytes"]), ("sha256", info["sha256"])])),
            ("checks_passed", sum(1 for i in checks.items if i["ok"])), ("checks_failed", len(checks.failed())),
            ("checks", checks.items), ("failed", checks.failed()), ("timings_s", timings)])
    finally:
        _close_all(opened)
