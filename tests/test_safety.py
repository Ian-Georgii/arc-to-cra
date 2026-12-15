"""The shared safety rules (arc2cra/safety.py), on synthetic files only."""

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import unittest

from tests import helpers as h
from arc2cra import report as report_mod
from arc2cra import safety as S
from arc2cra.context import CraData
from arc2cra.errors import BrowserRunning, CheckFailed, Refused, Unsupported


class Hashing(h.TempCase):
    def test_sums_roundtrip_and_shasum_format(self):
        d = os.path.join(self.root, "b")
        os.mkdir(d)
        names = ["History", "Visited Links", "odd\\name", "line\nbreak"]
        entries = []
        for n in names:
            h.write(os.path.join(d, n), n.encode() * 3)
            entries.append((S.sha256_file(os.path.join(d, n)), n))
        text = S.format_sums(entries)
        self.assertEqual(list(S.parse_sums(text).items()), [(n, s) for s, n in entries])
        h.write(os.path.join(d, S.SUMS_NAME), text)
        self.assertEqual(S.verify_sums(d)["bad"], [])
        with open(os.path.join(d, "History"), "ab") as f:
            f.write(b"x")
        self.assertEqual(S.verify_sums(d)["bad"], ["History"])

    @unittest.skipUnless(shutil.which("shasum"), "shasum not installed")
    def test_shasum_can_check_our_sums(self):
        d = os.path.join(self.root, "b")
        os.mkdir(d)
        h.write(os.path.join(d, "History"), b"abc")
        h.write(os.path.join(d, "Visited Links"), b"def")
        h.write(os.path.join(d, S.SUMS_NAME), S.format_sums(
            [(S.sha256_file(os.path.join(d, n)), n) for n in ("History", "Visited Links")]))
        r = subprocess.run(["shasum", "-a", "256", "-c", S.SUMS_NAME], cwd=d, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0)

    def test_malformed_sums_line(self):
        with self.assertRaises(CheckFailed):
            S.parse_sums("not a sums line\n")


class Paths(h.TempCase):
    def test_is_under_is_case_insensitive(self):
        self.assertTrue(S.is_under("/a/B/c", "/a/b"))
        self.assertTrue(S.is_under("/a/b", "/a/b/"))
        self.assertFalse(S.is_under("/a/bc", "/a/b"))

    def test_runs_root_refuses_protected_folders(self):
        cra = self.ctx.default_cra_dir
        for bad in (os.path.join(cra, "x"), os.path.join(self.ctx.default_arc_dir, "y"),
                    os.path.join(self.ctx.default_export_root, "z"), os.path.join(self.ctx.repo_dir, "runs")):
            with self.assertRaises(Refused):
                S.runs_root_for(self.ctx, bad, cra)
        self.assertEqual(S.runs_root_for(self.ctx, None, cra), self.ctx.default_runs_root)

    def test_runs_root_refuses_a_link_into_cra(self):
        os.makedirs(self.ctx.default_cra_dir)
        link = os.path.join(self.root, "sneaky")
        os.symlink(self.ctx.default_cra_dir, link)
        with self.assertRaises(Refused):
            S.runs_root_for(self.ctx, os.path.join(link, "runs"), self.ctx.default_cra_dir)

    def test_run_folder_is_private_and_unique(self):
        root = os.path.join(self.root, "runs")
        a = S.create_run_folder(self.ctx, root, "demo")
        b = S.create_run_folder(self.ctx, root, "demo")
        self.assertNotEqual(a, b)
        self.assertTrue(b.endswith("-2"))
        for p in (a, os.path.dirname(a), os.path.dirname(os.path.dirname(a)), root):
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o700, p)
        self.assertIn(os.path.join("2030-03-01", "demo", "20300301T120000Z"), a)

    def test_leftovers(self):
        d = os.path.join(self.root, "c")
        os.mkdir(d)
        for n in ("archive.json.corrupt", "History.new", "x.json.arc2cra-new", "fine.json"):
            h.write(os.path.join(d, n), b"")
        found = S.leftovers(d, ("History", "archive.json"))
        self.assertEqual(found, ["History.new", "archive.json.corrupt", "x.json.arc2cra-new"])
        with self.assertRaises(Refused):
            S.refuse_leftovers(d, ("History",))


class Sqlite(h.TempCase):
    def db(self):
        p = os.path.join(self.root, "History")
        con = sqlite3.connect(p)
        con.execute("CREATE TABLE t (x)")
        con.commit()
        con.close()
        return p

    def test_journal_states(self):
        p = self.db()
        self.assertEqual(S.journal_state(p), "absent")
        h.write(p + "-journal", b"")
        self.assertEqual(S.journal_state(p), "empty")
        h.write(p + "-journal", b"\0" * 28)
        self.assertEqual(S.journal_state(p), "cold")
        h.write(p + "-journal", b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\0" * 20)
        self.assertEqual(S.journal_state(p), "hot")
        with self.assertRaises(Refused):
            S.refuse_unsettled_db(p, "History")
        with self.assertRaises(S.HotJournal):
            S.open_ro(p)

    def test_wal(self):
        p = self.db()
        self.assertEqual(S.wal_state(p), "absent")
        h.write(p + "-wal", b"")
        self.assertEqual(S.wal_state(p), "empty")
        S.refuse_unsettled_db(p, "History")
        h.write(p + "-wal", b"x")
        with self.assertRaises(Refused):
            S.refuse_unsettled_db(p, "History")

    def test_open_ro_cannot_write(self):
        con = S.open_ro(self.db())
        with self.assertRaises(sqlite3.Error):
            con.execute("INSERT INTO t VALUES (1)")
        con.close()


class Browsers(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        self.cra = self.ctx.default_cra_dir
        os.makedirs(os.path.join(self.cra, "Chromium"))

    def test_quit_means_quit(self):
        S.refuse_if_running(self.ctx, self.cra)

    def test_each_cra_signal_refuses(self):
        p = self.ctx.probe
        for setup in (lambda: p.names.add("Cra"), lambda: p.patterns.add("/Cra\\.app/Contents/")):
            p.names.clear()
            p.patterns.clear()
            setup()
            with self.assertRaises(BrowserRunning):
                S.refuse_if_running(self.ctx, self.cra)
        p.names.clear()
        p.patterns.clear()
        lock = os.path.join(self.cra, "Chromium", "SingletonLock")
        os.symlink("somehost-99999", lock)          # stale: no such process; still refused for Cra
        with self.assertRaises(BrowserRunning) as cm:
            S.refuse_if_running(self.ctx, self.cra)
        self.assertIn("stale", cm.exception.message)
        self.assertEqual(cm.exception.exit_code, 4)

    def test_arc_signals(self):
        p = self.ctx.probe
        p.names.add("Arc")
        with self.assertRaises(BrowserRunning):
            S.refuse_if_running(self.ctx, self.cra)
        p.names.clear()
        lock = os.path.join(self.ctx.default_arc_dir, "User Data", "SingletonLock")
        os.makedirs(os.path.dirname(lock))
        os.symlink("somehost-4242", lock)
        S.refuse_if_running(self.ctx, self.cra)          # stale Arc lock: Arc may never run again
        self.assertEqual(S.arc_state(self.ctx, self.ctx.default_arc_dir).lock, "stale")
        p.alive.add(4242)
        with self.assertRaises(BrowserRunning):
            S.refuse_if_running(self.ctx, self.cra)

    def test_probe_fails_closed_without_pgrep(self):
        from arc2cra.context import ProcessProbe
        probe = ProcessProbe(pgrep=None)
        probe.pgrep = None
        with self.assertRaises(Refused):
            probe.by_name("Cra")


class Files(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        self.dir = os.path.join(self.root, "live")
        os.mkdir(self.dir)
        self.target = h.write(os.path.join(self.dir, "archive.json"), b"old", 0o644)
        self.src = h.write(os.path.join(self.root, "new.json"), b"new contents")
        self.sha = S.sha256_file(self.src)

    def test_atomic_install_keeps_mode_and_reads_back(self):
        S.atomic_install(self.src, self.target, self.sha)
        with open(self.target, "rb") as f:
            self.assertEqual(f.read(), b"new contents")
        self.assertEqual(stat.S_IMODE(os.stat(self.target).st_mode), 0o644)
        self.assertFalse(os.path.exists(self.target + S.STAGE_SUFFIX))

    def test_wrong_hash_leaves_target(self):
        with self.assertRaises(Refused):
            S.atomic_install(self.src, self.target, "0" * 64)
        with open(self.target, "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertFalse(os.path.exists(self.target + S.STAGE_SUFFIX))

    def test_guard_failure_leaves_target(self):
        def guard():
            raise BrowserRunning("Cra is running")
        with self.assertRaises(BrowserRunning):
            S.atomic_install(self.src, self.target, self.sha, guard=guard)
        with open(self.target, "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(os.listdir(self.dir), ["archive.json"])

    def test_refuses_symlink_and_leftover_stage(self):
        link = os.path.join(self.dir, "link.json")
        os.symlink(self.target, link)
        with self.assertRaises(Refused):
            S.atomic_install(self.src, link, self.sha)
        h.write(self.target + S.STAGE_SUFFIX, b"")
        with self.assertRaises(Refused):
            S.atomic_install(self.src, self.target, self.sha)

    def test_create_new_file_never_overwrites(self):
        new = os.path.join(self.dir, "keybindings.json")
        S.create_new_file(self.src, new, self.sha, mode=0o640)
        self.assertEqual(stat.S_IMODE(os.stat(new).st_mode), 0o640)
        with self.assertRaises(Refused):
            S.create_new_file(self.src, new, self.sha)
        self.assertEqual(sorted(os.listdir(self.dir)), ["archive.json", "keybindings.json"])

    def test_copy_exclusive_refuses_existing(self):
        with self.assertRaises(FileExistsError):
            S.copy_exclusive(self.src, self.target)

    def test_move_aside(self):
        dest = os.path.join(self.root, "stale")
        os.mkdir(dest)
        S.move_aside(self.target, dest)
        self.assertFalse(os.path.exists(self.target))
        self.assertTrue(os.path.isfile(os.path.join(dest, "archive.json")))


class BackupTest(h.TempCase):
    def test_backup_seal_and_changes(self):
        cra = CraData(os.path.join(self.root, "Cra"))
        os.makedirs(cra.profile)
        h.write(cra.history_db, b"history bytes", 0o600)
        h.write(cra.archive_json, b"[]", 0o644)
        folder = os.path.join(self.root, "backup")
        os.mkdir(folder)
        b = S.Backup(folder, cra)
        b.add(cra.history_db)
        b.add(cra.archive_json)
        self.assertIsNone(b.add(cra.keybindings_json, required=False))
        with self.assertRaises(Unsupported):
            b.add(cra.commandbar_json)
        b.seal()
        self.assertEqual(S.verify_sums(folder)["files"], 2)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(folder, "History")).st_mode), 0o400)
        self.assertEqual(b.entries["History"]["mode"], "600")
        self.assertEqual(b.changed_since(), [])
        h.write(cra.archive_json, b"[1]")
        h.write(cra.keybindings_json, b"{}")
        self.assertEqual(sorted(b.changed_since()), ["archive.json", "keybindings.json"])

    def test_backup_refuses_links(self):
        cra = CraData(os.path.join(self.root, "Cra"))
        os.makedirs(cra.dir)
        real = h.write(os.path.join(self.root, "elsewhere.json"), b"[]")
        os.symlink(real, cra.archive_json)
        folder = os.path.join(self.root, "backup")
        os.mkdir(folder)
        with self.assertRaises(Refused):
            S.Backup(folder, cra).add(cra.archive_json)


class Privacy(h.TempCase):
    def test_counts_only(self):
        S.counts_only({"a": 1, "b": {"c": [1, 2, None, True]}, "d": "fixed label"})
        for bad in ({"a": "https://x.example/"}, {"a": object()}, {"https://k.example": 1}):
            with self.assertRaises(Refused):
                S.counts_only(bad)

    def test_report_guard_blocks_urls(self):
        r = report_mod.Report("demo")
        r.say("a line with https://leak.example/MARKER")
        import io
        out, err = io.StringIO(), io.StringIO()
        code = r.render(0, json_mode=False, out=out, err=err)
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("leak", err.getvalue())
        out = io.StringIO()
        r.render(0, json_mode=True, out=out, err=err)
        self.assertNotIn("leak", out.getvalue())
        self.assertFalse(json.loads(out.getvalue())["ok"])

    def test_describe_exception_has_no_path(self):
        try:
            open(os.path.join(self.root, "MARKER-secret.example"), "rb")
        except OSError as e:
            text = S.describe_exception(e)
        self.assertEqual(text, "FileNotFoundError ENOENT")

    def test_shell_line_with_home_expands_exactly(self):
        home = os.path.join(self.root, "home dir")
        argv = ["python3", "-I", os.path.join(home, "a $b `c` \\d \"e\""), "--x", home, "/elsewhere/it's"]
        line = S.shell_line(argv, home)
        self.assertNotIn(self.root, line)
        r = subprocess.run(["/bin/sh", "-c", 'for a in %s; do printf "%%s\\n" "$a"; done' % line],
                           stdout=subprocess.PIPE, env={"HOME": home, "PATH": "/usr/bin:/bin"})
        self.assertEqual(r.stdout.decode().splitlines(), argv)

    def test_undo_txt(self):
        run = os.path.join(self.root, "run with space")
        os.mkdir(run)
        argv = S.undo_argv(self.ctx, run, "/x/Cra dir")
        S.write_undo_txt(run, argv)
        with open(os.path.join(run, S.UNDO_NAME)) as f:
            text = f.read()
        self.assertIn("undo --run '%s' --cra-dir '/x/Cra dir' --go" % run, text)
        self.assertTrue(text.splitlines()[-1].startswith("python3 -I "))


if __name__ == "__main__":
    unittest.main()
