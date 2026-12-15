"""A writing step end to end: dry run, --go, refusals, failure after the swap, and undo.

A test-only step ("demo") uses every Transaction call a real step uses: back_up (present and absent
files), settle, add_input, build_path, gate, install, create (one named file and a listed one),
move_aside and remove_derived.
"""

import collections
import hashlib
import json
import os
import unittest

from tests import helpers as h
from arc2cra import safety as S
from arc2cra.context import CraData
from arc2cra.errors import Refused
from arc2cra.steps import Step


class DemoStep(Step):
    name = "demo"
    title = "Demo step for the tests"
    order = 999

    def add_arguments(self, parser):
        parser.add_argument("--extra", type=int, default=1)
        parser.add_argument("--structural-fail", action="store_true")
        parser.add_argument("--boom-after-swap", action="store_true")

    def options(self, args):
        return collections.OrderedDict([("extra", args.extra), ("structural_fail", args.structural_fail),
                                        ("boom_after_swap", args.boom_after_swap)])

    def plan(self, tx):
        tx.gate.structural("demo shape", not tx.options["structural_fail"], "the demo says no")
        tx.settle(tx.cra.history_db, "History")
        archive = tx.back_up(tx.cra.archive_json)
        tx.back_up(tx.cra.keybindings_json, required=False)
        tx.back_up(tx.cra.history_db)
        tx.back_up(os.path.join(tx.cra.profile, "Visited Links"), required=False)
        tx.add_input("arc archive", tx.arc.archive_items)
        with open(archive) as f:
            data = json.load(f)
        for i in range(tx.options["extra"]):
            data.append({"MARKER": "https://added.example/%d" % i})
        h.write(tx.build_path("archive.json"), json.dumps(data))
        h.write(tx.build_path("keybindings.json"), "{}")
        h.write(tx.build_path("icons", "one.example.png"), b"PNG MARKER")
        tx.counts.update({"added": tx.options["extra"], "icons": 1})

    def apply(self, tx):
        tx.install(os.path.join(tx.build_dir, "archive.json"), tx.cra.archive_json)
        tx.create(os.path.join(tx.build_dir, "keybindings.json"), tx.cra.keybindings_json)
        journal = tx.cra.history_db + "-journal"
        if os.path.lexists(journal):
            tx.move_aside(journal)
        tx.remove_derived(os.path.join(tx.cra.profile, "Visited Links"))
        tx.make_dir(tx.cra.favicons_dir)
        tx.create(os.path.join(tx.build_dir, "icons", "one.example.png"),
                  os.path.join(tx.cra.favicons_dir, "one.example.png"), listed=True)
        if tx.options["boom_after_swap"]:
            raise RuntimeError("MARKER boom")


class PrefsStep(Step):
    """Changes one key of Cra's preferences domain through `defaults import`."""
    name = "prefsdemo"
    title = "Preferences demo for the tests"
    needs_arc_copy = False

    def plan(self, tx):
        import plistlib
        path = tx.back_up_defaults("dk.kildahl.cra")
        with open(path, "rb") as f:
            prefs = plistlib.load(f)
        prefs["updateChannel"] = "stable"
        out = tx.build_path("prefs.plist")
        with open(out, "wb") as f:
            plistlib.dump(prefs, f)
        tx.counts["changed"] = 1

    def apply(self, tx):
        tx.import_defaults("dk.kildahl.cra", os.path.join(tx.build_dir, "prefs.plist"))


def snapshot(folder):
    out = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        for f in filenames:
            p = os.path.join(dirpath, f)
            if os.path.islink(p):
                out[os.path.relpath(p, folder)] = "link:" + os.readlink(p)
            else:
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, folder)] = hashlib.sha256(fh.read()).hexdigest()
    return out


class Base(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        h.make_arc_copy(self.ctx)
        self._reg = h.registered_step(DemoStep)
        self._reg.__enter__()
        self.runs = self.ctx.default_runs_root

    def tearDown(self):
        self._reg.__exit__(None, None, None)
        h.TempCase.tearDown(self)

    def demo(self, *extra):
        code, out, err = h.run_cli(self.ctx, ["demo"] + list(extra))
        self.assertClean(out, err)
        return code, out, err

    def runs_of(self, status=None):
        return [(p, r) for p, r in S.iter_runs(self.runs, "demo") if status is None or r["status"] == status]


class DryRunAndGo(Base):
    def test_dry_run_changes_nothing(self):
        before = snapshot(self.cra_dir)
        code, out, err = self.demo()
        self.assertEqual(code, 0, err)
        self.assertEqual(snapshot(self.cra_dir), before)
        self.assertIn("DRY RUN", out)
        self.assertIn("demo --cra-dir", out)
        self.assertIn("--go", out)
        (path, rec), = self.runs_of("dry-run")
        self.assertEqual(rec["counts"], {"added": 1, "icons": 1})
        self.assertEqual(S.verify_sums(os.path.join(path, "backup"))["bad"], [])
        self.assertIsNone(rec["backup"]["keybindings.json"]["sha256"])
        self.assertClean(h.tree_text(self.runs))

    def test_go_needs_a_matching_dry_run(self):
        before = snapshot(self.cra_dir)
        code, out, err = self.demo("--go")
        self.assertEqual(code, 2)
        self.assertIn("no dry run", err)
        self.assertEqual(snapshot(self.cra_dir), before)
        self.assertEqual(self.demo()[0], 0)
        code, out, err = self.demo("--go", "--extra", "2")       # other options than the dry run
        self.assertEqual(code, 2)
        self.assertIn("changed since your last dry run", err)
        with open(self.cra.archive_json, "a") as f:                # Cra's file changed since the dry run
            f.write(" ")
        before = snapshot(self.cra_dir)
        code, out, err = self.demo("--go")
        self.assertEqual(code, 2)
        self.assertEqual(snapshot(self.cra_dir), before)

    def test_go_applies_and_undo_puts_back(self):
        before = snapshot(self.cra_dir)
        self.assertEqual(self.demo()[0], 0)
        code, out, err = self.demo("--go")
        self.assertEqual(code, 0, err)
        self.assertIn("Done.", out)
        self.assertIn("undo --run", out)
        (run, rec), = self.runs_of("applied")
        with open(self.cra.archive_json) as f:
            self.assertEqual(len(json.load(f)), 2)
        self.assertTrue(os.path.isfile(self.cra.keybindings_json))
        self.assertFalse(os.path.exists(os.path.join(self.cra.profile, "Visited Links")))
        self.assertFalse(os.path.exists(self.cra.history_db + "-journal"))
        self.assertTrue(os.path.isfile(os.path.join(run, "stale", "History-journal")))
        self.assertTrue(os.path.isfile(os.path.join(self.cra.favicons_dir, "one.example.png")))
        self.assertEqual([a["kind"] for a in rec["actions"]],
                         ["installed", "created", "moved_aside", "removed", "made_dir"])
        self.assertEqual(rec["created_files"], 1)
        self.assertEqual(rec["confirmed_by_dry_run"], self.runs_of("dry-run")[0][0])
        with open(os.path.join(run, "UNDO.txt")) as f:
            undo_line = f.read().splitlines()[-1]
        self.assertIn("undo --run", undo_line)
        self.assertIn("--cra-dir", undo_line)
        self.assertTrue(undo_line.endswith("--go"))
        self.assertClean(h.tree_text(self.runs))

        # undo: a dry run first, then --go
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", run])
        self.assertEqual(code, 0, err)
        self.assertIn("DRY RUN", out)
        self.assertIn("Would put back 2 file(s)", out)
        self.assertIn("put back 1 empty journal file(s)", out)
        code, out, err = h.run_cli(self.ctx, ["undo", "--last", "demo", "--go"])
        self.assertEqual(code, 0, err)
        self.assertClean(out, err)
        self.assertIn("Will put back 2 file(s)", out)                          # the plan, then what was done
        self.assertIn("Will also put back 1 empty journal file(s)", out)
        self.assertIn("Undone: 2 file(s) put back", out)
        self.assertNotIn("Would", out)
        self.assertEqual(snapshot(self.cra_dir), before)                       # byte for byte, journal included
        self.assertFalse(os.path.exists(os.path.join(run, "stale", "History-journal")))
        rec = S.read_json(os.path.join(run, "RUN.json"))
        self.assertEqual(rec["status"], "undone")
        self.assertTrue(os.path.isfile(os.path.join(rec["undo_kept_in"], "archive.json")))
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", run, "--go"])
        self.assertEqual(code, 0)
        self.assertIn("Nothing to undo", out)

    def test_undo_keeps_a_made_file_that_changed(self):
        self.assertEqual(self.demo()[0], 0)
        self.assertEqual(self.demo("--go")[0], 0)
        h.write(os.path.join(self.cra.favicons_dir, "one.example.png"), b"Cra saved its own icon here")
        code, d, err = h.run_json(self.ctx, ["undo", "--last", "demo", "--go"])
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["made_files_changed_since_and_kept"], 1)
        self.assertTrue(os.path.isfile(os.path.join(self.cra.favicons_dir, "one.example.png")))

    def test_undo_refusals(self):
        self.assertEqual(self.demo()[0], 0)
        (dry, _), = self.runs_of("dry-run")
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", dry, "--go"])
        self.assertEqual(code, 0)
        self.assertIn("changed nothing", out)
        self.assertEqual(self.demo("--go")[0], 0)
        (run, _), = self.runs_of("applied")
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", run, "--cra-dir", os.path.join(self.root, "other")])
        self.assertEqual(code, 2)
        self.ctx.probe.names.add("Cra")
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", run, "--go"])
        self.assertEqual(code, 4)
        self.ctx.probe.names.clear()
        backup = os.path.join(run, "backup", "archive.json")
        os.chmod(backup, 0o600)
        h.write(backup, b"tampered")
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", run, "--go"])
        self.assertEqual(code, 1)
        self.assertIn("SHA256SUMS", err)
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", self.root])
        self.assertEqual(code, 2)


class Refusals(Base):
    def test_browser_running(self):
        self.ctx.probe.names.add("Cra")
        code, out, err = self.demo()
        self.assertEqual(code, 4)
        self.assertEqual(self.runs_of(), [])                       # refused before any run folder
        self.ctx.probe.names.clear()
        self.assertEqual(self.demo()[0], 0)
        self.ctx.probe.patterns.add("/Arc\\.app/")
        before = snapshot(self.cra_dir)
        self.assertEqual(self.demo("--go")[0], 4)
        self.assertEqual(snapshot(self.cra_dir), before)

    def test_untested_version_and_override(self):
        h.make_app(self.ctx.apps_dirs[0], "Cra", "0.1.99")
        code, out, err = self.demo()
        self.assertEqual(code, 3)
        self.assertIn("0.1.99", err)
        self.assertIn("--allow-untested-versions", err)
        self.assertEqual(self.runs_of(), [])
        code, d, err = h.run_json(self.ctx, ["demo", "--allow-untested-versions"])
        self.assertEqual(code, 0, err)
        cra = [f for f in d["versions"] if f["name"] == "cra_app_version"][0]
        self.assertTrue(cra["overridden"])
        self.assertIn("--allow-untested-versions", d["go_command"])

    def test_structural_gate_has_no_override(self):
        code, out, err = self.demo("--structural-fail", "--allow-untested-versions")
        self.assertEqual(code, 3)
        self.assertIn("structural", err)
        (path, rec), = self.runs_of()
        self.assertEqual(rec["status"], "refused")

    def test_hot_journal_refused(self):
        h.write(self.cra.history_db + "-journal", b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\0" * 20)
        code, out, err = self.demo()
        self.assertEqual(code, 2)
        self.assertIn("hot journal", err)

    def test_leftovers_refused_for_every_step(self):
        for leftover in ("sidebar.json.corrupt", os.path.join("Chromium", "Default", "History.arc2cra-new")):
            path = h.write(os.path.join(self.cra_dir, leftover), b"x")
            code, out, err = self.demo()
            self.assertEqual(code, 2)
            self.assertIn("leftover", err)
            os.unlink(path)
        self.assertEqual(self.runs_of(), [])

    def test_no_cra_folder(self):
        code, out, err = self.demo("--cra-dir", os.path.join(self.root, "nothing"))
        self.assertEqual(code, 3)

    def test_failure_after_swap_prints_undo(self):
        self.assertEqual(self.demo("--boom-after-swap")[0], 0)
        code, out, err = self.demo("--boom-after-swap", "--go")
        self.assertEqual(code, 1)
        self.assertIn("after the swap point", err)
        self.assertIn("RuntimeError", err)
        self.assertIn("undo --run", err)
        (run, rec), = self.runs_of("failed-after-swap")
        code, out, err = h.run_cli(self.ctx, ["undo", "--last", "demo", "--go"])
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(os.path.join(self.cra.favicons_dir, "one.example.png")))
        self.assertFalse(os.path.exists(self.cra.keybindings_json))

    def test_live_change_before_swap_is_caught(self):
        from arc2cra.context import locate_arc_copy
        tx = S.Transaction(self.ctx, "demo", self.cra, locate_arc_copy(self.ctx), go=True)
        tx.begin()
        tx.back_up(self.cra.archive_json)
        tx.finish_plan()
        with self.assertRaises(Refused):
            tx.install(self.cra.settings_json, self.cra.archive_json)      # not before before_swap()
        with open(self.cra.archive_json, "a") as f:
            f.write(" ")
        with self.assertRaises(Refused) as cm:
            tx.before_swap()
        self.assertIn("changed since the backup", cm.exception.message)
        self.assertFalse(os.path.exists(os.path.join(tx.run, "UNDO.txt")))

    def test_writes_stay_inside_cra(self):
        from arc2cra.context import locate_arc_copy
        tx = S.Transaction(self.ctx, "demo", self.cra, locate_arc_copy(self.ctx), go=True)
        tx.begin()
        tx.finish_plan()
        tx.before_swap()
        with self.assertRaises(Refused):
            tx.create(self.cra.settings_json, os.path.join(self.root, "outside.json"))
        with self.assertRaises(Refused):
            tx.build_path("..", "escape")


class Preferences(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        import plistlib
        h.make_cra(self.ctx)
        self.plist = os.path.join(self.ctx.prefs_dir, "dk.kildahl.cra.plist")
        with open(self.plist, "wb") as f:
            plistlib.dump({"updateChannel": "new", "other": 1}, f, fmt=plistlib.FMT_BINARY)
        self._reg = h.registered_step(PrefsStep)
        self._reg.__enter__()

    def tearDown(self):
        self._reg.__exit__(None, None, None)
        h.TempCase.tearDown(self)

    def prefs(self):
        import plistlib
        with open(self.plist, "rb") as f:
            return plistlib.load(f)

    def test_import_and_undo(self):
        self.assertEqual(h.run_cli(self.ctx, ["prefsdemo"])[0], 0)
        code, out, err = h.run_cli(self.ctx, ["prefsdemo", "--go"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.prefs(), {"updateChannel": "stable", "other": 1})
        code, out, err = h.run_cli(self.ctx, ["undo", "--last", "prefsdemo", "--go"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.prefs(), {"updateChannel": "new", "other": 1})
        code, out, err = h.run_cli(self.ctx, ["undo", "--last", "prefsdemo", "--go"])
        self.assertEqual(code, 2)                      # nothing applied is left to undo
        self.assertIn("no applied run", err)
        (run, rec), = S.iter_runs(self.ctx.default_runs_root, "prefsdemo")[1:]
        code, out, err = h.run_cli(self.ctx, ["undo", "--run", run, "--go"])
        self.assertEqual(code, 0)
        self.assertIn("Nothing to undo", out)

    def test_prefs_changed_since_dry_run(self):
        import plistlib
        self.assertEqual(h.run_cli(self.ctx, ["prefsdemo"])[0], 0)
        with open(self.plist, "wb") as f:
            plistlib.dump({"updateChannel": "new", "other": 2}, f)
        code, out, err = h.run_cli(self.ctx, ["prefsdemo", "--go"])
        self.assertEqual(code, 2)
        self.assertEqual(self.prefs()["other"], 2)


if __name__ == "__main__":
    unittest.main()
