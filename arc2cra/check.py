"""`check`: what did Cra's own Arc import miss? Counts only. Writes nothing.

    arc2cra check [--include-search] [--cra-dir DIR] [--cra-app APP] [--arc-copy DIR] [--export-root DIR] [--json]

Reads the Arc copy (made by `copy`) and Cra's data folder. Cra must be quit, so its databases are
settled; they are opened read-only. Arc may run: only the copy is read.

It prints counts only:
- per writing step, what it would bring: history pages and visits Cra lacks, archived tabs past
  the 1,500 cut that Cra lacks, Cmd-T picks Cra lacks (within its 500 cap), page icons, and the Arc
  habits that differ from Cra's settings;
- whether Cra's own import ran (typed addresses in history.json);
- on Cra 1.0.1 and later, that its own import brings what archive, cmdt and habits add, so those
  usually find little or nothing;
- on Cra 1.0.2 and later, that its own import brings everything, so this tool is usually not needed (and no
  suggested order: the writing steps refuse there);
- two ad blockers on at once, two password managers at once;
- site permissions, zoom levels and app approvals in Arc and in Cra (counts by kind; never merged:
  a hand-edited Chromium Preferences file can reset a whole profile);
- whether Arc's hidden Chromium bookmarks are a one-day import you never used;
- partitioned (embedded) and expired cookies Cra's import leaves behind by design;
- the coming auto-archive wave of imported Today tabs;
and ends with a suggested order for the writing steps. Each suggested command carries the --cra-dir,
--cra-app, --arc-copy and --export-root given to check, so it aims at the same folders.
"""

from . import estimates, versions
from .context import CraData, locate_arc_copy
from .errors import EXIT_OK, Unsupported
from .readers import arc_import_recorded, auto_archive_wave, typed_addresses, wave_line
from .safety import norm, refuse_if_running, shell_line, tool_command
from .steps import STEP_MODULES, get_step, load_steps

#: Suggested order. History first: icons only map pages that are in Cra's History.
ORDER = ("history", "archive", "cmdt", "icons", "habits")
LABELS = {"icons": "optional, cosmetic (shows on the History page only)"}
#: Said under these steps on Cra 1.0.1 and later, whose own Arc import brings the same.
NEWER_IMPORT = {
    "archive": "Cra's own import brings up to 10,000 archived tabs from Cra 1.0.1, so this usually finds little "
               "or nothing.",
    "cmdt": "Cra's own import brings Arc's Cmd-T memory from Cra 1.0.1, so this usually finds little or nothing.",
    "habits": "Cra's own import brings all but folder_previews and chatgpt_in_command_bar from Cra 1.0.1 (with "
              "Settings ticked), so this usually finds little else.",
}


def n_of(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def add_arguments(parser):
    parser.add_argument("--include-search", action="store_true",
                        help="count Arc's search picks too for the cmdt step (off by default)")


def _step_estimate(name, ctx, cra, arc, args, newer=False):
    step = get_step(name)
    if step is not None:
        try:
            got = step.estimate(ctx, cra, arc)
        except Exception:
            got = None
        if got is not None:
            return estimates.json_safe(got)
    fn = estimates.BUILT_IN[name]
    if name == "cmdt":
        return fn(cra, arc, include_search=args.include_search)
    if name == "habits":
        return fn(cra, arc, cra_1_0_1=newer)
    return fn(cra, arc)


def _line(name, e, newer=False):
    if not e.get("available"):
        return "%s: not counted (%s)." % (name, e.get("reason", "unreadable"))
    if name == "history":
        return ("history: %d of Arc's %d pages and %d of its %d visits are not in Cra."
                % (e["urls_not_in_cra"], e["arc_urls"], e["visits_not_in_cra"], e["arc_visits"]))
    if name == "archive":
        return ("archive: %d archived tabs are past the %s; %d of them are missing from Cra%s."
                % (e["older_than_the_1500_cut"], "newest 1,500" if newer else "1,500 Cra's import keeps",
                   e["missing"], "" if e["fits_under_cap"] else " (more than Cra's 10,000 cap)"))
    if name == "cmdt":
        return ("cmdt: %d Cmd-T picks read; %d usable keys, %d already in Cra; %d would be added (Cra keeps %d at most)."
                % (e["arc_picks"], e["usable_keys"], e["keys_cra_has"], e["would_add"], e["cap"]))
    if name == "icons":
        return ("icons: %d of Arc's page icons could be added now, %d after the history step."
                % (e["addable_now"], e["addable_after_history_step"]))
    if name == "habits":
        return "habits: %s differ from Cra's." % n_of(e["differences"], "Arc setting")
    work = e.get("work")
    return "%s: %s" % (name, "nothing to do" if not work else "%s to bring over" % work)


def suggested_argv(name, args, cra, arc):
    """A step's dry-run command with the folders check itself was given, so the suggestion aims at the
    same Cra folder and the same Arc copy. Flags left out on check stay out (the step's defaults apply)."""
    argv = [name]
    if args.cra_dir:
        argv += ["--cra-dir", cra.dir]
    if args.cra_app:
        argv += ["--cra-app", norm(args.cra_app)]
    if args.arc_copy:
        argv += ["--arc-copy", arc.run_dir or arc.raw]
    elif args.export_root:
        argv += ["--export-root", norm(args.export_root)]
    if name == "cmdt" and args.include_search:
        argv.append("--include-search")
    return argv


def run(ctx, args, report):
    cra = CraData(norm(args.cra_dir or ctx.default_cra_dir))
    if not cra.exists():
        raise Unsupported("Cra's data folder was not found", hint="Open Cra once and quit it, or pass --cra-dir.")
    refuse_if_running(ctx, cra.dir, check_arc=False)
    arc = locate_arc_copy(ctx, args.export_root, args.arc_copy)
    report.put("arc_copy", arc.name)
    report.say("Reading the Arc copy %s and Cra's data folder (read-only). Counts only."
               % (arc.name or "given with --arc-copy"))
    load_steps()
    found = versions.cra_app_version(ctx, args.cra_app)
    newer = versions.cra_import_brings_more(found)
    everything = found not in versions.TESTED_CRA_VERSIONS and versions.cra_import_brings_all(found)
    if everything:
        report.say(versions.CRA_BRINGS_ALL + " " + versions.USE_CRA_IMPORT)

    # ---- Cra's own import first
    total, typed = typed_addresses(cra)
    recorded = arc_import_recorded(cra)
    imp = report.section("cra_import")
    imp["typed_addresses"] = typed
    imp["arc_recorded"] = recorded
    imp["ran"] = bool(recorded) or bool(typed)
    imp["brings_archive_cmdt_habits"] = newer
    imp["brings_everything"] = everything
    if not imp["ran"]:
        report.warn("No sign that Cra's own Arc import ran. Run it first: it alone brings spaces, tabs, passwords "
                    "and cookies. Then run check again.")

    # ---- per step
    steps = report.section("steps")
    report.say("")
    report.say("What each step would bring:")
    for name in ORDER:
        e = _step_estimate(name, ctx, cra, arc, args, newer)
        steps[name] = e
        label = LABELS.get(name)
        report.say("  " + _line(name, e, newer) + (" [%s]" % label if label else ""))
        if newer and name in NEWER_IMPORT:
            e["cra_import_brings_it"] = True
            report.say("    " + NEWER_IMPORT[name])

    # ---- extras
    x = report.section("extras")
    b = estimates.blockers(cra)
    x["blockers"] = b
    if b["two_blockers"]:
        report.warn("Two ad blockers are on: Cra's own and uBlock Origin. Keep one (the habits step asks which).")
    p = estimates.password_managers(cra)
    x["password_managers"] = p
    if p["two_password_managers"]:
        report.warn("Two password managers are on: %d passwords in Cra's own store, and the iCloud Passwords "
                    "extension. Pick one; check the other has your logins before you turn it off."
                    % p["cra_saved_passwords"])
    perms = estimates.permissions(cra, arc)
    x["site_settings"] = perms
    a = perms.get("arc") or {}
    if a:
        n = sum(v["allow"] + v["block"] for v in a["permissions"].values())
        report.say("Site settings in Arc: %s, %s, %s. They are not moved on purpose: a hand-edited Preferences "
                   "file can reset a whole Chromium profile. Cra asks again as you browse."
                   % (n_of(n, "permission decision"), n_of(a["zoom_levels"], "zoom level"),
                      n_of(a["apps_allowed_to_open"], "app approval")))
    bm = estimates.bookmarks(arc)
    x["hidden_bookmarks"] = bm
    if bm.get("available") and bm["bookmarks"]:
        report.say("Arc's hidden Chromium bookmarks: %s in %s, %d also in your Arc sidebar: %s."
                   % (n_of(bm["bookmarks"], "bookmark"), n_of(bm["folders"], "folder"), bm["also_in_arc_sidebar"],
                      bm["verdict"]))
        report.note("copy --readable writes them as chromium-bookmarks.html. Cra's bookmarks-file import would put "
                    "them all into one new space, every one pinned. Keep the file instead if you never used them.")
    ck = estimates.cookies_left_behind(arc, ctx.now())
    x["cookies"] = ck
    if ck.get("available"):
        report.say("Cookies in Arc: %d; %d are partitioned (inside embedded frames) and %d expired. Cra's import "
                   "leaves those out by design; at worst an embed asks you to sign in once."
                   % (ck["total"], ck["partitioned"], ck.get("expired", 0)))
    w = auto_archive_wave(cra, ctx.now().timestamp())
    x["auto_archive_wave"] = w
    line = wave_line(w)
    if line:
        report.warn(line)

    # ---- order
    order = []
    for name in ORDER if not everything else ():          # on Cra 1.0.2 and later every writing step refuses
        e = steps[name]
        if e.get("available") and e.get("work"):
            if newer and name == "archive" and not e.get("fits_under_cap"):
                continue      # Cra's own import filled the archive; the step would refuse over the cap
            order.append(name)
    report.put("suggested_order", order)
    commands = [shell_line(tool_command(ctx, *suggested_argv(name, args, cra, arc)), ctx.home) for name in order]
    report.put("suggested_commands", commands)
    report.say("")
    if order:
        report.say("Suggested order (one at a time, each a dry run first; quit Cra before each):")
        for i, (name, line) in enumerate(zip(order, commands), 1):
            label = LABELS.get(name)
            report.say("  %d. %s%s" % (i, line, "   (%s)" % label if label else ""))
        missing = [n for n in order if n not in STEP_MODULES or get_step(n) is None]
        if missing:
            report.note("Not in this version yet: %s." % ", ".join(missing))
    elif everything:
        report.say("No steps to suggest on this Cra: its own import brings it all.")
    else:
        report.say("Nothing left to bring over.")
    report.say("After the next Cra update, run recheck.")
    return EXIT_OK
