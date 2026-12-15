"""`recheck`: after a Cra update, is everything still there? Reads Cra's data; changes nothing in it.

    arc2cra recheck [--record] [--cra-dir DIR] [--cra-app APP] [--runs-root DIR] [--json]

Cra updates often, and its engine may change. This checks, with Cra quit:
- Cra's version now, and the version of the last run that changed something;
- no .corrupt file (Cra sets a file it cannot read aside under that name and starts it empty);
- the visit floor: the visits in Cra's History older than a fixed moment. The history step records
  that number when it runs (visit-floor.json in its run folder). Cra's engine keeps old visits only
  because of its no-expiry patch; if the count falls, either you cleared history, or the engine
  lost that patch and is deleting visits older than 90 days. Then recheck exits 1;
- archived tabs and Cmd-T picks now, against what each step's run recorded (a lower count is only
  reported: Cra changes these files as you use it).

--record writes a new floor into a run folder of its own (<runs root>/<date>/recheck/<time>/), for
example after you checked in Cra that your old history is there.
"""

import collections
import datetime
import os

from . import __version__, TOOL_NAME
from .context import CraData
from .errors import EXIT_CHECK_FAILED, EXIT_OK, Unsupported
from .readers import load_json_or_none
from .safety import (HotJournal, create_run_folder, iter_runs, leftovers, norm, open_ro, refuse_if_running,
                     runs_root_for, utc_iso, write_json_atomic, RUN_RECORD, UNDOABLE)
from .steps import get_step, load_steps
from .versions import TESTED_CRA_VERSIONS, cra_app_version

FLOOR_FILE = "visit-floor.json"
FLOOR_DAYS = 90
CHROME_EPOCH = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc)


def add_arguments(parser):
    parser.add_argument("--record", action="store_true",
                        help="write a new visit floor (in a run folder of its own) after the checks")


def chrome_us(dt):
    return int((dt - CHROME_EPOCH).total_seconds() * 1000000)


def visits_before(history_db, cutoff_us):
    """Visits in a History file older than cutoff_us (Chromium time). Read-only."""
    con = open_ro(history_db)
    try:
        return con.execute("SELECT COUNT(*) FROM visits WHERE visit_time < ?", (cutoff_us,)).fetchone()[0]
    finally:
        con.close()


def record_floor(ctx, run_dir, history_db, days=FLOOR_DAYS):
    """Write <run_dir>/visit-floor.json: how many visits are older than `days` days now.

    The history step calls this after its swap and read-back, with the live History (Cra quit)."""
    cutoff = ctx.now() - datetime.timedelta(days=days)
    floor = collections.OrderedDict([
        ("kind", "history-visit-floor"), ("tool", TOOL_NAME), ("tool_version", __version__),
        ("recorded_utc", utc_iso(ctx.now())), ("cutoff_utc", utc_iso(cutoff)), ("cutoff_us", chrome_us(cutoff)),
        ("visits_before_cutoff", visits_before(history_db, chrome_us(cutoff)))])
    write_json_atomic(os.path.join(run_dir, FLOOR_FILE), floor)
    return floor


def newest_floor(runs_root):
    best = None
    for path, rec in iter_runs(runs_root):
        f = load_json_or_none(os.path.join(path, FLOOR_FILE))
        if isinstance(f, dict) and f.get("kind") == "history-visit-floor" and isinstance(f.get("cutoff_us"), int) \
                and isinstance(f.get("visits_before_cutoff"), int):
            if best is None or f.get("recorded_utc", "") >= best[1].get("recorded_utc", ""):
                best = (path, f)
    return best


def _count_json(path, key=None):
    data = load_json_or_none(path)
    if key is None:
        return len(data) if isinstance(data, list) else None
    inner = data.get(key) if isinstance(data, dict) else None
    return len(inner) if isinstance(inner, dict) else None


def run(ctx, args, report):
    cra = CraData(norm(args.cra_dir or ctx.default_cra_dir))
    if not cra.exists():
        raise Unsupported("Cra's data folder was not found", hint="Pass --cra-dir if it is somewhere else.")
    refuse_if_running(ctx, cra.dir, check_arc=False)
    runs_root = runs_root_for(ctx, args.runs_root, cra.dir)
    load_steps()
    failed = False

    # ---- versions
    v = report.section("versions")
    now_version = cra_app_version(ctx, args.cra_app)
    applied = [(p, r) for p, r in iter_runs(runs_root) if r.get("status") in UNDOABLE + ("undone",)]
    last_version = applied[-1][1].get("cra_app_version") if applied else None
    v["cra_now"] = now_version
    v["cra_at_last_run"] = last_version
    v["tested"] = now_version in TESTED_CRA_VERSIONS
    if last_version and now_version != last_version:
        report.say("Cra was updated since the last run: %s, then %s." % (last_version, now_version))
    else:
        report.say("Cra version: %s." % (now_version or "not found"))
    if not v["tested"]:
        report.warn("This Cra version is not one this tool was tested with; recheck still reads, but writing steps "
                    "will refuse unless you add --allow-untested-versions.")

    # ---- .corrupt files
    corrupt = [n for n in leftovers(cra.dir, cra.JSON_STORES) if n.endswith(".corrupt")]
    report.put("corrupt_files", len(corrupt))
    if corrupt:
        failed = True
        report.say("FOUND %d .corrupt file(s) in Cra's folder: Cra could not read a file and started it empty. "
                   "The run folder's backup and UNDO.txt can put the last good one back." % len(corrupt))
    else:
        report.say("No .corrupt files.")

    # ---- the visit floor
    h = report.section("history")
    if os.path.isfile(cra.history_db):
        try:
            cutoff = chrome_us(ctx.now() - datetime.timedelta(days=FLOOR_DAYS))
            h["visits_older_than_90_days"] = visits_before(cra.history_db, cutoff)
            floor = newest_floor(runs_root)
            if floor:
                path, f = floor
                now_count = visits_before(cra.history_db, f["cutoff_us"])
                h["floor_recorded_utc"] = f.get("recorded_utc")
                h["floor_cutoff_utc"] = f.get("cutoff_utc")
                h["floor"] = f["visits_before_cutoff"]
                h["now_before_cutoff"] = now_count
                h["floor_holds"] = now_count >= f["visits_before_cutoff"]
                if h["floor_holds"]:
                    report.say("Old visits: %d before the recorded moment (the floor was %d). They are still there."
                               % (now_count, f["visits_before_cutoff"]))
                else:
                    failed = True
                    report.say("OLD VISITS FELL: %d before the recorded moment, the floor was %d. Either you cleared "
                               "history, or Cra's engine no longer keeps visits older than 90 days. Do not merge "
                               "again until you know which; the history step's backup still holds them."
                               % (now_count, f["visits_before_cutoff"]))
            else:
                h["floor_holds"] = None
                report.say("Old visits: %d older than 90 days. No floor recorded yet (the history step records "
                           "one; or use --record)." % h["visits_older_than_90_days"])
        except HotJournal:
            failed = True
            h["readable"] = False
            report.say("History has unfinished changes (hot journal). Start Cra, quit it, and run recheck again.")
    else:
        h["readable"] = False
        report.say("No History in Cra's folder.")

    # ---- archive and picks, and any step's own recheck
    c = report.section("counts")
    c["archive_entries"] = _count_json(cra.archive_json)
    c["cmdt_picks"] = _count_json(cra.commandbar_json, "queriesToSelected")
    report.say("Archived tabs now: %s. Cmd-T picks now: %s." % (c["archive_entries"], c["cmdt_picks"]))
    steps = report.section("steps")
    for path, rec in reversed(applied):
        name = rec.get("step")
        if name in steps or rec.get("status") == "undone":
            continue
        step = get_step(name)
        got = step.recheck(ctx, cra, path, rec) if step is not None else None
        base = (rec.get("counts") or {}).get("recheck_baseline")
        entry = collections.OrderedDict([("run", path)])
        if isinstance(got, dict):
            entry.update(got)
            if got.get("ok") is False:
                failed = True
        if isinstance(base, dict):
            entry["baseline"] = base
            lower = [k for k, n in base.items() if isinstance(n, int) and isinstance(c.get(k), int) and c[k] < n]
            entry["lower_than_baseline"] = lower
            if lower:
                report.say("%s: %s lower than right after the run (Cra changes these as you use it; check that "
                           "this is expected)." % (name, ", ".join(lower)))
        steps[name] = entry

    if args.record and os.path.isfile(cra.history_db) and not failed:
        run_dir = create_run_folder(ctx, runs_root, "recheck")
        write_json_atomic(os.path.join(run_dir, RUN_RECORD), collections.OrderedDict([
            ("tool", TOOL_NAME), ("tool_version", __version__), ("step", "recheck"), ("mode", "record"),
            ("status", "recorded"), ("created_utc", utc_iso(ctx.now())), ("cra_dir", cra.dir),
            ("cra_app_version", now_version)]))
        f = record_floor(ctx, run_dir, cra.history_db)
        report.put("recorded_floor", f["visits_before_cutoff"])
        report.put("run_folder", run_dir)
        report.say("Recorded a new floor: %d visits older than 90 days. Run folder: %s"
                   % (f["visits_before_cutoff"], ctx.tilde(run_dir)))
    elif args.record:
        report.say("No new floor recorded (a check failed, or there is no History).")
    return EXIT_CHECK_FAILED if failed else EXIT_OK
