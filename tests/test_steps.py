"""What every writing step shares: the registry, the labels, --go applying only the plan the dry run showed,
undo flags only where a step has them, and that no step prints a value from the synthetic data."""

import unittest

from tests import helpers as h
from arc2cra import steps
from arc2cra.steps import Step


class Counted(Step):
    """A test-only step whose plan depends on something outside its inputs."""
    name = "counted"
    title = "Counted step for the tests"
    needs_arc_copy = False
    value = 1

    def plan(self, tx):
        tx.back_up(tx.cra.archive_json)
        tx.counts["value"] = Counted.value

    def apply(self, tx):
        pass


class Registry(h.TempCase):
    def test_the_five_steps_in_order(self):
        names = [s.name for s in steps.load_steps()]
        self.assertEqual(names[:5], ["history", "archive", "cmdt", "icons", "habits"])
        icons = steps.get_step("icons")
        self.assertEqual(icons.label, "optional, cosmetic (shows on the History page only)")
        self.assertEqual(steps.get_step("history").undo_options, ("keep_later_visits",))
        self.assertEqual(steps.get_step("habits").undo_options, ("whole",))
        for name in ("archive", "cmdt", "icons"):
            self.assertEqual(steps.get_step(name).undo_options, ())

    def test_help_and_check_list_every_step(self):
        code, out, err = self.cli("--help")
        for name in ("history", "archive", "cmdt", "icons", "habits"):
            self.assertIn(name, out)
        self.assertIn("optional, cosmetic (shows on the History page only)", " ".join(out.split()))
        h.make_cra(self.ctx)
        h.make_arc_copy(self.ctx)
        code, out, err = self.cli("check")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Not in this version yet", out)

    def test_every_step_prints_counts_only(self):
        h.make_cra(self.ctx)
        h.make_arc_copy(self.ctx)
        for name in ("history", "archive", "cmdt", "icons", "habits"):
            code, d, err = self.cli_json(name)
            self.assertIn(code, (0, 3, 5), (name, err))
            self.assertClean(str(d))
        self.assertClean(h.tree_text(self.ctx.default_runs_root))


class GoAppliesWhatTheDryRunShowed(h.TempCase):
    def setUp(self):
        h.TempCase.setUp(self)
        h.make_cra(self.ctx)
        self._reg = h.registered_step(Counted)
        self._reg.__enter__()

    def tearDown(self):
        self._reg.__exit__(None, None, None)
        Counted.value = 1
        h.TempCase.tearDown(self)

    def test_a_changed_plan_is_refused(self):
        self.assertEqual(self.cli("counted")[0], 0)
        Counted.value = 2
        code, out, err = self.cli("counted", "--go")
        self.assertEqual(code, 2)
        self.assertIn("plan differs", err)
        self.assertEqual(self.cli("counted")[0], 0)
        self.assertEqual(self.cli("counted", "--go")[0], 0)

    def test_undo_flags_only_where_a_step_has_them(self):
        self.assertEqual(self.cli("counted")[0], 0)
        self.assertEqual(self.cli("counted", "--go")[0], 0)
        for flag in ("--whole", "--keep-later-visits"):
            code, out, err = self.cli("undo", "--last", "counted", flag)
            self.assertEqual(code, 2)
            self.assertIn("not an undo option", err)
        self.assertEqual(self.cli("undo", "--last", "counted")[0], 0)


if __name__ == "__main__":
    unittest.main()
