"""archive: the archived tabs past Cra's 1,500 cut, into Cra's archive.json. A dry run unless --go.

    arc2cra archive [--allow-calibration-drift] [--go] [shared flags]

Cra's own Arc import keeps Arc's newest 1,500 archived tabs (from Cra 1.0.1, the newest 10,000). This
adds the older ones Cra does not have yet (matched by exact address, as Cra's importer does), with
their icons, exactly as Cra's importer would have written them. Cra keeps up to 10,000, so after a
Cra 1.0.1 import there is usually nothing left to add.

What it does (the safety layer in safety.py does the backup, the browser checks and the swap):
  1. Refuses while Cra or Arc runs, and when archive.json.corrupt (or any .corrupt file) is there.
  2. Backs up archive.json, archive.json.bak and sidebar.json, and builds from the copies.
  3. Validates Cra's archive.json against the rules of Cra's decoder, and checks that it is in the
     byte layout Cra's own writer makes (else it refuses: it never re-encodes what Cra wrote).
  4. Rebuilds Cra's own import of the newest 1,500 with the same rules and compares (calibration).
     A difference refuses, unless you add --allow-calibration-drift (for example after renaming a
     space in Cra). If Cra's archive holds none of them, Cra's own import has not run: it refuses.
  5. Builds the new archive.json (every existing entry byte for byte unchanged, newest first, within
     the cap), validates it again, and the icon files Cra's importer would have added.
  6. --go: copies the icon files into Cra's Favicons folder (never over a file), then swaps
     archive.json in with one rename, reads it back and validates it once more.

Undo: `undo --run <folder>` puts archive.json and archive.json.bak back, moves the icon files the
run added aside (unless Cra changed them since), and moves a later archive.json.corrupt aside.

Counts only. Never an address, a title or a space name. The icon files are named after sites; they
live in the run folder's build/ (data, not a log).

There is also a no-code way: Cra's own importer, pointed at a scratch folder with CRA_ARC_DIR, can
do a second pass. This step is for when you want the checks and the undo.
"""

import collections
import os
import re

from . import _archive_rest as R
from . import versions
from .errors import CheckFailed, Refused, Unsupported
from .safety import require_regular_file
from .steps import Step, register

ICON_LINE = re.compile(r"^(host|tab)\t([0-9a-f]{64})\t([^/\x00\t\n]+\.png)$")
NEWER_IMPORT = ("Cra's own import brings up to 10,000 archived tabs from Cra 1.0.1, so this step usually finds "
                "little or nothing to add.")
NEWER_IMPORT_FULL = ("Cra keeps 10,000 archived tabs at most, and from Cra 1.0.1 its own import brings the newest "
                     "10,000. The older ones do not fit; there is nothing for this step to do.")


def _icon_lines(path):
    """[(kind, sha256, file name)] from the build's icons.tsv, each line checked."""
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f.read().splitlines():
            if not line:
                continue
            m = ICON_LINE.match(line)
            if not m or m.group(3).startswith("."):
                raise CheckFailed("icons.tsv in the build has a malformed line")
            out.append((m.group(1), m.group(2), m.group(3)))
    return out


@register
class ArchiveStep(Step):
    name = "archive"
    title = "Bring over the older archived tabs Cra's import left out"
    order = 20
    undo_also = ("archive.json.bak", "archive.json.corrupt")

    def add_arguments(self, parser):
        parser.add_argument("--allow-calibration-drift", action="store_true",
                            help="go on when Cra's own import of the newest entries differs from these rules (for "
                                 "example after you renamed a space in Cra)")

    def options(self, args):
        return collections.OrderedDict([("allow_calibration_drift", bool(args.allow_calibration_drift))])

    # ------------------------------------------------------------------ plan
    def plan(self, tx):
        cra, arc = tx.cra, tx.arc
        require_regular_file(arc.archive_items, "the Arc copy's archive (StorableArchiveItems.json)")
        require_regular_file(arc.sidebar, "the Arc copy's sidebar (StorableSidebar.json)")
        archive = tx.back_up(cra.archive_json)
        tx.back_up(cra.archive_json + ".bak", name="archive.json.bak", required=False)
        tx.back_up(cra.archive_json + ".corrupt", name="archive.json.corrupt", required=False)
        sidebar = tx.back_up(cra.sidebar_json)
        tx.add_input("Arc archive", arc.archive_items)
        tx.add_input("Arc sidebar", arc.sidebar)

        out = tx.build_path("archive")
        try:
            rep = R.build(arc.arc, archive, sidebar, cra.favicons_dir, out,
                          allow_calibration_drift=tx.options["allow_calibration_drift"])
        except R.NoImport:
            raise Unsupported("Cra's archive holds none of Arc's newest 1,500 archived tabs: Cra's own Arc import "
                              "has not run, or its archive was emptied. Nothing was changed.",
                              hint="Run Cra's own Arc import first (it brings the newest archived tabs), quit Cra, "
                                   "then run this again.")
        except R.Drift as e:
            raise Unsupported("%s. Nothing was changed." % e,
                              hint="If you renamed or removed a space in Cra since its import, add "
                                   "--allow-calibration-drift. Otherwise: " + versions.ISSUES_HINT)
        except R.OverCap as e:
            raise Unsupported("%s. Nothing was changed." % e,
                              hint=NEWER_IMPORT_FULL if versions.cra_import_brings_more(tx.cra_version) else None)
        except R.Refusal as e:
            raise Unsupported("archive.json is not in a state this tool covers: %s. Nothing was changed." % e,
                              hint="This check has no override. " + versions.ISSUES_HINT)
        tx.gate.structural("Cra's archive.json decoder rules and byte layout", True)
        built = os.path.join(out, "archive.json")
        icons_tsv = os.path.join(out, "icons.tsv")
        _icon_lines(icons_tsv)
        tx.add_input("built archive.json", built)
        tx.add_input("built icon list", icons_tsv)

        c, cal, o = rep["counts"], rep["calibration_newest"], rep["output"]
        mismatches = sum(v for k, v in cal.items() if k.startswith("mismatch:"))
        tx.counts.update(collections.OrderedDict([
            ("arc_entries", c.get("arc_entries", 0)), ("arc_entries_cra_keeps", c.get("arc_kept", 0)),
            ("older_than_the_cut", c.get("arc_older_than_cut", 0)),
            ("older_already_in_cra", c.get("older_already_in_cra", 0)), ("to_add", c.get("to_add", 0)),
            ("cra_entries_before", rep["existing_entries"]["count"]), ("cra_entries_after", o["entries"]),
            ("cap", R.CAP), ("icon_files_host", c.get("icon_files_host", 0)),
            ("icon_files_tab", c.get("icon_files_tab", 0)),
            ("added_with_space", sum(v for k, v in c.items() if k.startswith("added_by_cra_space:S"))),
            ("added_without_space", c.get("added_by_cra_space:none", 0)),
            ("calibration_matched", cal.get("matched", 0)), ("calibration_mismatches", mismatches),
            ("newest_not_in_cra", cal.get("arc_newest_not_in_cra", 0)),
            ("created_at_from", rep["created_at_source"]),
            ("existing_entries_byte_identical", rep["existing_entries"]["byte_identical_in_output"]),
            ("output_sha256", o["archive_sha256"]),
            ("recheck_baseline", {"archive_entries": o["entries"]}),
            ("cra_import_brings_it", versions.cra_import_brings_more(tx.cra_version)),
        ]))

    def describe(self, counts):
        c = counts
        lines = ["Arc's archive: %d entries Cra's import would read; %d are past the newest 1,500."
                 % (c["arc_entries_cra_keeps"], c["older_than_the_cut"]),
                 "Of those, %d are in Cra already and %d would be added. Cra's archive goes from %d to %d entries "
                 "(it keeps %d at most)." % (c["older_already_in_cra"], c["to_add"], c["cra_entries_before"],
                                            c["cra_entries_after"], c["cap"]),
                 "Icons: %d site icons and %d per-tab icons would be added." % (c["icon_files_host"],
                                                                                c["icon_files_tab"]),
                 "Calibration: %d of Cra's own imported entries rebuilt with these rules, %d differences."
                 % (c["calibration_matched"], c["calibration_mismatches"])]
        if c["newest_not_in_cra"]:
            lines.append("Note: %d of Arc's newest 1,500 are not in Cra (archived in Arc after Cra's import, or "
                         "removed in Cra). This step does not add those." % c["newest_not_in_cra"])
        if c.get("cra_import_brings_it"):
            lines.append(NEWER_IMPORT)
        if not c["to_add"]:
            lines.append("Nothing to add. --go would change nothing.")
        return lines

    # ------------------------------------------------------------------ apply
    def apply(self, tx):
        cra = tx.cra
        if not tx.counts.get("to_add"):
            return
        out = os.path.join(tx.build_dir, "archive")
        icons = _icon_lines(os.path.join(out, "icons.tsv"))
        skipped = 0
        if icons:
            tx.make_dir(cra.favicons_dir)
        for kind, digest, name in icons:
            src = os.path.join(out, "Favicons", name)
            target = os.path.join(cra.favicons_dir, name)
            if os.path.lexists(target):
                if kind == "host":
                    skipped += 1          # Cra has one now; its importer copies one only when there is none
                    continue
                raise Refused("a per-tab icon file the build adds exists already in Cra's Favicons; it was not "
                              "replaced")
            tx.create(src, target, mode=0o644, listed=True)
        tx.counts["host_icons_cra_had_meanwhile"] = skipped
        built = os.path.join(out, "archive.json")
        tx.install(built, cra.archive_json)
        back = tx.read_back(cra.archive_json)
        rep = R.check(back, favicon_dirs=[cra.favicons_dir])
        if rep["error_count"] or not rep["cra_byte_layout"] or rep["stats"].get("entries") != tx.counts["cra_entries_after"]:
            raise CheckFailed("archive.json as installed does not pass Cra's decoder rules")
        os.unlink(back)

    def recheck(self, ctx, cra, run_dir, record):
        if not os.path.isfile(cra.archive_json):
            return {"ok": True, "archive_json": "missing"}
        try:
            rep = R.check(cra.archive_json)
        except R.Refusal:
            return {"ok": False, "archive_json": "unreadable"}
        return collections.OrderedDict([("ok", rep["error_count"] == 0), ("decoder_rule_errors", rep["error_count"]),
                                        ("entries", rep["stats"].get("entries"))])

    def undo(self, ctx, run_dir, record, cra, go, report, options=None):
        from .undo import generic_undo

        def after(keep):
            rep = R.check(cra.archive_json)
            if rep["error_count"]:
                raise CheckFailed("the restored archive.json fails Cra's decoder rules (it is the backup)")
        return generic_undo(ctx, run_dir, record, cra, go, report, also=self.undo_also, after=after)
