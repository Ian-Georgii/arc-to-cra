"""Writing steps: the registry, the base class and the driver.

A writing step is one module (arc2cra/history.py, archive.py, cmdt.py, icons.py, habits.py) with a
Step subclass decorated with @register. The command line finds every module named in STEP_MODULES
that exists, and gives each registered step its own subcommand with the shared flags:

    --go  --cra-dir  --cra-app  --arc-copy  --export-root  --runs-root  --allow-untested-versions  --json

A step fills in plan() and apply(). The driver, run_step(), does everything else in the order the
safety rules require (see safety.Transaction). A step never writes in Cra's folder itself. In plan()
it uses tx.back_up(), tx.back_up_defaults(), tx.settle(), tx.add_input(), tx.gate and tx.build_path();
in apply() it uses tx.install(), tx.create(), tx.make_dir(), tx.move_aside(), tx.remove_derived(),
tx.import_defaults() and tx.read_back(). The apply() calls only work after the driver's before_swap()
checks passed, and each is recorded in RUN.json so that `undo` can reverse it.

Minimal example:

    from .steps import Step, register

    @register
    class ExampleStep(Step):
        name = "example"
        title = "What it brings over, in one line"
        order = 50

        def plan(self, tx):
            copy = tx.back_up(tx.cra.archive_json)            # backup/archive.json, hashed
            tx.add_input("arc archive", tx.arc.archive_items)  # hashed into the fingerprint
            out = tx.build_path("archive.json")               # a new file in build/
            ...build out from copy and the input, then verify it...
            tx.counts.update({"added": 3})

        def apply(self, tx):
            tx.install(tx.build_dir + "/archive.json", tx.cra.archive_json)
"""

import collections
import importlib
import importlib.util

from .context import CraData, locate_arc_copy
from .errors import AfterSwapError, Arc2CraError, CheckFailed, EXIT_OK
from .safety import Transaction, describe_exception, norm, tool_command

#: Modules that hold writing steps, in the order `check` suggests running them. A module that is
#: not there yet is skipped.
STEP_MODULES = ("history", "archive", "cmdt", "icons", "habits")

_REGISTRY = collections.OrderedDict()


def register(cls):
    """Class decorator: make a Step subclass a subcommand."""
    inst = cls()
    if not inst.name or not isinstance(inst.name, str):
        raise TypeError("a step needs a name")
    _REGISTRY[inst.name] = inst
    return cls


def load_steps():
    """Import the step modules that exist. Returns the registered steps, sorted by order."""
    for m in STEP_MODULES:
        full = __package__ + "." + m
        if importlib.util.find_spec(full) is not None:
            importlib.import_module(full)
    return sorted(_REGISTRY.values(), key=lambda s: (s.order, s.name))


def get_step(name):
    load_steps()
    return _REGISTRY.get(name)


def registered():
    return list(_REGISTRY.values())


class Step(object):
    """Base class of a writing step. Override plan() and apply(); the rest has defaults."""

    #: The subcommand name.
    name = None
    #: One line for --help and for `check`.
    title = ""
    #: Where `check` puts it in the suggested order (lower first).
    order = 100
    #: A short label shown next to the title, such as "optional, cosmetic (shows on the History page only)".
    label = ""
    #: Whether the step reads an Arc copy (then --arc-copy / --export-root apply).
    needs_arc_copy = True

    # ---- command line
    def add_arguments(self, parser):
        """Add step-specific flags. The shared ones are added by the command line."""

    def options(self, args):
        """The step's own options that change the plan, as {name: value}. They go into the plan's
        fingerprint, RUN.json and the printed --go command. Values: bool, int, str or None."""
        return collections.OrderedDict()

    def option_flags(self, options):
        """Turn options() back into command-line flags (for the printed --go command). The default
        maps name -> --name with _ as -; True -> the bare flag; False and None -> nothing."""
        argv = []
        for k, v in options.items():
            flag = "--" + k.replace("_", "-")
            if v is True:
                argv.append(flag)
            elif v is False or v is None:
                continue
            else:
                argv += [flag, str(v)]
        return argv

    # ---- the write
    def plan(self, tx):
        """Back up, check, build into tx.build_dir, verify, and fill tx.counts. No writes in Cra's folder."""
        raise NotImplementedError

    def apply(self, tx):
        """Put the build in place with tx.install() and friends, then check the result."""
        raise NotImplementedError

    def describe(self, counts):
        """Human lines for the plan's counts. Counts only."""
        return ["%s: %s" % (k, v) for k, v in counts.items() if not isinstance(v, (dict, list))]

    # ---- the read-only commands
    def estimate(self, ctx, cra, arc):
        """Counts for `check` (what this step would bring), read-only, or None to let check use its
        built-in estimate. Must not write anything and must print nothing."""
        return None

    def recheck(self, ctx, cra, run_dir, record):
        """Counts for `recheck` after a Cra update, compared with an applied run's RUN.json; or None.
        Return {"ok": bool, ...counts}. ok False makes recheck exit 1."""
        return None

    #: Undo flags this step understands, from undo.UNDO_OPTIONS (for example "whole").
    undo_options = ()
    #: Backup entry names that undo also puts back as backed up (a .bak copy, a derived cache), or moves
    #: aside when the backup recorded them as absent (a .corrupt file). See undo.generic_undo.
    undo_also = ()

    def undo(self, ctx, run_dir, record, cra, go, report, options=None):
        """Put the backup back. The default restores what RUN.json says the run did (see undo.py).
        options: the undo flags given, {name: bool}; only names in undo_options are ever set."""
        from .undo import generic_undo
        return generic_undo(ctx, run_dir, record, cra, go, report, also=self.undo_also)


def go_argv(ctx, step, args, cra, arc, runs_root, options):
    """The exact --go command, every path absolute."""
    argv = [step.name, "--cra-dir", cra.dir]
    if arc is not None:
        argv += ["--arc-copy", arc.run_dir or arc.raw]
    argv += ["--runs-root", runs_root]
    if getattr(args, "cra_app", None):
        argv += ["--cra-app", norm(args.cra_app)]
    if getattr(args, "allow_untested_versions", False):
        argv.append("--allow-untested-versions")
    argv += step.option_flags(options)
    argv.append("--go")
    return tool_command(ctx, *argv)


def run_step(step, ctx, args, report):
    """Run one writing step as a dry run, or with --go. Returns an exit code or raises."""
    cra = CraData(norm(args.cra_dir or ctx.default_cra_dir))
    arc = locate_arc_copy(ctx, args.export_root, args.arc_copy) if step.needs_arc_copy else None
    options = step.options(args)
    tx = Transaction(ctx, step.name, cra, arc, go=args.go, options=options, runs_root=args.runs_root,
                     export_root=args.export_root, allow_untested=args.allow_untested_versions, report=report,
                     cra_app=args.cra_app)
    tx.go_argv = go_argv(ctx, step, args, cra, arc, tx.runs_root, tx.options)
    report.put("step", step.name)
    report.put("mode", "go" if tx.go else "dry-run")
    if step.label:
        report.say("%s; %s." % (step.title, step.label))
    elif step.title:
        report.say(step.title)
    try:
        tx.begin()
        report.put("run_folder", tx.run)
        step.plan(tx)
        tx.finish_plan()
        report.put("counts", tx.counts)
        for line in step.describe(tx.counts):
            report.say(line)
        if not tx.go:
            tx.finish_dry_run()
            return EXIT_OK
        tx.confirm_go()
        tx.before_swap()
        step.apply(tx)
        tx.finish_applied()
        return EXIT_OK
    except AfterSwapError as e:
        tx.fail(e)
        if not e.undo_command and tx.undo_argv:
            e.undo_command = tx.undo_line()
        raise
    except Arc2CraError as e:
        tx.fail(e)
        if tx.swap_started:
            raise AfterSwapError(e.message + " (after the swap point)", tx.undo_line(), e.hint)
        if tx.run:
            report.note("This run's folder is kept, with its backup copy; you may delete it: %s" % ctx.tilde(tx.run))
        raise
    except Exception as e:
        tx.fail(e)
        if tx.swap_started:
            raise AfterSwapError("unexpected error after the swap point (%s)" % describe_exception(e),
                                 tx.undo_line())
        raise CheckFailed("unexpected error before any change (%s); nothing in Cra's folder was changed"
                          % describe_exception(e))
    finally:
        report.put("versions", tx.gate.as_list())
