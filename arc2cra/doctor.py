"""`doctor`: is everything in place for the next step? Reads only; writes nothing.

    arc2cra doctor [--verify-copy] [--cra-dir DIR] [--cra-app APP] [--arc-copy DIR] [--export-root DIR]
                   [--runs-root DIR] [--json]

It reports, with counts, booleans and versions only:
- Python and macOS; the Cra and Arc apps found, their versions, and whether Cra's is a tested one;
- whether Cra or Arc runs (process name, a process from the app, Chromium's SingletonLock);
- Cra's data folder and the files the steps use; whether Cra's own Arc import ran;
- the newest Arc copy, its manifest (every listed file there; every hash too with --verify-copy);
- leftover .corrupt and staging files, SQLite journal states, free disk space;
- the coming auto-archive wave of imported Today tabs; this tool's earlier runs.

Exit code: 4 if Cra or Arc runs; else 1 if something needs fixing first (a leftover file, a hot
journal, a damaged copy); else 3 if Cra's version is not a tested one; else 0. On Cra 1.0.2 and later,
whose own import brings everything the steps add, it says so instead of the untested-version line.
"""

import collections
import os
import sys

from .arccopy import verify_manifest
from .context import CraData, list_copies, locate_arc_copy
from .errors import (Arc2CraError, EXIT_BROWSER_RUNNING, EXIT_CHECK_FAILED, EXIT_OK, EXIT_UNSUPPORTED)
from .readers import arc_import_recorded, auto_archive_wave, typed_addresses, wave_line
from .safety import (GB, arc_state, cra_state, free_bytes, iter_runs, journal_state, leftovers, norm,
                     runs_root_for, wal_state)
from .versions import (CRA_BRINGS_ALL, TESTED_CRA_VERSIONS, USE_CRA_IMPORT, chromium_version_of_copy, arc_app_version,
                       cra_import_brings_all, read_app_version)

CRA_FILES = collections.OrderedDict([
    ("History", ("profile", "History")), ("Favicons", ("profile", "Favicons")),
    ("archive.json", ("dir", "archive.json")), ("commandbar.json", ("dir", "commandbar.json")),
    ("history.json", ("dir", "history.json")), ("settings.json", ("dir", "settings.json")),
    ("sidebar.json", ("dir", "sidebar.json")), ("keybindings.json", ("dir", "keybindings.json")),
])


def add_arguments(parser):
    parser.add_argument("--verify-copy", action="store_true",
                        help="hash every file of the Arc copy against its MANIFEST.sha256 (slow on a big copy)")


def _size(path):
    try:
        return os.path.getsize(path) if os.path.isfile(path) else 0
    except OSError:
        return 0


def disk_estimate(cra, arc):
    """Free space the biggest writing steps want: the history step about 3 x Cra's History + Arc's
    History + 2 GB; the icons step about Cra's History + 3 x (both Favicons) + 1 GB."""
    ch, cf = _size(cra.history_db), _size(cra.favicons_db)
    ah = _size(arc.history_db) if arc else 0
    af = _size(arc.favicons_db) if arc else 0
    history = 3 * ch + ah + 2 * GB
    icons = ch + 3 * (af + cf) + GB
    return max(history, icons)


def run(ctx, args, report):
    fails, unsupported, running = [], False, False

    # ---- Python and platform
    py = sys.version_info
    report.put("python", collections.OrderedDict([("version", "%d.%d.%d" % tuple(py[:3])), ("ok", py >= (3, 9))]))
    report.say("Python %d.%d.%d%s" % (py[0], py[1], py[2], "" if py >= (3, 9) else " (works; 3.9 or newer is the tested floor)"))
    report.put("platform", sys.platform)
    if sys.platform != "darwin":
        report.warn("This tool is for macOS. Elsewhere only its tests make sense.")

    # ---- Cra
    cra = CraData(norm(args.cra_dir or ctx.default_cra_dir))
    c = report.section("cra")
    app = ctx.find_app("Cra", args.cra_app)
    version = read_app_version(app)
    c["app_found"] = bool(app)
    c["app_version"] = version
    c["tested_versions"] = list(TESTED_CRA_VERSIONS)
    c["tested"] = version in TESTED_CRA_VERSIONS
    c["import_brings_everything"] = cra_import_brings_all(version)
    st = cra_state(ctx, cra.dir)
    c.update(st.as_dict())
    c["data_folder_found"] = cra.exists()
    c["custom_data_folder"] = bool(args.cra_dir)
    c["profile_found"] = os.path.isdir(cra.profile)
    files = collections.OrderedDict()
    for label, (where, name) in CRA_FILES.items():
        files[label] = os.path.isfile(os.path.join(cra.profile if where == "profile" else cra.dir, name))
    c["files"] = files
    if not app:
        report.say("Cra: app not found in the Applications folders.")
        unsupported = True
    elif not c["tested"] and c["import_brings_everything"]:
        report.say("Cra %s: %s %s" % (version, CRA_BRINGS_ALL, USE_CRA_IMPORT))
        unsupported = True
    else:
        report.say("Cra %s: %s." % (version or "(version unreadable)",
                                    "a tested version" if c["tested"] else
                                    "NOT a tested version (tested: %s); writing steps will refuse unless you add "
                                    "--allow-untested-versions" % ", ".join(TESTED_CRA_VERSIONS)))
        if not c["tested"]:
            unsupported = True
    if st.running:
        running = True
        report.say("Cra is RUNNING (%s). Quit it (Cmd-Q, also from the menu bar) before any step writes." % "; ".join(st.reasons))
    else:
        report.say("Cra is not running.")
    if not cra.exists():
        report.say("Cra's data folder was not found%s." % (" at --cra-dir" if args.cra_dir else ""))
        fails.append("no Cra data folder")
    else:
        report.say("Cra's data folder: found; %d of %d files the steps use are there."
                   % (sum(files.values()), len(files)))

        # leftovers and journals
        left = leftovers(cra.dir, CraData.JSON_STORES) + leftovers(cra.profile, ("History", "Favicons"))
        c["leftover_files"] = len(left)
        if left:
            fails.append("leftover files")
            report.say("LEFTOVER files in Cra's folder: %d (a .corrupt file means Cra set a file aside; a staging "
                       "file means a run stopped half way). Look at them before any step." % len(left))
        j = collections.OrderedDict()
        for db in ("History", "Favicons"):
            path = os.path.join(cra.profile, db)
            j[db] = {"journal": journal_state(path), "wal": wal_state(path)}
            if j[db]["journal"] == "hot" or j[db]["wal"] == "present":
                fails.append("unsettled database")
                report.say("%s has unfinished changes (hot journal or WAL). Start Cra, quit it, then run doctor again." % db)
        c["journals"] = j

        # did Cra's own Arc import run?
        total, typed = typed_addresses(cra)
        recorded = arc_import_recorded(cra)
        imp = report.section("cra_import")
        imp["history_json_entries"] = total
        imp["typed_addresses"] = typed
        imp["arc_recorded"] = recorded
        imp["ran"] = bool(recorded) or bool(typed)
        if imp["ran"]:
            report.say("Cra's own Arc import: it ran (%s typed addresses in history.json)." % (typed if typed is not None else "no"))
        else:
            report.say("Cra's own Arc import: NO sign of it. Run it first (Settings > Your data > Import from another "
                       "browser), while Arc's Keychain item still exists: it alone brings passwords and cookies.")

        # the auto-archive wave
        w = auto_archive_wave(cra, ctx.now().timestamp())
        report.put("auto_archive_wave", w)
        line = wave_line(w)
        if line:
            report.warn(line)

    # ---- Arc
    a = report.section("arc")
    arc_app = ctx.find_app("Arc")
    a["app_found"] = bool(arc_app)
    a["app_version"] = read_app_version(arc_app)
    ast = arc_state(ctx, ctx.default_arc_dir)
    a.update(ast.as_dict())
    a["live_folder_found"] = os.path.isdir(ctx.default_arc_dir)
    a["boosts_cache_found"] = os.path.isdir(ctx.default_firestore_dir)
    if ast.running:
        running = True
        report.say("Arc is RUNNING (%s). Quit it before copy and before any step writes." % "; ".join(ast.reasons))
    else:
        report.say("Arc is not running%s." % (" (its lock file is stale)" if ast.lock == "stale" else ""))
    if a["live_folder_found"] or a["app_found"]:
        report.note("Arc's data is still on this Mac. Make a copy now (copy) and run Cra's own Arc import while "
                    "the 'Arc Safe Storage' Keychain item exists. This tool never touches the Keychain.")
        report.note("Easels and Notes live on Arc's servers and cannot be exported from files. Look at them in Arc "
                    "while it still works.")

    # ---- the Arc copy
    e = report.section("arc_copy")
    root = norm(args.export_root or ctx.default_export_root)
    names = list_copies(root)
    e["export_root_found"] = os.path.isdir(root)
    e["copies"] = len(names)
    e["newest"] = names[-1] if names else None
    copy = None
    if args.arc_copy or names:
        try:
            copy = locate_arc_copy(ctx, args.export_root, args.arc_copy)
        except Arc2CraError as err:
            e["problem"] = err.message
            fails.append("arc copy")
            report.say("Arc copy: %s." % err.message)
    if copy is not None:
        m = verify_manifest(copy.raw, full=args.verify_copy)
        e["manifest"] = m
        e["readable"] = bool(copy.readable and os.path.isdir(copy.readable))
        v, src = arc_app_version(ctx, copy)
        e["arc_version"] = v
        e["chromium_version"] = chromium_version_of_copy(copy)
        e["has_history"] = os.path.isfile(copy.history_db)
        e["has_archive"] = os.path.isfile(copy.archive_items)
        bad = (not m["present"]) or m.get("unreadable") or m["missing"] or m["mismatched"]
        if bad:
            fails.append("arc copy damaged")
        report.say("Arc copy: %d found, newest %s; manifest lists %d files, %d missing%s.%s"
                   % (len(names), copy.name or "(given with --arc-copy)", m["files_listed"], m["missing"],
                      (", %d hashed, %d differ" % (m["hashed"], m["mismatched"])) if args.verify_copy else "",
                      "" if m["present"] else " NO MANIFEST: make a new copy."))
    elif not names:
        report.say("Arc copy: none yet. Quit Arc and run copy.")

    # ---- disk
    d = report.section("disk")
    try:
        runs_root = runs_root_for(ctx, args.runs_root, cra.dir, args.export_root)
    except Arc2CraError as err:
        runs_root = None
        fails.append("runs folder")
        report.say("Runs folder: %s." % err.message)
    where = runs_root or ctx.home
    d["free_bytes"] = free_bytes(where)
    d["suggested_free_bytes"] = disk_estimate(cra, copy)
    d["enough"] = d["free_bytes"] >= d["suggested_free_bytes"]
    report.say("Disk: %d MB free where run folders go; the biggest step wants about %d MB.%s"
               % (d["free_bytes"] // (1024 * 1024), d["suggested_free_bytes"] // (1024 * 1024),
                  "" if d["enough"] else " NOT ENOUGH: free some space first."))

    # ---- earlier runs
    if runs_root:
        r = report.section("runs")
        runs = iter_runs(runs_root)
        by = collections.Counter(rec.get("status", "?") for _, rec in runs)
        r["total"] = len(runs)
        r["by_status"] = dict(by)
        if runs:
            report.say("Earlier runs of this tool: %d (%s)." % (len(runs), ", ".join("%d %s" % (n, s) for s, n in sorted(by.items()))))
        if by.get("swapping") or by.get("failed-after-swap"):
            fails.append("a run stopped after its swap")
            report.say("A run stopped after it began to change Cra's files. Its UNDO.txt has the undo command.")

    report.put("problems", len(fails))
    if running:
        return EXIT_BROWSER_RUNNING
    if fails:
        return EXIT_CHECK_FAILED
    if unsupported:
        return EXIT_UNSUPPORTED
    report.say("All set.")
    return EXIT_OK
