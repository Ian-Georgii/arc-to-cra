"""Version gates: advisory pins with an override, structural checks without one."""

import os
import sqlite3
import unittest

from tests import helpers as h
from arc2cra import versions as V
from arc2cra.errors import Unsupported
from arc2cra.safety import open_ro


class AppVersions(h.TempCase):
    def test_read_app_version(self):
        self.assertEqual(V.cra_app_version(self.ctx), "0.1.71")
        self.assertIsNone(V.read_app_version(os.path.join(self.root, "missing.app")))
        other = h.make_app(os.path.join(self.root, "elsewhere"), "Cra", "0.2.0")
        self.assertEqual(V.cra_app_version(self.ctx, other), "0.2.0")

    def test_arc_version_from_app_or_copy(self):
        self.assertEqual(V.arc_app_version(self.ctx), ("1.2.3", "app"))
        ctx = h.make_ctx(os.path.join(self.root, "b"), arc_version=None)
        from arc2cra.context import locate_arc_copy
        h.make_arc_copy(ctx)
        copy = locate_arc_copy(ctx)
        self.assertEqual(V.arc_app_version(ctx, copy), ("1.2.3", "copy log"))
        self.assertEqual(V.chromium_version_of_copy(copy), "158.0.1.2")


class Gates(unittest.TestCase):
    def test_advisory_refuses_then_override(self):
        g = V.Gate()
        self.assertTrue(g.advisory("x", "0.1.71", ("0.1.71",)))
        with self.assertRaises(Unsupported) as cm:
            g.advisory("cra_app_version", "0.1.80", ("0.1.71",), "Cra's version")
        self.assertEqual(cm.exception.exit_code, 3)
        self.assertIn("0.1.80", cm.exception.message)
        self.assertIn("--allow-untested-versions", cm.exception.hint)
        g = V.Gate(allow_untested=True)
        self.assertFalse(g.advisory("cra_app_version", "0.1.80", ("0.1.71",)))
        self.assertTrue(g.as_list()[0]["overridden"])

    def test_structural_has_no_override(self):
        g = V.Gate(allow_untested=True)
        with self.assertRaises(Unsupported):
            g.structural("archive.json shape", False, "unexpected key")

    def test_not_found_is_advisory(self):
        with self.assertRaises(Unsupported) as cm:
            V.Gate().advisory("cra_app_version", None, ("0.1.71",), "Cra's version")
        self.assertIn("not found", cm.exception.message)


class Databases(h.TempCase):
    def history(self, version=70, compat=16, extra_col=None):
        self.n = getattr(self, "n", 0) + 1
        p = os.path.join(self.root, "History-%d" % self.n)
        con = h.create_db(p, "cra_history_schema.sql", {"version": version, "last_compatible_version": compat})
        if extra_col:
            con.execute("ALTER TABLE visits ADD COLUMN %s" % extra_col)
            con.commit()
        con.close()
        return open_ro(p)

    def test_history_meta(self):
        g = V.Gate()
        self.assertEqual(V.check_history_meta(g, self.history(), "Cra History"), (70, 16))
        with self.assertRaises(Unsupported):
            V.check_history_meta(V.Gate(), self.history(71, 16), "Cra History")
        with self.assertRaises(Unsupported):
            V.check_history_meta(V.Gate(), self.history(70, 71), "Cra History")
        g = V.Gate(allow_untested=True)
        V.check_history_meta(g, self.history(71, 71), "Cra History")
        self.assertEqual(sum(1 for f in g.as_list() if f.get("overridden")), 2)

    def test_meta_missing_is_structural(self):
        p = os.path.join(self.root, "empty.db")
        con = sqlite3.connect(p)
        con.execute("CREATE TABLE meta (key, value)")
        con.commit()
        con.close()
        with self.assertRaises(Unsupported):
            V.check_history_meta(V.Gate(allow_untested=True), open_ro(p), "History")

    def test_required_columns_and_drift(self):
        cols = ("id", "url", "visit_time")
        V.check_required_columns(V.Gate(), self.history(), "Cra History", "visits", cols)
        with self.assertRaises(Unsupported):
            V.check_required_columns(V.Gate(), self.history(), "Cra History", "visits", cols + ("nope",))
        drifted = self.history(extra_col="newcol INTEGER NOT NULL DEFAULT 0")
        V.check_required_columns(V.Gate(), drifted, "Cra History", "visits",
                                 [c[0] for c in V.table_columns(drifted, "visits") if c[0] != "newcol"])
        # A NOT NULL column with no default is drift (SQLite allows adding it only to an empty table).
        p = os.path.join(self.root, "drift.db")
        con = sqlite3.connect(p)
        con.execute("CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, newcol TEXT NOT NULL)")
        con.commit()
        con.close()
        with self.assertRaises(Unsupported) as cm:
            V.check_required_columns(V.Gate(allow_untested=True), open_ro(p), "Cra History", "visits", cols)
        self.assertIn("newcol", cm.exception.message)

    def test_integrity(self):
        V.check_integrity(V.Gate(), self.history(), "Cra History")
        V.check_favicons_meta(V.Gate(), open_ro(os.path.join(h.make_cra(self.ctx), "Chromium", "Default", "Favicons")),
                              "Cra Favicons")


if __name__ == "__main__":
    unittest.main()
