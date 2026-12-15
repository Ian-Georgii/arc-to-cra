"""End to end, on synthetic data only: doctor, check, every writing step with --go on a fake Cra folder,
recheck, then undo of each step. At the end Cra's data folder must be back byte for byte (every file,
its mode and every folder), and Cra's preferences must hold what they held before.

The fake Cra folder is the shared one from tests/helpers.py, plus what each step needs to have work to do:
an archive.json as Cra's own Arc import leaves it (the archive tests' fixture), Favicons databases with
images on both sides (the icons tests' fixture), and settings.json in Cra's own layout (the habits tests'
fixture). Nothing here reads a real browser folder, starts a process or touches the Keychain.
"""

import hashlib
import json
import os
import plistlib
import sqlite3
import stat
import unittest

from tests import helpers as h
from tests import test_archive as ta
from tests import test_habits as th
from tests import test_icons as ti
from arc2cra import safety as S
from arc2cra.arccopy import write_manifest
from arc2cra.context import CraData

STEPS = ("history", "archive", "cmdt", "icons", "habits")
# The answers a user gives the habits step (its dry run asks for them, exit 5).
HABIT_ANSWERS = ("--yes", "peek_links_to_other_sites", "--no", "little_window_hotkey_everywhere",
                 "--blocker", "ublock", "--channel", "stable")
STEP_ARGS = {"habits": HABIT_ANSWERS}


def tree(folder):
    """{relative path: (kind, mode, sha256 or link target)} for every file, folder and link under folder."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        for d in dirnames:
            p = os.path.join(dirpath, d)
            out[os.path.relpath(p, folder)] = ("dir", stat.S_IMODE(os.lstat(p).st_mode), None)
        for f in filenames:
            p = os.path.join(dirpath, f)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[os.path.relpath(p, folder)] = ("link", None, os.readlink(p))
                continue
            with open(p, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            out[os.path.relpath(p, folder)] = ("file", stat.S_IMODE(st.st_mode), digest)
    return out


def plist_content(path):
    with open(path, "rb") as f:
        return plistlib.load(f)


class EndToEnd(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        ctx = self.ctx
        self.cra_dir = h.make_cra(ctx)
        self.cra = CraData(self.cra_dir)
        run = h.make_arc_copy(ctx)
        raw = os.path.join(run, "raw")
        arc = os.path.join(raw, "Arc")

        # archive: two of Arc's older archived tabs have icons in Arc's cache; Cra's archive.json is what its
        # own import left (the newest 1,500, in Cra's byte layout), plus one entry Cra archived itself.
        cache = os.path.join(arc, "ArchiveItemsFaviconCache")
        os.makedirs(cache)
        for i in (1500, 1501):
            h.write(os.path.join(cache, hashlib.md5(("ID-%d" % i).encode()).hexdigest()),
                    ta.png(16, 16, b"MARKER%d" % i))
        with open(self.cra.archive_json, "rb") as f:
            own = json.load(f)
        own[0]["item"]["data"]["tab"]["_0"]["url"] = "https://old.example/1502"
        archive = ta.cra_archive_after_import(arc, self.cra_dir, own=own)
        h.write(self.cra.archive_json + ".bak", archive)

        # icons: Favicons with images on both sides; Cra's History holds the pages the icons belong to.
        arc_fav = os.path.join(arc, "User Data", "Default", "Favicons")
        for p in (self.cra.favicons_db, arc_fav):
            os.unlink(p)
        con = ti.make_favicons(self.cra.favicons_db, ti.ddl("cra_favicons_schema.sql"))
        ti.fill(con, ti.CRA_ICONS, ti.CRA_BITMAPS, ti.CRA_MAPS)
        con.close()
        os.chmod(self.cra.favicons_db, 0o600)
        con = ti.make_favicons(arc_fav, ti.ddl("arc_favicons_schema.sql"))
        ti.fill(con, ti.ARC_ICONS, ti.ARC_BITMAPS, ti.ARC_MAPS)
        con.close()
        h.write(self.cra.favicons_db + "-journal", b"")
        con = sqlite3.connect(self.cra.history_db)
        h.add_history(con, [(u, [h.NOW]) for u in ti.HISTORY])
        con.close()
        h.write(self.cra.history_db + "-journal", b"")              # as Chromium leaves it after a clean quit
        h.write(os.path.join(self.cra.profile, "History Provider Cache"), b"MARKER cache")

        # habits: settings.json in Cra's own layout; Cra's preferences domain without an update channel.
        h.write(self.cra.settings_json, th.cra_json(th.synthetic_settings()), 0o644)
        with open(self.cra.commandbar_json, "rb") as f:
            h.write(self.cra.commandbar_json + ".bak", f.read())
        self.plist = os.path.join(ctx.prefs_dir, "dk.kildahl.cra.plist")
        h.write(self.plist, th.synthetic_plist())

        # The copy changed above: write its manifest again, as `copy` would have.
        os.chmod(os.path.join(raw, "MANIFEST.sha256"), 0o600)
        os.unlink(os.path.join(raw, "MANIFEST.sha256"))
        write_manifest(raw)

    def step(self, name, *extra):
        """A dry run, then --go, as the README and the skill run each step."""
        args = STEP_ARGS.get(name, ())
        self.ctx.clock.tick()
        code, dry, err = self.cli_json(name, *(args + extra))
        self.assertEqual(code, 0, (name, err))
        self.assertIn("--go", dry["go_command"])
        self.ctx.clock.tick()
        code, done, err = self.cli_json(name, *(args + extra + ("--go",)))
        self.assertEqual(code, 0, (name, err))
        # --go applies the plan the dry run showed (it may add counts of its own, such as the visit floor).
        self.assertEqual({k: done["counts"].get(k) for k in dry["counts"]}, dry["counts"], name)
        (run, rec), = self.runs_of(name, "applied")
        with open(os.path.join(run, "UNDO.txt")) as f:
            undo_line = f.read().splitlines()[-1]
        self.assertIn("undo --run", undo_line)
        self.assertTrue(undo_line.endswith("--go"))
        return run, dry["counts"]

    def test_every_step_then_undo_of_each_restores_byte_for_byte(self):
        before = tree(self.cra_dir)
        prefs_before = plist_content(self.plist)

        code, d, err = self.cli_json("doctor")
        self.assertEqual(code, 0, err)
        code, d, err = self.cli_json("check")
        self.assertEqual(code, 0, err)
        self.assertEqual(tree(self.cra_dir), before)                     # read-only commands wrote nothing

        runs, counts = {}, {}
        for name in STEPS:
            runs[name], counts[name] = self.step(name)
            self.assertNotEqual(tree(self.cra_dir), before, name)

        # Each step really changed what it says it changes.
        self.assertEqual(h.rows(self.cra.history_db, "SELECT COUNT(*) FROM visit_source"),
                         [(counts["history"]["visits_added"],)])
        self.assertGreater(counts["history"]["visits_added"], 0)
        with open(self.cra.archive_json, "rb") as f:
            self.assertEqual(len(json.load(f)), counts["archive"]["cra_entries_after"])
        self.assertGreater(counts["archive"]["to_add"], 0)
        with open(self.cra.commandbar_json, "rb") as f:
            self.assertEqual(len(json.load(f)["queriesToSelected"]), counts["cmdt"]["cra_picks_after"])
        self.assertGreater(counts["cmdt"]["added"], 0)
        self.assertGreater(counts["icons"]["page_icons_added"], 0)
        self.assertEqual(h.rows(self.cra.favicons_db, "SELECT COUNT(*) FROM icon_mapping"),
                         [(counts["icons"]["cra_page_icons_after"],)])
        with open(self.cra.settings_json, "rb") as f:
            s = json.load(f)
        self.assertEqual((s["peekLinksToOtherSites"], s["adAwayEnabled"]), (False, False))
        self.assertEqual(plist_content(self.plist).get("updateChannel"), "stable")

        code, d, err = self.cli_json("recheck")
        self.assertEqual(code, 0, err)
        self.assertTrue(d["history"]["floor_holds"])
        code, d, err = self.cli_json("doctor")
        self.assertEqual(code, 0, err)

        # A second pass finds nothing left to do.
        self.ctx.clock.tick()
        code, d, err = self.cli_json("history")
        self.assertEqual(code, 0, err)
        self.assertTrue(d["counts"]["nothing_to_add"])
        code, d, err = self.cli_json("cmdt")
        self.assertEqual((code, d["counts"]["added"]), (0, 0), err)

        # Undo, newest first: a dry run that changes nothing, then --go.
        for name in reversed(STEPS):
            self.ctx.clock.tick()
            snap = tree(self.cra_dir)
            code, d, err = self.cli_json("undo", "--last", name)
            self.assertEqual(code, 0, (name, err))
            self.assertIn("--go", d["go_command"])
            self.assertEqual(tree(self.cra_dir), snap, name)
            code, d, err = self.cli_json("undo", "--last", name, "--go")
            self.assertEqual(code, 0, (name, err))
            self.assertEqual(S.read_json(os.path.join(runs[name], "RUN.json"))["status"], "undone", name)

        after = tree(self.cra_dir)
        self.assertEqual(sorted(after), sorted(before))
        self.assertEqual(after, before)
        # macOS keeps preferences in its own byte layout, so the content is what must match.
        self.assertEqual(plist_content(self.plist), prefs_before)

        code, d, err = self.cli_json("doctor")
        self.assertEqual(code, 0, err)
        self.assertClean(h.tree_text(self.ctx.default_runs_root))

    def test_a_set_aside_journal_with_content_never_goes_back(self):
        """Undo puts back only an empty (or zeroed) journal: one with content could make SQLite replay it."""
        run, counts = self.step("icons")
        self.assertTrue(os.path.isfile(os.path.join(run, "stale", "Favicons-journal")))
        h.write(os.path.join(run, "stale", "Favicons-journal"), b"\x01" * 16)   # as if it had changes in it
        code, d, err = self.cli_json("undo", "--last", "icons")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["set_aside_journals_to_put_back"], 0)
        self.assertEqual(self.cli("undo", "--last", "icons", "--go")[0], 0)
        self.assertFalse(os.path.exists(self.cra.favicons_db + "-journal"))
        self.assertTrue(os.path.isfile(os.path.join(run, "stale", "Favicons-journal")))


if __name__ == "__main__":
    unittest.main()
