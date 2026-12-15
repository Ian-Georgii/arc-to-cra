"""history: Arc's full browsing history into Cra's History. A dry run unless --go.

    arc2cra history [--prune YYYY-MM-DD] [--marker 4|5] [--go] [shared flags]

Cra's own Arc import brings only the addresses you typed. This brings every page and visit from the
Arc copy's History into Cra's Chromium History, so Cmd-T and the History page (Cmd-Y) know your old
pages too.

What it does (the safety layer in safety.py does the backup, the browser checks and the swap):
  1. Refuses while Cra or Arc runs, or when Cra's History has a hot journal or a non-empty -wal.
  2. Checks both History files: the schema version (advisory), the tables and columns the merge
     writes, no new NOT NULL column without a default, quick_check (structural).
  3. Backs up History, Visited Links and History Provider Cache into the run folder.
  4. Builds a new History in the run folder from the backup copy (never from the live file):
     Arc's urls and visits are added, Cra's own rows are never changed except the counters, title and
     hidden flag of pages both have. Every imported visit carries a visit_source marker (4 by
     default), so the merge can be taken out again later.
  5. Checks the result twice: PRAGMA integrity_check, the count equations, Cra's untouched rows by
     hash, every inserted row exactly as planned, and a re-plan that must find nothing left to add.
  6. --go: moves a stale History-journal, -wal and -shm aside, swaps the new History in with one
     rename, reads it back, deletes the caches Chromium rebuilds by itself (Visited Links, History
     Provider Cache; both are in the backup), and records the visit floor `recheck` watches.

Undo: `undo --run <folder>` puts the backed-up History back whole (visits made since are lost).
`undo --run <folder> --keep-later-visits` instead removes only what the merge added, by its marker,
and keeps the visits you made since.

Counts only: pages, visits, years, hashes. Never an address, a title or a search term.
"""

import collections
import datetime
import os

from . import _merge_history as mh
from . import versions
from .errors import CheckFailed, Refused, Unsupported
from .recheck import record_floor
from .safety import (GB, STATUS_UNDONE, atomic_install, copy_exclusive, ensure_private_dirs, journal_state,
                     make_private_dir, move_aside, open_ro, read_json, refuse_if_running, refuse_symlink,
                     refuse_unsettled_db, require_regular_file, sha256_file, shell_line, tool_command, utc_iso,
                     utc_stamp, verify_sums, write_json_atomic, RUN_RECORD)
from .steps import Step, register

MB = 1024 * 1024
#: Caches Chromium rebuilds from History by itself. The swap deletes them (they are in the backup).
DERIVED = ("Visited Links", "History Provider Cache")
SIDE_FILES = ("-journal", "-wal", "-shm")
MERGE_LOG = "history-merge.json"
CHROME_EPOCH = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc)


def chrome_us(dt):
    return int((dt - CHROME_EPOCH).total_seconds() * 1000000)


def prune_date(text):
    """argparse type for --prune: YYYY-MM-DD."""
    import argparse
    try:
        datetime.datetime.strptime(text, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")
    return text


def merge_error(e, what="the history merge"):
    """A merger refusal as one of the tool's errors. The merger's messages are fixed text and counts."""
    if isinstance(e, mh.ChecksFailed):
        return CheckFailed("a check of %s failed (%s); nothing in Cra's folder was changed"
                           % (what, ", ".join(str(c["id"]) for c in e.checks if not c.get("ok")) or "see run folder"))
    if isinstance(e, mh.HotJournal) or "hot journal" in str(e) or "-wal" in str(e):
        return Refused("%s stopped: %s" % (what, e),
                       hint="Open the browser that owns the file, quit it with Cmd-Q, and run this again.")
    return Unsupported("%s stopped at %s: %s" % (what, mh.current_stage(), e),
                       hint="This check has no override. " + versions.ISSUES_HINT)


def _side_files_present(db):
    return [db + s for s in SIDE_FILES if os.path.lexists(db + s)]


@register
class HistoryStep(Step):
    name = "history"
    title = "Bring over Arc's full browsing history (pages and visits)"
    order = 10
    undo_options = ("keep_later_visits",)
    undo_also = DERIVED

    def add_arguments(self, parser):
        parser.add_argument("--prune", metavar="YYYY-MM-DD", type=prune_date,
                            help="leave out pages you never typed, visited at most once and last visited before "
                                 "this date")
        parser.add_argument("--marker", type=int, choices=mh.MARKER_CHOICES, default=mh.MARKER_DEFAULT,
                            help="the visit_source value every imported visit gets: 4 (imported, the default) or 5")

    def options(self, args):
        return collections.OrderedDict([("prune", args.prune), ("marker", args.marker)])

    # ------------------------------------------------------------------ plan
    def plan(self, tx):
        cra, arc = tx.cra, tx.arc
        require_regular_file(arc.history_db, "the Arc copy's History")
        require_regular_file(cra.history_db, "Cra's History")
        tx.settle(cra.history_db, "Cra's History")
        journal = journal_state(cra.history_db)
        check_versions = not tx.gate.allow_untested

        # Version gates (advisory) and the columns the merge names (structural), on both files.
        for path, lbl, role in ((cra.history_db, "Cra's History", "cra"), (arc.history_db, "Arc's History", "arc")):
            try:
                con = open_ro(path)
            except Refused:
                if role == "cra":
                    raise
                continue          # Arc's hot journal: the merge rolls it back in a private copy
            try:
                versions.check_history_meta(tx.gate, con, lbl)
                for table, cols in mh.REQUIRED:
                    versions.check_required_columns(tx.gate, con, lbl, table, cols,
                                                    refuse_new_not_null=(role == "cra"))
            finally:
                con.close()

        hist = os.path.getsize(cra.history_db)
        arc_size = os.path.getsize(arc.history_db)
        # The backup, the merged file (Cra's plus Arc's rows) and room to spare; doctor reports the same figure.
        tx.need_space(3 * hist + arc_size + 2 * GB)
        tx.need_space_beside(cra.history_db, hist + arc_size + 256 * MB)

        backup = tx.back_up(cra.history_db)
        for name in DERIVED:
            tx.back_up(os.path.join(cra.profile, name), required=False)
        tx.add_input("Arc History", arc.history_db)
        if os.path.isfile(arc.history_db + "-journal"):
            tx.add_input("Arc History journal", arc.history_db + "-journal")

        opts = tx.options
        now = chrome_us(tx.ctx.now())
        out = tx.build_path("merge", "History")
        try:
            log = mh.build(arc.history_db, backup, out, marker=opts["marker"], prune=opts["prune"], now=now,
                           check_versions=check_versions)
            second = mh.check(out, arc.history_db, backup, marker=opts["marker"], prune=opts["prune"], now=now,
                              check_versions=check_versions)
        except mh.MergeError as e:
            raise merge_error(e)
        if not second["ok"]:
            raise CheckFailed("the second full check of the merged History failed (checks %s); nothing in Cra's "
                              "folder was changed" % ", ".join(str(i) for i in second["failed"]))
        write_json_atomic(os.path.join(tx.run, MERGE_LOG), log)

        p = log["plan"]
        before, after = log["tables_before"]["cra"], log["tables_after"]["output"]
        tx.counts.update(collections.OrderedDict([
            ("nothing_to_add", log["nothing_to_add"]),
            ("arc_urls", p["arc_urls"]), ("arc_visits", p["arc_visits"]),
            ("urls_added", p["urls_inserted"]), ("visits_added", p["visits_inserted"]),
            ("urls_in_both", p["overlap_urls"]), ("urls_in_both_updated", p["overlap_urls_updated"]),
            ("skipped_urls", p["skipped_urls"]), ("skipped_visits", p["skipped_visits"]),
            ("cra_urls_before", before["urls"]), ("cra_urls_after", after["urls"]),
            ("cra_visits_before", before["visits"]), ("cra_visits_after", after["visits"]),
            ("visits_added_per_year", log["per_year"]["inserted"]),
            ("checks_passed", sum(1 for c in log["checks"] if c["ok"])), ("checks", len(log["checks"])),
            ("second_check_passed", len(second["checks"]) - len(second["failed"])),
            ("marker", opts["marker"]), ("boundary", log["boundary"]),
            ("cra_journal", journal),
            ("arc_journal_rolled_back_in_a_copy", log["files"]["arc"]["rolled_back_copy"]),
            ("output_sha256", log["files"]["output"]["sha256"]), ("output_bytes", log["files"]["output"]["bytes"]),
        ]))

    def describe(self, counts):
        c = counts
        lines = ["Pages: %d of Arc's %d are new to Cra; %d are in both (%d of those get Arc's counts added)."
                 % (c["urls_added"], c["arc_urls"], c["urls_in_both"], c["urls_in_both_updated"]),
                 "Visits: %d of Arc's %d would be added. Cra's History goes from %d to %d pages and %d to %d visits."
                 % (c["visits_added"], c["arc_visits"], c["cra_urls_before"], c["cra_urls_after"],
                    c["cra_visits_before"], c["cra_visits_after"])]
        years = c.get("visits_added_per_year") or {}
        if years:
            lines.append("Visits added per year: %s." % ", ".join("%s: %d" % kv for kv in sorted(years.items())))
        skipped = c.get("skipped_visits") or {}
        if skipped:
            lines.append("Visits left out: %s." % ", ".join("%s %d" % (k.replace("_", " "), v)
                                                             for k, v in sorted(skipped.items())))
        lines.append("Checks: %d of %d passed on the build, and a second full check passed %d."
                     % (c["checks_passed"], c["checks"], c["second_check_passed"]))
        if c["nothing_to_add"]:
            lines.append("Nothing to add: Cra's History already holds all of it. --go would change nothing.")
        return lines

    # ------------------------------------------------------------------ apply
    def apply(self, tx):
        cra = tx.cra
        if not tx.counts.get("nothing_to_add"):
            refuse_unsettled_db(cra.history_db, "Cra's History")
            for side in _side_files_present(cra.history_db):
                tx.move_aside(side)
            tx.install(os.path.join(tx.build_dir, "merge", "History"), cra.history_db, mode=0o600)
            for name in DERIVED:
                tx.remove_derived(os.path.join(cra.profile, name))
        floor = record_floor(tx.ctx, tx.run, cra.history_db)
        tx.counts["visit_floor"] = floor["visits_before_cutoff"]
        if tx.report is not None:
            tx.report.say("Open Cra, press Cmd-T and type a word from a page you visited long ago; Cmd-Y shows old "
                          "dates. After the next Cra update, run recheck.")

    # ------------------------------------------------------------------ undo
    def undo(self, ctx, run_dir, record, cra, go, report, options=None):
        if (options or {}).get("keep_later_visits"):
            return unmerge_undo(ctx, run_dir, record, cra, go, report)
        return Step.undo(self, ctx, run_dir, record, cra, go, report, options)


def unmerge_undo(ctx, run_dir, record, cra, go, report):
    """Take out what the run's merge added, by its marker and id boundary, and keep everything else."""
    if record.get("status") == STATUS_UNDONE:
        report.say("This run was undone already (%s). Nothing to do." % (record.get("undo_kind") or "backup put back"))
        return 0
    sums = verify_sums(os.path.join(run_dir, "backup"))
    if sums["bad"]:
        raise CheckFailed("the backup does not match its SHA256SUMS; nothing was changed")
    refuse_if_running(ctx, cra.dir)
    log_path = os.path.join(run_dir, MERGE_LOG)
    if not os.path.isfile(log_path):
        raise Refused("this run folder has no %s, so the merge cannot be taken out by its marker" % MERGE_LOG,
                      hint="Use undo without --keep-later-visits to put the backup back whole.")
    try:
        log = read_json(log_path)
    except (OSError, ValueError):
        raise CheckFailed("%s in the run folder cannot be read" % MERGE_LOG)
    live = cra.history_db
    refuse_symlink(live, "History")
    if not os.path.isfile(live):
        raise Unsupported("Cra's History is missing")
    refuse_unsettled_db(live, "Cra's History")
    check_versions = True
    stamp = utc_stamp(ctx.now())
    work = make_private_dir(os.path.join(run_dir, ("rolled-back-" if go else "unmerge-dry-run-") + stamp))
    out = os.path.join(work, "unmerged", "History")
    ensure_private_dirs(os.path.dirname(out))
    try:
        rep = mh.unmerge(live, out, log, check_versions=check_versions)
    except mh.MergeError as e:
        raise merge_error(e, "taking the merge out")
    r = rep["result"]
    counts = collections.OrderedDict([
        ("visits_to_remove", r["visits_removed"]), ("urls_to_remove", r["urls_removed"]),
        ("imported_urls_kept_with_later_visits", r["imported_urls_kept_with_later_visits"]),
        ("cra_urls_recounted", r["cra_overlap_urls_recomputed"]),
        ("history_is_as_the_merge_left_it", rep["input_is_merge_output"]),
        ("checks_passed", sum(1 for c in rep["checks"] if c["ok"])), ("checks", len(rep["checks"]))])
    report.put("counts", counts)
    report.say("Taking the merge out: %d imported visits and %d imported pages with no visits left %s go; "
               "%d imported pages you visited since stay. Checks: %d of %d passed."
               % (counts["visits_to_remove"], counts["urls_to_remove"], "will" if go else "would",
                  counts["imported_urls_kept_with_later_visits"], counts["checks_passed"], counts["checks"]))
    if not go:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
        line = shell_line(tool_command(ctx, "undo", "--run", run_dir, "--cra-dir", cra.dir, "--keep-later-visits",
                                       "--go"), ctx.home)
        report.say("DRY RUN: nothing changed. To do it, quit Cra and run:")
        report.say("  " + line)
        report.put("go_command", line)
        return 0
    want = sha256_file(out)

    def guard():
        refuse_if_running(ctx, cra.dir)
        if sha256_file(live) != rep["files"]["input"]["sha256"]:
            raise Refused("Cra's History changed while the merge was taken out; nothing was replaced")

    copy_exclusive(live, os.path.join(work, "History"))
    for side in _side_files_present(live):
        move_aside(side, work)
    atomic_install(out, live, want, mode=0o600, guard=guard)
    for name in DERIVED:
        p = os.path.join(cra.profile, name)
        if os.path.lexists(p):
            move_aside(p, work)
    os.unlink(out)
    record["status"] = STATUS_UNDONE
    record["undone_utc"] = utc_iso(ctx.now())
    record["undo_kept_in"] = work
    record["undo_kind"] = "merge taken out, later visits kept"
    write_json_atomic(os.path.join(run_dir, RUN_RECORD), record)
    report.put("rolled_back_folder", work)
    report.say("Done: the merge is out, your later visits stay. The History as it was before this undo is kept in: %s"
               % ctx.tilde(work))
    return 0
