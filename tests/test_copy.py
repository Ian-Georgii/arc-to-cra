"""copy: a dated, read-only Arc copy with exclusions, hard links to the previous copy, and a manifest."""

import os
import stat
import unittest

from tests import helpers as h
from arc2cra import arccopy


def all_read_only(top):
    for dirpath, dirnames, filenames in os.walk(top):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            if not os.path.islink(p) and os.lstat(p).st_mode & 0o222:
                return False
    return True


class Copy(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        h.make_arc_live(self.ctx)

    def dest(self, name=None):
        return os.path.join(self.ctx.default_export_root, name or self.ctx.today_local())

    def test_first_copy(self):
        code, d, err = h.run_json(self.ctx, ["copy"])
        self.assertEqual(code, 0, err)
        raw = os.path.join(self.dest(), "raw")
        arc = os.path.join(raw, "Arc")
        self.assertTrue(os.path.isfile(os.path.join(arc, "User Data", "Default", "History")))
        self.assertTrue(os.path.isfile(os.path.join(arc, "StorableArchiveItems.json")))
        self.assertTrue(os.path.isfile(os.path.join(raw, "firestore-Arc", "bcny-arc-server", "main", "000001.log")))
        for gone in (("User Data", "Default", "Cache"), ("User Data", "Safe Browsing"), ("User Data", "SingletonCookie")):
            self.assertFalse(os.path.lexists(os.path.join(arc, *gone)), gone)
        self.assertEqual(d["counts"]["settings"], "exported")
        self.assertTrue(os.path.isfile(os.path.join(raw, "company.thebrowser.Browser.plist")))
        with open(os.path.join(raw, "COPY-LOG.txt")) as f:
            log = f.read()
        self.assertIn("Arc version: 1.2.3", log)
        self.assertIn("none (first copy)", log)
        self.assertNotIn(self.ctx.home, log)
        m = arccopy.verify_manifest(raw, full=True)
        self.assertEqual((m["missing"], m["mismatched"]), (0, 0))
        self.assertEqual(m["files_listed"], d["counts"]["files"])
        self.assertTrue(all_read_only(raw))
        self.assertEqual(stat.S_IMODE(os.stat(self.dest()).st_mode), 0o700)
        self.assertEqual(d["counts"]["hard_linked"], 0)
        self.assertGreater(d["counts"]["excluded"], 2)
        self.assertClean(str(d), err)

    def test_second_copy_links_unchanged_files(self):
        self.assertEqual(h.run_cli(self.ctx, ["copy"])[0], 0)
        first = self.dest()
        changed = os.path.join(self.ctx.default_arc_dir, "StorableSidebar.json")
        h.write(changed, b'{"sidebar": {"containers": []}}')
        os.utime(changed, (2000000000, 2000000000))
        self.ctx.clock.tick(3600)
        code, d, err = h.run_json(self.ctx, ["copy"])
        self.assertEqual(code, 0, err)
        second = d["copy_folder"]
        self.assertNotEqual(first, second)
        self.assertTrue(os.path.basename(second).startswith(self.ctx.today_local() + "-"))
        same = os.path.join("raw", "Arc", "User Data", "Default", "History")
        self.assertEqual(os.stat(os.path.join(first, same)).st_ino, os.stat(os.path.join(second, same)).st_ino)
        side = os.path.join("raw", "Arc", "StorableSidebar.json")
        self.assertNotEqual(os.stat(os.path.join(first, side)).st_ino, os.stat(os.path.join(second, side)).st_ino)
        self.assertGreater(d["counts"]["hard_linked"], 5)
        self.assertGreater(d["counts"]["hashes_reused"], 5)
        m = arccopy.verify_manifest(os.path.join(second, "raw"), full=True)
        self.assertEqual((m["missing"], m["mismatched"]), (0, 0))

    def test_refuses_while_arc_runs(self):
        self.ctx.probe.patterns.add("/Arc\\.app/")
        code, out, err = h.run_cli(self.ctx, ["copy"])
        self.assertEqual(code, 4)
        self.assertFalse(os.path.exists(self.ctx.default_export_root + "/" + self.ctx.today_local()))

    def test_locks(self):
        lock = os.path.join(self.ctx.default_arc_dir, "User Data", "SingletonLock")
        os.symlink("somehost-777", lock)
        code, out, err = h.run_cli(self.ctx, ["copy"])
        self.assertEqual(code, 0, err)
        self.assertIn("stale", out)
        self.assertFalse(os.path.lexists(os.path.join(self.dest(), "raw", "Arc", "User Data", "SingletonLock")))
        self.ctx.probe.alive.add(777)
        self.ctx.clock.tick(5)
        self.assertEqual(h.run_cli(self.ctx, ["copy"])[0], 4)

    def test_refusals(self):
        code, out, err = h.run_cli(self.ctx, ["copy", "--arc-dir", os.path.join(self.root, "no-arc")])
        self.assertEqual(code, 3)
        code, out, err = h.run_cli(self.ctx, ["copy", "--export-root", os.path.join(self.ctx.default_arc_dir, "x")])
        self.assertEqual(code, 2)
        code, out, err = h.run_cli(self.ctx, ["copy", "--export-root", os.path.join(self.ctx.repo_dir, "x")])
        self.assertEqual(code, 2)
        real = arccopy.free_bytes
        arccopy.free_bytes = lambda p: 0
        try:
            code, out, err = h.run_cli(self.ctx, ["copy"])
        finally:
            arccopy.free_bytes = real
        self.assertEqual(code, 2)
        self.assertIn("disk space", err)

    def test_settings_fallback(self):
        self.ctx.defaults.fail_export = True
        code, d, err = h.run_json(self.ctx, ["copy"])
        self.assertEqual(code, 0)
        self.assertEqual(d["counts"]["settings"], "copied")

    def test_readable(self):
        code, out, err = h.run_cli(self.ctx, ["copy", "--readable"])
        self.assertEqual(code, 0, err)
        readable = os.path.join(self.dest(), "readable")
        self.assertTrue(os.path.isfile(os.path.join(readable, "README.md")))
        self.assertTrue(os.path.isfile(os.path.join(readable, "cmdt-arc-ranking.json")))
        with open(os.path.join(readable, "README.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("## Moving to Cra", text)
        self.assertIn("copy --readable", text)
        self.assertClean(out, err)


class Excludes(unittest.TestCase):
    def test_patterns(self):
        e = arccopy.Excludes()
        self.assertTrue(e.excluded("User Data/Default/Cache", True))
        self.assertFalse(e.excluded("User Data/Default/Cache", False))       # a file named Cache stays
        self.assertTrue(e.excluded("User Data/Default/Service Worker/CacheStorage", True))
        self.assertFalse(e.excluded("Other/Service Worker/CacheStorage", True))
        self.assertTrue(e.excluded("deep/down/SingletonLock", False))
        self.assertFalse(e.excluded("User Data/Default/History", False))


if __name__ == "__main__":
    unittest.main()
