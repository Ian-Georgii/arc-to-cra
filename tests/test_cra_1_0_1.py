"""Cra 1.0.1: the facts the tool relies on, pinned, and the archive, cmdt and habits steps run after Cra's own import.

What Cra's MIT source at tag v1.0.1 (https://github.com/VictorKildahl/cra) shows, next to v1.0.0:
- The same engine branch, Chromium 159.0.8154 (a security build; scripts/fetch-engine.sh), the same JSONStore coder,
  ArchivedItem, TabData and RankingData.
- Cra's own Arc import now also brings:
  - Arc's Cmd-T memory (ImportedCommandBarPicks, SidebarStore.adoptCommandBarPicks): page picks and tab picks with a
    web address, keyed as Cra keys its own (lowercased, trimmed), Cra's own picks win, 500 at most;
  - up to ArchiveLimit.kept (10,000) archived tabs, not 1,500, de-duplicated by exact address against archive.json as
    before, and added at once without trimming to the cap (SidebarStore.appendArchived(contentsOf:));
  - with Settings ticked, 10 of the 12 habits (ArcHabitsImport.all): all but folderPreviews and chatGPTInCommandBar.
- littleWindowOnOptionCommandClick is on by default (#1771) and read only once the one-time mark
  littleWindowOnOptionCommandClickDefaultMigrated is true; without it Cra turns the switch on.
- A tab container's Chromium folder also loads every Extensions folder a profile list names (ExtensionProfiles,
  `containers`).
Synthetic data only.
"""

import collections
import datetime
import json
import os
import tempfile
import unittest
import uuid

from tests import helpers as h
from tests import test_cra_1_0 as t10
from tests import test_end_to_end as te
from tests import test_habits as th
from arc2cra import _archive_rest as R
from arc2cra import _cmdt_merge as M
from arc2cra import _ubo_check as UBO
from arc2cra import estimates as E
from arc2cra import versions as V
from arc2cra.arccopy import write_manifest
from arc2cra.context import CraData
from arc2cra.steps import get_step

CONTAINER = t10.CONTAINER
# Keys settings.json gains in Cra 1.0.1, as Cra 1.0.1 writes them at its first save (it saves at every launch).
SETTINGS_NEW_IN_1_0_1 = {
    "littleWindowOnOptionCommandClick": True, "littleWindowOnOptionCommandClickDefaultMigrated": True,
    "cornerRoundness": 100, "fadeUnloadedFavorites": False}
# ArcHabitsImport.all at v1.0.1: Cra's setting and the Arc keys it reads, in order (opposite ones marked True).
CRA_1_0_1_HABITS = {
    "peekLinksToOtherSites": (("modalEnabled", False),),
    "peekOnShiftClick": (("shiftClickModalEntryPointEnabled", False), ("disableShiftClickToOpenLinksInModal", True)),
    "littleWindowShortcutEverywhere": (("globalLittleBrowserHotkeyEnabled", False),),
    "littleWindowOnOptionCommandClick": (("optionCommandClickLittleArcEntryPointEnabled", False),),
    "tidyTabs": (("tidyTabsEnabled", False),),
    "tidyTabTitles": (("renamePinnedTabsEnabled", False),),
    "tidyDownloads": (("renameDownloadsEnabled", False),),
    "fiveSecondPreviews": (("hoverCardsEnabled", False),),
    "askOnPage": (("askOnPageEnabled", False),),
    "instantLinks": (("instantLinksEnabled", False),),
}
SEARCH_SUBTYPES = ("chromiumSearchWhatYouTyped", "chromiumSearchSuggestion", "chromiumSearchHistory")
PAGE_SUBTYPES = ("chromiumHistory", "chromiumNavigateWhatYouTyped", "chromiumNavigateSuggestion")


# ------------------------------------------------------------------------------- Cra 1.0.1's import, modelled

def archive_after_101_import(arc_dir, cra_dir, own=(), kept_limit=R.CAP):
    """archive.json as Cra 1.0.1's Arc import leaves it: Cra's `own` entries, plus Arc's newest `kept_limit` whose
    address Cra's archive did not hold (`known`, computed once), all sorted newest first and not trimmed."""
    with open(os.path.join(arc_dir, "StorableSidebar.json"), "rb") as f:
        spaces = R.arc_spaces(json.load(f))
    with open(os.path.join(arc_dir, "StorableArchiveItems.json"), "rb") as f:
        kept = R.arc_entries(json.load(f), spaces, None, collections.Counter())
    with open(os.path.join(cra_dir, "sidebar.json"), "rb") as f:
        ordered = R.cra_ordered_spaces(json.load(f))
    known = {e["item"]["data"]["tab"]["_0"]["url"] for e in own}
    entries = list(own)
    for x in kept[:kept_limit]:
        if x["url"] in known:
            continue
        e = R.new_entry(x, "2030-01-02T10:00:00Z", R.space_id_for(x["space_title"], ordered)[0])
        e["item"]["id"] = str(uuid.uuid4()).upper()
        entries.append(e)
    entries.sort(key=lambda e: R.ref_from_iso(e["archivedAt"]), reverse=True)
    data = R.cra_dumps(entries)
    h.write(os.path.join(cra_dir, "archive.json"), data, 0o644)
    return data


def ranking_after_101_import(arc_dir, cra_dir):
    """commandbar.json as Cra 1.0.1's Arc import leaves it (ImportedCommandBarPicks.merging): Cra's own picks, plus
    each text's newest page or tab pick with a web address, keyed lowercased and trimmed, in the room under 500."""
    with open(os.path.join(arc_dir, "StorableCommandBarAdditionalRanking.json"), "rb") as f:
        arc = json.load(f)
    path = os.path.join(cra_dir, "commandbar.json")
    with open(path, "rb") as f:
        cra = json.load(f)
    best = {}
    for profile in arc["dataByProfile"].values():
        for typed, sel in profile["queriesToSelectedArchetype"].items():
            arch = sel.get("archetype") or {}
            row = (arch.get("associatedValues") or {}).get("associatedValue0") or {}
            t, sub = arch.get("type"), row.get("type")
            kind = ("page" if t == "topDomain" or (t == "chromiumArchetype" and sub in PAGE_SUBTYPES) else
                    "tab" if t == "tab" else "search" if sub in SEARCH_SUBTYPES else None)
            url = row.get("url")
            if kind in (None, "search") or not isinstance(url, str) or not url.startswith(("http://", "https://")):
                continue
            key = typed.lower().strip(" \t")
            if key and key not in cra["queriesToSelected"]:
                if key not in best or sel["selectedAt"] > best[key][0]:
                    best[key] = (sel["selectedAt"], url)
    room = 500 - len(cra["queriesToSelected"])
    for key, (_, url) in sorted(best.items(), key=lambda kv: -kv[1][0])[:room]:
        cra["queriesToSelected"][key] = url
    data = M.encode_cra_style(cra)
    h.write(path, data, 0o644)
    return data


def settings_after_101_import(**over):
    """settings.json as Cra 1.0.1 writes it after its import with Settings ticked: Arc's stored switches taken (the
    fixture's Arc has Peek and the Little Window hotkey off), 1.0.0's and 1.0.1's keys there."""
    values = dict(t10.SETTINGS_NEW_IN_1_0, **SETTINGS_NEW_IN_1_0_1)
    values.update(peekLinksToOtherSites=False, littleWindowShortcutEverywhere=False)
    values.update(over)
    return th.cra_json(th.synthetic_settings(**values))


def rewrite_manifest(run):
    raw = os.path.join(run, "raw")
    os.chmod(os.path.join(raw, "MANIFEST.sha256"), 0o600)
    os.unlink(os.path.join(raw, "MANIFEST.sha256"))
    write_manifest(raw)


def set_arc_prefs(run, **values):
    h.arc_prefs_plist(os.path.join(run, "raw", "company.thebrowser.Browser.plist"), **values)
    rewrite_manifest(run)


def archive_entry(i, when):
    url = "https://over.example/%d" % i
    return {"archivedAt": h.iso(when), "reason": "manual", "wasPinned": False,
            "item": {"id": "%08X-0000-4000-8000-000000000000" % i, "children": [], "isUnread": False,
                     "createdAt": "2030-01-02T10:00:00Z",
                     "data": {"tab": {"_0": {"url": url, "savedURL": url, "savedTitle": "MARKER", "muted": False}}}}}


# ------------------------------------------------------------------------------- facts

class Versions(h.TempCase):
    def test_tested(self):
        self.assertIn("1.0.1", V.TESTED_CRA_VERSIONS)
        ctx = h.make_ctx(os.path.join(self.root, "v101"), cra_version="1.0.1")
        self.assertTrue(V.check_cra_app(V.Gate(), ctx))

    def test_cra_import_brings_more(self):
        for version in ("1.0.1", "1.0.2", "1.1", "2.0.0"):
            self.assertTrue(V.cra_import_brings_more(version), version)
        for version in ("1.0.0", "1.0", "0.1.71", "0.9.99", None, "", "1.0.1-beta", "v1.0.1"):
            self.assertFalse(V.cra_import_brings_more(version), version)
        self.assertEqual(V.version_tuple("1.0.1"), (1, 0, 1))


class Formats(unittest.TestCase):
    def test_limits_and_split(self):
        self.assertEqual((R.CUT, R.CAP, E.ARCHIVE_CAP, M.DEFAULT_CAP), (1500, 10000, 10000, 500))

    def test_habit_table_matches_cras_import(self):
        table = {key: arc_keys for _, key, _, arc_keys in E.HABITS}
        imported = {key: arc_keys for name, key, _, arc_keys in E.HABITS if name not in E.NOT_IMPORTED_BY_CRA}
        self.assertEqual(imported, CRA_1_0_1_HABITS)
        self.assertEqual(set(table) - set(CRA_1_0_1_HABITS), {"folderPreviews", "chatGPTInCommandBar"})

    def test_little_window_default_and_mark(self):
        key, mark, f = E.LITTLE_WINDOW_KEY, E.LITTLE_WINDOW_MARK, E.cra_habit_value
        default = {k: d for _, k, d, _ in E.HABITS}[key]
        self.assertIs(default, False)                                         # 1.0.0's, kept for older Cra
        cases = [({}, False, True), ({key: False}, False, True), ({key: False, mark: False}, False, True),
                 ({key: False, mark: True}, False, False), ({mark: True}, False, True),
                 ({key: True, mark: True}, True, True)]
        for settings, older, newer in cases:
            self.assertIs(f(settings, key, default, False), older, settings)
            self.assertIs(f(settings, key, default, True), newer, settings)
        self.assertIs(f({"tidyTabs": False}, "tidyTabs", True, True), False)  # other habits read as before

    def test_check_leaves_the_cap_out(self):
        # Cra 1.0.1's import can leave archive.json past 10,000; Cra reads it, so recheck must not call it broken.
        data = [archive_entry(i, h.NOW - datetime.timedelta(minutes=i + 1)) for i in range(R.CAP + 1)]
        self.assertIn("over_cap_10000", R.validate_archive(data)[0])         # the rule for what this tool writes
        with tempfile.TemporaryDirectory(prefix="arc2cra-test-") as d:
            path = h.write(os.path.join(d, "archive.json"), R.cra_dumps(data))
            rep = R.check(path)
            self.assertEqual((rep["error_count"], rep["entries_over_cap"], rep["cra_byte_layout"]), (0, 1, True))
            self.assertTrue(get_step("archive").recheck(None, CraData(d), d, {})["ok"])


class UboInContainers(unittest.TestCase):
    """From Cra 1.0.1 a container's folder also loads an Extensions folder that a profile list names."""

    setUp, tearDown, make = th.UboCheck.setUp, th.UboCheck.tearDown, th.UboCheck.make
    make_two = t10.UboInContainers.make_two

    def test_listed_folder_loads_in_containers(self):
        root = self.make_two({"state": 1}, {"state": 0}, scopes={"ubo": ["Default"]})
        self.assertTrue(UBO.check(root)["enabled_everywhere"])                        # Cra 1.0.0: not there
        rep = UBO.check(root, containers_join_lists=True)
        self.assertFalse(rep["enabled_everywhere"])
        self.assertEqual((rep["loads_in"], rep["disabled_in"]), ([CONTAINER, "Default"], [CONTAINER]))

    def test_empty_list_still_loads_nowhere(self):
        root = self.make_two({"state": 0}, {"state": 0}, scopes={"ubo": []})
        rep = UBO.check(root, containers_join_lists=True)
        self.assertEqual((rep["loads_in"], rep["disabled_in"]), ([], []))

    def test_folder_not_named_like_a_container_does_not_join(self):
        root = self.make_two({"state": 1}, {"state": 1}, scopes={"ubo": ["Default"]})
        os.makedirs(os.path.join(root, "Chromium", "Container not-a-uuid"))
        self.assertEqual(UBO.check(root, containers_join_lists=True)["loads_in"], [CONTAINER, "Default"])


# ------------------------------------------------------------------------------- the archive merge

class ArchiveBuild(h.TempCase):
    """_archive_rest.build on Cra 1.0.1-shaped archives."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        self.arc = h.fill_arc_folder(os.path.join(self.root, "arc"), with_user_data=False)
        with open(self.cra.archive_json, "rb") as f:
            self.own = json.load(f)                                   # one entry Cra archived itself, not from Arc
        self.own[0]["item"]["data"]["tab"]["_0"]["url"] = "https://own.example/MARKER"
        self.n = 0

    def build(self, **kw):
        self.n += 1
        return R.build(self.arc, self.cra.archive_json, self.cra.sidebar_json, self.cra.favicons_dir,
                       os.path.join(self.root, "out%d" % self.n), **kw)

    def tie_across_the_cut(self):
        path = os.path.join(self.arc, "StorableArchiveItems.json")
        with open(path, "rb") as f:
            root = json.load(f)
        items = root["items"]
        at = {items[i]: items[i + 1] for i in range(0, len(items), 2)}
        at["ID-1500"]["archivedAt"] = at["ID-1499"]["archivedAt"]
        h.write_json(path, root)

    def test_nothing_added_after_a_101_import(self):
        before = archive_after_101_import(self.arc, self.cra_dir, own=self.own)
        self.assertEqual(len(json.loads(before)), 1504)
        rep = self.build()
        c = rep["counts"]
        self.assertEqual((c["arc_older_than_cut"], c["older_already_in_cra"], c["to_add"]), (3, 3, 0))
        self.assertEqual(rep["calibration_newest"]["matched"], 1500)
        self.assertEqual(sum(v for k, v in rep["calibration_newest"].items() if k.startswith("mismatch:")), 0)
        with open(os.path.join(self.root, "out1", "archive.json"), "rb") as f:
            self.assertEqual(f.read(), before)

    def test_own_entry_with_an_arc_address_is_not_added_twice(self):
        self.own[0]["item"]["data"]["tab"]["_0"]["url"] = "https://old.example/1502"   # Cra's import skipped Arc's
        archive_after_101_import(self.arc, self.cra_dir, own=self.own)
        with open(self.cra.archive_json, "rb") as f:
            self.assertEqual(len(json.load(f)), 1503)
        self.assertEqual(self.build()["counts"]["to_add"], 0)

    def test_tie_across_the_1500_cut(self):
        self.tie_across_the_cut()
        archive_after_101_import(self.arc, self.cra_dir, own=self.own)
        rep = self.build()                                             # 1.0.1 imported both: nothing ambiguous
        self.assertEqual((rep["counts"]["cut_tie_all_in_cra"], rep["counts"]["to_add"]), (1, 0))
        archive_after_101_import(self.arc, self.cra_dir, own=self.own, kept_limit=R.CUT)    # an older Cra's import
        with self.assertRaises(R.Refusal) as cm:
            self.build()
        self.assertIn("share archivedAt across the 1500 cut", str(cm.exception))

    def test_archive_past_the_cap_after_the_import(self):
        # appendArchived(contentsOf:) does not trim: Cra's own entry plus the import's, one over a cap of 1,503.
        before = archive_after_101_import(self.arc, self.cra_dir, own=self.own, kept_limit=1503)
        rep = self.build(cap=1503)
        self.assertEqual((rep["counts"]["cra_entries_over_cap"], rep["counts"]["to_add"]), (1, 0))
        with open(os.path.join(self.root, "out1", "archive.json"), "rb") as f:
            self.assertEqual(f.read(), before)
        # Full with the newest 1,502 (the import's cut and the cap): the oldest Arc entry does not fit.
        archive_after_101_import(self.arc, self.cra_dir, own=self.own, kept_limit=1502)
        with self.assertRaises(R.OverCap):
            self.build(cap=1502)


# ------------------------------------------------------------------------------- the steps after Cra 1.0.1's import

class AfterCra101Import(h.TempCase):
    """Cra 1.0.1, after its own Arc import with every box ticked: archive, cmdt and habits find nothing to add, say why,
    and --go changes nothing."""

    APP = "1.0.1"

    def setUp(self):
        h.TempCase.setUp(self)
        h.make_app(os.path.join(self.root, "apps"), "Cra", self.APP)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        self.run = h.make_arc_copy(self.ctx)
        self.arc = os.path.join(self.run, "raw", "Arc")
        with open(self.cra.archive_json, "rb") as f:
            own = json.load(f)
        archive_after_101_import(self.arc, self.cra_dir, own=own)
        ranking_after_101_import(self.arc, self.cra_dir)
        h.write(self.cra.settings_json, settings_after_101_import(), 0o644)
        h.write(os.path.join(self.ctx.prefs_dir, "dk.kildahl.cra.plist"), th.synthetic_plist())

    def unchanged_go(self, step, *args):
        self.ctx.clock.tick()
        code, d, err = self.cli_json(step, *args)
        self.assertEqual(code, 0, err)
        before = h.snapshot(self.cra_dir)
        self.ctx.clock.tick()
        self.assertEqual(self.cli(step, *(args + ("--go",)))[0], 0)
        self.assertEqual(h.snapshot(self.cra_dir), before)
        return d

    def test_check_says_cras_import_brings_it(self):
        code, d, err = self.cli_json("check")
        self.assertEqual(code, 0, err)
        self.assertTrue(d["cra_import"]["brings_archive_cmdt_habits"])
        s = d["steps"]
        self.assertEqual((s["archive"]["missing"], s["cmdt"]["would_add"], s["habits"]["differences"]), (0, 0, 0))
        for name in ("archive", "cmdt", "habits"):
            self.assertTrue(s[name]["cra_import_brings_it"], name)
            self.assertNotIn(name, d["suggested_order"])
        self.assertIn("  archive: 3 archived tabs are past the newest 1,500; 0 of them are missing from Cra.",
                      d["lines"])
        for line in ("Cra's own import brings up to 10,000 archived tabs from Cra 1.0.1",
                     "Cra's own import brings Arc's Cmd-T memory from Cra 1.0.1",
                     "Cra's own import brings all but folder_previews and chatgpt_in_command_bar from Cra 1.0.1"):
            self.assertTrue(any(x.strip().startswith(line) for x in d["lines"]), line)

    def test_archive_adds_nothing(self):
        d = self.unchanged_go("archive")
        c = d["counts"]
        self.assertEqual((c["older_already_in_cra"], c["to_add"], c["calibration_mismatches"]), (3, 0, 0))
        self.assertTrue(c["cra_import_brings_it"])
        self.assertTrue(any("from Cra 1.0.1" in x for x in d["lines"]))
        self.assertIn("Nothing to add. --go would change nothing.", d["lines"])

    def test_cmdt_adds_nothing_unless_search(self):
        d = self.unchanged_go("cmdt")
        c = d["counts"]
        self.assertEqual((c["arc_keys"], c["keys_cra_has"], c["keys_cra_has_with_another_page"], c["added"]),
                         (4, 4, 0, 0))
        self.assertTrue(any("from Cra 1.0.1" in x for x in d["lines"]))
        # Search picks Cra's import leaves out on purpose come only when asked; Cra's own picks stay as they are.
        with open(self.cra.commandbar_json, "rb") as f:
            before = json.load(f)["queriesToSelected"]
        self.ctx.clock.tick()
        self.assertEqual(self.cli("cmdt", "--include-search")[0], 0)
        self.ctx.clock.tick()
        self.assertEqual(self.cli("cmdt", "--include-search", "--go")[0], 0)
        with open(self.cra.commandbar_json, "rb") as f:
            after = json.load(f)["queriesToSelected"]
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertEqual(set(after) - set(before), {"se"})

    def test_habits_finds_nothing(self):
        d = self.unchanged_go("habits", "--blocker", "both")
        c = d["counts"]
        self.assertEqual((c["arc_settings_differences"], c["changes"]), (0, 0))
        self.assertTrue(any("from Cra 1.0.1" in x for x in d["lines"]))

    def test_habits_asks_only_what_cras_import_leaves(self):
        set_arc_prefs(self.run, folderPreviewEnabled=False, gptSiteSearchEnabled=True, tidyTabsEnabled=False)
        h.write(self.cra.settings_json, settings_after_101_import(tidyTabs=False), 0o644)
        code, d, err = self.cli_json("habits", "--blocker", "both")
        self.assertEqual(code, 5, err)
        self.assertEqual([q["name"] for q in d["choices"]["settings"]], ["folder_previews", "chatgpt_in_command_bar"])


class AfterCra101ImportOnOlderCra(AfterCra101Import):
    """The same folder with Cra 1.0.0's app: the steps still find nothing, and say nothing about 1.0.1."""

    APP = "1.0.0"

    def test_check_says_cras_import_brings_it(self):
        code, d, err = self.cli_json("check")
        self.assertEqual(code, 0, err)
        self.assertFalse(d["cra_import"]["brings_archive_cmdt_habits"])
        self.assertFalse(any("1.0.1" in x for x in d["lines"]))
        self.assertIn("  archive: 3 archived tabs are past the 1,500 Cra's import keeps; 0 of them are missing "
                      "from Cra.", d["lines"])

    def test_archive_adds_nothing(self):
        d = self.unchanged_go("archive")
        self.assertEqual((d["counts"]["to_add"], d["counts"]["cra_import_brings_it"]), (0, False))
        self.assertFalse(any("1.0.1" in x for x in d["lines"]))

    def test_cmdt_adds_nothing_unless_search(self):
        d = self.unchanged_go("cmdt")
        self.assertEqual((d["counts"]["added"], d["counts"]["cra_import_brings_it"]), (0, False))

    def test_habits_finds_nothing(self):
        d = self.unchanged_go("habits", "--blocker", "both")
        self.assertEqual((d["counts"]["changes"], d["counts"]["cra_import_brings_it"]), (0, False))


class FullArchiveAfterCra101Import(h.TempCase):
    """Arc had more archived tabs than Cra keeps: Cra 1.0.1's import filled the archive (10,000, plus one Cra archived
    itself, not trimmed). check does not suggest archive, and archive refuses over the cap and says why."""

    def setUp(self):
        h.TempCase.setUp(self)
        h.make_app(os.path.join(self.root, "apps"), "Cra", "1.0.1")
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        run = h.make_arc_copy(self.ctx, archive_entries=R.CAP + 50)
        with open(self.cra.archive_json, "rb") as f:
            own = json.load(f)
        own[0]["item"]["data"]["tab"]["_0"]["url"] = "https://own.example/MARKER"
        archive_after_101_import(os.path.join(run, "raw", "Arc"), self.cra_dir, own=own)

    def test_check_and_step(self):
        before = h.snapshot(self.cra_dir)
        code, d, err = self.cli_json("check")
        self.assertEqual(code, 0, err)
        a = d["steps"]["archive"]
        self.assertEqual((a["cra_entries"], a["missing"], a["fits_under_cap"]), (R.CAP + 1, 50, False))
        self.assertNotIn("archive", d["suggested_order"])
        self.assertTrue(any(x.endswith("missing from Cra (more than Cra's 10,000 cap).") for x in d["lines"]))
        code, d, err = self.cli_json("archive")
        self.assertEqual(code, 3, err)
        self.assertIn("over Cra's cap of 10000", d["error"]["message"])
        self.assertIn("from Cra 1.0.1 its own import brings the newest 10,000", d["error"]["hint"])
        self.assertEqual(h.snapshot(self.cra_dir), before)


class LittleWindowOn101(h.TempCase):
    """little_window_on_option_command_click in a settings.json an older Cra saved (no mark): Cra 1.0.1 reads it on."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        run = h.make_arc_copy(self.ctx)
        set_arc_prefs(run, optionCommandClickLittleArcEntryPointEnabled=False)
        self.original = th.cra_json(th.synthetic_settings(**t10.SETTINGS_NEW_IN_1_0))   # the switch off, no mark
        h.write(self.cra.settings_json, self.original, 0o644)
        h.write(os.path.join(self.ctx.prefs_dir, "dk.kildahl.cra.plist"), th.synthetic_plist())
        self.args = ("--no", "peek_links_to_other_sites,little_window_hotkey_everywhere", "--blocker", "both")

    def settings(self):
        with open(self.cra.settings_json, "rb") as f:
            return json.loads(f.read())

    def test_older_cra_sees_no_difference(self):
        h.make_app(os.path.join(self.root, "apps"), "Cra", "1.0.0")
        code, d, err = self.cli_json("habits", *self.args)
        self.assertEqual(code, 0, err)
        row = next(r for r in d["counts"]["habits"] if r["name"] == "little_window_on_option_command_click")
        self.assertEqual((row["arc"], row["cra"], row["differs"]), (False, False, False))

    def test_cra_101_asks_and_sets_the_mark(self):
        h.make_app(os.path.join(self.root, "apps"), "Cra", "1.0.1")
        code, d, err = self.cli_json("check")
        self.assertEqual(d["steps"]["habits"]["little_window_on_option_command_click"]["cra"], True)
        code, d, err = self.cli_json("habits", *self.args)
        self.assertEqual(code, 5, err)
        self.assertEqual(d["choices"]["settings"],
                         [{"name": "little_window_on_option_command_click", "arc": False, "cra": True}])
        args = self.args + ("--yes", "little_window_on_option_command_click")
        self.ctx.clock.tick()
        code, d, err = self.cli_json("habits", *args)
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["settings_keys"], [E.LITTLE_WINDOW_MARK])   # the switch is off in the file already
        self.assertTrue(any(E.LITTLE_WINDOW_MARK in x for x in d["lines"]))
        self.ctx.clock.tick()
        self.assertEqual(self.cli("habits", "--go", *args)[0], 0)
        s = self.settings()
        self.assertEqual((s[E.LITTLE_WINDOW_KEY], s[E.LITTLE_WINDOW_MARK]), (False, True))
        self.assertIs(E.cra_habit_value(s, E.LITTLE_WINDOW_KEY, False, True), False)
        self.ctx.clock.tick()
        self.assertEqual(self.cli("undo", "--last", "habits")[0], 0)
        self.assertEqual(self.cli("undo", "--last", "habits", "--go")[0], 0)
        with open(self.cra.settings_json, "rb") as f:
            self.assertEqual(f.read(), self.original)


class UboContainerOn101(h.TempCase):
    """--blocker ublock refuses on Cra 1.0.1 when uBlock Origin, listed for Default only, is off in a container."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        h.make_arc_copy(self.ctx)
        h.write(self.cra.settings_json, th.cra_json(th.synthetic_settings()), 0o644)
        h.write(os.path.join(self.ctx.prefs_dir, "dk.kildahl.cra.plist"), th.synthetic_plist())
        h.write_json(os.path.join(self.cra_dir, "extension-profiles.json"), {h.UBO_ID: ["Default"]})
        h.write_json(os.path.join(self.cra.chromium, CONTAINER, "Preferences"),
                     {"extensions": {"settings": {h.UBO_ID: {"state": 0}}}})
        self.args = ("habits", "--no", "peek_links_to_other_sites,little_window_hotkey_everywhere",
                     "--blocker", "ublock")

    def test_older_cra_goes_on(self):
        h.make_app(os.path.join(self.root, "apps"), "Cra", "1.0.0")
        self.assertEqual(self.cli(*self.args)[0], 0)

    def test_cra_101_refuses(self):
        h.make_app(os.path.join(self.root, "apps"), "Cra", "1.0.1")
        before = h.snapshot(self.cra_dir)
        code, out, err = self.cli(*self.args)
        self.assertEqual(code, 2, err)
        self.assertIn("tab containers", err)
        self.assertEqual(h.snapshot(self.cra_dir), before)


class EndToEndOnCra101(t10.EndToEndOnCra10):
    """Every step, recheck and undo, byte for byte, with Cra 1.0.1 and its settings keys, after an import an older Cra
    made (the newest 1,500 archived tabs, no Cmd-T picks): the steps still bring what that import left out."""

    def setUp(self):
        t10.EndToEndOnCra10.setUp(self)
        h.make_app(os.path.join(self.root, "apps"), "Cra", "1.0.1")
        values = dict(t10.SETTINGS_NEW_IN_1_0, **SETTINGS_NEW_IN_1_0_1)
        h.write(self.cra.settings_json, th.cra_json(th.synthetic_settings(**values)), 0o644)

    def test_doctor_and_check(self):
        code, d, err = self.cli_json("doctor")
        self.assertEqual(code, 0, err)
        self.assertEqual((d["cra"]["app_version"], d["cra"]["tested"]), ("1.0.1", True))
        code, d, err = self.cli_json("check")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["suggested_order"], ["history", "archive", "cmdt", "icons", "habits"])


if __name__ == "__main__":
    unittest.main()
