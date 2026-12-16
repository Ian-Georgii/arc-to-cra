"""The habits step: the line-scoped settings.json editor and the exact plist editor (ported, synthetic data
only), the uBlock Origin check, and the step end to end: questions, answers, the ad-blocker choice, the update
channel, and both kinds of undo.
"""

import datetime
import json
import os
import plistlib
import shutil
import struct
import tempfile
import unittest

from tests import helpers as h
from arc2cra import _settings_patch as sp
from arc2cra import _ubo_check as ubo
from arc2cra import estimates
from arc2cra import safety as S
from arc2cra.context import CraData, same_folder


def cra_json(obj):
    """JSON as Cra's JSONEncoder writes it: prettyPrinted, sortedKeys, " : ", slashes escaped, no final newline."""
    text = json.dumps(obj, indent=2, sort_keys=True, separators=(",", " : "), ensure_ascii=False)
    return text.replace("/", "\\/").encode("utf-8")


DROP = object()  # synthetic_settings(key=DROP) leaves the key out

# An example set of changes for the editor's tests (the step chooses its own from Arc's data).
TARGETS = {"adAwayEnabled": False, "anudeepEnabled": False, "httpsOnly": True,
           "littleWindowOnOptionCommandClick": True, "littleWindowShortcutEverywhere": False,
           "peekLinksToOtherSites": False, "peekOnShiftClick": False, "tidyTabs": False}


def synthetic_settings(**over):
    s = {
        "adAwayEnabled": True,
        "anudeepEnabled": True,
        "autoArchive": "twelveHours",
        "blockCookieBanners": False,
        "boostsEnabled": True,
        "commandUsage": {"newTab": 3, "zz": 1},
        "crashReports": "never",
        "customBlocklists": [],
        "disabledCustomBlocklists": [],
        "fingerprintingProtection": False,
        "homePage": {"cards": ["a", "b"], "nested": {"deep": [1, 2.5, None]}},
        "httpsOnly": False,
        "keepActiveSites": [{"host": "example.invalid", "note": "x/y"}],
        "littleWindowOnOptionCommandClick": False,
        "littleWindowShortcutEverywhere": True,
        "peekExpandInSourceTab": False,
        "peekInEveryTab": True,  # hangs on peekLinksToOtherSites; left as it is
        "peekLinksToOtherSites": True,
        "peekOnShiftClick": True,
        "personalFiltersEnabled": True,
        "searchEngine": "google",
        "sendAnonymousData": False,
        "shareUsageStats": False,
        "strictListsVersion": 1,
        "tidyTabTitles": False,
        "tidyTabs": True,
        "zoomLevels": {"example.invalid": 1.25},
    }
    s.update(over)
    for k in [k for k, v in over.items() if v is DROP]:
        del s[k]
    return s


def synthetic_plist(channel=None, fmt=plistlib.FMT_BINARY, sub_us=True):
    obj = {
        "SUAutomaticallyUpdate": True,
        "SUHasLaunchedBefore": True,
        "SULastCheckTime": datetime.datetime(2030, 2, 1, 9, 30, 15, 250000),
        "appIcon": "synthetic",
        "mcpEnabled": False,
    }
    if channel is not None:
        obj["updateChannel"] = channel
    raw = plistlib.dumps(obj, fmt=fmt)
    if fmt == plistlib.FMT_BINARY and sub_us:
        i = raw.index(b"\x33")
        value = struct.unpack(">d", raw[i + 1:i + 9])[0] + 4.6e-7  # bits plistlib alone would round away
        raw = raw[:i + 1] + struct.pack(">d", value) + raw[i + 9:]
    return raw


CHANNEL = {"updateChannel": "stable"}


class SettingsPatch(unittest.TestCase):
    def test_habits_map_to_bool_keys(self):
        names = [x[0] for x in estimates.HABITS]
        self.assertEqual(len(names), len(set(names)))
        for name, key, default, arc_keys in estimates.HABITS:
            self.assertIsInstance(default, bool)
            self.assertTrue(arc_keys)
            self.assertIn(name, estimates.HABIT_LABELS)

    def test_five_second_previews_reads_hover_cards_enabled(self):
        arc_keys = {x[0]: x[3] for x in estimates.HABITS}["five_second_previews"]
        self.assertIs(estimates.arc_habit_value({"hoverCardsEnabled": True}, arc_keys), True)
        self.assertIs(estimates.arc_habit_value({"hoverCardsEnabled": False}, arc_keys), False)

    def test_five_second_previews_ignores_keys_arc_does_not_write(self):
        arc_keys = {x[0]: x[3] for x in estimates.HABITS}["five_second_previews"]
        self.assertIsNone(estimates.arc_habit_value({"fiveSecondPreviewsEnabled": True}, arc_keys))
        self.assertIsNone(estimates.arc_habit_value({"fiveSecondPreviews": True}, arc_keys))

    def test_patch_changes_target_lines_only(self):
        before = cra_json(synthetic_settings())
        after = sp.patch_settings(before, TARGETS)
        a, b = json.loads(before), json.loads(after)
        self.assertEqual({k for k in a if a[k] != b.get(k)}, set(TARGETS))
        self.assertEqual(set(a), set(b))
        for k, v in TARGETS.items():
            self.assertIs(b[k], v)
        self.assertIs(b["peekInEveryTab"], True)  # the hidden row under the Peek switch stays as it was
        lb, la = before.split(b"\n"), after.split(b"\n")
        self.assertEqual(len(lb), len(la))
        self.assertEqual(sum(1 for x, y in zip(lb, la) if x != y), 8)
        self.assertIn(b"x\\/y", after)  # escaped slashes kept as they were
        rep = sp.check_settings(before, after, TARGETS)
        self.assertEqual(rep["problems"], [])
        self.assertTrue(rep["other_lines_identical"])
        self.assertFalse(rep["blocking_after"]["cra_blocker_on"])
        self.assertEqual(len(rep["changed"]), 8)

    def test_absent_targets_are_written_where_sorted_keys_puts_them(self):
        # Cra's decoder: a missing littleWindowShortcutEverywhere, peekLinksToOtherSites, peekOnShiftClick or
        # tidyTabs is true; the patch writes each one false where sortedKeys puts it.
        drop = dict.fromkeys(("littleWindowShortcutEverywhere", "peekLinksToOtherSites", "peekOnShiftClick", "tidyTabs"), DROP)
        before = cra_json(synthetic_settings(**drop))
        after = sp.patch_settings(before, TARGETS)
        b = json.loads(after)
        for k in drop:
            self.assertIs(b[k], False)
        keys = [json.loads(b'"' + m.group(1) + b'"') for m in sp._KEY_LINE.finditer(after)]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(sp.check_settings(before, after, TARGETS)["problems"], [])
        self.assertEqual(sp.revert_settings(after, before, list(TARGETS)), before)

    def test_idempotent(self):
        once = sp.patch_settings(cra_json(synthetic_settings()), TARGETS)
        self.assertEqual(sp.patch_settings(once, TARGETS), once)
        self.assertEqual(sp.check_settings(once, once, TARGETS)["changed"], [])

    def test_missing_keys_are_inserted_in_order(self):
        before = cra_json(synthetic_settings(httpsOnly=DROP, littleWindowOnOptionCommandClick=DROP))
        after = sp.patch_settings(before, TARGETS)
        b = json.loads(after)
        self.assertIs(b["httpsOnly"], True)
        self.assertIs(b["littleWindowOnOptionCommandClick"], True)
        keys = [json.loads(b'"' + m.group(1) + b'"') for m in sp._KEY_LINE.finditer(after)]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(sp.check_settings(before, after, TARGETS)["problems"], [])

    def test_insert_after_the_last_key_and_remove_it_again(self):
        doc = cra_json({"aKey": True, "bList": [1, {"x": "y"}]})
        out, changed = sp.set_bool(doc, "zKey", True)
        self.assertTrue(changed)
        self.assertEqual(json.loads(out), {"aKey": True, "bList": [1, {"x": "y"}], "zKey": True})
        back, changed = sp.set_bool(out, "zKey", None)
        self.assertTrue(changed)
        self.assertEqual(back, doc)
        mid, _ = sp.set_bool(doc, "abc", False)
        self.assertEqual(sp.set_bool(mid, "abc", None)[0], doc)

    def test_other_settings_are_never_a_precondition(self):
        for over in ({"sendAnonymousData": True}, {"sendAnonymousData": DROP}):
            doc = cra_json(synthetic_settings(**over))
            self.assertEqual(sp.check_settings(doc, sp.patch_settings(doc, TARGETS), TARGETS)["problems"], [])

    def test_refuses_strict_lists_when_turning_the_lists_off(self):
        doc = cra_json(synthetic_settings(customBlocklists=[sp.STRICT_LIST_ADDRESSES[0], "https://example.invalid/l.txt"]))
        with self.assertRaises(sp.Refused):
            sp.patch_settings(doc, TARGETS)
        sp.patch_settings(doc, {"tidyTabs": False})        # other changes are fine

    def test_other_lists_are_left_and_reported(self):
        doc = cra_json(synthetic_settings(customBlocklists=["https://example.invalid/l.txt"]))
        out = sp.patch_settings(doc, TARGETS)
        rep = sp.check_settings(doc, out, TARGETS)
        self.assertEqual(rep["problems"], [])
        self.assertTrue(rep["blocking_after"]["cra_blocker_on"])
        self.assertEqual(rep["blocking_after"]["custom_lists_on"], 1)

    def test_refuses_wrong_types_duplicates_and_other_layouts(self):
        for doc in (
            cra_json(synthetic_settings(httpsOnly="yes")),
            cra_json(synthetic_settings(adAwayEnabled=1)),
            cra_json(synthetic_settings(tidyTabs=None)),
            cra_json(synthetic_settings(peekOnShiftClick=0)),
            b'{\n  "adAwayEnabled" : true,\n  "adAwayEnabled" : false\n}',
            json.dumps(synthetic_settings()).encode(),  # compact: not Cra's layout
            cra_json(synthetic_settings()).replace(b"\n", b"\r\n"),
            b"[1, 2]",
            b'{\n  "a" : NaN\n}',
            b"\xff\xfe",
        ):
            with self.assertRaises(sp.Refused):
                sp.patch_settings(doc, TARGETS)
        with self.assertRaises(sp.Refused):
            sp.patch_settings(cra_json(synthetic_settings()), {"tidyTabs": "off"})

    def test_revert_restores_targets_and_keeps_later_changes(self):
        orig = cra_json(synthetic_settings())
        patched = sp.patch_settings(orig, TARGETS)
        self.assertEqual(sp.revert_settings(patched, orig, list(TARGETS)), orig)
        later = patched.replace(b'"searchEngine" : "google"', b'"searchEngine" : "duckDuckGo"')
        back = sp.revert_settings(later, orig, list(TARGETS))
        b = json.loads(back)
        self.assertEqual(b["searchEngine"], "duckDuckGo")
        for k in TARGETS:
            self.assertEqual(b[k], json.loads(orig)[k])

    def test_revert_removes_keys_the_original_lacked(self):
        orig = cra_json(synthetic_settings(httpsOnly=DROP))
        back = sp.revert_settings(sp.patch_settings(orig, TARGETS), orig, list(TARGETS))
        self.assertEqual(back, orig)

    def test_check_flags_any_other_change(self):
        orig = cra_json(synthetic_settings())
        patched = sp.patch_settings(orig, TARGETS)
        other = patched.replace(b'"shareUsageStats" : false', b'"shareUsageStats" : true')
        rep = sp.check_settings(orig, other, TARGETS)
        self.assertEqual(rep["unexpected_changed"], ["shareUsageStats"])
        self.assertTrue(rep["problems"])
        spaced = patched.replace(b'"searchEngine" : "google"', b'"searchEngine" :  "google"')
        rep = sp.check_settings(orig, spaced, TARGETS)
        self.assertFalse(rep["other_lines_identical"])
        self.assertTrue(rep["problems"])
        self.assertTrue(sp.check_settings(orig, orig, TARGETS)["problems"])  # targets not set
        self.assertEqual(sp.check_settings(orig, orig, TARGETS, "any")["problems"], [])
        self.assertNotIn("google", json.dumps(rep))                      # the report names no other value


class PlistPatch(unittest.TestCase):
    def test_patch_adds_channel_and_keeps_exact_date(self):
        raw = synthetic_plist()
        plain = plistlib.dumps(plistlib.loads(raw), fmt=plistlib.FMT_BINARY)
        self.assertNotEqual(sp.bplist_dates(plain), sp.bplist_dates(raw))  # why RawDate exists
        new = sp.patch_plist(raw, CHANNEL)
        self.assertEqual(sp.bplist_dates(new), sp.bplist_dates(raw))
        a, b = plistlib.loads(raw), plistlib.loads(new)
        self.assertEqual(b["updateChannel"], "stable")
        self.assertEqual({k: v for k, v in b.items() if k != "updateChannel"}, a)
        rep = sp.check_plist(raw, new, CHANNEL)
        self.assertEqual(rep["problems"], [])
        self.assertEqual(rep["changed"], [{"key": "updateChannel", "before": None, "after": "stable"}])
        self.assertTrue(rep["dates_exact"])

    def test_idempotent_and_no_op_keeps_bytes(self):
        once = sp.patch_plist(synthetic_plist(), CHANNEL)
        self.assertEqual(sp.patch_plist(once, CHANNEL), once)
        already = synthetic_plist(channel="stable")
        self.assertEqual(sp.patch_plist(already, CHANNEL), already)

    def test_new_becomes_stable_and_reverts(self):
        orig = synthetic_plist(channel="new")
        new = sp.patch_plist(orig, CHANNEL)
        self.assertEqual(plistlib.loads(new)["updateChannel"], "stable")
        back = sp.revert_plist(new, orig, ["updateChannel"])
        self.assertEqual(plistlib.loads(back), plistlib.loads(orig))
        self.assertEqual(sp.bplist_dates(back), sp.bplist_dates(orig))

    def test_revert_removes_channel_the_original_lacked(self):
        orig = synthetic_plist()
        back = sp.revert_plist(sp.patch_plist(orig, CHANNEL), orig, ["updateChannel"])
        self.assertNotIn("updateChannel", plistlib.loads(back))
        self.assertEqual(sp.bplist_dates(back), sp.bplist_dates(orig))
        self.assertEqual(sp.revert_plist(orig, orig, ["updateChannel"]), orig)

    def test_xml_plist(self):
        raw = synthetic_plist(fmt=plistlib.FMT_XML)
        new = sp.patch_plist(raw, CHANNEL)
        self.assertTrue(new.startswith(b"<?xml"))
        self.assertEqual(sp.check_plist(raw, new, CHANNEL)["problems"], [])

    def test_check_flags_other_keys_and_bad_input(self):
        raw = synthetic_plist()
        other = plistlib.loads(sp.patch_plist(raw, CHANNEL))
        other["mcpEnabled"] = True
        rep = sp.check_plist(raw, plistlib.dumps(other, fmt=plistlib.FMT_BINARY), CHANNEL)
        self.assertEqual(rep["unexpected_changed"], ["SULastCheckTime", "mcpEnabled"])  # date rounded too
        with self.assertRaises(sp.Refused):
            sp.patch_plist(b"bplist00garbage", CHANNEL)
        with self.assertRaises(sp.Refused):
            sp.patch_plist(plistlib.dumps([1, 2], fmt=plistlib.FMT_BINARY), CHANNEL)


class UboCheck(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="arc2cra-test-")
        self.dir = self._td.name

    def tearDown(self):
        self._td.cleanup()

    def make(self, entry, scopes=None, profiles=("Default",), name="uBlock Origin"):
        root = os.path.join(self.dir, "Cra")
        os.makedirs(os.path.join(root, "Extensions", "ubo"))
        h.write_json(os.path.join(root, "Extensions", "ubo", "manifest.json"),
                     {"name": name, "version": "0.0.1", "manifest_version": 2})
        for p in profiles:
            d = os.path.join(root, "Chromium", p)
            settings = {} if entry is None else {ubo.UBO_ID: entry}
            h.write_json(os.path.join(d, "Secure Preferences"), {"extensions": {"settings": settings}})
            h.write_json(os.path.join(d, "Preferences"), {"extensions": {}})
        if scopes is not None:
            h.write_json(os.path.join(root, "extension-profiles.json"), scopes)
        return root

    def test_enabled(self):
        rep = ubo.check(self.make({"location": 8}))
        self.assertTrue(rep["enabled_everywhere"])
        self.assertEqual(rep["enabled_in"], ["Default"])

    def test_manifest_v2_reason_does_not_count(self):
        rep = ubo.check(self.make({"location": 8, "disable_reasons": [ubo.UNSUPPORTED_MANIFEST_VERSION]}))
        self.assertTrue(rep["enabled_everywhere"])

    def test_disabled(self):
        for entry in ({"disable_reasons": [1]}, {"state": 0}):
            with self.subTest(entry=entry):
                self._td.cleanup()
                self._td = tempfile.TemporaryDirectory(prefix="arc2cra-test-")
                self.dir = self._td.name
                rep = ubo.check(self.make(entry))
                self.assertFalse(rep["enabled_everywhere"])
                self.assertEqual(rep["disabled_in"], ["Default"])

    def test_scoped_profiles(self):
        rep = ubo.check(self.make({"state": 0}, scopes={"ubo": ["Profile 1"]}, profiles=("Default", "Profile 1")))
        self.assertFalse(rep["enabled_everywhere"])  # off in the one profile it loads in
        self.assertEqual(rep["loads_in"], ["Profile 1"])

    def test_not_found(self):
        self.assertFalse(ubo.check(self.make({"location": 8}, name="Something Else"))["found"])

    def test_no_entry_yet_counts_as_on(self):
        self.assertTrue(ubo.check(self.make(None))["enabled_everywhere"])

    def test_id_from_key_shape(self):
        ext_id = ubo.extension_id_from_key("AAAA")
        self.assertEqual(len(ext_id), 32)
        self.assertTrue(set(ext_id) <= set("abcdefghijklmnop"))
        self.assertIsNone(ubo.extension_id_from_key("abc"))          # bad padding


# ---------------------------------------------------------------------------------------------- the step

class HabitsStep(h.TempCase):
    """`arc2cra habits` on the mini Cra folder (settings.json in Cra's layout, uBlock Origin on) and an Arc copy
    whose preferences have Peek and the Little Window hotkey off."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        h.make_arc_copy(self.ctx)
        self.original = cra_json(synthetic_settings())
        h.write(self.cra.settings_json, self.original, 0o644)
        self.plist = os.path.join(self.ctx.prefs_dir, "dk.kildahl.cra.plist")
        self.prefs = synthetic_plist()
        h.write(self.plist, self.prefs)

    def settings(self):
        with open(self.cra.settings_json, "rb") as f:
            return json.loads(f.read())

    def channel(self):
        with open(self.plist, "rb") as f:
            return plistlib.load(f).get("updateChannel")

    ANSWERS = ("--yes", "peek_links_to_other_sites", "--no", "little_window_hotkey_everywhere")

    def test_questions_first(self):
        before = h.snapshot(self.cra_dir)
        code, d, err = self.cli_json("habits")
        self.assertEqual(code, 5, err)
        self.assertEqual(d["error"]["type"], "ChoiceNeeded")
        names = [q["name"] for q in d["choices"]["settings"]]
        self.assertEqual(names, ["peek_links_to_other_sites", "little_window_hotkey_everywhere"])
        self.assertEqual(d["choices"]["settings"][0], {"name": "peek_links_to_other_sites", "arc": False, "cra": True})
        self.assertTrue(d["choices"]["blocker"])
        self.assertEqual(h.snapshot(self.cra_dir), before)
        (run, rec), = self.runs_of("habits")
        self.assertEqual(rec["status"], "refused")
        code, out, err = self.cli("habits", "--yes", "peek_links_to_other_sites")
        self.assertEqual(code, 5)
        self.assertIn("little_window_hotkey_everywhere: Arc off, Cra on", out)
        self.assertIn("--blocker ublock", out)
        self.assertEqual(self.cli("habits", "--yes", "no_such_setting")[0], 2)
        self.assertEqual(self.cli("habits", "--yes", "tidy_tabs", "--no", "tidy_tabs", "--blocker", "both")[0], 2)

    def test_answers_go_and_undo_by_key(self):
        args = self.ANSWERS + ("--blocker", "ublock", "--channel", "stable")
        code, d, err = self.cli_json("habits", *args)
        self.assertEqual(code, 0, err)
        c = d["counts"]
        self.assertEqual(c["settings_keys"], ["adAwayEnabled", "anudeepEnabled", "peekLinksToOtherSites"])
        self.assertEqual((c["channel_now"], c["channel_after"], c["preferences_change"]), ("new", "stable", True))
        self.assertTrue(c["two_blockers"])
        self.assertIn("--yes peek_links_to_other_sites", d["go_command"])
        self.assertIn("--channel stable", d["go_command"])
        code, out, err = self.cli("habits", "--go", *args)
        self.assertEqual(code, 0, err)
        s = self.settings()
        self.assertEqual((s["adAwayEnabled"], s["anudeepEnabled"], s["peekLinksToOtherSites"]), (False, False, False))
        self.assertIs(s["littleWindowShortcutEverywhere"], True)
        self.assertEqual(self.channel(), "stable")
        with open(self.plist, "rb") as f:
            self.assertEqual(sp.bplist_dates(f.read()), sp.bplist_dates(self.prefs))   # dates kept exact
        (run, rec), = self.runs_of("habits", "applied")
        self.assertEqual([a["kind"] for a in rec["actions"]], ["installed", "defaults_imported"])
        self.assertClean(h.tree_text(self.ctx.default_runs_root))

        # A change made in Cra since stays; only the run's keys go back.
        with open(self.cra.settings_json, "rb") as f:
            later = f.read().replace(b'"searchEngine" : "google"', b'"searchEngine" : "duckDuckGo"')
        h.write(self.cra.settings_json, later)
        code, d, err = self.cli_json("undo", "--run", run)
        self.assertEqual(code, 0, err)
        self.assertIn("later changes kept", d["counts"]["settings_json"])
        code, out, err = self.cli("undo", "--run", run, "--go")
        self.assertEqual(code, 0, err)
        s = self.settings()
        self.assertEqual(s["searchEngine"], "duckDuckGo")
        self.assertEqual((s["adAwayEnabled"], s["anudeepEnabled"], s["peekLinksToOtherSites"]), (True, True, True))
        self.assertIsNone(self.channel())
        self.assertEqual(S.read_json(os.path.join(run, "RUN.json"))["undo_kind"], "keys")

    def test_undo_whole(self):
        args = self.ANSWERS + ("--blocker", "both", "--channel", "stable")
        self.assertEqual(self.cli("habits", *args)[0], 0)
        self.assertEqual(self.cli("habits", "--go", *args)[0], 0)
        with open(self.cra.settings_json, "rb") as f:
            h.write(self.cra.settings_json, f.read().replace(b'"searchEngine" : "google"', b'"searchEngine" : "x"'))
        code, d, err = self.cli_json("undo", "--last", "habits", "--whole")
        self.assertEqual(code, 0, err)
        self.assertIn("--whole", d["go_command"])
        self.assertEqual(self.cli("undo", "--last", "habits", "--whole", "--go")[0], 0)
        with open(self.cra.settings_json, "rb") as f:
            self.assertEqual(f.read(), self.original)
        with open(self.plist, "rb") as f:
            self.assertEqual(plistlib.loads(f.read()), plistlib.loads(self.prefs))
        self.assertEqual(self.cli("undo", "--last", "history", "--whole")[0], 2)

    def test_untouched_file_goes_back_whole(self):
        args = self.ANSWERS + ("--blocker", "both")
        self.assertEqual(self.cli("habits", *args)[0], 0)
        self.assertEqual(self.cli("habits", "--go", *args)[0], 0)
        code, d, err = self.cli_json("undo", "--last", "habits")
        self.assertEqual(d["counts"]["settings_json"], "whole file back")
        self.assertEqual(d["counts"]["preferences"], "not changed by the run")
        self.assertEqual(self.cli("undo", "--last", "habits", "--go")[0], 0)
        with open(self.cra.settings_json, "rb") as f:
            self.assertEqual(f.read(), self.original)

    def test_blocker_cra_and_no_changes(self):
        code, d, err = self.cli_json("habits", "--no", "peek_links_to_other_sites,little_window_hotkey_everywhere",
                                     "--blocker", "cra")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["changes"], 0)
        self.assertTrue(any("Turn uBlock Origin off" in line for line in d["lines"]))
        before = h.snapshot(self.cra_dir)
        code, out, err = self.cli("habits", "--go", "--no", "peek_links_to_other_sites,little_window_hotkey_everywhere",
                                  "--blocker", "cra")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.snapshot(self.cra_dir), before)

    def test_blocker_refusals(self):
        h.write_json(self.cra.preferences, {"extensions": {"settings": {h.UBO_ID: {"state": 0}}}})
        code, d, err = self.cli_json("habits", *self.ANSWERS)
        self.assertEqual(code, 0, err)                                  # one blocker: no question
        self.assertFalse(d["counts"]["two_blockers"])
        code, out, err = self.cli("habits", "--blocker", "ublock", *self.ANSWERS)
        self.assertEqual(code, 2)
        self.assertIn("not on in every Cra profile", err)
        h.write_json(self.cra.preferences, {"extensions": {"settings": {h.UBO_ID: {"state": 1}}}})
        h.write(self.cra.settings_json, cra_json(synthetic_settings(customBlocklists=[sp.STRICT_LIST_ADDRESSES[1]])))
        code, out, err = self.cli("habits", "--blocker", "ublock", *self.ANSWERS)
        self.assertEqual(code, 3)
        self.assertIn("Strict blocking", err)

    def test_not_cras_layout(self):
        h.write_json(self.cra.settings_json, synthetic_settings())
        code, out, err = self.cli("habits", "--blocker", "both", *self.ANSWERS)
        self.assertEqual(code, 3)
        self.assertIn("one top-level line", err)

    def test_nothing_differs(self):
        h.arc_prefs_plist(os.path.join(self.ctx.default_export_root, h.COPY_NAME, "raw",
                                       "company.thebrowser.Browser.plist"),
                          modalEnabled=True, globalLittleBrowserHotkeyEnabled=True)
        code, d, err = self.cli_json("habits", "--blocker", "both")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["arc_settings_differences"], 0)
        self.assertEqual(d["counts"]["changes"], 0)
        self.assertEqual(d["counts"]["channel_now"], "new")

    def test_another_cra_folder_leaves_the_preferences_alone(self):
        """--cra-dir naming a copy: the update channel (macOS preferences of the Cra on this Mac) is neither
        read nor changed, and --channel is refused. settings.json of the copy is still handled."""
        other = os.path.join(self.root, "cra-copy")
        shutil.copytree(self.cra_dir, other, symlinks=True)
        args = ("--cra-dir", other) + self.ANSWERS + ("--blocker", "both")
        del self.ctx.defaults.log[:]
        code, d, err = self.cli_json("habits", *args)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.ctx.defaults.log, [])
        self.assertEqual((d["counts"]["channel_now"], d["counts"]["channel_read"]), (None, False))
        self.assertIn("Update channel: not read. It belongs to the Cra on this Mac, and --cra-dir names another "
                      "folder.", d["lines"])
        code, out, err = self.cli("habits", "--channel", "stable", *args)
        self.assertEqual(code, 2)
        self.assertIn("--channel", err)
        self.assertEqual(self.ctx.defaults.log, [])
        before = h.snapshot(self.cra_dir)
        code, out, err = self.cli("habits", "--go", *args)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.ctx.defaults.log, [])
        self.assertEqual(h.snapshot(self.cra_dir), before)               # the usual folder is untouched
        with open(self.plist, "rb") as f:
            self.assertEqual(f.read(), self.prefs)                       # and so are the preferences
        with open(CraData(other).settings_json, "rb") as f:
            self.assertFalse(json.loads(f.read())["peekLinksToOtherSites"])
        # The usual folder, named on the command line, still reads the channel.
        code, d, err = self.cli_json("habits", "--cra-dir", self.cra_dir, *(self.ANSWERS + ("--blocker", "both")))
        self.assertEqual(code, 0, err)
        self.assertEqual((d["counts"]["channel_now"], d["counts"]["channel_read"]), ("new", True))
        self.assertIn(("export", "dk.kildahl.cra"), self.ctx.defaults.log)

    def test_same_folder(self):
        a = os.path.join(self.root, "Folder")
        os.makedirs(a)
        lower = os.path.join(self.root, "folder")
        self.assertEqual(same_folder(a, lower), os.path.exists(lower))      # other case: only if the disk ignores case
        self.assertTrue(same_folder(a, a + os.sep))
        link = os.path.join(self.root, "link")
        os.symlink(a, link)
        self.assertTrue(same_folder(link, a))                                 # through a link
        self.assertFalse(same_folder(a, os.path.join(self.root, "other")))
        self.assertFalse(same_folder(os.path.join(self.root, "x"), os.path.join(self.root, "y")))

    def test_arc_settings_missing(self):
        os.unlink(os.path.join(self.ctx.default_export_root, h.COPY_NAME, "raw", "company.thebrowser.Browser.plist"))
        self.assertEqual(self.cli("habits")[0], 3)


if __name__ == "__main__":
    unittest.main()
