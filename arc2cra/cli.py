"""The command line: `python3 -I arc2cra <command> [options]`.

Read-only commands: doctor, copy (writes only a new copy folder), check, recheck.
Writing steps (each a dry run unless --go): whatever arc2cra/steps.py finds (history, archive, cmdt,
icons, habits). undo puts back what a writing step replaced.

Every command takes --json and then prints one JSON object instead of lines.
"""

import argparse
import collections
import importlib
import sys

from . import __version__, TOOL_NAME
from .context import Context
from .errors import AfterSwapError, Arc2CraError, EXIT_CHECK_FAILED, EXIT_REFUSED
from .report import PrivacyGuardTripped, Report
from .safety import describe_exception
from .steps import load_steps, run_step

# name -> (module, one-line help, parent option groups)
COMMANDS = collections.OrderedDict([
    ("doctor", ("doctor", "Check versions, running browsers, folders, disk space and leftovers. Writes nothing.",
                ("cra", "arc", "runs"))),
    ("copy", ("arccopy", "Make a dated, read-only copy of Arc's data (quit Arc first).", ())),
    ("check", ("check", "Count what Cra's own Arc import left out. Counts only; writes nothing.", ("cra", "arc"))),
    ("recheck", ("recheck", "After a Cra update: are the old visits, archive and Cmd-T picks still there?",
                 ("cra", "runs"))),
    ("undo", ("undo", "Put back what a writing step replaced, from its run folder (dry run unless --go).",
              ("cra", "runs"))),
])

EPILOG = """exit codes:
  0  done, or a dry run that passed      3  input not in a state this tool covers
  1  a check failed                      4  Cra or Arc is running
  2  refused, or bad usage               5  a choice is needed from you

Every writing step is a dry run unless you add --go. Nothing is sent anywhere."""


def _parents():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print one JSON object (counts only) instead of lines")
    cra = argparse.ArgumentParser(add_help=False)
    cra.add_argument("--cra-dir", metavar="DIR", help="Cra's data folder (default: ~/Library/Application Support/Cra)")
    cra.add_argument("--cra-app", metavar="APP", help="Cra.app, if it is not in an Applications folder")
    arc = argparse.ArgumentParser(add_help=False)
    arc.add_argument("--arc-copy", metavar="DIR", help="the Arc copy to read (default: the newest under --export-root)")
    arc.add_argument("--export-root", metavar="DIR", help="where copy put its dated folders (default: ~/Downloads/arc-export)")
    runs = argparse.ArgumentParser(add_help=False)
    runs.add_argument("--runs-root", metavar="DIR", help="where run folders go (default: ~/Downloads/arc2cra)")
    return common, {"cra": cra, "arc": arc, "runs": runs}


def build_parser(steps):
    p = argparse.ArgumentParser(prog=TOOL_NAME, description="Move the rest of your Arc data into Cra, safely.",
                                epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version="%s %s" % (TOOL_NAME, __version__))
    sub = p.add_subparsers(dest="command", metavar="<command>")
    common, groups = _parents()
    modules = {}
    for name, (modname, help_text, needs) in COMMANDS.items():
        mod = importlib.import_module(__package__ + "." + modname)
        modules[name] = mod
        sp = sub.add_parser(name, parents=[common] + [groups[g] for g in needs], help=help_text,
                            description=help_text, epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
        mod.add_arguments(sp)
    for step in steps:
        title = step.title + ("; %s" % step.label if step.label else "")
        sp = sub.add_parser(step.name, parents=[common, groups["cra"], groups["arc"], groups["runs"]], help=title,
                            description=title + ". A dry run unless you add --go.", epilog=EPILOG,
                            formatter_class=argparse.RawDescriptionHelpFormatter)
        sp.add_argument("--go", action="store_true", help="apply (default: dry run). Needs a dry run with the same inputs first")
        sp.add_argument("--allow-untested-versions", action="store_true",
                        help="go on with a Cra version this tool was not tested with (structural checks still apply)")
        step.add_arguments(sp)
    return p, modules


_DEFAULTS = {"json": False, "cra_dir": None, "cra_app": None, "arc_copy": None, "export_root": None,
             "runs_root": None, "go": False, "allow_untested_versions": False}


def main(argv=None, ctx=None, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    if sys.version_info < (3, 8):
        err.write("%s needs Python 3.9 or newer (3.8 works).\n" % TOOL_NAME)
        return EXIT_REFUSED
    steps = load_steps()
    parser, modules = build_parser(steps)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else EXIT_REFUSED
    if not args.command:
        parser.print_help(out)
        return EXIT_REFUSED
    for k, v in _DEFAULTS.items():
        if not hasattr(args, k):
            setattr(args, k, v)
    ctx = ctx or Context()
    report = Report(args.command)
    try:
        if args.command in modules:
            code = modules[args.command].run(ctx, args, report)
        else:
            step = next(s for s in steps if s.name == args.command)
            code = run_step(step, ctx, args, report)
    except AfterSwapError as e:
        report.set_error(type(e).__name__, e.message, e.hint, e.undo_command)
        code = e.exit_code
    except Arc2CraError as e:
        report.set_error(type(e).__name__, e.message, e.hint)
        code = e.exit_code
    except PrivacyGuardTripped:
        report = Report(args.command)
        report.set_error("PrivacyGuard", "internal error: a report held something that looked like a web address; "
                                         "it was not printed")
        code = EXIT_CHECK_FAILED
    except KeyboardInterrupt:
        report.set_error("Interrupted", "stopped (Ctrl-C). If a step was changing Cra's files, its run folder's "
                                        "UNDO.txt has the undo command.")
        code = EXIT_REFUSED
    except Exception as e:
        report.set_error("InternalError", "unexpected error (%s)" % describe_exception(e),
                         "Please report the command and this line (no data is needed).")
        code = EXIT_CHECK_FAILED
    return report.render(code, json_mode=args.json, out=out, err=err)
