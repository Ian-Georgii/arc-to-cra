"""Cra 1.0.0: the facts the tool relies on, pinned, and every step run on a folder shaped as Cra 1.0.0 leaves it.

What Cra's MIT source at tag v1.0.0 (https://github.com/VictorKildahl/cra) shows, next to v0.1.71:
- The app reports version 1.0.0: Info.plist's __VERSION__ is the tag without its "v" (the release workflow).
- The engine is the same Chromium 159 (scripts/fetch-engine.sh), so History stays at meta version 70 and
  Favicons at 9.
- ArchivedItem, SidebarItem, ItemData, RankingData, HistoryEntry and the JSONStore coder are the same.
  TabData gains an optional containerID, the tab container a tab's pages load in.
- The 12 habit keys, the blocker keys and their defaults are the same. settings.json gains other keys,
  among them backgroundTabsBelowCurrentDefaultMigrated, a one-time mark; the habits step leaves them alone.
- A tab container keeps its own Chromium profile folder, "Container <UUID>", beside Default and
  "Profile <UUID>". The engine installs an Extensions/ folder there too, unless extension-profiles.json
  leaves it out.
Synthetic data only.
"""

import hashlib
import json
import os
import unittest

from tests import helpers as h
from tests import test_end_to_end as te
from tests import test_habits as th
from arc2cra import _archive_rest as R
from arc2cra import _cmdt_merge as M
from arc2cra import _settings_patch as SP
from arc2cra import _ubo_check as UBO
from arc2cra import estimates as E
from arc2cra import versions as V
from arc2cra.errors import Unsupported

CONTAINER_ID = "C0A7A1E5-0000-4000-8000-000000000002"
CONTAINER = "Container " + CONTAINER_ID

# TabData's stored properties at v1.0.0 (SidebarModel.swift, TabData and TabData.init(from:)).
TAB_KEYS_1_0 = {"url", "savedURL", "savedTitle", "muted", "timeLastActiveAt", "activeTabBeforeCreationID",
                "referrerID", "faviconKey", "customIconKey", "tileColor", "liveItemURL", "liveSubtitle",
                "liveGoneAt", "themeColor", "homeTitle", "containerID"}
# ArchivedItem at v1.0.0 (synthesized Codable): required, then optional.
ENTRY_KEYS_1_0 = ({"archivedAt", "reason", "wasPinned", "item"},
                  {"sourceSpaceID", "fromLittleWindow", "sourceFolderID", "sourceIndex", "sourceProfile",
                   "clearBatchID"})
# SidebarItem.CodingKeys at v1.0.0, and the ones its init(from:) decodes with decode() rather than decodeIfPresent().
ITEM_KEYS_1_0 = {"id", "parentID", "title", "children", "isUnread", "createdAt", "data", "folderIcon", "folderSymbol",
                 "folderSystemSymbol", "folderEmoji", "folderIconReplaces", "liveFolder", "pluginFolder", "tabGroup",
                 "linkGroup", "linkGroupSource", "groupColor", "groupIconKey", "groupShowsFolder"}
ITEM_REQUIRED_1_0 = {"id", "children", "isUnread", "createdAt", "data"}
# AppSettings at v1.0.0: each habit key and its decodeIfPresent(Bool.self) ?? default.
HABIT_DEFAULTS_1_0 = {
    "peekLinksToOtherSites": True, "peekOnShiftClick": True, "littleWindowShortcutEverywhere": True,
    "littleWindowOnOptionCommandClick": False, "folderPreviews": True, "tidyTabs": True, "tidyTabTitles": False,
    "tidyDownloads": False, "fiveSecondPreviews": False, "askOnPage": False, "instantLinks": False,
    "chatGPTInCommandBar": False}
# Keys settings.json gains in Cra 1.0.0 (AppSettings writes every key), as Cra writes them after its update.
SETTINGS_NEW_IN_1_0 = {
    "backgroundTabsBelowCurrent": True, "backgroundTabsBelowCurrentDefaultMigrated": True,
    "liquidGlassSidebarControls": False, "newFoldersAtTop": False, "renamedPinnedTabsShowPage": False,
    "sidebarGlassActiveOnly": False, "sidebarGlassMonochromeTint": False, "sidebarGlassOpacity": 65}


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class Versions(h.TempCase):
    def test_tested_list(self):
        self.assertEqual(V.TESTED_CRA_VERSIONS, ("0.1.71", "1.0.0", "1.0.1"))

    def test_gate(self):
        for version in ("0.1.71", "1.0.0", "1.0.1"):
            ctx = h.make_ctx(os.path.join(self.root, version), cra_version=version)
            self.assertTrue(V.check_cra_app(V.Gate(), ctx), version)
        for version in ("1.0.2", "1.1.0", "0.1.72", "1.0"):
            ctx = h.make_ctx(os.path.join(self.root, version), cra_version=version)
            with self.assertRaises(Unsupported) as cm:
                V.check_cra_app(V.Gate(), ctx)
            self.assertEqual(cm.exception.exit_code, 3, version)
            if version in ("1.0.2", "1.1.0"):       # Cra's own import brings it all: tests/test_cra_1_0_2.py
                self.assertIn(V.CRA_BRINGS_ALL, cm.exception.message)
            else:
                self.assertIn("0.1.71, 1.0.0, 1.0.1", cm.exception.message)

    def test_same_engine_schemas(self):
        self.assertEqual((V.HISTORY_SCHEMA_VERSION, V.HISTORY_MAX_COMPATIBLE), (70, 70))
        self.assertEqual((V.FAVICONS_SCHEMA_VERSION, V.FAVICONS_COMPATIBLE_VERSION), (9, 9))

    def test_doctor_says_tested(self):
        ctx = h.make_ctx(os.path.join(self.root, "v1"), cra_version="1.0.0")
        h.make_cra(ctx)
        h.make_arc_copy(ctx)
        code, d, err = h.run_json(ctx, ["doctor"])
        self.assertEqual(code, 0, err)
        self.assertEqual(d["cra"]["app_version"], "1.0.0")
        self.assertTrue(d["cra"]["tested"])
        self.assertEqual(d["cra"]["tested_versions"], ["0.1.71", "1.0.0", "1.0.1"])


class Formats(unittest.TestCase):
    def test_archive_keys(self):
        self.assertEqual(set(R.TAB_OPTIONAL), TAB_KEYS_1_0)
        self.assertEqual(R.TAB_OPTIONAL["containerID"], "uuid")
        self.assertEqual((set(R.ENTRY_REQUIRED), set(R.ENTRY_OPTIONAL)), ENTRY_KEYS_1_0)
        self.assertEqual(set(R.ITEM_REQUIRED) | set(R.ITEM_OPTIONAL), ITEM_KEYS_1_0)
        self.assertEqual(set(R.ITEM_REQUIRED), ITEM_REQUIRED_1_0)
        self.assertEqual(R.REASONS, ("manual", "auto", "clear", "spaceDeleted"))

    def test_limits(self):
        self.assertEqual((R.CUT, R.CAP), (1500, 10000))           # Importers.swift, ArchiveLimit.kept
        self.assertEqual((E.ARCHIVE_CUT, E.ARCHIVE_CAP, E.CMDT_CAP), (1500, 10000, 500))
        self.assertEqual(M.DEFAULT_CAP, 500)                     # recordQuerySelection

    def test_entry_from_a_container_tab(self):
        e = {"archivedAt": "2030-01-02T10:00:00Z", "reason": "auto", "wasPinned": False,
             "item": {"id": "A1000000-0000-4000-8000-000000000001", "children": [], "isUnread": False,
                      "createdAt": "2030-01-01T10:00:00Z",
                      "data": {"tab": {"_0": {"url": "https://a.test/", "savedURL": "https://a.test/", "savedTitle": "",
                                              "muted": False, "containerID": CONTAINER_ID}}}}}
        errors, warnings, _ = R.validate_archive([e])
        self.assertEqual((dict(errors), dict(warnings)), ({}, {}))
        data = R.cra_dumps([e])
        self.assertEqual(R.cra_dumps(json.loads(data)), data)
        e["item"]["data"]["tab"]["_0"]["containerID"] = "not-a-uuid"
        self.assertIn("tab.type:containerID", R.validate_archive([e])[0])

    def test_habit_keys_and_defaults(self):
        self.assertEqual({key: default for _, key, default, _ in E.HABITS}, HABIT_DEFAULTS_1_0)
        self.assertEqual(SP.BLOCKER_KEYS, ("adAwayEnabled", "anudeepEnabled"))
        self.assertEqual((SP.UPDATE_CHANNELS, SP.CHANNEL_KEY), (("new", "stable"), "updateChannel"))

    def test_settings_with_cra_1_0_keys(self):
        before = th.cra_json(th.synthetic_settings(**SETTINGS_NEW_IN_1_0))
        after = SP.patch_settings(before, th.TARGETS)
        rep = SP.check_settings(before, after, th.TARGETS)
        self.assertEqual(rep["problems"], [])
        self.assertTrue(rep["other_lines_identical"])
        b = json.loads(after)
        for k, v in SETTINGS_NEW_IN_1_0.items():
            self.assertEqual((k, b[k]), (k, v))
        self.assertEqual(SP.revert_settings(after, before, list(th.TARGETS)), before)

    def test_ubo_profile_folders(self):
        for name in ("Default", "Profile 1", "Profile " + CONTAINER_ID, CONTAINER):
            self.assertTrue(UBO.is_profile_folder(name), name)
        for name in ("System Profile", "Guest Profile", "Containers", "ShaderCache", "Crashpad", "default"):
            self.assertFalse(UBO.is_profile_folder(name), name)


class UboInContainers(unittest.TestCase):
    """uBlock Origin must be on in a tab container's profile too, where it loads there."""

    setUp, tearDown, make = th.UboCheck.setUp, th.UboCheck.tearDown, th.UboCheck.make

    def make_two(self, default_entry, container_entry, scopes=None):
        root = self.make(default_entry, scopes=scopes)
        d = os.path.join(root, "Chromium", CONTAINER)
        settings = {} if container_entry is None else {UBO.UBO_ID: container_entry}
        h.write_json(os.path.join(d, "Secure Preferences"), {"extensions": {"settings": settings}})
        h.write_json(os.path.join(d, "Preferences"), {"extensions": {}})
        os.makedirs(os.path.join(root, "Chromium", "ShaderCache"))
        return root

    def test_on_in_both(self):
        rep = UBO.check(self.make_two({"state": 1}, {"state": 1}))
        self.assertTrue(rep["enabled_everywhere"])
        self.assertEqual(rep["profiles"], [CONTAINER, "Default"])
        self.assertEqual(rep["enabled_in"], [CONTAINER, "Default"])

    def test_off_in_a_container(self):
        rep = UBO.check(self.make_two({"state": 1}, {"disable_reasons": [1]}))
        self.assertFalse(rep["enabled_everywhere"])
        self.assertEqual(rep["disabled_in"], [CONTAINER])

    def test_no_entry_yet_in_a_container(self):
        self.assertTrue(UBO.check(self.make_two({"state": 1}, None))["enabled_everywhere"])

    def test_container_without_preferences_is_unreadable(self):
        root = self.make({"state": 1})
        os.makedirs(os.path.join(root, "Chromium", CONTAINER))
        rep = UBO.check(root)
        self.assertFalse(rep["enabled_everywhere"])
        self.assertEqual(rep["unreadable_in"], [CONTAINER])

    def test_left_out_by_extension_profiles(self):
        rep = UBO.check(self.make_two({"state": 1}, {"state": 0}, scopes={"ubo": ["Default"]}))
        self.assertTrue(rep["enabled_everywhere"])   # it does not load there, so it is not off there
        self.assertEqual(rep["loads_in"], ["Default"])


class EndToEndOnCra10(te.EndToEnd):
    """The whole end-to-end run (every step, recheck, undo of each, byte for byte) on Cra 1.0.0's folder shape:
    settings.json with 1.0.0's keys, a tab container in sidebar.json and on a tab, an archived container tab,
    and the container's own Chromium folder, with its own History, that no step may touch."""

    def setUp(self):
        te.EndToEnd.setUp(self)
        h.make_app(os.path.join(self.root, "apps"), "Cra", "1.0.0")
        h.write(self.cra.settings_json, th.cra_json(th.synthetic_settings(**SETTINGS_NEW_IN_1_0)), 0o644)
        with open(self.cra.sidebar_json, "rb") as f:
            sidebar = json.load(f)
        sidebar["tabContainers"] = [{"id": CONTAINER_ID, "name": "Work", "color": "orange"}]
        tab = next(i for i in sidebar["items"] if "tab" in i["data"])
        tab["data"]["tab"]["_0"]["containerID"] = CONTAINER_ID
        h.write_json(self.cra.sidebar_json, sidebar)
        with open(self.cra.archive_json, "rb") as f:
            archive = json.load(f)
        own = next(e for e in archive if e["item"]["data"]["tab"]["_0"]["url"] == "https://old.example/1502")
        own["item"]["data"]["tab"]["_0"]["containerID"] = CONTAINER_ID
        with open(self.cra.archive_json, "wb") as f:
            f.write(R.cra_dumps(archive))
        self.container = os.path.join(self.cra.chromium, CONTAINER)
        h.write_json(os.path.join(self.container, "Preferences"),
                     {"extensions": {"settings": {h.UBO_ID: {"state": 1}}}})
        con = h.create_db(os.path.join(self.container, "History"), "cra_history_schema.sql",
                          {"version": 70, "last_compatible_version": 16, "mmap_status": -1})
        h.add_history(con, [("https://container.example/MARKER", [h.NOW])])
        con.close()

    def test_doctor_and_check(self):
        code, d, err = self.cli_json("doctor")
        self.assertEqual(code, 0, err)
        self.assertEqual((d["cra"]["app_version"], d["cra"]["tested"]), ("1.0.0", True))
        self.assertEqual(self.cli_json("check")[0], 0)

    def test_history_leaves_the_container_alone(self):
        before = sha(os.path.join(self.container, "History"))
        default_before = sha(self.cra.history_db)
        self.step("history")
        self.assertEqual(sha(os.path.join(self.container, "History")), before)
        self.assertNotEqual(sha(self.cra.history_db), default_before)

    def test_habits_leaves_cra_1_0_keys_alone(self):
        with open(self.cra.settings_json, "rb") as f:
            lines_before = [ln.rstrip(b",") for ln in f.read().split(b"\n")
                            if any(b'"%s"' % k.encode() in ln for k in SETTINGS_NEW_IN_1_0)]
        self.assertEqual(len(lines_before), len(SETTINGS_NEW_IN_1_0))
        self.step("habits")
        with open(self.cra.settings_json, "rb") as f:
            raw = f.read()
        self.assertEqual([ln.rstrip(b",") for ln in raw.split(b"\n")
                          if any(b'"%s"' % k.encode() in ln for k in SETTINGS_NEW_IN_1_0)], lines_before)
        self.assertEqual(json.loads(raw)["adAwayEnabled"], False)

    def test_ublock_off_in_a_container_refuses(self):
        h.write_json(os.path.join(self.container, "Preferences"),
                     {"extensions": {"settings": {h.UBO_ID: {"state": 0}}}})
        before = te.tree(self.cra_dir)
        code, out, err = self.cli("habits", *te.HABIT_ANSWERS)
        self.assertEqual(code, 2, err)
        self.assertIn("tab containers", err)
        code, out, err = self.cli("habits", *(te.HABIT_ANSWERS + ("--go",)))
        self.assertEqual(code, 2, err)
        self.assertEqual(te.tree(self.cra_dir), before)


if __name__ == "__main__":
    unittest.main()
