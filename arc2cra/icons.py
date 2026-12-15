"""icons: Arc's site icons into Cra's Favicons database. Optional, cosmetic (shows on the History page only).

    arc2cra icons [--go] [shared flags]

Chromium keeps a page's small icon in its Favicons database. Cra's History page (Cmd-Y) shows them
next to each entry; nothing else in Cra reads Arc's. This adds Arc's icons for pages that are in
Cra's History (so run the history step first) and that Cra has no icon for yet. Cra's own icons
always win. It is the biggest file this tool touches, for a small gain: skip it if you like.

What it does (the safety layer in safety.py does the backup, the browser checks and the swap):
  1. Refuses while Cra or Arc runs, when Favicons-journal or Favicons-wal is not empty, and when
     History has a hot journal or a non-empty -wal.
  2. Checks that Arc's and Cra's Favicons have the same schema (every table, column and index) and
     the same meta versions (9 is the known one: advisory).
  3. Backs up Favicons, takes a hashed copy of History (to know which pages are there), and builds a
     new Favicons in the run folder from the backup copy.
  4. Checks the result twice: integrity, Cra's rows unchanged, counts, no dangling references, every
     added row equal to Arc's.
  5. --go: moves an empty Favicons-journal (and any -wal, -shm) aside, swaps Favicons in with one
     rename, reads it back and checks the copy once more.

Undo: `undo --run <folder>` puts the backed-up Favicons back. Icons Cra saved since go with it;
Chromium fetches a page's icon again on the next visit.

Counts only. Never an address or an image.
"""

import collections
import os

from . import _merge_favicons as MF
from . import versions
from .errors import CheckFailed, Refused, Unsupported
from .safety import GB, copy_exclusive, open_ro, require_regular_file, sha256_file
from .steps import Step, register

MB = 1024 * 1024
LABEL = "optional, cosmetic (shows on the History page only)"
SIDE_FILES = ("-journal", "-wal", "-shm")


def merge_error(e, what="the icons merge"):
    if isinstance(e, MF.ChecksFailed):
        return CheckFailed("a check of %s failed (%s); nothing in Cra's folder was changed"
                           % (what, ", ".join(str(c["id"]) for c in e.checks if not c.get("ok"))))
    text = str(e)
    if "hot journal" in text or "-wal" in text:
        return Refused("%s stopped: %s" % (what, text),
                       hint="Open the browser that owns the file, quit it with Cmd-Q, and run this again.")
    return Unsupported("%s stopped at %s: %s" % (what, MF.current_stage(), text),
                       hint="This check has no override. " + versions.ISSUES_HINT)


def _not_empty(path):
    return os.path.lexists(path) and (os.path.islink(path) or os.path.getsize(path) > 0)


def refuse_busy_favicons(db):
    for side in ("-journal", "-wal"):
        if _not_empty(db + side):
            raise Refused("Favicons%s is not empty (unfinished changes)" % side,
                          hint="Start Cra, quit it with Cmd-Q, and run this again.")


@register
class IconsStep(Step):
    name = "icons"
    title = "Bring over Arc's site icons for the pages in Cra's History"
    label = LABEL
    order = 40

    # ------------------------------------------------------------------ plan
    def plan(self, tx):
        cra, arc = tx.cra, tx.arc
        require_regular_file(arc.favicons_db, "the Arc copy's Favicons")
        require_regular_file(cra.favicons_db, "Cra's Favicons")
        require_regular_file(cra.history_db, "Cra's History")
        refuse_busy_favicons(cra.favicons_db)
        tx.settle(cra.history_db, "Cra's History")
        check_versions = not tx.gate.allow_untested
        for path, lbl in ((cra.favicons_db, "Cra's Favicons"), (arc.favicons_db, "Arc's Favicons")):
            con = open_ro(path)
            try:
                versions.check_favicons_meta(tx.gate, con, lbl)
                for table, cols in MF.REQUIRED.items():
                    versions.check_required_columns(tx.gate, con, lbl, table, cols, refuse_new_not_null=False)
            finally:
                con.close()

        fav = os.path.getsize(cra.favicons_db)
        hist = os.path.getsize(cra.history_db)
        arc_size = os.path.getsize(arc.favicons_db)
        # The History copy, then the backup, the result and VACUUM's temporary copy; doctor reports the same figure.
        tx.need_space(hist + 3 * (arc_size + fav) + GB)
        tx.need_space_beside(cra.favicons_db, arc_size + fav + 256 * MB)

        backup = tx.back_up(cra.favicons_db)
        tx.add_input("Arc Favicons", arc.favicons_db)
        hist_copy = tx.build_path("input", "History")
        copy_exclusive(cra.history_db, hist_copy, keep_stat=False, mode=0o600)
        if sha256_file(hist_copy) != sha256_file(cra.history_db):
            raise Refused("Cra's History changed while it was copied; did Cra start? Nothing was changed.")
        tx.add_input("Cra History (copy)", hist_copy)

        out = tx.build_path("merge", "Favicons")
        try:
            rep = MF.build(arc.favicons_db, backup, hist_copy, out, check_versions=check_versions)
            second = MF.check(out, arc.favicons_db, backup, hist_copy, check_versions=check_versions)
        except MF.MergeError as e:
            raise merge_error(e)
        if not second["ok"]:
            raise CheckFailed("the second full check of the new Favicons failed (checks %s); nothing in Cra's "
                              "folder was changed" % ", ".join(str(i) for i in second["failed"]))
        if not tx.go:
            os.unlink(hist_copy)

        p, a, i, o = rep["plan"], rep["plan"]["added"], rep["inputs"], rep["output"]
        tx.counts.update(collections.OrderedDict([
            ("nothing_to_add", rep["nothing_to_add"]),
            ("arc_pages", p["arc_pages"]), ("arc_pages_in_cra_history", p["arc_pages_in_cra_history"]),
            ("skipped", p["skipped"]),
            ("pages_added", a["pages"]), ("page_icons_added", a["icon_mapping"]), ("icons_added", a["favicons"]),
            ("images_added", a["favicon_bitmaps"]), ("image_bytes_added", a["bitmap_bytes"]),
            ("icons_shared_with_cra", a["icons_reused_from_cra"]),
            ("cra_page_icons_before", i["cra"]["icon_mapping"]), ("cra_page_icons_after", o["icon_mapping"]),
            ("schema_identical_after_normalising", rep["schema"]["identical_after_normalising"]),
            ("checks_passed", rep["checks_passed"]), ("checks", rep["checks_passed"] + rep["checks_failed"]),
            ("second_check_passed", second["checks_passed"]),
            ("output_bytes", o["bytes"]), ("output_sha256", o["sha256"]),
        ]))

    def describe(self, counts):
        c = counts
        lines = ["Arc has icons for %d pages; %d of them are in Cra's History." % (c["arc_pages"],
                                                                                 c["arc_pages_in_cra_history"]),
                 "%d pages would get an icon (%d icons, %d images, %d bytes); Cra's own icons win where both have one."
                 % (c["pages_added"], c["icons_added"], c["images_added"], c["image_bytes_added"]),
                 "Cra's page icons go from %d to %d." % (c["cra_page_icons_before"], c["cra_page_icons_after"]),
                 "Checks: %d of %d passed on the build, and a second full check passed %d."
                 % (c["checks_passed"], c["checks"], c["second_check_passed"])]
        if c["nothing_to_add"]:
            lines.append("Nothing to add. --go would change nothing.")
        return lines

    # ------------------------------------------------------------------ apply
    def apply(self, tx):
        cra = tx.cra
        hist_copy = os.path.join(tx.build_dir, "input", "History")
        if tx.counts.get("nothing_to_add"):
            if os.path.lexists(hist_copy):
                os.unlink(hist_copy)
            return
        refuse_busy_favicons(cra.favicons_db)
        for side in SIDE_FILES:
            if os.path.lexists(cra.favicons_db + side):
                tx.move_aside(cra.favicons_db + side)
        tx.install(os.path.join(tx.build_dir, "merge", "Favicons"), cra.favicons_db)
        back = tx.read_back(cra.favicons_db)
        try:
            rep = MF.check(back, tx.arc.favicons_db, tx.backup.path("Favicons"), hist_copy,
                           check_versions=not tx.gate.allow_untested)
        except MF.MergeError as e:
            raise merge_error(e, "the check of the installed Favicons")
        if not rep["ok"]:
            raise CheckFailed("the installed Favicons fails its check (checks %s)" % ", ".join(str(i) for i in rep["failed"]))
        os.unlink(back)
        os.unlink(hist_copy)
