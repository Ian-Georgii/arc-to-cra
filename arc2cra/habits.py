"""habits: the Arc settings Cra's import leaves out, one yes or no each. A dry run unless --go.

    arc2cra habits [--yes NAMES] [--no NAMES] [--blocker cra|ublock|both] [--channel new|stable] [--go]

Cra mirrors a dozen of Arc's switches (Peek, the Little Window hotkey, Tidy Tabs and other Max
features). Before 1.0.1 its import read none of them; from 1.0.1, with Settings ticked, it reads all
but folder previews and ChatGPT in the Command Bar. This reads your Arc preferences from the Arc copy
and proposes only the switches where Arc held an explicit value that differs from Cra's now. Nothing
is changed unless you answer it: --yes NAME to take Arc's value, --no NAME to keep Cra's. Names can
be given comma-separated, and each flag more than once. On Cra 1.0.1 and later, taking Arc's value
for little_window_on_option_command_click also sets Cra's one-time mark for that switch, without which
Cra 1.0.1 turns it on whatever settings.json holds.

Two more choices need you, because Arc's data cannot answer them:
  --blocker   asked only when Cra's own ad blocking and uBlock Origin are both on. "ublock" turns
              Cra's built-in lists off (only if uBlock Origin is on in every profile it loads in);
              "cra" changes nothing here (turn uBlock Origin off in Cra's Extensions settings
              yourself: this tool never edits extensions); "both" keeps both.
  --channel   Cra's update channel. "new" (Cra's default) gets builds the day they are made;
              "stable" only once they held up on new. Optional; never asked.

The update channel lives in macOS preferences (the dk.kildahl.cra domain), not in Cra's data folder.
Those preferences belong to the Cra on this Mac, so the step reads or changes them only when it works
on Cra's usual data folder. With --cra-dir naming another folder (a copy, for example), it does not
read them, and --channel is refused: the copy has no update channel of its own to change.

While a question is open the step stops with exit code 5 and lists every open question.

What it does (the safety layer in safety.py does the backup, the browser checks and the swap):
  1. Refuses while Cra or Arc runs.
  2. Backs up settings.json, and with --channel the whole dk.kildahl.cra preferences domain
     (`defaults export`).
  3. Edits settings.json as text, one line per key, every other byte as Cra wrote it; refuses a key
     that is not exactly one top-level line in Cra's layout. Checks that only those keys changed.
  4. Edits the preferences with every date kept exact, and checks that only updateChannel changed.
  5. --go: swaps settings.json in with one rename and reads it back; hands the preferences to
     macOS with `defaults import` (never a copy over the plist file) and reads them back.

Undo: `undo --run <folder>` puts back only the keys the run changed, keeping any other change made
since (if the file is still exactly as the run wrote it, the backed-up file goes back whole).
`undo --run <folder> --whole` puts the whole settings.json and preferences domain back.

Not moved: Arc's custom keyboard shortcuts (StorableKeyBindings.json). Their format is not known well
enough; the step counts them so you can set them again in Cra's Settings > Shortcuts.

Prints setting names, their on/off values, counts and hashes. Never another setting's value.
"""

import argparse
import collections
import os

from . import _settings_patch as SP
from . import _ubo_check as UBO
from . import estimates, versions
from .context import CRA_PREFS_DOMAIN, is_usual_cra_dir
from .errors import CheckFailed, ChoiceNeeded, Refused, Unsupported, UsageError
from .safety import (STATUS_UNDONE, atomic_install, copy_exclusive, create_new_file, make_private_dir,
                     refuse_if_running, refuse_symlink, require_regular_file, sha256_bytes, sha256_file, utc_iso,
                     utc_stamp, verify_sums, write_json_atomic, write_new_file, RUN_RECORD)
from .steps import Step, register

NAMES = tuple(h[0] for h in estimates.HABITS)
BLOCKER_CHOICES = ("cra", "ublock", "both")
PREFS_NAME = CRA_PREFS_DOMAIN + ".plist"
NEWER_IMPORT = ("Cra's own import brings all of these but folder_previews and chatgpt_in_command_bar from Cra 1.0.1, "
                "with Settings ticked, so this step usually finds little else. A difference in the others may be a "
                "change you made in Cra since; --no keeps it.")


def name_list(text):
    """argparse type: comma-separated habit names, each one known."""
    names = [n.strip() for n in (text or "").split(",") if n.strip()]
    bad = [n for n in names if n not in NAMES]
    if bad or not names:
        raise argparse.ArgumentTypeError("unknown habit name; known: %s" % ", ".join(NAMES))
    return names


def _joined(lists):
    names = sorted({n for group in (lists or []) for n in group})
    return ",".join(names) if names else None


def _split(text):
    return [n for n in (text or "").split(",") if n]


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _onoff(v):
    return "on" if v is True else "off" if v is False else "not set"


def arc_shortcut_count(path):
    """How many shortcuts Arc's StorableKeyBindings.json holds of your own (bindings with a key), or None."""
    from .readers import load_json_or_none
    root = load_json_or_none(path)
    if root is None:
        return None
    n, stack = 0, [root]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if "keyEquivalent" in o:
                n += 1
            stack.extend(v for v in o.values() if isinstance(v, (dict, list)))
        elif isinstance(o, list):
            stack.extend(v for v in o if isinstance(v, (dict, list)))
    return n


@register
class HabitsStep(Step):
    name = "habits"
    title = "Carry over the Arc settings Cra's import leaves out, one yes or no each"
    order = 50
    undo_options = ("whole",)

    def add_arguments(self, parser):
        parser.add_argument("--yes", metavar="NAMES", type=name_list, action="append",
                            help="take Arc's value for these settings (names from the dry run, comma-separated)")
        parser.add_argument("--no", metavar="NAMES", type=name_list, action="append",
                            help="keep Cra's value for these settings")
        parser.add_argument("--blocker", choices=BLOCKER_CHOICES,
                            help="when Cra's ad blocking and uBlock Origin are both on: keep cra, ublock, or both")
        parser.add_argument("--channel", choices=SP.UPDATE_CHANNELS,
                            help="set Cra's update channel (new: Cra's default; stable: only builds that held up)")

    def options(self, args):
        return collections.OrderedDict([("yes", _joined(args.yes)), ("no", _joined(args.no)),
                                        ("blocker", args.blocker), ("channel", args.channel)])

    # ------------------------------------------------------------------ plan
    def plan(self, tx):
        cra, arc, opts = tx.cra, tx.arc, tx.options
        yes, no = set(_split(opts["yes"])), set(_split(opts["no"]))
        if yes & no:
            raise UsageError("a setting is both --yes and --no: %s" % ", ".join(sorted(yes & no)))
        usual = is_usual_cra_dir(tx.ctx, cra.dir)
        if opts["channel"] and not usual:
            raise UsageError("--channel changes the update channel of the Cra on this Mac (it lives in macOS "
                             "preferences, not in a data folder), but --cra-dir names another folder. Nothing "
                             "was changed.",
                             hint="Leave --channel out here. To change the channel, run habits without --cra-dir, "
                                  "or set it in Cra's Settings.")
        prefs = estimates.arc_prefs(arc)
        if prefs is None:
            raise Unsupported("Arc's settings (its preferences file) are not in the Arc copy",
                              hint="Make a new copy with copy, with Arc quit.")
        tx.add_input("Arc settings", arc.prefs_plist)
        require_regular_file(cra.settings_json, "Cra's settings.json")
        backup = tx.back_up(cra.settings_json)
        data = _read(backup)
        try:
            settings = SP.load_settings(data)
        except SP.Refused as e:
            raise Unsupported("Cra's settings.json is not in a state this tool covers (%s)" % e,
                              hint="This check has no override. " + versions.ISSUES_HINT)
        tx.gate.structural("Cra's settings.json", True)
        newer = versions.cra_import_brings_more(tx.cra_version)

        # ---- habits
        rows, undecided, targets = [], [], collections.OrderedDict()
        for name, key, default, arc_keys in estimates.HABITS:
            if key in settings and not isinstance(settings[key], bool):
                raise Unsupported("%s in settings.json is not on or off; this tool does not cover that" % key)
            arc_v = estimates.arc_habit_value(prefs, arc_keys)
            cra_v = estimates.cra_habit_value(settings, key, default, newer)
            differs = arc_v is not None and arc_v != cra_v
            answer = "yes" if name in yes else "no" if name in no else None
            if differs and answer is None:
                undecided.append(name)
            if differs and answer == "yes":
                targets[key] = arc_v
            rows.append(collections.OrderedDict([("name", name), ("cra_key", key), ("arc", arc_v), ("cra", cra_v),
                                                 ("differs", differs), ("answer", answer)]))
        mark = estimates.LITTLE_WINDOW_MARK
        if newer and estimates.LITTLE_WINDOW_KEY in targets and settings.get(mark) is not True:
            if mark in settings and not isinstance(settings[mark], bool):
                raise Unsupported("%s in settings.json is not on or off; this tool does not cover that" % mark)
            targets[mark] = True      # else Cra 1.0.1 reads the switch as on, whatever the file holds

        # ---- ad blockers
        try:
            state = SP.blocker_state(settings)
        except SP.Refused as e:
            raise Unsupported("Cra's settings.json is not in a state this tool covers (%s)" % e)
        # From Cra 1.0.1 a tab container loads every Extensions folder a profile list names; so does an unknown Cra.
        ubo = UBO.check(cra.dir, containers_join_lists=newer or tx.cra_version is None)
        ubo_on = bool(ubo["found"] and (ubo["enabled_in"] or ubo["no_entry_in"]))
        two = bool(state["built_in_lists_on"] and ubo_on)
        blocker = opts["blocker"]
        if two and blocker is None:
            undecided.append("blocker")
        if blocker == "ublock":
            if not ubo["enabled_everywhere"]:
                raise Refused("uBlock Origin is not on in every Cra profile it loads in (tab containers count as "
                              "profiles), and --blocker ublock turns Cra's own ad blocking off. Nothing was changed.",
                              hint="Turn uBlock Origin on in Cra's Extensions settings (for a tab container, on "
                                   "Chrome's extensions page opened in one of its tabs), or choose --blocker cra or "
                                   "--blocker both.")
            if state["built_in_lists_on"]:
                for k in SP.BLOCKER_KEYS:
                    targets[k] = False

        # ---- update channel
        channel = opts["channel"]
        channel_now = None
        new_plist = None
        if channel:
            pbackup = tx.back_up_defaults(CRA_PREFS_DOMAIN)
            pdata = _read(pbackup)
            try:
                obj, _ = SP.load_plist(pdata)
            except SP.Refused as e:
                raise Unsupported("Cra's preferences are not in a state this tool covers (%s)" % e)
            channel_now = obj.get(SP.CHANNEL_KEY) if obj.get(SP.CHANNEL_KEY) in SP.UPDATE_CHANNELS else "new"
            if channel_now != channel:
                try:
                    new_plist = SP.patch_plist(pdata, {SP.CHANNEL_KEY: channel})
                except SP.Refused as e:
                    raise Unsupported("Cra's preferences cannot be changed safely (%s)" % e)
                rep = SP.check_plist(pdata, new_plist, {SP.CHANNEL_KEY: channel})
                if rep["problems"]:
                    raise CheckFailed("the new preferences fail their check: %s" % "; ".join(rep["problems"]))
        elif usual:
            channel_now = self._peek_channel(tx)

        shortcuts = arc_shortcut_count(arc.keybindings) if os.path.isfile(arc.keybindings) else None
        common = collections.OrderedDict([
            ("arc_settings_differences", sum(1 for r in rows if r["differs"])), ("habits", rows),
            ("two_blockers", two), ("cra_blocker_on", state["cra_blocker_on"]), ("ublock_origin_on", ubo_on),
            ("ublock_origin_on_everywhere", bool(ubo["enabled_everywhere"])), ("blocker_choice", blocker),
            ("channel_now", channel_now), ("channel_read", usual), ("arc_custom_shortcuts", shortcuts),
            ("settings_sync_state", os.path.isfile(os.path.join(cra.dir, "sync.json"))),
            ("cra_import_brings_it", newer)])

        if undecided:
            self._ask(tx, rows, undecided, two)

        # ---- build
        settings_changes = []
        if targets:
            try:
                new = SP.patch_settings(data, targets)
            except SP.Refused as e:
                raise Unsupported("settings.json cannot be changed safely (%s). Nothing was changed." % e,
                                  hint="Change it in Cra's Settings instead.")
            rep = SP.check_settings(data, new, targets)
            if rep["problems"]:
                raise CheckFailed("the new settings.json fails its check: %s" % "; ".join(rep["problems"]))
            settings_changes = [c["key"] for c in rep["changed"]]
            if new != data:
                out = tx.build_path("settings.json")
                write_new_file(out, new, 0o600)
                tx.add_input("built settings.json", out)
        if new_plist is not None:
            out = tx.build_path("preferences.plist")
            write_new_file(out, new_plist, 0o600)
            tx.add_input("built preferences", out)

        tx.counts.update(common)
        tx.counts.update(collections.OrderedDict([
            ("settings_keys", settings_changes), ("settings_targets", dict(targets)),
            ("channel_after", channel or channel_now), ("preferences_change", new_plist is not None),
            ("changes", len(settings_changes) + (1 if new_plist is not None else 0))]))

    def _peek_channel(self, tx):
        """Cra's update channel now, read with `defaults export` into the run folder and deleted again.
        Only called for Cra's usual data folder (see the module docstring)."""
        tmp = os.path.join(tx.run, ".channel-peek.plist")
        try:
            if not tx.ctx.defaults.export(CRA_PREFS_DOMAIN, tmp):
                return None
            obj, _ = SP.load_plist(_read(tmp))
            v = obj.get(SP.CHANNEL_KEY)
            return v if v in SP.UPDATE_CHANNELS else "new"
        except (OSError, SP.Refused):
            return None
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)

    def _ask(self, tx, rows, undecided, two):
        report = tx.report
        questions = []
        for r in rows:
            if r["name"] in undecided:
                questions.append(collections.OrderedDict([("name", r["name"]), ("arc", r["arc"]), ("cra", r["cra"])]))
        if report is not None:
            report.put("choices", collections.OrderedDict([("settings", questions),
                                                           ("blocker", "blocker" in undecided)]))
            if questions:
                report.say("%d Arc setting(s) differ from Cra's. Answer each with --yes NAME (take Arc's) or "
                           "--no NAME (keep Cra's):" % len(questions))
                for q in questions:
                    report.say("  %s: Arc %s, Cra %s. %s" % (q["name"], _onoff(q["arc"]), _onoff(q["cra"]),
                                                             estimates.HABIT_LABELS.get(q["name"], "")))
            if "blocker" in undecided:
                report.say("Two ad blockers are on: Cra's own lists and uBlock Origin. Keep one: --blocker ublock "
                           "(turns Cra's lists off), --blocker cra (then turn uBlock Origin off in Cra's Extensions "
                           "settings yourself), or --blocker both.")
        raise ChoiceNeeded("%d choice(s) needed before this step can go on; nothing was changed" % len(undecided),
                           hint="Run it again with an answer for each (see the lines above).")

    def describe(self, counts):
        c = counts
        lines = []
        diffs = [r for r in c["habits"] if r["differs"]]
        if diffs:
            lines.append("Arc settings that differ from Cra's: %d." % len(diffs))
            for r in diffs:
                lines.append("  %s: Arc %s, Cra %s; your answer: %s." % (r["name"], _onoff(r["arc"]), _onoff(r["cra"]),
                                                                       r["answer"]))
        else:
            lines.append("No Arc setting differs from Cra's.")
        if c.get("cra_import_brings_it"):
            lines.append(NEWER_IMPORT)
        if estimates.LITTLE_WINDOW_MARK in c["settings_keys"]:
            lines.append("Also sets %s, so Cra keeps little_window_on_option_command_click as answered."
                         % estimates.LITTLE_WINDOW_MARK)
        if c["two_blockers"]:
            lines.append("Ad blockers: both on; your choice: %s." % c["blocker_choice"])
            if c["blocker_choice"] == "cra":
                lines.append("  Turn uBlock Origin off in Cra's Extensions settings (this tool does not change "
                             "extensions).")
        if not c.get("channel_read", True):
            lines.append("Update channel: not read. It belongs to the Cra on this Mac, and --cra-dir names another "
                         "folder.")
        elif c["channel_now"] is not None or c["channel_after"]:
            lines.append("Update channel: %s now%s." % (c["channel_now"] or "unknown",
                                                       "" if c["channel_after"] == c["channel_now"]
                                                       else ", %s after" % c["channel_after"]))
        if c["arc_custom_shortcuts"]:
            lines.append("Arc has %d keyboard shortcut(s) of your own. They are not moved; set them again in Cra's "
                         "Settings > Shortcuts." % c["arc_custom_shortcuts"])
        if c["settings_sync_state"] and c["settings_keys"]:
            lines.append("Note: Cra keeps settings-sync state. If sync is on, these settings reach your other Macs "
                         "too, as a change in Settings would. The update channel stays this Mac's own.")
        lines.append("Changes: %d setting(s) in settings.json%s." % (len(c["settings_keys"]),
                                                                    ", and the update channel"
                                                                    if c["preferences_change"] else ""))
        if not c["changes"]:
            lines.append("Nothing to change. --go would change nothing.")
        return lines

    # ------------------------------------------------------------------ apply
    def apply(self, tx):
        cra = tx.cra
        targets = tx.counts.get("settings_targets") or {}
        built = os.path.join(tx.build_dir, "settings.json")
        if os.path.isfile(built):
            tx.install(built, cra.settings_json)
            back = tx.read_back(cra.settings_json)
            rep = SP.check_settings(_read(tx.backup.path("settings.json")), _read(back), targets)
            os.unlink(back)
            if rep["problems"]:
                raise CheckFailed("settings.json as installed fails its check: %s" % "; ".join(rep["problems"]))
        plist = os.path.join(tx.build_dir, "preferences.plist")
        if os.path.isfile(plist):
            tx.import_defaults(CRA_PREFS_DOMAIN, plist)
            after = os.path.join(tx.run, "readback-preferences.plist")
            if not tx.ctx.defaults.export(CRA_PREFS_DOMAIN, after):
                raise CheckFailed("the preferences could not be read back after the import")
            try:
                rep = SP.check_plist(_read(tx.backup.path(PREFS_NAME)), _read(after),
                                     {SP.CHANNEL_KEY: tx.counts["channel_after"]})
            finally:
                os.unlink(after)
            if rep["problems"]:
                raise CheckFailed("the preferences as imported fail their check: %s" % "; ".join(rep["problems"]))
        if tx.report is not None and tx.counts.get("changes"):
            tx.report.say("Open Cra and look at the settings you chose; they show the new values.")

    # ------------------------------------------------------------------ undo
    def undo(self, ctx, run_dir, record, cra, go, report, options=None):
        return habits_undo(ctx, run_dir, record, cra, go, report, whole=bool((options or {}).get("whole")))


def habits_undo(ctx, run_dir, record, cra, go, report, whole=False):
    """Put back what a habits run changed. Default: only the keys it changed, as backed up (absent stays
    absent), other changes made since kept; if a file is still exactly as the run wrote it, the backed-up
    file goes back whole. whole: settings.json and the preferences domain go back whole."""
    from .undo import undo_go_command
    backup_dir = os.path.join(run_dir, "backup")
    sums = verify_sums(backup_dir)
    if sums["bad"]:
        raise CheckFailed("the backup does not match its SHA256SUMS (%d file(s)); nothing was changed"
                          % len(sums["bad"]))
    refuse_if_running(ctx, cra.dir)
    counts = record.get("counts") or {}
    keys = [k for k in (counts.get("settings_keys") or []) if isinstance(k, str)]
    actions = record.get("actions") or []
    installed = next((a for a in actions if a.get("kind") == "installed" and a.get("backup") == "settings.json"), None)
    imported = next((a for a in actions if a.get("kind") == "defaults_imported"), None)
    out = collections.OrderedDict()

    # settings.json
    s_new, s_what = None, "not changed by the run"
    if installed:
        refuse_symlink(cra.settings_json, "settings.json")
        orig = _read(os.path.join(backup_dir, "settings.json"))
        live = _read(cra.settings_json) if os.path.isfile(cra.settings_json) else None
        if live is None:
            s_new, s_what = orig, "whole file back (it is missing now)"
        elif live == orig:
            s_what = "already as backed up"
        elif whole or sha256_bytes(live) == installed.get("after_sha256"):
            s_new, s_what = orig, "whole file back"
        else:
            try:
                reverted = SP.revert_settings(live, orig, keys)
            except SP.Refused as e:
                raise Unsupported("settings.json cannot be put back key by key (%s); nothing was changed" % e,
                                  hint="Add --whole to put the whole backed-up file back (later changes are lost).")
            rep = SP.check_settings(live, reverted, dict((k, True) for k in keys), expect="any")
            if rep["problems"]:
                raise CheckFailed("putting the keys back would change more than them; nothing was changed")
            if reverted == live:
                s_what = "the run's keys already as backed up"
            else:
                s_new, s_what = reverted, "the run's %d key(s) back, later changes kept" % len(keys)
    out["settings_json"] = s_what

    # the preferences domain
    p_new, p_what = None, "not changed by the run"
    if imported:
        orig_p = os.path.join(backup_dir, imported.get("backup") or PREFS_NAME)
        tmp = os.path.join(run_dir, ".undo-live.plist")
        if os.path.lexists(tmp):
            os.unlink(tmp)
        try:
            if not ctx.defaults.export(CRA_PREFS_DOMAIN, tmp):
                raise Refused("defaults export of Cra's preferences failed; nothing was changed")
            live_p = _read(tmp)
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        orig_bytes = _read(orig_p)
        if whole:
            same = _canonical(live_p) == _canonical(orig_bytes)
            if not same:
                p_new, p_what = orig_bytes, "whole domain back"
            else:
                p_what = "already as backed up"
        else:
            try:
                reverted = SP.revert_plist(live_p, orig_bytes, [SP.CHANNEL_KEY])
            except SP.Refused as e:
                raise Unsupported("Cra's preferences cannot be put back key by key (%s); nothing was changed" % e,
                                  hint="Add --whole to put the whole backed-up domain back.")
            if reverted == live_p:
                p_what = "updateChannel already as backed up"
            else:
                p_new, p_what = reverted, "updateChannel back, the rest as it is now"
    out["preferences"] = p_what
    report.put("counts", out)
    report.say("settings.json: %s." % s_what)
    report.say("Cra's preferences: %s." % p_what)
    if s_new is None and p_new is None:
        report.say("Nothing to undo.")
        return 0
    if not go:
        line = undo_go_command(ctx, run_dir, cra.dir, {"whole": whole})
        report.say("DRY RUN: nothing changed. To undo, quit Cra and run:")
        report.say("  " + line)
        report.put("go_command", line)
        return 0

    refuse_if_running(ctx, cra.dir)
    keep = make_private_dir(os.path.join(run_dir, "rolled-back-" + utc_stamp(ctx.now())))
    if s_new is not None:
        src = write_new_file(os.path.join(keep, "settings.json.undo"), s_new, 0o600)
        want = sha256_file(src)
        if os.path.isfile(cra.settings_json):
            copy_exclusive(cra.settings_json, os.path.join(keep, "settings.json"))
            before = sha256_file(cra.settings_json)

            def guard():
                refuse_if_running(ctx, cra.dir)
                if sha256_file(cra.settings_json) != before:
                    raise Refused("settings.json changed meanwhile; it was not replaced")
            atomic_install(src, cra.settings_json, want, mode=None, guard=guard)
        else:
            create_new_file(src, cra.settings_json, want, mode=0o644, guard=lambda: refuse_if_running(ctx, cra.dir))
    if p_new is not None:
        src = write_new_file(os.path.join(keep, "preferences.undo.plist"), p_new, 0o600)
        refuse_if_running(ctx, cra.dir)
        if not ctx.defaults.import_(CRA_PREFS_DOMAIN, src):
            raise CheckFailed("defaults import failed: the preferences were not put back"
                              + (" (settings.json was)" if s_new is not None else ""))
        check = os.path.join(keep, "preferences.after.plist")
        if not ctx.defaults.export(CRA_PREFS_DOMAIN, check) or _canonical(_read(check)) != _canonical(p_new):
            raise CheckFailed("the preferences do not read back as put back")
    record["status"] = STATUS_UNDONE
    record["undone_utc"] = utc_iso(ctx.now())
    record["undo_kept_in"] = keep
    record["undo_kind"] = "whole" if whole else "keys"
    write_json_atomic(os.path.join(run_dir, RUN_RECORD), record)
    report.put("rolled_back_folder", keep)
    report.say("Undone. What was there before the undo is kept in: %s" % ctx.tilde(keep))
    return 0


def _canonical(data):
    """A hash of a plist's content whatever its byte layout (for comparing exports)."""
    import plistlib
    try:
        obj = plistlib.loads(data)
    except Exception:
        return sha256_bytes(data)
    return sha256_bytes(plistlib.dumps(obj, fmt=plistlib.FMT_XML, sort_keys=True))
