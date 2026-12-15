"""The icons step: the Favicons merge (ported, synthetic rows only) and the step end to end.

The table layouts come from tests/fixtures/*_favicons_schema.sql and cra_history_schema.sql: the CREATE
statements of the real Cra and Arc files (schema text only, no rows). Every row here is made up (example.*
addresses, fake image bytes).
"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import urllib.parse

from tests import helpers as h
from arc2cra import _merge_favicons as mf
from arc2cra.context import CraData

T0 = 13_380_000_000_000_000   # a Chromium time in 2025 (microseconds since 1601)


def ddl(name):
    with open(os.path.join(h.FIXTURES, name), encoding="utf-8") as f:
        return "\n".join(line for line in f.read().splitlines() if not line.startswith("--"))


def png(tag, size=16):
    return b"\x89PNG\r\n\x1a\n" + hashlib.sha256(tag.encode()).digest() * (size // 8)


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def make_favicons(path, schema_text, version=9, compat=9, extra=()):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA page_size=2048")
    con.execute("PRAGMA journal_mode=DELETE")
    con.executescript(schema_text)
    for stmt in extra:
        con.execute(stmt)
    con.executemany("INSERT INTO meta(key, value) VALUES (?, ?)",
                    [("version", str(version)), ("last_compatible_version", str(compat)), ("mmap_status", "-1")])
    return con


def make_history(path, urls):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA journal_mode=DELETE")
    con.executescript(ddl("cra_history_schema.sql"))
    con.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", [("version", "70"), ("last_compatible_version", "16")])
    con.executemany("INSERT INTO urls(id, url, title, visit_count, typed_count, last_visit_time, hidden) "
                    "VALUES (?, ?, '', 1, 0, ?, 0)", [(i + 1, u, T0) for i, u in enumerate(urls)])
    con.close()


CRA_ICONS = [(1, "https://example.com/favicon.ico", 1), (2, "https://example.org/favicon.ico", 1)]
CRA_BITMAPS = [(1, 1, T0, png("cra1-16"), 16, 16, 0), (2, 1, T0, png("cra1-32", 32), 32, 32, 0),
               (3, 2, T0, png("cra2-16"), 16, 16, 0)]
CRA_MAPS = [(1, "https://example.com/", 1, 0), (2, "https://example.org/shared", 2, 0)]

ARC_ICONS = [
    (10, "https://example.com/favicon.ico", 1),    # same (url, type) as Cra's icon 1: reused, not added
    (11, "https://example.net/favicon.ico", 1),    # new
    (12, "https://example.net/favicon.ico", 2),    # same url, other icon_type: new
    (13, "https://four.example/favicon.ico", 1),    # used only by a page not in History: not added
    (14, "https://example.net/favicon.ico", 1),    # Arc's own duplicate of 11: folded into it
    (15, "https://five.example/favicon.ico", 1),   # used only by a page Cra maps already: not added
    (16, "https://six.example/i.ico", 1),          # no bitmaps: its page is skipped
]
ARC_BITMAPS = [
    (20, 10, T0 + 1, png("arc10-16"), 16, 16, 0),
    (21, 10, T0 + 1, png("arc10-32", 32), 32, 32, 0),
    (22, 11, T0 + 2, png("arc11-16"), 16, 16, T0 + 5),     # last_requested set (an on-demand icon)
    (23, 11, 0, png("arc11-32", 32), 32, 32, 0),           # last_updated 0 (out of date)
    (24, 12, T0 + 3, png("arc12-180", 64), 180, 180, 0),
    (25, 13, T0 + 4, png("arc13-16"), 16, 16, 0),
    (26, 14, T0 + 4, png("arc14-16"), 16, 16, 0),
    (27, 15, T0 + 4, png("arc15-16"), 16, 16, 0),
]
ARC_MAPS = [
    (100, "https://example.com/a", 10, 0),       # added, points at Cra's icon 1
    (101, "https://example.net/", 11, 0),        # added, new icon
    (102, "https://example.net/b", 12, 1),       # added, page_url_type 1 kept
    (103, "https://four.example/x", 13, 0),       # not in Cra's History: skipped
    (104, "https://example.org/shared", 15, 0),  # Cra maps this page: skipped (Cra wins)
    (105, "https://example.net/c", 14, 0),       # added, points at the icon made from 11
    (106, "https://six.example/", 16, 0),        # icon without bitmaps: skipped
    (107, "https://example.net/d", 999, 0),      # dangling icon id: skipped
]
HISTORY = ["https://example.com/", "https://example.com/a", "https://example.net/", "https://example.net/b",
           "https://example.net/c", "https://example.org/shared", "https://six.example/", "https://example.net/d"]


def fill(con, icons, bitmaps, maps):
    con.executemany("INSERT INTO favicons(id, url, icon_type) VALUES (?, ?, ?)", icons)
    con.executemany("INSERT INTO favicon_bitmaps(id, icon_id, last_updated, image_data, width, height, last_requested) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", bitmaps)
    if "page_url_type" in [r[1] for r in con.execute("PRAGMA table_info(icon_mapping)")]:
        con.executemany("INSERT INTO icon_mapping(id, page_url, icon_id, page_url_type) VALUES (?, ?, ?, ?)", maps)
    else:
        con.executemany("INSERT INTO icon_mapping(id, page_url, icon_id) VALUES (?, ?, ?)", [m[:3] for m in maps])


def rows(path, sql, params=()):
    con = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()




class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arc2cra-favicons-test-")
        os.chmod(self.tmp, 0o700)
        for d in ("arc", "cra", "hist"):
            os.mkdir(os.path.join(self.tmp, d), 0o700)
        self.arc = os.path.join(self.tmp, "arc", "Favicons")
        self.cra = os.path.join(self.tmp, "cra", "Favicons")
        self.hist = os.path.join(self.tmp, "hist", "History")
        self.build_inputs()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build_inputs(self, arc_schema=None, arc_version=9, arc_compat=9, cra_version=9, cra_compat=9,
                     arc_extra=(), cra_extra=()):
        for p in (self.arc, self.cra, self.hist):
            if os.path.exists(p):
                os.unlink(p)
        c = make_favicons(self.cra, ddl("cra_favicons_schema.sql"), cra_version, cra_compat, cra_extra)
        fill(c, CRA_ICONS, CRA_BITMAPS, CRA_MAPS)
        c.close()
        a = make_favicons(self.arc, arc_schema or ddl("arc_favicons_schema.sql"), arc_version, arc_compat, arc_extra)
        fill(a, ARC_ICONS, ARC_BITMAPS, ARC_MAPS)
        a.close()
        make_history(self.hist, HISTORY)

    def out(self, name="out"):
        return os.path.join(self.tmp, name, "Favicons")

    def build(self, out=None, cra=None, **kw):
        out = out or self.out()
        r = mf.build(self.arc, cra or self.cra, self.hist, out, **kw)
        self.assertNotIn("example.", json.dumps(r))
        return r, out

    def check(self, db):
        r = mf.check(db, self.arc, self.cra, self.hist)
        self.assertNotIn("example.", json.dumps(r))
        return r


class TestMerge(Fixture):
    def test_counts_and_ids(self):
        r, out = self.build()
        a = r["plan"]["added"]
        self.assertEqual((a["icon_mapping"], a["favicons"], a["favicon_bitmaps"]), (4, 2, 3))
        self.assertEqual(a["icons_reused_from_cra"], 1)
        self.assertEqual(a["arc_duplicate_icons_folded"], 1)
        self.assertEqual(r["plan"]["skipped"], {"dangling_icon": 1, "icon_without_bitmaps": 1, "page_mapped_by_cra": 1,
                                                "page_not_in_history": 1, "duplicate": 0})
        self.assertEqual(r["output"]["icon_mapping"], 6)
        self.assertEqual(r["checks_failed"], 0)
        self.assertEqual(rows(out, "SELECT id FROM favicons ORDER BY id"), [(1,), (2,), (3,), (4,)])
        self.assertEqual(rows(out, "SELECT id, icon_id FROM favicon_bitmaps WHERE id > 3 ORDER BY id"),
                         [(4, 3), (5, 3), (6, 4)])
        self.assertEqual(rows(out, "SELECT id, page_url, icon_id, page_url_type FROM icon_mapping WHERE id > 2 ORDER BY id"),
                         [(3, "https://example.com/a", 1, 0), (4, "https://example.net/", 3, 0),
                          (5, "https://example.net/b", 4, 1), (6, "https://example.net/c", 3, 0)])
        self.assertEqual(rows(out, "PRAGMA integrity_check"), [("ok",)])

    def test_cra_rows_win(self):
        before = {t: rows(self.cra, "SELECT * FROM %s ORDER BY id" % t) for t in mf.ICON_TABLES}
        r, out = self.build()
        for t in mf.ICON_TABLES:
            self.assertEqual(rows(out, "SELECT * FROM %s WHERE id <= ? ORDER BY id" % t, (r["plan"]["id_bases"][t],)),
                             before[t])
        self.assertEqual(rows(out, "SELECT icon_id FROM icon_mapping WHERE page_url = ?", ("https://example.org/shared",)),
                         [(2,)])
        # Cra's icon 1 keeps its own two bitmaps; Arc's bitmaps for the same icon are not added.
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicon_bitmaps WHERE icon_id = 1"), [(2,)])
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicon_bitmaps WHERE image_data = ?", (png("arc10-16"),)), [(0,)])
        self.assertEqual(rows(out, "SELECT key, value FROM meta ORDER BY key"),
                         rows(self.cra, "SELECT key, value FROM meta ORDER BY key"))

    def test_only_history_pages_added(self):
        r, out = self.build()
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM icon_mapping WHERE page_url = ?", ("https://four.example/x",)), [(0,)])
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicons WHERE url = ?", ("https://four.example/favicon.ico",)), [(0,)])
        con = sqlite3.connect(out)
        con.execute("ATTACH DATABASE ? AS h", (self.hist,))
        self.assertEqual(con.execute("SELECT COUNT(*) FROM icon_mapping m WHERE m.id > 2 AND m.page_url NOT IN "
                                     "(SELECT url FROM h.urls)").fetchone()[0], 0)
        con.close()

    def test_icon_dedupe(self):
        r, out = self.build()
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM (SELECT url, icon_type FROM favicons GROUP BY 1, 2 HAVING COUNT(*) > 1)"),
                         [(0,)])
        self.assertEqual(rows(out, "SELECT icon_type FROM favicons WHERE url = ? ORDER BY icon_type",
                              ("https://example.net/favicon.ico",)), [(1,), (2,)])
        self.assertEqual(rows(out, "SELECT icon_id FROM icon_mapping WHERE page_url = ?", ("https://example.com/a",)), [(1,)])
        # Arc's duplicate icon 14 is folded into 11: its bitmap is not added, its page points at 11's copy.
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicon_bitmaps WHERE image_data = ?", (png("arc14-16"),)), [(0,)])
        self.assertEqual(rows(out, "SELECT icon_id FROM icon_mapping WHERE page_url = ?", ("https://example.net/c",)), [(3,)])

    def test_columns_copied_as_they_are(self):
        r, out = self.build()
        got = rows(out, "SELECT last_updated, image_data, width, height, last_requested FROM favicon_bitmaps WHERE id > 3 ORDER BY id")
        want = [b[2:] for b in ARC_BITMAPS if b[1] in (11, 12)]
        self.assertEqual(got, want)
        self.assertEqual(r["plan"]["added"]["page_url_type"], {"0": 3, "1": 1})
        self.assertEqual(r["plan"]["added"]["bitmaps_last_requested_nonzero"], 1)
        self.assertEqual(r["plan"]["added"]["bitmaps_last_updated_zero"], 1)
        self.assertEqual(r["plan"]["arc_bitmaps_last_requested_nonzero"], 1)

    def test_extra_column_is_copied(self):
        extra = ["ALTER TABLE favicons ADD COLUMN extra_flag INTEGER DEFAULT 0"]
        self.build_inputs(arc_extra=extra, cra_extra=extra)
        con = sqlite3.connect(self.arc)
        con.execute("UPDATE favicons SET extra_flag = id * 7")
        con.commit()
        con.close()
        r, out = self.build()
        self.assertIn("extra_flag", r["schema"]["columns"]["favicons"])
        self.assertEqual(rows(out, "SELECT extra_flag FROM favicons WHERE id > 2 ORDER BY id"), [(77,), (84,)])

    def test_orphan_free(self):
        r, out = self.build()
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM icon_mapping WHERE icon_id IS NULL OR icon_id NOT IN (SELECT id FROM favicons)"), [(0,)])
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicon_bitmaps WHERE icon_id NOT IN (SELECT id FROM favicons)"), [(0,)])
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicons WHERE id > 2 AND id NOT IN (SELECT icon_id FROM favicon_bitmaps)"), [(0,)])
        self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicons WHERE id > 2 AND id NOT IN (SELECT icon_id FROM icon_mapping)"), [(0,)])
        for tag in ("arc13-16", "arc15-16"):
            self.assertEqual(rows(out, "SELECT COUNT(*) FROM favicon_bitmaps WHERE image_data = ?", (png(tag),)), [(0,)])
        self.assertEqual(rows(out, "PRAGMA foreign_key_check"), [])

    def test_deterministic(self):
        r1, o1 = self.build(self.out("a"))
        r2, o2 = self.build(self.out("b"))
        for r in (r1, r2):
            r.pop("timings_s")
        self.assertEqual(r1, r2)
        self.assertEqual(sha(o1), sha(o2))

    def test_rerun_adds_nothing(self):
        r, out = self.build()
        r2, out2 = self.build(self.out("again"), cra=out)
        self.assertTrue(r2["nothing_to_add"])
        self.assertEqual(r2["output"]["icon_mapping"], r["output"]["icon_mapping"])

    def test_check_mode_and_tampering(self):
        r, out = self.build()
        self.assertTrue(self.check(out)["ok"])
        bad = os.path.join(self.tmp, "bad", "Favicons")
        os.mkdir(os.path.dirname(bad), 0o700)
        shutil.copyfile(out, bad)
        con = sqlite3.connect(bad)
        con.execute("DELETE FROM favicon_bitmaps WHERE id = 6")
        con.commit()
        con.close()
        rep = self.check(bad)
        self.assertFalse(rep["ok"])
        failed = {c["name"] for c in rep["checks"] if not c["ok"]}
        self.assertIn("counts_equal_cra_plus_plan", failed)
        self.assertIn("added_icons_have_bitmaps_and_mappings", failed)
        shutil.copyfile(out, bad)
        con = sqlite3.connect(bad)
        con.execute("UPDATE icon_mapping SET page_url_type = 1 WHERE id = 1")
        con.commit()
        con.close()
        self.assertIn("cra_rows_unchanged", {c["name"] for c in self.check(bad)["checks"] if not c["ok"]})

    def test_whitespace_only_difference_is_accepted(self):
        r, out = self.build()
        self.assertEqual(r["schema"]["whitespace_only_differences"], ["icon_mapping"])

    def test_schema_mismatch_refused(self):
        no_put = ddl("cra_favicons_schema.sql").replace(",page_url_type INTEGER DEFAULT 0", "")
        other_default = ddl("cra_favicons_schema.sql").replace("icon_type INTEGER DEFAULT 1", "icon_type INTEGER DEFAULT 2")
        cases = [
            ("missing column", dict(arc_schema=no_put), "icon_mapping"),
            ("other default", dict(arc_schema=other_default), "favicons"),
            ("extra index", dict(arc_extra=["CREATE INDEX extra_idx ON favicons(icon_type)"]), "extra_idx"),
            ("extra column", dict(arc_extra=["ALTER TABLE favicon_bitmaps ADD COLUMN x INTEGER"]), "favicon_bitmaps"),
            ("version", dict(arc_version=8, arc_compat=8), "meta versions differ"),
            ("compat", dict(arc_compat=8), "meta versions differ"),
            ("unknown version", dict(arc_version=10, arc_compat=10, cra_version=10, cra_compat=10), "knows version 9"),
        ]
        for label, kw, words in cases:
            with self.subTest(label):
                self.build_inputs(**kw)
                out = self.out("refused-" + label.replace(" ", "-"))
                with self.assertRaises(mf.MergeError) as cm:
                    self.build(out)
                self.assertIn(words, str(cm.exception))
                self.assertFalse(os.path.exists(out))
                self.assertFalse(os.path.exists(out + ".partial"))

    def test_unknown_version_with_the_gate_overridden(self):
        self.build_inputs(arc_version=10, arc_compat=10, cra_version=10, cra_compat=10)
        r, out = self.build(check_versions=False)
        self.assertEqual(r["plan"]["added"]["icon_mapping"], 4)
        self.assertTrue(mf.check(out, self.arc, self.cra, self.hist, check_versions=False)["ok"])

    def test_refusals(self):
        with open(self.arc + "-journal", "wb") as f:
            f.write(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\x00" * 504)
        with self.assertRaises(mf.MergeError) as cm:
            self.build()
        self.assertIn("hot journal", str(cm.exception))
        os.unlink(self.arc + "-journal")
        r, out = self.build()
        with self.assertRaises(mf.MergeError) as cm:
            self.build(out)
        self.assertIn("already exists", str(cm.exception))
        with self.assertRaises(mf.MergeError):
            mf.build(self.arc, self.cra, self.cra, self.out("same"))


# ---------------------------------------------------------------------------------------------- the step

class IconsStep(h.TempCase):
    """`arc2cra icons` with the fixture's Favicons planted in the mini Cra folder and the Arc copy."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        run = h.make_arc_copy(self.ctx)
        arc_fav = os.path.join(run, "raw", "Arc", "User Data", "Default", "Favicons")
        for p in (self.cra.favicons_db, arc_fav):
            os.unlink(p)
        c = make_favicons(self.cra.favicons_db, ddl("cra_favicons_schema.sql"))
        fill(c, CRA_ICONS, CRA_BITMAPS, CRA_MAPS)
        c.close()
        os.chmod(self.cra.favicons_db, 0o600)
        a = make_favicons(arc_fav, ddl("arc_favicons_schema.sql"))
        fill(a, ARC_ICONS, ARC_BITMAPS, ARC_MAPS)
        a.close()
        h.write(self.cra.favicons_db + "-journal", b"")
        con = sqlite3.connect(self.cra.history_db)
        h.add_history(con, [(u, [h.NOW]) for u in HISTORY])
        con.close()
        self.original = sha(self.cra.favicons_db)

    def test_dry_run(self):
        before = h.snapshot(self.cra_dir)
        code, out, err = self.cli("icons")
        self.assertEqual(code, 0, err)
        self.assertIn("optional, cosmetic (shows on the History page only)", out)
        code, d, err = self.cli_json("icons")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.snapshot(self.cra_dir), before)
        c = d["counts"]
        self.assertEqual((c["page_icons_added"], c["icons_added"], c["images_added"]), (4, 2, 3))
        self.assertEqual((c["cra_page_icons_before"], c["cra_page_icons_after"]), (2, 6))
        self.assertEqual(c["checks_passed"], c["checks"])
        (run, rec), = self.runs_of("icons", "dry-run")[-1:]
        self.assertFalse(os.path.exists(os.path.join(run, "build", "input", "History")))   # the History copy went
        self.assertClean(h.tree_text(self.ctx.default_runs_root))

    def test_go_and_undo(self):
        self.assertEqual(self.cli("icons")[0], 0)
        code, out, err = self.cli("icons", "--go")
        self.assertEqual(code, 0, err)
        (run, rec), = self.runs_of("icons", "applied")
        db = self.cra.favicons_db
        self.assertEqual(rows(db, "SELECT COUNT(*) FROM icon_mapping"), [(6,)])
        self.assertEqual(rows(db, "PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(oct(os.stat(db).st_mode & 0o777), "0o600")
        self.assertFalse(os.path.exists(db + "-journal"))
        self.assertTrue(os.path.isfile(os.path.join(run, "stale", "Favicons-journal")))
        self.assertFalse(os.path.exists(os.path.join(run, "build", "input", "History")))
        self.assertFalse(os.listdir(os.path.join(run, "readback")))
        self.assertEqual([a["kind"] for a in rec["actions"]], ["moved_aside", "installed"])
        merged = sha(db)
        code, out, err = self.cli("undo", "--last", "icons")
        self.assertEqual(code, 0, err)
        self.assertEqual(sha(db), merged)
        code, out, err = self.cli("undo", "--last", "icons", "--go")
        self.assertEqual(code, 0, err)
        self.assertEqual(sha(db), self.original)
        code, out, err = self.cli("undo", "--run", run, "--go")
        self.assertEqual(code, 0, err)
        self.assertIn("Nothing to undo", out)

    def test_refusals(self):
        h.write(self.cra.favicons_db + "-journal", b"\0" * 512)
        code, out, err = self.cli("icons")
        self.assertEqual(code, 2)
        self.assertIn("is not empty", err)
        h.write(self.cra.favicons_db + "-journal", b"")
        h.write(self.cra.history_db + "-wal", b"MARKER")
        self.assertEqual(self.cli("icons")[0], 2)
        os.unlink(self.cra.history_db + "-wal")
        os.symlink("host-%d" % os.getpid(), self.cra.singleton_lock)
        self.assertEqual(self.cli("icons")[0], 4)
        os.unlink(self.cra.singleton_lock)
        con = sqlite3.connect(self.cra.favicons_db)
        con.execute("CREATE INDEX extra_idx ON favicons(icon_type)")
        con.commit()
        con.close()
        code, out, err = self.cli("icons", "--allow-untested-versions")
        self.assertEqual(code, 3)
        self.assertIn("schemas differ", err)


if __name__ == "__main__":
    unittest.main()
