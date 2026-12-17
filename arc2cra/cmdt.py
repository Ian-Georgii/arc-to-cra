"""cmdt: Arc's Cmd-T memory (what you picked for what you typed) into Cra's commandbar.json.

    arc2cra cmdt [--include-search] [--no-tab-picks] [--go] [shared flags]

Arc remembers, for each short query you typed into its command bar, the page you picked. Cra keeps
the same kind of memory (queriesToSelected). Its import brings Arc's from Cra 1.0.1 on, with the
same keys and cap, so on 1.0.1 this step usually adds nothing. This merges them: page picks, and tab
picks that carry a web address; search picks only with --include-search. Cra's own picks always win
and are never dropped or changed. Cra keeps 500 picks at most; the newest of Arc's fill whatever room
is left.

What it does (the safety layer in safety.py does the backup, the browser checks and the swap):
  1. Refuses while Cra or Arc runs, and when commandbar.json.corrupt (or any .corrupt file) is there.
  2. Backs up commandbar.json and commandbar.json.bak; builds from the copy.
  3. Reads Arc's picks from the Arc copy and checks their number against Arc's raw file.
  4. Validates Cra's file against the rules of Cra's decoder (stricter where it is ambiguous), merges,
     writes the result in the exact byte form Cra's own encoder writes, and validates it again: every
     Cra entry kept unchanged, commandUsage and recentlySwitchedToTabs untouched, the cap kept.
  5. --go: swaps commandbar.json in with one rename, reads it back and validates it once more.

Undo: `undo --run <folder>` puts commandbar.json and commandbar.json.bak back, and moves a later
commandbar.json.corrupt aside. Picks Cra learned after the run go with it.

Counts only. Never a query, an address or a title.
"""

import collections
import os
import pathlib

from . import _cmdt_merge as M
from . import versions
from .errors import CheckFailed, Unsupported
from .safety import require_regular_file, write_new_file
from .steps import Step, register

NEWER_IMPORT = ("Cra's own import brings Arc's Cmd-T memory from Cra 1.0.1, so this step usually finds little or "
                "nothing to add.")


@register
class CmdtStep(Step):
    name = "cmdt"
    title = "Bring over Arc's Cmd-T memory (what you picked for what you typed)"
    order = 30
    undo_also = ("commandbar.json.bak", "commandbar.json.corrupt")

    def add_arguments(self, parser):
        parser.add_argument("--include-search", action="store_true",
                            help="also bring over picks of search results (off by default)")
        parser.add_argument("--no-tab-picks", action="store_true",
                            help="leave out picks of open tabs (on by default: those that carry a web address)")

    def options(self, args):
        return collections.OrderedDict([("include_search", bool(args.include_search)),
                                        ("no_tab_picks", bool(args.no_tab_picks))])

    # ------------------------------------------------------------------ plan
    def plan(self, tx):
        from .arcexport import arc_sidebar
        cra, arc = tx.cra, tx.arc
        require_regular_file(arc.ranking, "the Arc copy's Cmd-T memory (StorableCommandBarAdditionalRanking.json)")
        backup = tx.back_up(cra.commandbar_json)
        tx.back_up(cra.commandbar_json + ".bak", name="commandbar.json.bak", required=False)
        tx.back_up(cra.commandbar_json + ".corrupt", name="commandbar.json.corrupt", required=False)
        tx.add_input("Arc Cmd-T memory", arc.ranking)
        try:
            arc_obj = arc_sidebar.read_ranking(pathlib.Path(arc.arc))
        except Exception:
            arc_obj = None
        if not isinstance(arc_obj, dict):
            raise Unsupported("Arc's Cmd-T memory cannot be read. Nothing was changed.",
                              hint=versions.ISSUES_HINT)
        opts = tx.options
        try:
            raw_total = M.arc_raw_total(arc.ranking)
            with open(backup, "rb") as f:
                cra_bytes = f.read()
            out_bytes, log = M.build(arc_obj, raw_total, cra_bytes, include_search=opts["include_search"],
                                     include_tabs=not opts["no_tab_picks"])
        except M.Invalid as e:
            reason = str(e)
            if reason.startswith("cra_in_"):
                raise Unsupported("Cra's commandbar.json is not in a state this tool covers (%s). Nothing was "
                                  "changed." % reason, hint="This check has no override. " + versions.ISSUES_HINT)
            if reason == "arc_counts_disagree":
                raise CheckFailed("Arc's Cmd-T memory read back with a different number of picks than the file "
                                  "holds. Nothing was changed.", hint=versions.ISSUES_HINT)
            raise CheckFailed("the merged commandbar.json failed a check (%s). Nothing was changed." % reason)
        except M.Refused as e:
            raise Unsupported("the Cmd-T merge refused (%s). Nothing was changed." % e)
        tx.gate.structural("Cra's commandbar.json decoder rules", True)
        out = tx.build_path("commandbar.json")
        write_new_file(out, out_bytes, 0o600)
        with open(out, "rb") as f:
            back = f.read()
        cra_obj, _, _, _ = M.load_cra(backup)
        check = M.check_bytes(back, max(M.DEFAULT_CAP, len(cra_obj["queriesToSelected"])), cra_obj)
        if back != out_bytes or not check["ok"]:
            raise CheckFailed("the merged commandbar.json does not read back as built. Nothing was changed.")
        tx.add_input("built commandbar.json", out)

        a, m = log["arc"], log["merge"]
        tx.counts.update(collections.OrderedDict([
            ("arc_picks", a["picks_read"]), ("arc_picks_used", a["url_picks_kept"]),
            ("arc_keys", a["distinct_keys"]), ("arc_picks_left_out", a["dropped"]),
            ("cra_picks_before", m["cra_entries"]), ("keys_cra_has", m["already_in_cra"]),
            ("keys_cra_has_with_another_page", m["cra_wins_different_url"]),
            ("added", m["added"]), ("added_by_kind", m["added_by_group"]), ("over_the_cap", m["over_cap"]),
            ("cra_picks_after", m["final"]), ("cap", m["cap"]),
            ("search_picks_included", opts["include_search"]), ("tab_picks_included", not opts["no_tab_picks"]),
            ("cra_file_in_cra_byte_form", log["cra_in"]["canonical_cra_encoding"]),
            ("output_sha256", log["output"]["sha256"]),
            ("recheck_baseline", {"cmdt_picks": m["final"]}),
            ("cra_import_brings_it", versions.cra_import_brings_more(tx.cra_version)),
        ]))

    def describe(self, counts):
        c = counts
        lines = ["Arc's Cmd-T memory: %d picks; %d usable (%d distinct queries)." % (c["arc_picks"], c["arc_picks_used"],
                                                                                    c["arc_keys"]),
                 "Cra has %d of those queries already (its own pick wins); %d would be added; %d do not fit under "
                 "Cra's cap of %d." % (c["keys_cra_has"], c["added"], c["over_the_cap"], c["cap"]),
                 "Cra's picks go from %d to %d." % (c["cra_picks_before"], c["cra_picks_after"])]
        if not c["search_picks_included"]:
            lines.append("Search picks are left out; add --include-search to bring them too.")
        if c.get("cra_import_brings_it"):
            lines.append(NEWER_IMPORT)
        if not c["added"]:
            lines.append("Nothing to add. --go would change nothing.")
        return lines

    # ------------------------------------------------------------------ apply
    def apply(self, tx):
        cra = tx.cra
        if not tx.counts.get("added"):
            return
        tx.install(os.path.join(tx.build_dir, "commandbar.json"), cra.commandbar_json)
        back = tx.read_back(cra.commandbar_json)
        with open(back, "rb") as f:
            data = f.read()
        cra_obj, _, _, _ = M.load_cra(tx.backup.path("commandbar.json"))
        check = M.check_bytes(data, max(M.DEFAULT_CAP, len(cra_obj["queriesToSelected"])), cra_obj)
        if not check["ok"]:
            raise CheckFailed("commandbar.json as installed does not pass Cra's decoder rules")
        os.unlink(back)

    def recheck(self, ctx, cra, run_dir, record):
        if not os.path.isfile(cra.commandbar_json):
            return {"ok": True, "commandbar_json": "missing"}
        with open(cra.commandbar_json, "rb") as f:
            check = M.check_bytes(f.read(), None)
        return collections.OrderedDict([("ok", bool(check.get("decoder_rules_ok"))),
                                        ("decoder_rule_problems", len(check.get("violations") or {}))])

    def undo(self, ctx, run_dir, record, cra, go, report, options=None):
        from .undo import generic_undo

        def after(keep):
            with open(cra.commandbar_json, "rb") as f:
                check = M.check_bytes(f.read(), None)
            if not check["ok"]:
                raise CheckFailed("the restored commandbar.json fails Cra's decoder rules (it is the backup)")
        return generic_undo(ctx, run_dir, record, cra, go, report, also=self.undo_also, after=after)
