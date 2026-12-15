"""The history step: the merge rules (ported, synthetic rows only) and the step end to end.

The table layouts come from tests/fixtures/*.sql: the CREATE statements of a real Cra (Chrome 159)
and Arc (migrated) History, schema text only, no rows. Every row is made up (example.com,
example.org, example.net).
"""

import calendar
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from tests import helpers as h
from arc2cra import _merge_history as mh
from arc2cra import safety as S
from arc2cra.context import CraData

FIX = h.FIXTURES
EPOCH = 11_644_473_600 * 1_000_000


def T(y, m=1, d=1, s=0):
    return (calendar.timegm((y, m, d, 0, 0, 0)) + s) * 1_000_000 + EPOCH


def ddl(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return "\n".join(line for line in f.read().splitlines() if not line.startswith("--"))


def make_db(path, schema_text, compat, extra_meta=()):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA journal_mode=DELETE")
    con.executescript(schema_text)
    con.executemany("INSERT INTO meta(key, value) VALUES (?, ?)",
                    [("version", "70"), ("last_compatible_version", str(compat)), ("mmap_status", "-1")]
                    + list(extra_meta))
    return con


CRA_URLS = [
    (1, "https://example.com/", "Example", 1, 0, T(2026, 12, 1), 0),
    (2, "https://example.org/hidden-in-cra", "", 1, 0, T(2026, 12, 2), 1),
    (3, "https://example.net/cra-only", "Cra only", 1, 1, T(2026, 12, 3), 0),
    (4, "https://example.com/old-title", "Cra Title", 1, 0, T(2026, 12, 10), 0),
    (5, "https://example.com/visible", "Visible", 1, 0, T(2026, 12, 4), 0),
]
# id, url, visit_time, transition, typed_score
CRA_VISITS = [
    (1, 1, T(2026, 12, 1), 1, 1),
    (2, 2, T(2026, 12, 2), 0, 0),
    (3, 3, T(2026, 12, 3), 1, 1),
    (4, 4, T(2026, 12, 10), 0, 0),
    (5, 5, T(2026, 12, 4), 0, 0),
]

ARC_URLS = [
    (1, "https://example.com/", "Example New", 5, 2, T(2025, 1, 1), 0),        # overlap, Arc older
    (2, "https://example.org/hidden-in-cra", "Arc title", 3, 0, T(2025, 6, 6), 0),  # overlap, un-hide
    (3, "https://example.com/old-title", "Arc Newer Title", 2, 0, T(2026, 12, 12), 0),  # overlap, Arc newer
    (4, "https://example.com/a", None, 3, 1, T(2023, 3, 4), 0),                # new, NULL title
    (5, "https://example.com/hidden", "Hidden", 1, 0, T(2024, 1, 1), 1),      # new, hidden
    (6, "javascript:void(0)", "js", 1, 0, T(2024, 1, 1), 0),                   # scheme skip
    (7, "https://example.com/future", "Future", 1, 0, T(2024, 1, 1), 0),       # only a future visit
    (8, "https://example.com/dup-key", "Dup", 2, 0, T(2024, 2, 2), 0),        # Arc's own duplicate pair
    (9, "http://Example.com/", "Other string", 1, 0, T(2023, 1, 1), 0),        # distinct string
    (10, "https://example.com/visible", "Visible", 1, 0, T(2024, 7, 7), 1),    # overlap, Arc hidden=1
]
FUTURE = mh.now_us() + 10 * mh.DAY_US
# id, url, visit_time, from_visit, opener_visit, transition, typed_score
ARC_VISITS = [
    (10, 1, T(2026, 12, 1), 0, None, 1, 1),            # same key as Cra visit 1 -> exists
    (11, 1, T(2025, 1, 1), 10, None, 0x08 | 0x30000000, 0),  # reload: not counted
    (12, 1, T(2024, 5, 5), 0, 0, 1, 1),                # typed
    (13, 4, T(2023, 3, 3), 12, 11, 0, 0),              # refs to visits inserted later
    (14, 4, T(2023, 3, 4), 999, None, 0, 0),           # dangling from_visit
    (15, 5, T(2024, 1, 1), 13, 0, 0, 0),
    (16, 6, T(2024, 1, 1), 0, 0, 0, 0),                # javascript: URL
    (17, 7, FUTURE, 0, 0, 0, 0),                       # future -> time window
    (18, 2, T(2025, 6, 6), 17, 0, 0, 0),               # from a skipped visit -> 0
    (19, 3, T(2026, 12, 12), 0, 0, 0, 0),
    (20, 8, T(2024, 2, 2), 0, 0, 0, 0),
    (21, 8, T(2024, 2, 2), 0, 0, 0, 0),                # duplicate (url, time) inside Arc
    (22, 9, T(2023, 1, 1), None, None, 0, 0),          # all-NULL optional columns
    (23, 4, T(2012, 1, 1), 0, 0, 0, 0),                # before the sanity window
    (24, 999, T(2024, 3, 3), 0, 0, 0, 0),              # visit without a URL row
    (25, 10, T(2024, 7, 7), 0, 0, 0, 0),               # overlap with Arc hidden=1
]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arc2cra-merge-test-")
        for d in ("arc", "cra", "work"):
            os.mkdir(os.path.join(self.tmp, d), 0o700)
        self.arc = os.path.join(self.tmp, "arc", "History")
        self.cra = os.path.join(self.tmp, "cra", "History")
        self.out = os.path.join(self.tmp, "work", "m1", "History")
        self.make_cra()
        self.make_arc()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_cra(self, path=None, schema=None, compat=16):
        con = make_db(path or self.cra, schema or ddl("cra_history_schema.sql"), compat)
        con.executemany("INSERT INTO urls(id, url, title, visit_count, typed_count, last_visit_time, hidden) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", CRA_URLS)
        con.executemany("INSERT INTO visits(id, url, visit_time, from_visit, external_referrer_url, transition, "
                        "segment_id, visit_duration, incremented_omnibox_typed_score, opener_visit, "
                        "originator_cache_guid, originator_visit_id, originator_from_visit, "
                        "originator_opener_visit, is_known_to_sync, consider_for_ntp_most_visited, "
                        "visited_link_id, app_id) VALUES (?, ?, ?, 0, '', ?, 0, 1234, ?, 0, '', 0, 0, 0, 0, 1, 7, '')",
                        CRA_VISITS)
        # A deleted visit leaves sqlite_sequence above MAX(id): new ids must start after it.
        con.execute("INSERT INTO visits(id, url, visit_time) VALUES (9, 1, ?)", (T(2026, 12, 5),))
        con.execute("DELETE FROM visits WHERE id = 9")
        con.execute("INSERT INTO segments(id, name, url_id) VALUES (1, 'http://example.com/', 1)")
        con.execute("INSERT INTO content_annotations(visit_id, annotation_flags, has_url_keyed_image) "
                    "VALUES (1, 0, 0)")
        con.execute("INSERT INTO clusters(should_show_on_prominent_ui_surfaces, label, raw_label, "
                    "triggerability_calculated, originator_cache_guid, originator_cluster_id) "
                    "VALUES (1, 'l', 'r', 1, '', 0)")
        con.close()

    def make_arc(self, path=None, urls=ARC_URLS, visits=ARC_VISITS):
        con = make_db(path or self.arc, ddl("arc_history_schema.sql"), 69,
                      extra_meta=[("early_expiration_threshold", "0")])
        con.executemany("INSERT INTO urls(id, url, title, visit_count, typed_count, last_visit_time, hidden) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", urls)
        # Arc's migrated column order; the optional columns stay NULL as in Arc's rows.
        con.executemany("INSERT INTO visits(id, url, visit_time, from_visit, opener_visit, transition, "
                        "incremented_omnibox_typed_score) VALUES (?, ?, ?, ?, ?, ?, ?)", visits)
        con.close()

    def build(self, cra=None, out=None, **kw):
        log = mh.build(self.arc, cra or self.cra, out or self.out, **kw)
        text = json.dumps(log)
        for needle in ("example", "Example", "javascript", "Arc title", "Cra only", "Hidden", self.tmp):
            self.assertNotIn(needle, text)
        return log

    @staticmethod
    def rows(path, sql, params=()):
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()


class BuildTests(Base):
    def test_counts_and_skips(self):
        r = self.build()
        p = r["plan"]
        self.assertEqual(p["urls_inserted"], 4)         # arc 4, 5, 8, 9
        self.assertEqual(p["visits_inserted"], 11)
        self.assertEqual(p["overlap_urls"], 4)
        self.assertEqual(p["overlap_urls_updated"], 4)
        self.assertEqual(p["skipped_urls"], {"no_importable_visits": 1, "scheme": 1})
        self.assertEqual(p["skipped_visits"], {"exists": 1, "orphan_visit": 1, "time_window": 2,
                                               "url_scheme": 1})
        self.assertTrue(p["identity_urls_ok"] and p["identity_visits_ok"])
        self.assertEqual(self.rows(self.out, "SELECT COUNT(*) FROM urls")[0][0], 5 + 4)
        self.assertEqual(self.rows(self.out, "SELECT COUNT(*) FROM visits")[0][0], 5 + 11)
        self.assertEqual(self.rows(self.out, "SELECT source, COUNT(*) FROM visit_source GROUP BY source"),
                         [(4, 11)])
        self.assertTrue(r["all_checks_ok"])

    def test_ids_start_after_sequence_and_from_opener_remap(self):
        r = self.build()
        self.assertEqual(r["boundary"], {"urls_max_id": 5, "visits_max_id": 9, "marker": 4})
        rows = self.rows(self.out, "SELECT v.id, u.url, v.visit_time, v.from_visit, v.opener_visit FROM visits v "
                                   "JOIN urls u ON u.id = v.url WHERE v.id > 9 ORDER BY v.id")
        # Insert order is visit_time, id: arc 22, 13, 14, 15, 20, 21, 12, 25, 11, 18, 19 -> ids 10..20
        self.assertEqual([r[0] for r in rows], list(range(10, 21)))
        self.assertEqual([r[1] for r in rows[4:6]], ["https://example.com/dup-key"] * 2)   # arc 20, 21
        got = {(u, t): (i, f, o) for i, u, t, f, o in rows}
        vid = {k: v[0] for k, v in got.items()}
        a = "https://example.com/a"
        self.assertEqual(vid[("http://Example.com/", T(2023, 1, 1))], 10)
        # arc 13: from 12, opener 11 (both inserted after it) -> their new ids
        self.assertEqual(got[(a, T(2023, 3, 3))][1:], (vid[("https://example.com/", T(2024, 5, 5))],
                                                         vid[("https://example.com/", T(2025, 1, 1))]))
        # arc 14: dangling from_visit -> 0
        self.assertEqual(got[(a, T(2023, 3, 4))][1:], (0, 0))
        # arc 15: from 13
        self.assertEqual(got[("https://example.com/hidden", T(2024, 1, 1))][1], vid[(a, T(2023, 3, 3))])
        # arc 11: from 10, which was skipped as already present -> Cra's own visit id 1
        self.assertEqual(got[("https://example.com/", T(2025, 1, 1))][1], 1)
        # arc 18: from 17, skipped by the time window -> 0
        self.assertEqual(got[("https://example.org/hidden-in-cra", T(2025, 6, 6))][1], 0)
        seq = dict(self.rows(self.out, "SELECT name, seq FROM sqlite_sequence"))
        self.assertEqual((seq["urls"], seq["visits"]), (9, 20))

    def test_counters_title_and_hidden_on_overlap(self):
        self.build()
        u = {r[0]: r[1:] for r in self.rows(self.out, "SELECT id, title, visit_count, typed_count, "
                                                      "last_visit_time, hidden FROM urls WHERE id <= 5")}
        # 1: + visit 12 (typed) + visit 11 (reload, not counted); Arc older -> keep title
        self.assertEqual(u[1], ("Example", 2, 1, T(2026, 12, 1), 0))
        # 2: Cra title empty -> Arc's; Arc hidden 0 -> un-hide
        self.assertEqual(u[2], ("Arc title", 2, 0, T(2026, 12, 2), 0))
        # 3: Cra only, untouched
        self.assertEqual(u[3], ("Cra only", 1, 1, T(2026, 12, 3), 0))
        # 4: Arc's last visit is later -> Arc title, last_visit_time moves
        self.assertEqual(u[4], ("Arc Newer Title", 2, 0, T(2026, 12, 12), 0))
        # 5: Arc hidden 1 never hides a visible Cra URL
        self.assertEqual(u[5], ("Visible", 2, 0, T(2026, 12, 4), 0))

    def test_hidden_and_new_url_values(self):
        self.build()
        new = {r[0]: r[1:] for r in self.rows(self.out, "SELECT url, title, visit_count, typed_count, "
                                                        "last_visit_time, hidden FROM urls WHERE id > 5")}
        self.assertEqual(new["https://example.com/hidden"], ("Hidden", 1, 0, T(2024, 1, 1), 1))
        self.assertEqual(new["https://example.com/a"], ("", 3, 1, T(2023, 3, 4), 0))   # NULL title -> ''
        self.assertNotIn("javascript:void(0)", new)
        self.assertNotIn("https://example.com/future", new)

    def test_not_null_columns_and_fixed_values(self):
        self.build()
        cols = [c[1] for c in self.rows(self.out, "PRAGMA table_info(visits)")]
        notnull = {c[1] for c in self.rows(self.out, "PRAGMA table_info(visits)") if c[3]}
        self.assertIn("visited_link_id", notnull)          # Chrome 159 schema
        rows = self.rows(self.out, "SELECT * FROM visits WHERE id > 9")
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn(None, row)
            d = dict(zip(cols, row))
            self.assertEqual((d["segment_id"], d["visited_link_id"], d["originator_cache_guid"], d["app_id"],
                              d["external_referrer_url"], d["is_known_to_sync"], d["originator_visit_id"],
                              d["originator_from_visit"], d["originator_opener_visit"]),
                             (0, 0, "", "", "", 0, 0, 0, 0))

    def test_arc_duplicate_pair_kept_on_first_run(self):
        self.build()
        n = self.rows(self.out, "SELECT COUNT(*) FROM visits v JOIN urls u ON u.id = v.url "
                                "WHERE u.url = 'https://example.com/dup-key'")[0][0]
        self.assertEqual(n, 2)

    def test_cra_rows_untouched(self):
        self.build()
        q_v = "SELECT * FROM visits WHERE id <= 9 ORDER BY id"
        self.assertEqual(self.rows(self.cra, q_v), self.rows(self.out, q_v))
        q_u = "SELECT * FROM urls WHERE id = 3"
        self.assertEqual(self.rows(self.cra, q_u), self.rows(self.out, q_u))
        for t in ("segments", "content_annotations", "clusters", "meta"):
            q = "SELECT * FROM %s ORDER BY 1" % t
            self.assertEqual(self.rows(self.cra, q), self.rows(self.out, q), t)
        self.assertEqual(self.rows(self.cra, "SELECT seq FROM sqlite_sequence WHERE name = 'clusters'"),
                         self.rows(self.out, "SELECT seq FROM sqlite_sequence WHERE name = 'clusters'"))
        self.assertEqual(self.rows(self.cra, "SELECT type, name, sql FROM sqlite_master ORDER BY name"),
                         self.rows(self.out, "SELECT type, name, sql FROM sqlite_master ORDER BY name"))

    def test_idempotent_second_run_adds_nothing(self):
        self.build()
        out2 = os.path.join(self.tmp, "work", "m2", "History")
        r2 = self.build(cra=self.out, out=out2)
        self.assertTrue(r2["nothing_to_add"])
        self.assertEqual((r2["plan"]["urls_inserted"], r2["plan"]["visits_inserted"],
                          r2["plan"]["overlap_urls_updated"]), (0, 0, 0))
        for t in ("urls", "visits", "visit_source", "sqlite_sequence", "meta"):
            q = "SELECT * FROM %s ORDER BY 1" % t
            self.assertEqual(self.rows(self.out, q), self.rows(out2, q), t)

    def test_later_export_adds_only_new_visits(self):
        self.build()
        arc2 = os.path.join(self.tmp, "arc2", "History")
        os.mkdir(os.path.dirname(arc2), 0o700)
        self.make_arc(arc2, urls=ARC_URLS + [(11, "https://example.com/newer", "N", 1, 0, T(2026, 12, 13), 0)],
                      visits=ARC_VISITS + [(26, 11, T(2026, 12, 13), 0, 0, 0, 0),
                                           (27, 1, T(2026, 12, 13), 0, 0, 1, 1)])
        out2 = os.path.join(self.tmp, "work", "m2", "History")
        p = mh.build(arc2, self.out, out2)["plan"]
        self.assertEqual((p["urls_inserted"], p["visits_inserted"], p["overlap_urls_updated"]), (1, 2, 1))
        self.assertEqual(self.rows(out2, "SELECT visit_count, typed_count, last_visit_time FROM urls WHERE id = 1"),
                         [(3, 2, T(2026, 12, 13))])

    def test_output_file_mode_log_and_privacy(self):
        log = self.build()
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(self.out)).st_mode & 0o777, 0o700)
        self.assertFalse(os.path.exists(self.out + "-journal"))
        self.assertFalse(os.path.exists(self.out + ".partial"))
        self.assertTrue(log["all_checks_ok"])
        self.assertEqual(log["boundary"]["marker"], 4)

    def test_marker_5(self):
        self.build(marker=5)
        self.assertEqual(self.rows(self.out, "SELECT source, COUNT(*) FROM visit_source GROUP BY source"),
                         [(5, 11)])

    def test_prune(self):
        r = self.build(prune="2023-06-01")
        # http://Example.com/ : never typed, 1 visit, last visit 2023-01-01 -> left out with its visit
        self.assertEqual(r["plan"]["skipped_urls"].get("pruned"), 1)
        self.assertEqual(r["plan"]["skipped_visits"].get("url_pruned"), 1)
        self.assertEqual(self.rows(self.out, "SELECT COUNT(*) FROM urls WHERE url = 'http://Example.com/'"),
                         [(0,)])

    def test_plan_writes_nothing(self):
        before = sorted(os.listdir(os.path.join(self.tmp, "work")))
        self.assertEqual(mh.plan(self.arc, self.cra)["plan"]["visits_inserted"], 11)
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "work"))), before)


class CheckTests(Base):
    def test_check_passes_on_output(self):
        self.build()
        rep = mh.check(self.out, self.arc, self.cra)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["failed"], [])
        names = {c["name"] for c in rep["checks"]}
        self.assertIn("integrity_check", names)
        self.assertIn("cra_rows_untouched", names)

    def test_check_detects_changed_cra_row(self):
        self.build()
        bad = os.path.join(self.tmp, "work", "bad", "History")
        os.mkdir(os.path.dirname(bad), 0o700)
        shutil.copyfile(self.out, bad)
        os.chmod(bad, 0o600)
        con = sqlite3.connect(bad, isolation_level=None)
        con.execute("UPDATE visits SET visit_duration = visit_duration + 1 WHERE id = 2")
        con.close()
        rep = mh.check(bad, self.arc, self.cra)
        self.assertFalse(rep["ok"])
        self.assertIn(9, rep["failed"])

    def test_check_detects_null_and_unmarked_import(self):
        self.build()
        bad = os.path.join(self.tmp, "work", "bad", "History")
        os.mkdir(os.path.dirname(bad), 0o700)
        shutil.copyfile(self.out, bad)
        os.chmod(bad, 0o600)
        con = sqlite3.connect(bad, isolation_level=None)
        con.execute("UPDATE visits SET app_id = NULL WHERE id = 12")
        con.execute("DELETE FROM visit_source WHERE id = 13")
        con.close()
        rep = mh.check(bad, self.arc, self.cra)
        self.assertFalse(rep["ok"])
        failed = rep["failed"]
        self.assertIn(16, failed)
        self.assertIn(17, failed)


class UnmergeTests(Base):
    def unmerge(self, src, out):
        return mh.unmerge(src, out, self.log)

    def test_unmerge_restores_cra(self):
        self.log = self.build()
        um = os.path.join(self.tmp, "work", "um", "History")
        r = self.unmerge(self.out, um)
        self.assertTrue(r["input_is_merge_output"])
        self.assertEqual(r["result"]["visits_removed"], 11)
        self.assertEqual(r["result"]["urls_removed"], 4)
        q_v = "SELECT * FROM visits ORDER BY id"
        self.assertEqual(self.rows(self.cra, q_v), self.rows(um, q_v))
        self.assertEqual(self.rows(um, "SELECT COUNT(*) FROM visit_source"), [(0,)])
        cra_u = {r[0]: r for r in self.rows(self.cra, "SELECT id, url, visit_count, typed_count, "
                                                      "last_visit_time FROM urls")}
        um_u = {r[0]: r for r in self.rows(um, "SELECT id, url, visit_count, typed_count, last_visit_time FROM urls")}
        self.assertEqual(cra_u, um_u)      # counters and times back; titles/hidden are not reverted
        for t in ("segments", "content_annotations", "clusters", "meta"):
            q = "SELECT * FROM %s ORDER BY 1" % t
            self.assertEqual(self.rows(self.cra, q), self.rows(um, q), t)

    def test_unmerge_keeps_visits_made_after_the_merge(self):
        self.log = self.build()
        used = os.path.join(self.tmp, "work", "used", "History")
        os.mkdir(os.path.dirname(used), 0o700)
        shutil.copyfile(self.out, used)
        os.chmod(used, 0o600)
        con = sqlite3.connect(used, isolation_level=None)
        # Chromium-style browsed visits after the swap: no visit_source row.
        imported = con.execute("SELECT id FROM urls WHERE url = 'https://example.com/a'").fetchone()[0]
        con.execute("INSERT INTO visits(url, visit_time, from_visit, external_referrer_url, transition, "
                    "segment_id, visit_duration, incremented_omnibox_typed_score, opener_visit, "
                    "originator_cache_guid, originator_visit_id, originator_from_visit, originator_opener_visit, "
                    "is_known_to_sync, consider_for_ntp_most_visited, visited_link_id, app_id) "
                    "VALUES (?, ?, 10, '', 1, 0, 0, 1, 0, '', 0, 0, 0, 0, 0, 0, '')", (imported, T(2026, 12, 15)))
        con.execute("UPDATE urls SET visit_count = visit_count + 1, last_visit_time = ? WHERE id = ?",
                    (T(2026, 12, 15), imported))
        con.close()
        um = os.path.join(self.tmp, "work", "um", "History")
        r = self.unmerge(used, um)
        self.assertFalse(r["input_is_merge_output"])
        self.assertEqual(r["result"]["urls_removed"], 3)
        self.assertEqual(r["result"]["imported_urls_kept_with_later_visits"], 1)
        self.assertEqual(r["result"]["from_visit_reset_to_0"], 1)
        self.assertEqual(self.rows(um, "SELECT visit_count, typed_count, last_visit_time FROM urls WHERE id = ?",
                                   (imported,)), [(1, 1, T(2026, 12, 15))])
        self.assertEqual(self.rows(um, "SELECT COUNT(*) FROM visits"), [(6,)])


class SafetyTests(Base):
    def assertRefused(self, words, **kw):
        with self.assertRaises(mh.MergeError) as cm:
            mh.build(self.arc, kw.pop("cra", self.cra), kw.pop("out", self.out), **kw)
        self.assertIn(words, str(cm.exception))
        return cm.exception

    def test_refuses_existing_out(self):
        os.makedirs(os.path.dirname(self.out), 0o700)
        open(self.out, "w").close()
        self.assertRefused("already exists")

    def test_refuses_shared_output_folder(self):
        d = os.path.join(self.tmp, "open")
        os.mkdir(d)
        os.chmod(d, 0o755)
        self.assertRefused("0700", out=os.path.join(d, "History"))

    def test_refuses_wrong_version(self):
        con = sqlite3.connect(self.cra, isolation_level=None)
        con.execute("UPDATE meta SET value = '69' WHERE key = 'version'")
        con.close()
        self.assertRefused("meta.version")
        self.assertFalse(os.path.exists(self.out))
        # The version pin gives way when the caller's gate was overridden; the structure is still checked.
        self.assertTrue(mh.build(self.arc, self.cra, self.out, check_versions=False)["all_checks_ok"])

    def test_refuses_schema_drift(self):
        drift = os.path.join(self.tmp, "drift", "History")
        os.mkdir(os.path.dirname(drift), 0o700)
        schema = ddl("cra_history_schema.sql").replace(
            "visited_link_id INTEGER DEFAULT 0 NOT NULL,app_id TEXT)",
            "visited_link_id INTEGER DEFAULT 0 NOT NULL,app_id TEXT,new_col INTEGER NOT NULL)")
        self.assertIn("new_col", schema)
        make_db(drift, schema, 16).close()
        self.assertRefused("schema drift", cra=drift)
        self.assertRefused("schema drift", cra=drift, check_versions=False)

    def test_refuses_trigger(self):
        con = sqlite3.connect(self.cra, isolation_level=None)
        con.execute("CREATE TRIGGER t AFTER INSERT ON visits BEGIN SELECT 1; END")
        con.close()
        self.assertRefused("triggers")

    def _hot_copy(self, src, dst):
        os.mkdir(os.path.dirname(dst), 0o700)
        con = sqlite3.connect(src, isolation_level=None)
        con.execute("PRAGMA cache_size=10")
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT INTO urls(url, title, visit_count, typed_count, last_visit_time, hidden) "
                        "VALUES (?, ?, 0, 0, ?, 0)",
                        [("https://example.com/tx%d" % i, "x" * 400, T(2024)) for i in range(3000)])
        shutil.copyfile(src, dst)
        shutil.copyfile(src + "-journal", dst + "-journal")
        con.execute("ROLLBACK")
        con.close()
        if mh.journal_state(dst) != "hot":
            self.skipTest("this SQLite does not spill a transaction to disk here, so no hot journal can be made")

    def test_hot_journal_cra_refused(self):
        hot = os.path.join(self.tmp, "hotcra", "History")
        self._hot_copy(self.cra, hot)
        self.assertRefused("hot journal", cra=hot)
        self.assertFalse(os.path.exists(self.out))

    def test_hot_journal_arc_rolled_back_in_private_copy(self):
        hot = os.path.join(self.tmp, "hotarc", "History")
        self._hot_copy(self.arc, hot)
        hot_before = (os.path.getsize(hot), os.path.getsize(hot + "-journal"))
        log = mh.build(hot, self.cra, self.out)
        self.assertEqual(log["plan"]["urls_inserted"], 4)     # the rolled-back state
        self.assertEqual((os.path.getsize(hot), os.path.getsize(hot + "-journal")), hot_before)
        self.assertEqual([d for d in os.listdir(os.path.dirname(self.out)) if "rollback" in d], [])
        self.assertTrue(log["files"]["arc"]["rolled_back_copy"])

    def test_inputs_not_modified(self):
        before = {p: mh.sha256_file(p) for p in (self.arc, self.cra)}
        self.build()
        self.assertEqual(before, {p: mh.sha256_file(p) for p in (self.arc, self.cra)})


class SelfTest(unittest.TestCase):
    def test_selftest_builtin(self):
        self.assertTrue(mh.selftest()["ok"])

    def test_selftest_with_fixture_schemas(self):
        tmp = tempfile.mkdtemp(prefix="arc2cra-merge-test-")
        try:
            cra, arc = os.path.join(tmp, "c"), os.path.join(tmp, "a")
            make_db(cra, ddl("cra_history_schema.sql"), 16).close()
            make_db(arc, ddl("arc_history_schema.sql"), 69).close()
            rep = mh.selftest(cra_schema_from=cra, arc_schema_from=arc)
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(rep["schema_from"], {"cra": "input", "arc": "input"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------------------------- the step

class HistoryStep(h.TempCase):
    """`arc2cra history` on a mini Cra folder (3 pages) and an Arc copy (7 pages, 12 visits)."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        h.make_arc_copy(self.ctx)
        self.original = h.sha(self.cra.history_db)

    def go(self, *extra):
        code, out, err = self.cli("history", *extra)
        self.assertEqual(code, 0, err)
        code, out, err = self.cli("history", "--go", *extra)
        self.assertEqual(code, 0, err)
        (run, rec), = self.runs_of("history", "applied")[-1:]
        return run, rec, out

    def test_dry_run_changes_nothing(self):
        before = h.snapshot(self.cra_dir)
        code, d, err = self.cli_json("history")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.snapshot(self.cra_dir), before)
        c = d["counts"]
        self.assertEqual((c["urls_added"], c["visits_added"], c["urls_in_both"]), (4, 9, 3))
        self.assertEqual((c["cra_urls_after"], c["cra_visits_after"]), (7, 12))
        self.assertEqual(c["checks_passed"], c["checks"])
        self.assertEqual(c["second_check_passed"], c["checks"])
        self.assertFalse(c["nothing_to_add"])
        (run, rec), = self.runs_of("history", "dry-run")
        self.assertTrue(os.path.isfile(os.path.join(run, "history-merge.json")))
        self.assertTrue(os.path.isfile(os.path.join(run, "build", "merge", "History")))
        self.assertClean(h.tree_text(self.ctx.default_runs_root))
        self.assertIn("--marker 4", d["go_command"])

    def test_go_swaps_and_undo_puts_back(self):
        h.write(os.path.join(self.cra.profile, "History Provider Cache"), b"MARKER cache")
        visited = h.sha(os.path.join(self.cra.profile, "Visited Links"))
        run, rec, out = self.go()
        self.assertIn("Done.", out)
        db = self.cra.history_db
        self.assertEqual(h.rows(db, "SELECT COUNT(*) FROM urls"), [(7,)])
        self.assertEqual(h.rows(db, "SELECT COUNT(*) FROM visits"), [(12,)])
        self.assertEqual(h.rows(db, "SELECT source, COUNT(*) FROM visit_source GROUP BY source"), [(4, 9)])
        self.assertEqual(h.rows(db, "PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(os.stat(db).st_mode & 0o777, 0o600)
        for name in ("Visited Links", "History Provider Cache", "History-journal"):
            self.assertFalse(os.path.exists(os.path.join(self.cra.profile, name)), name)
        self.assertTrue(os.path.isfile(os.path.join(run, "stale", "History-journal")))
        self.assertTrue(os.path.isfile(os.path.join(run, "visit-floor.json")))
        self.assertEqual([a["kind"] for a in rec["actions"]], ["moved_aside", "installed", "removed", "removed"])
        self.assertClean(h.tree_text(self.ctx.default_runs_root))
        code, d, err = self.cli_json("recheck")
        self.assertEqual(code, 0, err)
        self.assertTrue(d["history"]["floor_holds"])

        code, out, err = self.cli("undo", "--run", run)
        self.assertEqual(code, 0, err)
        self.assertIn("DRY RUN", out)
        code, out, err = self.cli("undo", "--last", "history", "--go")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.sha(db), self.original)
        self.assertEqual(h.sha(os.path.join(self.cra.profile, "Visited Links")), visited)
        self.assertTrue(os.path.isfile(os.path.join(self.cra.profile, "History Provider Cache")))
        self.assertEqual(S.read_json(os.path.join(run, "RUN.json"))["status"], "undone")

    def test_second_run_adds_nothing(self):
        self.go()
        merged = h.sha(self.cra.history_db)
        code, d, err = self.cli_json("history")
        self.assertEqual(code, 0, err)
        self.assertTrue(d["counts"]["nothing_to_add"])
        self.assertEqual((d["counts"]["urls_added"], d["counts"]["visits_added"]), (0, 0))
        code, out, err = self.cli("history", "--go")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.sha(self.cra.history_db), merged)

    def test_prune_and_marker_options(self):
        code, d, err = self.cli_json("history", "--marker", "5", "--prune", "2029-12-01")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["marker"], 5)
        self.assertIn("--prune 2029-12-01", d["go_command"])
        self.assertEqual(self.cli("history", "--prune", "1 Jan")[0], 2)
        self.assertEqual(self.cli("history", "--marker", "6")[0], 2)
        # --go with other options than the dry run refuses
        self.assertEqual(self.cli("history", "--go")[0], 2)

    def test_undo_keeping_later_visits(self):
        run, rec, out = self.go()
        db = self.cra.history_db
        con = sqlite3.connect(db, isolation_level=None)
        uid = con.execute("SELECT id FROM urls WHERE url = ?", (h.ARC_EXTRA_URLS[0],)).fetchone()[0]
        later = h.chrome_us(h.NOW)
        con.execute("INSERT INTO visits (url, visit_time, from_visit, transition, segment_id, visit_duration, "
                    "incremented_omnibox_typed_score, opener_visit, originator_cache_guid, originator_visit_id, "
                    "originator_from_visit, originator_opener_visit, is_known_to_sync, consider_for_ntp_most_visited, "
                    "visited_link_id, app_id, external_referrer_url) "
                    "VALUES (?, ?, 0, 1, 0, 0, 0, 0, '', 0, 0, 0, 0, 0, 0, '', '')", (uid, later))
        con.execute("UPDATE urls SET visit_count = visit_count + 1, last_visit_time = ? WHERE id = ?", (later, uid))
        con.close()
        code, d, err = self.cli_json("undo", "--run", run, "--keep-later-visits")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["visits_to_remove"], 9)
        self.assertEqual(d["counts"]["urls_to_remove"], 3)
        self.assertEqual(d["counts"]["imported_urls_kept_with_later_visits"], 1)
        self.assertIn("--keep-later-visits", d["go_command"])
        self.assertEqual(h.rows(db, "SELECT COUNT(*) FROM visits"), [(13,)])
        code, out, err = self.cli("undo", "--run", run, "--keep-later-visits", "--go")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.rows(db, "SELECT COUNT(*) FROM urls"), [(4,)])
        self.assertEqual(h.rows(db, "SELECT COUNT(*) FROM visits"), [(4,)])
        self.assertEqual(h.rows(db, "SELECT visit_count, last_visit_time FROM urls WHERE id = ?", (uid,)), [(1, later)])
        self.assertEqual(h.rows(db, "SELECT COUNT(*) FROM visit_source"), [(0,)])
        self.assertEqual(h.rows(db, "PRAGMA integrity_check"), [("ok",)])
        rec = S.read_json(os.path.join(run, "RUN.json"))
        self.assertEqual(rec["status"], "undone")
        self.assertTrue(os.path.isfile(os.path.join(rec["undo_kept_in"], "History")))
        code, out, err = self.cli("undo", "--run", run, "--keep-later-visits", "--go")
        self.assertEqual(code, 0, err)
        self.assertIn("undone already", out)
        self.assertEqual(self.cli("undo", "--last", "archive", "--keep-later-visits")[0], 2)

    def test_version_gate_and_structure(self):
        con = sqlite3.connect(self.cra.history_db, isolation_level=None)
        con.execute("UPDATE meta SET value = '71' WHERE key = 'version'")
        con.close()
        code, out, err = self.cli("history")
        self.assertEqual(code, 3)
        self.assertIn("71", err)
        self.assertIn("--allow-untested-versions", err)
        code, d, err = self.cli_json("history", "--allow-untested-versions")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["visits_added"], 9)
        con = sqlite3.connect(self.cra.history_db, isolation_level=None)
        con.execute("ALTER TABLE visits ADD COLUMN new_col INTEGER NOT NULL DEFAULT 0")
        con.close()
        self.assertEqual(self.cli("history", "--allow-untested-versions")[0], 0)   # has a default: fine
        con = sqlite3.connect(self.cra.history_db, isolation_level=None)
        con.execute("CREATE TABLE x (a INTEGER)")
        con.execute("CREATE TRIGGER t AFTER INSERT ON visits BEGIN SELECT 1; END")
        con.close()
        code, out, err = self.cli("history", "--allow-untested-versions")
        self.assertEqual(code, 3)
        self.assertIn("triggers", err)

    def test_refusals(self):
        h.write(self.cra.history_db + "-journal", b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\0" * 20)
        code, out, err = self.cli("history")
        self.assertEqual(code, 2)
        self.assertIn("hot journal", err)
        h.write(self.cra.history_db + "-journal", b"")
        self.ctx.probe.names.add("Cra")
        self.assertEqual(self.cli("history")[0], 4)
        self.ctx.probe.names.clear()
        arc_hist = os.path.join(self.ctx.default_export_root, h.COPY_NAME, "raw", "Arc", "User Data", "Default",
                                "History")
        os.chmod(arc_hist, 0o600)
        os.unlink(arc_hist)
        code, out, err = self.cli("history")
        self.assertEqual(code, 3)
        self.assertIn("missing", err)
