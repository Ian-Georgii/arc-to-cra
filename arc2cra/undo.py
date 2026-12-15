"""`undo`: put back what a writing step replaced, from its run folder. A dry run unless --go.

    arc2cra undo --run <run folder> [--cra-dir DIR] [--go]
    arc2cra undo --last <step> [--runs-root DIR] [--cra-dir DIR] [--go]

Every --go run writes UNDO.txt with the exact command. What undo does:

1. Checks the backup against its SHA256SUMS. Refuses while Cra or Arc runs.
2. Reads what the run did from RUN.json (its "actions") and created-files.tsv.
3. Dry run (default): says what it would put back, with counts. Nothing changes.
4. --go: first copies what is there now into <run>/rolled-back-<UTC time>/ (it may hold things Cra
   saved after the run; nothing is deleted), then:
     - a replaced file goes back from the backup (copy beside it, hash, one rename, read back);
       a database's -journal, -wal and -shm files move into the rolled-back folder with it;
     - a file the run made is moved into the rolled-back folder, if it is still as the run made it;
     - a cache the run deleted comes back from the backup;
     - an empty journal file the run set aside (in <run>/stale/) goes back where it was, if nothing
       is at that name by then. So Cra's folder ends up byte for byte as it was before the run.
   Anything Cra wrote after the run, into a file that goes back, stays only in the rolled-back folder.

A step with special needs (settings that live in macOS preferences, for example) gives its own
Step.undo(); the default is generic_undo() below.
"""

import collections
import os

from .context import CraData
from .errors import CheckFailed, EXIT_OK, Refused, UsageError
from .safety import (CREATED_LIST, RUN_RECORD, STAGE_SUFFIX, STATUS_UNDONE, UNDOABLE, atomic_install,
                     copy_exclusive, create_new_file, ensure_private_dirs, iter_runs, label, make_private_dir,
                     move_aside, norm, plist_canonical_sha, read_json, refuse_if_running, refuse_symlink, runs_root_for, sha256_file,
                     shell_line, utc_iso, utc_stamp, verify_sums, write_json_atomic, tool_command)
from .steps import get_step, load_steps

DB_SIDE_FILES = ("-journal", "-wal", "-shm")


#: Step-specific undo flags: name -> help. A step lists the ones it understands in Step.undo_options.
UNDO_OPTIONS = collections.OrderedDict([
    ("whole", "habits: put back the whole settings.json and preferences as backed up, losing changes made since "
              "(default: only the settings the run changed)"),
    ("keep_later_visits", "history: remove only what the merge added and keep the visits made since "
                          "(default: put the backed-up History back whole)"),
])


def add_arguments(parser):
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", metavar="DIR", help="the run folder to undo (UNDO.txt in it has the exact command)")
    g.add_argument("--last", metavar="STEP", help="undo the newest applied run of this step")
    parser.add_argument("--go", action="store_true", help="really put the backup back (default: dry run)")
    for name, help_text in UNDO_OPTIONS.items():
        parser.add_argument("--" + name.replace("_", "-"), action="store_true", help=help_text)


def undo_flags(options):
    """The command-line flags for a dict of undo options (for printed commands)."""
    return ["--" + k.replace("_", "-") for k, v in (options or {}).items() if v]


def undo_go_command(ctx, run_dir, cra_dir, options=None):
    return shell_line(tool_command(ctx, "undo", "--run", run_dir, "--cra-dir", cra_dir,
                                   *undo_flags(options)) + ["--go"], ctx.home)


def find_last(runs_root, step):
    runs = [(p, r) for p, r in iter_runs(runs_root, step) if r.get("status") in UNDOABLE]
    if not runs:
        raise Refused("no applied run of %s was found in the runs folder" % step,
                      hint="Pass --run with the folder printed when the step ran, or --runs-root.")
    return runs[-1]


def run(ctx, args, report):
    runs_root = runs_root_for(ctx, args.runs_root, args.cra_dir)
    if args.run:
        run_dir = norm(args.run)
        rec_path = os.path.join(run_dir, RUN_RECORD)
        if not os.path.isfile(rec_path):
            raise UsageError("that folder has no RUN.json; it is not an arc2cra run folder")
        try:
            record = read_json(rec_path)
        except (OSError, ValueError):
            raise CheckFailed("RUN.json in that folder cannot be read")
        if not isinstance(record, dict) or record.get("tool") != "arc2cra":
            raise UsageError("that folder is not an arc2cra run folder")
    else:
        load_steps()
        run_dir, record = find_last(runs_root, args.last)
    report.put("run_folder", run_dir)
    report.put("step", record.get("step"))
    status = record.get("status")
    report.put("run_status", status)
    recorded_cra = record.get("cra_dir")
    if args.cra_dir and recorded_cra and norm(args.cra_dir) != norm(recorded_cra):
        raise Refused("this run was made on another Cra data folder than --cra-dir",
                      hint="Use the --cra-dir from the run's UNDO.txt.")
    cra = CraData(norm(args.cra_dir or recorded_cra or ctx.default_cra_dir))
    if status not in UNDOABLE and status != STATUS_UNDONE:
        report.say("This run changed nothing in Cra's folder (status: %s). Nothing to undo." % status)
        return EXIT_OK
    step = get_step(record.get("step"))
    options = collections.OrderedDict((k, bool(getattr(args, k, False))) for k in UNDO_OPTIONS)
    for k, v in options.items():
        if v and (step is None or k not in step.undo_options):
            raise UsageError("--%s is not an undo option of the %s step" % (k.replace("_", "-"),
                                                                         record.get("step") or "unknown"))
    if step is None:
        return generic_undo(ctx, run_dir, record, cra, args.go, report)
    return step.undo(ctx, run_dir, record, cra, args.go, report, options)


def _created_entries(run_dir):
    path = os.path.join(run_dir, CREATED_LIST)
    out = []
    if not os.path.isfile(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            parts = line.split("\t", 1)
            if len(parts) != 2 or len(parts[0]) != 64:
                raise CheckFailed("created-files.tsv has a malformed line")
            out.append((parts[0], parts[1]))
    return out


def _prefs_equal(ctx, run_dir, domain, backup_path):
    """True if the live preferences domain has the same content as the backed-up export."""
    tmp = os.path.join(run_dir, ".undo-check.plist")
    if os.path.lexists(tmp):
        os.unlink(tmp)
    try:
        if not ctx.defaults.export(domain, tmp):
            return False
        return plist_canonical_sha(tmp) == plist_canonical_sha(backup_path)
    except ValueError:
        return False
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _set_aside_copy(run_dir, action, target):
    """The run's stale/ copy of a journal it set aside, if it may go back: still in stale/ under the same
    name, a regular file, and empty or with a zeroed header (nothing SQLite would play back). Else None."""
    to = action.get("to") or ""
    if not target or os.path.dirname(to) != "stale" or os.path.basename(to) != os.path.basename(target):
        return None
    src = os.path.join(run_dir, to)
    if os.path.islink(src) or not os.path.isfile(src):
        return None
    if os.path.getsize(src):
        with open(src, "rb") as f:
            if any(f.read(8)):
                return None
    return src


def _mode(text, default=0o600):
    try:
        m = int(text, 8)
    except (TypeError, ValueError):
        return default
    return m if 0 <= m <= 0o777 else default


def generic_undo(ctx, run_dir, record, cra, go, report, also=(), after=None):
    """Undo from RUN.json's actions and the backup. See the module docstring.

    also: backup entry names that go back as backed up even though the run did not change them (Cra may
    have since: a .bak copy it rotates, a cache it rebuilds). One the backup holds is put back if it
    differs; one the backup recorded as absent is moved into the rolled-back folder if it is there now
    (a .corrupt file, so that Cra can set a bad file aside again).
    after(keep): called with the rolled-back folder once everything is back, for a step's own checks."""
    backup_dir = os.path.join(run_dir, "backup")
    sums = verify_sums(backup_dir)
    if sums["bad"]:
        raise CheckFailed("the backup does not match its SHA256SUMS (%d file(s)); nothing was changed"
                          % len(sums["bad"]))
    refuse_if_running(ctx, cra.dir)
    restore, remove, keep_changed, already = [], [], 0, 0
    restore_prefs, made_dirs, aside, set_aside = [], [], [], []
    for a in reversed(record.get("actions") or []):
        kind = a.get("kind")
        target = cra.abs(a.get("target", "")) if a.get("target") else None
        if target:
            refuse_symlink(target, label(target))
        if kind in ("installed", "removed"):
            name = a.get("backup")
            want = sums["sums"].get(name)
            if not want:
                if kind == "removed":
                    continue
                raise CheckFailed("the backup has no copy of %s" % label(name or ""))
            now = sha256_file(target) if os.path.isfile(target) else None
            if now == want:
                already += 1
                continue
            restore.append((target, os.path.join(backup_dir, name), want, a))
        elif kind == "made_dir":
            made_dirs.append(target)
            continue
        elif kind == "moved_aside":
            src = _set_aside_copy(run_dir, a, target)
            if src is not None:
                set_aside.append((src, target))
            continue
        elif kind == "defaults_imported":
            name = a.get("backup")
            if not sums["sums"].get(name):
                raise CheckFailed("the backup has no copy of a preferences domain")
            src = os.path.join(backup_dir, name)
            if _prefs_equal(ctx, run_dir, a.get("domain"), src):
                already += 1
            else:
                restore_prefs.append((a.get("domain"), src))
            continue
        elif kind == "created":
            now = sha256_file(target) if os.path.isfile(target) else None
            if now is None:
                already += 1
            elif now == a.get("after_sha256"):
                remove.append((target, a.get("target")))
            else:
                keep_changed += 1
    entries = record.get("backup") or {}
    handled = {r[0] for r in restore}
    for name in also:
        e = entries.get(name)
        if not isinstance(e, dict) or not e.get("rel"):
            continue
        target = cra.abs(e["rel"])
        if target in handled:
            continue
        refuse_symlink(target, label(target))
        want = sums["sums"].get(name)
        if e.get("sha256") is None:
            if os.path.lexists(target):
                aside.append(target)
            continue
        if not want:
            raise CheckFailed("the backup has no copy of %s" % label(name))
        now = sha256_file(target) if os.path.isfile(target) else None
        if now != want:
            restore.append((target, os.path.join(backup_dir, name), want, {"backup": name}))
    for sha, rel in _created_entries(run_dir):
        target = cra.abs(rel)
        if os.path.islink(target) or not os.path.isfile(target):
            already += 1
            continue
        if sha256_file(target) == sha:
            remove.append((target, rel))
        else:
            keep_changed += 1
    freed = {r[0] + side for r in restore for side in DB_SIDE_FILES}
    journals_back = [(src, t) for src, t in set_aside if t in freed or not os.path.lexists(t)]
    journals_left = len(set_aside) - len(journals_back)
    counts = collections.OrderedDict([("files_to_put_back", len(restore)), ("preference_domains_to_put_back", len(restore_prefs)),
                                      ("made_files_to_move_aside", len(remove)),
                                      ("made_files_changed_since_and_kept", keep_changed),
                                      ("leftover_files_to_move_aside", len(aside)),
                                      ("set_aside_journals_to_put_back", len(journals_back)),
                                      ("already_as_before", already)])
    report.put("counts", counts)
    report.say("Backup verified: %d file(s) match SHA256SUMS." % sums["files"])
    will = "Will" if go else "Would"     # the plan, said before --go carries it out
    report.say("%s put back %d file(s) from the backup; %s move aside %d file(s) the run made; "
               "%d made file(s) changed since and stay; %d already as before."
               % (will, len(restore), will.lower(), len(remove), keep_changed, already))
    if aside:
        report.say("%s also move aside %d file(s) that were not there before the run (such as a .corrupt "
                   "file)." % (will, len(aside)))
    if restore_prefs:
        report.say("%s put back %d preferences domain(s) whole, as backed up (later changes to them are lost)."
                   % (will, len(restore_prefs)))
    if journals_back:
        report.say("%s also put back %d empty journal file(s) the run set aside." % (will, len(journals_back)))
    if journals_left:
        report.say("%d journal file(s) the run set aside stay in its stale/ folder: Cra has made a new one since."
                   % journals_left)
    if not restore and not remove and not restore_prefs and not aside and not journals_back:
        report.say("Nothing to undo: Cra's folder already matches the backup.")
        return EXIT_OK
    if not go:
        line = undo_go_command(ctx, run_dir, cra.dir)
        report.say("DRY RUN: nothing changed. To undo, quit Cra and run:")
        report.say("  " + line)
        report.put("go_command", line)
        return EXIT_OK

    refuse_if_running(ctx, cra.dir)
    keep = make_private_dir(os.path.join(run_dir, "rolled-back-" + utc_stamp(ctx.now())))

    def guard():
        refuse_if_running(ctx, cra.dir)

    restored = 0
    for target, src, want, a in restore:
        if os.path.lexists(target + STAGE_SUFFIX):
            raise Refused("a staging file is left over next to %s" % label(target))
        if os.path.isfile(target):
            copy_exclusive(target, os.path.join(keep, os.path.basename(target)))
        for side in DB_SIDE_FILES:
            if os.path.lexists(target + side):
                move_aside(target + side, keep)
        entry = (record.get("backup") or {}).get(a.get("backup")) or {}
        if os.path.isfile(target):
            # The mode it had when backed up; the target's own if the backup did not record one.
            atomic_install(src, target, want, mode=_mode(entry.get("mode"), None), guard=guard)
        else:
            create_new_file(src, target, want, mode=_mode(entry.get("mode")), guard=guard)
        restored += 1
    for domain, src in restore_prefs:
        refuse_if_running(ctx, cra.dir)
        if not ctx.defaults.import_(domain, src):
            raise CheckFailed("defaults import of the backed-up preferences failed")
    moved = 0
    for target, rel in remove:
        dest_dir = ensure_private_dirs(os.path.join(keep, "made-by-the-run", os.path.dirname(rel)))
        move_aside(target, dest_dir)
        moved += 1
    for target in aside:
        dest_dir = ensure_private_dirs(os.path.join(keep, "not-there-before", os.path.dirname(cra.rel(target))))
        move_aside(target, dest_dir)
        moved += 1
    for d in made_dirs:
        try:
            os.rmdir(d)              # only if empty: anything Cra put there since stays
        except OSError:
            pass
    for src, target in journals_back:
        if os.path.lexists(target):
            continue                 # Cra's own file wins; the set-aside one stays in stale/
        move_aside(src, os.path.dirname(target))
    for target, src, want, a in restore:
        if sha256_file(target) != want:
            raise CheckFailed("%s does not match the backup after the undo" % label(target))
    if after is not None:
        after(keep)
    record["status"] = STATUS_UNDONE
    record["undone_utc"] = utc_iso(ctx.now())
    record["undo_kept_in"] = keep
    write_json_atomic(os.path.join(run_dir, RUN_RECORD), record)
    report.put("rolled_back_folder", keep)
    report.say("Undone: %d file(s) put back, %d made file(s) moved aside." % (restored, moved))
    report.say("What was there before the undo is kept in: %s" % ctx.tilde(keep))
    return EXIT_OK
