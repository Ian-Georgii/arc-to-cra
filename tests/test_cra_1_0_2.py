"""Cra 1.0.2 and later: Cra's own import brings everything the writing steps add, so they refuse and say so.

What Cra's MIT source at tag v1.0.2 (https://github.com/VictorKildahl/cra) shows, next to v1.0.1:
- After an import, every page the other browser visited goes into the profile's Chromium history, so Cmd-T knows it
  however old (commit d4698ab08, issue #1726: WholeHistoryImport and the engine's ImportHistory).
- With what 1.0.1 already brings (Cmd-T memory, up to 10,000 archived tabs, 10 of Arc's 12 switches), the steps are not
  needed. The import is "Import from Arc or Dia..." in the menu bar's Cra menu (CraCore AppMenu, KeyBindings
  importData).
So on a Cra version that is plain numbers and at least 1.0.2, every writing step refuses with exit 3 and points at
Cra's own import instead of the usual untested-version line; --allow-untested-versions goes on as for any untested
version; doctor and check print the same note. A pre-release or odd version string keeps the usual refusal.
Synthetic data only.
"""

import os
import unittest

from tests import helpers as h
from tests import test_cra_1_0_1 as t101
from tests import test_end_to_end as te
from arc2cra import versions as V
from arc2cra.errors import Unsupported

NEWER = ("1.0.2", "1.0.10", "1.1.0")
ODD = ("1.0.2-beta", "v1.0.2", "1.0.2 (1)", "1.0.2b1")
GENERIC = "which this tool was not tested with"


class Versions(h.TempCase):
    def test_brings_all(self):
        for version in NEWER + ("1.0.2.1", "2", "2.0.0"):
            self.assertTrue(V.cra_import_brings_all(version), version)
        for version in ("1.0.1", "1.0.0", "1.0", "0.1.71", "0.9.99", None, "") + ODD:
            self.assertFalse(V.cra_import_brings_all(version), version)
        self.assertNotIn("1.0.2", V.TESTED_CRA_VERSIONS)

    def test_gate_says_cra_brings_it_all(self):
        for version in NEWER:
            ctx = h.make_ctx(os.path.join(self.root, version), cra_version=version)
            with self.assertRaises(Unsupported) as cm:
                V.check_cra_app(V.Gate(), ctx)
            self.assertEqual(cm.exception.exit_code, 3, version)
            self.assertEqual(cm.exception.message, V.CRA_BRINGS_ALL + " Nothing was changed.")
            self.assertEqual(cm.exception.hint, V.USE_CRA_IMPORT)
            self.assertNotIn(V.OVERRIDE_FLAG, cm.exception.hint)

    def test_gate_keeps_the_usual_refusal_for_odd_versions(self):
        for i, version in enumerate(ODD):
            ctx = h.make_ctx(os.path.join(self.root, "odd-%d" % i), cra_version=version)
            with self.assertRaises(Unsupported) as cm:
                V.check_cra_app(V.Gate(), ctx)
            self.assertEqual(cm.exception.exit_code, 3, version)
            self.assertIn(GENERIC, cm.exception.message)
            self.assertIn(V.OVERRIDE_FLAG, cm.exception.hint)
            self.assertNotIn(V.CRA_BRINGS_ALL, cm.exception.message)

    def test_override_as_before(self):
        ctx = h.make_ctx(os.path.join(self.root, "v102"), cra_version="1.0.2")
        g = V.Gate(allow_untested=True)
        self.assertFalse(V.check_cra_app(g, ctx))
        f, = g.as_list()
        self.assertEqual((f["name"], f["found"], f["ok"], f["overridden"]), ("cra_app_version", "1.0.2", False, True))


class OnCra102(h.TempCase):
    """Cra 1.0.1's folder shape (tests/test_cra_1_0_1.py's end-to-end fixture: every step has work to do), with the
    app's version changed."""

    def setUp(self):
        t101.EndToEndOnCra101.setUp(self)

    def use(self, version):
        h.make_app(os.path.join(self.root, "apps"), "Cra", version)

    def step_argv(self, name, *extra):
        return (name,) + te.STEP_ARGS.get(name, ()) + extra

    def test_every_step_refuses_on_1_0_2_and_later(self):
        before = te.tree(self.cra_dir)
        for version in NEWER:
            self.use(version)
            for name in te.STEPS:
                for extra in ((), ("--go",)):
                    code, out, err = self.cli(*self.step_argv(name, *extra))
                    self.assertEqual(code, 3, (version, name, extra, err))
                    self.assertIn(V.CRA_BRINGS_ALL, err)
                    self.assertIn("Import from Arc or Dia", err)
                    self.assertNotIn(V.OVERRIDE_FLAG, err)
                    self.assertNotIn(GENERIC, err)
                code, d, err = self.cli_json(*self.step_argv(name))
                self.assertEqual((code, d["exit"]), (3, "not covered"))
                self.assertEqual(d["error"]["message"], V.CRA_BRINGS_ALL + " Nothing was changed.")
                self.assertEqual(d["error"]["hint"], V.USE_CRA_IMPORT)
                self.assertEqual(self.runs_of(name), [], (version, name))       # refused before any run folder
        self.assertEqual(te.tree(self.cra_dir), before)

    def test_1_0_1_still_runs(self):
        self.use("1.0.1")
        for name in te.STEPS:
            code, d, err = self.cli_json(*self.step_argv(name))
            self.assertEqual(code, 0, (name, err))
            self.assertIn("--go", d["go_command"])

    def test_pre_release_keeps_the_usual_refusal(self):
        for version in ODD:
            self.use(version)
            code, out, err = self.cli("history")
            self.assertEqual(code, 3, (version, err))
            self.assertIn(GENERIC, err)
            self.assertIn(V.OVERRIDE_FLAG, err)
            self.assertNotIn(V.CRA_BRINGS_ALL, err)

    def test_override_goes_on_as_before(self):
        for version in ("1.0.2", "1.1.0"):
            self.use(version)
            self.ctx.clock.tick()
            code, d, err = self.cli_json("history", V.OVERRIDE_FLAG)
            self.assertEqual(code, 0, (version, err))
            cra = [f for f in d["versions"] if f["name"] == "cra_app_version"][0]
            self.assertEqual((cra["found"], cra["ok"], cra["overridden"]), (version, False, True))
            self.assertIn(V.OVERRIDE_FLAG, d["go_command"])

    def test_doctor_prints_the_note(self):
        for version in NEWER:
            self.use(version)
            code, out, err = self.cli("doctor")
            self.assertEqual(code, 3, (version, out + err))
            self.assertIn("Cra %s: %s %s" % (version, V.CRA_BRINGS_ALL, V.USE_CRA_IMPORT), out)
            self.assertNotIn("NOT a tested version", out)
            code, d, err = self.cli_json("doctor")
            self.assertEqual(code, 3)
            self.assertEqual((d["cra"]["tested"], d["cra"]["import_brings_everything"]), (False, True))
        self.use("1.0.2-beta")
        code, out, err = self.cli("doctor")
        self.assertEqual(code, 3)
        self.assertIn("NOT a tested version", out)
        self.assertNotIn(V.CRA_BRINGS_ALL, out)
        self.use("1.0.1")
        code, d, err = self.cli_json("doctor")
        self.assertEqual(code, 0, err)
        self.assertFalse(d["cra"]["import_brings_everything"])
        self.assertNotIn(V.CRA_BRINGS_ALL, " ".join(d["lines"]))

    def test_check_prints_the_note_and_suggests_no_step(self):
        before = te.tree(self.cra_dir)
        for version in NEWER:
            self.use(version)
            code, out, err = self.cli("check")
            self.assertEqual(code, 0, (version, err))
            self.assertIn(V.CRA_BRINGS_ALL + " " + V.USE_CRA_IMPORT, out)
            self.assertNotIn("Suggested order", out)
            code, d, err = self.cli_json("check")
            self.assertEqual(code, 0, err)
            self.assertTrue(d["cra_import"]["brings_everything"])
            self.assertEqual((d["suggested_order"], d["suggested_commands"]), ([], []))
        self.use("1.0.1")
        code, d, err = self.cli_json("check")
        self.assertEqual(code, 0, err)
        self.assertFalse(d["cra_import"]["brings_everything"])
        self.assertNotIn(V.CRA_BRINGS_ALL, " ".join(d["lines"]))
        self.assertEqual(d["suggested_order"], ["history", "archive", "cmdt", "icons", "habits"])
        self.assertEqual(te.tree(self.cra_dir), before)


if __name__ == "__main__":
    unittest.main()
