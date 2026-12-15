"""doctor, check and recheck on a synthetic Cra folder and Arc copy. Counts only, nothing written."""

import datetime
import os
import shlex
import shutil
import sqlite3
import unittest

from tests import helpers as h
from arc2cra import readers, recheck
from arc2cra import safety as S
from arc2cra.context import CraData


def snapshot(folder):
    from tests.test_transaction import snapshot as snap
    return snap(folder)


class Doctor(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        h.make_arc_copy(self.ctx)

    def test_all_set(self):
        before = snapshot(self.ctx.home)
        code, out, err = h.run_cli(self.ctx, ["doctor"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("All set.", out)
        self.assertIn("auto-archive together", out)
        self.assertClean(out, err)
        self.assertEqual(snapshot(self.ctx.home), before)

    def test_json(self):
        code, d, err = h.run_json(self.ctx, ["doctor", "--verify-copy"])
        self.assertEqual(code, 0)
        self.assertTrue(d["ok"])
        self.assertEqual(d["cra"]["app_version"], "0.1.71")
        self.assertTrue(d["cra"]["tested"])
        self.assertTrue(d["cra_import"]["ran"])
        self.assertEqual(d["arc_copy"]["newest"], h.COPY_NAME)
        self.assertEqual(d["arc_copy"]["manifest"]["mismatched"], 0)
        self.assertEqual(d["arc_copy"]["manifest"]["hashed"], d["arc_copy"]["manifest"]["files_listed"])
        self.assertEqual(d["auto_archive_wave"]["largest_group"], 12)
        self.assertEqual(d["auto_archive_wave"]["due_date"], "2030-03-21")
        self.assertClean(str(d))

    def test_running_browser_is_exit_4(self):
        self.ctx.probe.names.add("Arc")
        code, out, err = h.run_cli(self.ctx, ["doctor"])
        self.assertEqual(code, 4)
        self.assertIn("Arc is RUNNING", out)

    def test_leftovers_and_damaged_copy_are_exit_1(self):
        h.write(os.path.join(self.cra_dir, "archive.json.corrupt"), b"x")
        code, out, err = h.run_cli(self.ctx, ["doctor"])
        self.assertEqual(code, 1)
        self.assertIn("LEFTOVER", out)
        os.unlink(os.path.join(self.cra_dir, "archive.json.corrupt"))
        victim = os.path.join(self.ctx.default_export_root, h.COPY_NAME, "raw", "Arc", "StorableSidebar.json")
        h.write(victim, b"changed")
        self.assertEqual(h.run_cli(self.ctx, ["doctor"])[0], 0)           # quick check: present is enough
        code, d, err = h.run_json(self.ctx, ["doctor", "--verify-copy"])
        self.assertEqual(code, 1)
        self.assertEqual(d["arc_copy"]["manifest"]["mismatched"], 1)

    def test_untested_version_is_exit_3(self):
        h.make_app(self.ctx.apps_dirs[0], "Cra", "0.1.99")
        code, out, err = h.run_cli(self.ctx, ["doctor"])
        self.assertEqual(code, 3)
        self.assertIn("NOT a tested version", out)

    def test_no_import_yet(self):
        os.unlink(os.path.join(self.cra_dir, "imported-browsers.json"))
        h.write_json(os.path.join(self.cra_dir, "history.json"), [])
        code, out, err = h.run_cli(self.ctx, ["doctor"])
        self.assertIn("NO sign of it", out)


class Check(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        h.make_arc_copy(self.ctx)

    def test_counts(self):
        before = snapshot(self.ctx.home)
        code, d, err = h.run_json(self.ctx, ["check"])
        self.assertEqual(code, 0, err)
        self.assertEqual(snapshot(self.ctx.home), before)
        s = d["steps"]
        self.assertEqual((s["history"]["urls_not_in_cra"], s["history"]["visits_not_in_cra"]), (4, 9))
        self.assertEqual((s["history"]["arc_urls"], s["history"]["arc_visits"]), (7, 12))
        self.assertEqual((s["archive"]["older_than_the_1500_cut"], s["archive"]["missing"]), (3, 2))
        self.assertEqual(s["archive"]["arc_entries_cra_keeps"], 1503)
        self.assertEqual((s["cmdt"]["usable_keys"], s["cmdt"]["keys_cra_has"], s["cmdt"]["would_add"]), (4, 1, 3))
        self.assertEqual((s["icons"]["addable_now"], s["icons"]["addable_after_history_step"]), (1, 5))
        self.assertEqual(s["habits"]["differences"], 2)
        x = d["extras"]
        self.assertTrue(x["blockers"]["two_blockers"])
        self.assertEqual(x["password_managers"]["cra_saved_passwords"], 5)
        self.assertTrue(x["password_managers"]["two_password_managers"])
        self.assertEqual(x["site_settings"]["arc"]["permissions"]["geolocation"], {"allow": 1, "block": 1, "other": 0})
        self.assertNotIn("site_engagement", x["site_settings"]["arc"]["permissions"])
        self.assertEqual(x["site_settings"]["arc"]["zoom_levels"], 1)
        self.assertEqual(x["hidden_bookmarks"]["verdict"], "one-day import, likely never used")
        self.assertTrue(x["hidden_bookmarks"]["imported_folder_name"])
        self.assertEqual((x["cookies"]["total"], x["cookies"]["partitioned"], x["cookies"]["expired"]), (10, 2, 3))
        self.assertEqual(d["suggested_order"], ["history", "archive", "cmdt", "icons", "habits"])
        self.assertTrue(d["cra_import"]["ran"])
        self.assertClean(str(d))

    def test_human_output_is_clean(self):
        code, out, err = h.run_cli(self.ctx, ["check"])
        self.assertEqual(code, 0)
        self.assertIn("optional, cosmetic (shows on the History page only)", out)
        self.assertIn("Suggested order", out)
        self.assertClean(out, err)

    def test_search_picks_flag(self):
        code, d, err = h.run_json(self.ctx, ["check", "--include-search"])
        self.assertEqual(d["steps"]["cmdt"]["usable_keys"], 5)

    def argv_of(self, line):
        """A printed command back as argv, "$HOME/..." expanded as the shell would."""
        argv = [a.replace("$HOME", self.ctx.home, 1) if a.startswith("$HOME") else a for a in shlex.split(line)]
        self.assertEqual(argv[:2], ["python3", "-I"])
        return argv[3:]

    def test_suggested_commands_keep_the_folders_check_was_given(self):
        code, d, err = h.run_json(self.ctx, ["check"])
        self.assertEqual(code, 0, err)
        self.assertEqual([self.argv_of(c) for c in d["suggested_commands"]], [[n] for n in d["suggested_order"]])

        # check aimed at a Cra folder and an Arc copy elsewhere: every suggestion aims there too.
        other = os.path.join(self.root, "cra-elsewhere")
        shutil.copytree(self.cra_dir, other, symlinks=True)
        copy = os.path.join(self.ctx.default_export_root, h.COPY_NAME)
        code, d, err = h.run_json(self.ctx, ["check", "--cra-dir", other, "--arc-copy", copy, "--include-search"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(d["suggested_commands"]), len(d["suggested_order"]))
        for name, line in zip(d["suggested_order"], d["suggested_commands"]):
            argv = self.argv_of(line)
            self.assertEqual(argv[0], name)
            self.assertEqual(argv[argv.index("--cra-dir") + 1], other)
            self.assertEqual(argv[argv.index("--arc-copy") + 1], copy)
            self.assertEqual("--include-search" in argv, name == "cmdt")
            self.assertIn(line, "\n".join(d["lines"]))              # the printed lines say the same
        # Run one suggestion as printed: its dry run reads the other folder, not the usual one.
        cmdt = self.argv_of(d["suggested_commands"][d["suggested_order"].index("cmdt")])
        before = snapshot(self.cra_dir)
        code, d2, err = h.run_json(self.ctx, cmdt)
        self.assertEqual(code, 0, err)
        rec = S.read_json(os.path.join(d2["run_folder"], "RUN.json"))
        self.assertEqual(rec["cra_dir"], other)
        self.assertTrue(rec["options"]["include_search"])
        self.assertEqual(snapshot(self.cra_dir), before)

        code, d, err = h.run_json(self.ctx, ["check", "--export-root", self.ctx.default_export_root])
        self.assertEqual(code, 0, err)
        for line in d["suggested_commands"]:
            argv = self.argv_of(line)
            self.assertEqual(argv[argv.index("--export-root") + 1], self.ctx.default_export_root)
            self.assertNotIn("--cra-dir", argv)

    def test_refusals(self):
        self.ctx.probe.names.add("Cra")
        self.assertEqual(h.run_cli(self.ctx, ["check"])[0], 4)
        self.ctx.probe.names.clear()
        self.ctx.probe.names.add("Arc")          # Arc may run: check reads the copy only
        self.assertEqual(h.run_cli(self.ctx, ["check"])[0], 0)
        self.ctx.probe.names.clear()
        code, out, err = h.run_cli(self.ctx, ["check", "--export-root", os.path.join(self.root, "none")])
        self.assertEqual(code, 3)
        self.assertIn("run copy first", err.lower())
        os.makedirs(self.ctx.default_arc_dir, exist_ok=True)
        code, out, err = h.run_cli(self.ctx, ["check", "--arc-copy", self.ctx.default_arc_dir])
        self.assertIn(code, (2, 3))

    def test_missing_inputs_are_reported_not_fatal(self):
        raw = os.path.join(self.ctx.default_export_root, h.COPY_NAME, "raw", "Arc")
        for dirpath, dirnames, filenames in os.walk(raw):
            os.chmod(dirpath, 0o700)
        os.unlink(os.path.join(raw, "StorableCommandBarAdditionalRanking.json"))
        os.unlink(os.path.join(raw, "User Data", "Default", "History"))
        code, d, err = h.run_json(self.ctx, ["check"])
        self.assertEqual(code, 0)
        self.assertFalse(d["steps"]["history"]["available"])
        self.assertFalse(d["steps"]["cmdt"]["available"])
        self.assertNotIn("history", d["suggested_order"])


class Wave(h.TempCase):
    def test_wave_rules(self):
        cra = CraData(h.make_cra(self.ctx, today_tabs=12, wave_age_days=10))
        now = h.NOW.timestamp()
        w = readers.auto_archive_wave(cra, now)
        self.assertEqual((w["largest_group"], w["days_ahead"], w["timer"], w["warn"]), (12, 20, "thirtyDays", True))
        h.write_json(cra.settings_json, {"autoArchiveEnabled": False})
        self.assertEqual(readers.auto_archive_wave(cra, now)["largest_group"], 0)
        h.write_json(cra.settings_json, {"autoArchive": "thirtyDays", "autoArchiveDays": 90})
        w = readers.auto_archive_wave(cra, now)
        self.assertEqual((w["timer"], w["days_ahead"]), ("ninetyDays", 80))
        h.write_json(cra.settings_json, {"autoArchive": "sevenDays"})
        self.assertFalse(readers.auto_archive_wave(cra, now)["warn"])     # already archived: in the past

    def test_small_batches_do_not_warn(self):
        cra = CraData(h.make_cra(self.ctx, today_tabs=3))
        self.assertFalse(readers.auto_archive_wave(cra, h.NOW.timestamp())["warn"])


class Recheck(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        con = sqlite3.connect(self.cra.history_db)
        h.add_history(con, [("https://older.example/%d" % i, [h.NOW - datetime.timedelta(days=200)]) for i in range(5)])
        con.close()

    def test_no_floor_yet_then_record(self):
        code, d, err = h.run_json(self.ctx, ["recheck"])
        self.assertEqual(code, 0, err)
        self.assertEqual(d["history"]["visits_older_than_90_days"], 5)
        self.assertIsNone(d["history"]["floor_holds"])
        code, d, err = h.run_json(self.ctx, ["recheck", "--record"])
        self.assertEqual(code, 0)
        self.assertEqual(d["recorded_floor"], 5)
        self.ctx.clock.tick(86400 * 30)
        code, d, err = h.run_json(self.ctx, ["recheck"])
        self.assertTrue(d["history"]["floor_holds"])
        self.assertClean(str(d))

    def test_floor_fall_is_exit_1(self):
        run = os.path.join(self.root, "runs-x", "2030-03-01", "history", "20300301T120000Z")
        os.makedirs(run)
        h.write_json(os.path.join(run, "RUN.json"), {"tool": "arc2cra", "step": "history", "status": "applied",
                                                     "created_utc": "2030-03-01T12:00:00Z", "cra_app_version": "0.1.70"})
        f = recheck.record_floor(self.ctx, run, self.cra.history_db)
        self.assertEqual(f["visits_before_cutoff"], 5)
        con = sqlite3.connect(self.cra.history_db)
        con.execute("DELETE FROM visits WHERE visit_time < ?", (h.chrome_us(h.NOW - datetime.timedelta(days=100)),))
        con.commit()
        con.close()
        code, out, err = h.run_cli(self.ctx, ["recheck", "--runs-root", os.path.join(self.root, "runs-x")])
        self.assertEqual(code, 1)
        self.assertIn("OLD VISITS FELL", out)
        self.assertIn("0.1.70, then 0.1.71", out)

    def test_corrupt_is_exit_1(self):
        h.write(os.path.join(self.cra_dir, "commandbar.json.corrupt"), b"x")
        code, out, err = h.run_cli(self.ctx, ["recheck"])
        self.assertEqual(code, 1)
        self.assertIn(".corrupt", out)

    def test_cra_running(self):
        self.ctx.probe.names.add("Cra")
        self.assertEqual(h.run_cli(self.ctx, ["recheck"])[0], 4)


if __name__ == "__main__":
    unittest.main()
