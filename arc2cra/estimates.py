"""Read-only counts for `check`: what each writing step would bring, and the extras.

Each function takes a CraData and an ArcCopy, opens files read-only (SQLite with mode=ro, JSON and
plist files plainly), and returns an OrderedDict of counts and booleans. On a missing or unreadable
input it returns {"available": False, "reason": <fixed text>}. Nothing here returns a URL, a title,
a search term, a domain or any other value from your data, and nothing here writes.

A writing step may give a more exact count through its own Step.estimate(); check prefers that.
These built-in estimates use the same matching rules as the steps:
  history  a URL is new when its exact string is not in Cra's urls table; a visit is new when the
           pair (URL string, visit_time) is not in Cra's visits (history-merge rules).
  archive  Cra's importer keeps Arc's newest 1,500 archived tabs whose saved address it accepts
           (ImportedAddress.keeps); an older one is missing when its address is not in Cra's
           archive.json (Importers.swift:368-394, and 804-817 at v0.1.71 or 802-815 at v1.0.0). Cra
           keeps up to 10,000.
  cmdt     Arc's Cmd-T picks with a web address (page picks, and tab picks that carry one); search
           picks only with --include-search. Keys as Cra makes them (lowercase, trimmed). Cra's own
           keys always win; Cra keeps at most 500 (SidebarStore.swift:4260-4268 at v0.1.71, 4326-4334
           at v1.0.0).
  icons    Arc's page icons whose page Cra does not map yet and whose page is in Cra's History now,
           or will be after the history step.
  habits   Arc preferences that differ from Cra's settings now (keys Cra maps itself, per its source).
From Cra 1.0.1 Cra's own import brings the Cmd-T memory, up to 10,000 archived tabs and (with Settings
ticked) 10 of the 12 habits itself; the same rules then find little or nothing left (versions.py).
"""

import collections
import datetime
import json
import os
import pathlib
import plistlib
import sqlite3
import unicodedata
import urllib.parse

from .readers import Unreadable, cra_settings, load_json, load_json_or_none
from .safety import HotJournal, journal_state, open_ro

ARCHIVE_CUT = 1500
ARCHIVE_CAP = 10000
CMDT_CAP = 500

# Swift's CharacterSet.whitespaces: tab, the 17 Zs code points and U+200B (measured with swiftc).
SWIFT_WHITESPACE = "\t" + "".join(chr(c) for c in (0x20, 0xA0, 0x1680, 0x2000, 0x2001, 0x2002, 0x2003, 0x2004,
                                                    0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A, 0x202F, 0x205F,
                                                    0x3000)) + "​"
PAGE_SUBTYPES = frozenset({"chromiumHistory", "chromiumNavigateWhatYouTyped", "chromiumNavigateSuggestion"})
SEARCH_SUBTYPES = frozenset({"chromiumSearchWhatYouTyped", "chromiumSearchSuggestion", "chromiumSearchHistory"})

UBO_ID = "cjpalhdlnbpafiamejdnhcphjbkeiagm"           # uBlock Origin's public Chrome Web Store id
ICLOUD_PASSWORDS_ID = "pejdijmoenmkgeppbflobdenhhabjlaj"  # iCloud Passwords' public Chrome Web Store id
UNSUPPORTED_MANIFEST_VERSION = 1 << 23                # Chromium's "Manifest V2" disable reason, which Cra overrides

# Permission types counted from Chromium's Preferences (profile.content_settings.exceptions).
PERMISSION_TYPES = ("geolocation", "notifications", "media_stream_mic", "media_stream_camera",
                    "automatic_downloads", "clipboard", "local_network_access", "midi_sysex", "sensors",
                    "popups", "sound", "storage_access", "window_placement", "idle_detection")

# Habits: (name, Cra settings.json key, Cra's default, Arc preference keys as (key, inverted)).
# Cra's source names the Arc key each setting mirrors (Packages/CraCore/Sources/CraCore/SidebarModel.swift,
# AppSettings, the same at v0.1.71 and v1.0.0: the comment on each property, and its decodeIfPresent(Bool.self)
# ?? default). There Cra's own Arc import reads none of these. disableShiftClickToOpenLinksInModal is Arc's other
# Shift-click Peek key, read the opposite way round (by its name, true means Shift-click Peek off), and counts only
# where shiftClickModalEntryPointEnabled is absent. Only a key Arc's preferences hold as a bool counts: an absent
# key says nothing about what you chose. The key names were checked against a real Arc preferences file, names only:
# 5-Second Previews is hoverCardsEnabled, which Cra's comment at those versions misnamed.
# At v1.0.1 the keys and defaults are the same but one (LITTLE_WINDOW_KEY below), and Cra's own Arc import reads ten of
# them (ArcHabitsImport.all, the same Arc keys in the same order): all but folderPreviews and chatGPTInCommandBar.
HABITS = (
    ("peek_links_to_other_sites", "peekLinksToOtherSites", True, (("modalEnabled", False),)),
    ("peek_on_shift_click", "peekOnShiftClick", True,
     (("shiftClickModalEntryPointEnabled", False), ("disableShiftClickToOpenLinksInModal", True))),
    ("little_window_hotkey_everywhere", "littleWindowShortcutEverywhere", True,
     (("globalLittleBrowserHotkeyEnabled", False),)),
    ("little_window_on_option_command_click", "littleWindowOnOptionCommandClick", False,
     (("optionCommandClickLittleArcEntryPointEnabled", False),)),
    ("folder_previews", "folderPreviews", True, (("folderPreviewEnabled", False),)),
    ("tidy_tabs", "tidyTabs", True, (("tidyTabsEnabled", False),)),
    ("tidy_tab_titles", "tidyTabTitles", False, (("renamePinnedTabsEnabled", False),)),
    ("tidy_downloads", "tidyDownloads", False, (("renameDownloadsEnabled", False),)),
    ("five_second_previews", "fiveSecondPreviews", False, (("hoverCardsEnabled", False),)),
    ("ask_on_page", "askOnPage", False, (("askOnPageEnabled", False),)),
    ("instant_links", "instantLinks", False, (("instantLinksEnabled", False),)),
    ("chatgpt_in_command_bar", "chatGPTInCommandBar", False, (("gptSiteSearchEnabled", False),)),
)

#: What each habit is, in Cra's words where its Settings names it (plain text for messages).
HABIT_LABELS = {
    "peek_links_to_other_sites": "Open a Peek window when clicking on links to other sites (Settings > Tabs & Links)",
    "peek_on_shift_click": "Open a Peek window when clicking on links with Shift held (Settings > Tabs & Links)",
    "little_window_hotkey_everywhere": "Open a Little Window with Option-Command-N from any app (Settings > Tabs & Links)",
    "little_window_on_option_command_click": "Open a Little Window when clicking a link with Option-Command held "
                                             "(Cra uses that click for Split View when this is off)",
    "folder_previews": "Previews of a folder's tabs when the pointer rests on it",
    "tidy_tabs": "Tidy Tabs (Settings > AI > Max)",
    "tidy_tab_titles": "Tidy Tab Titles (Settings > AI > Max)",
    "tidy_downloads": "Tidy Downloads (Settings > AI > Max)",
    "five_second_previews": "5-Second Previews (Settings > AI > Max)",
    "ask_on_page": "Ask on Page (Settings > AI > Max)",
    "instant_links": "Instant Links (Settings > AI > Max)",
    "chatgpt_in_command_bar": "ChatGPT in the Command Bar (Settings > AI > Max)",
}


def arc_habit_value(prefs, arc_keys):
    """Arc's value for one habit as a bool, or None when Arc's preferences hold none of its keys as a bool."""
    for key, inverted in arc_keys:
        v = prefs.get(key)
        if isinstance(v, bool):
            return (not v) if inverted else v
    return None


#: Cra 1.0.1 (#1771): on by default, and read from settings.json only once the one-time mark is there; without it
#: (a file an older Cra saved, which saved it off for everyone) Cra 1.0.1 turns it on (SidebarModel.swift:742-745,
#: 1505-1507). Cra 1.0.1 writes the mark at its next save.
LITTLE_WINDOW_KEY = "littleWindowOnOptionCommandClick"
LITTLE_WINDOW_MARK = "littleWindowOnOptionCommandClickDefaultMigrated"
#: The two habits Cra's own Arc import does not read, even from 1.0.1 with Settings ticked.
NOT_IMPORTED_BY_CRA = ("folder_previews", "chatgpt_in_command_bar")


def cra_habit_value(settings, cra_key, default, cra_1_0_1=False):
    """The value Cra reads for one habit from settings.json (cra_1_0_1: as Cra 1.0.1 and later read it)."""
    if cra_1_0_1 and cra_key == LITTLE_WINDOW_KEY:
        if settings.get(LITTLE_WINDOW_MARK) is not True:
            return True
        default = True
    value = settings.get(cra_key, default)
    return value if isinstance(value, bool) else default

CHROME_EPOCH = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc)


def unavailable(reason):
    return collections.OrderedDict([("available", False), ("reason", reason)])


def _uri(path):
    return "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"


def _attach(con, path, alias):
    if journal_state(path) == "hot":
        raise HotJournal("a database has a hot journal")
    con.execute("ATTACH DATABASE ? AS %s" % alias, (_uri(path),))


def _one(con, sql, params=()):
    return con.execute(sql, params).fetchone()[0]


def _has_table(con, schema, table):
    return _one(con, "SELECT COUNT(*) FROM %s.sqlite_master WHERE type = 'table' AND name = ?" % schema, (table,)) > 0


def _meta(con, schema):
    try:
        rows = dict(con.execute("SELECT key, value FROM %s.meta WHERE key IN ('version', 'last_compatible_version')"
                                % schema))
        return int(rows.get("version")), int(rows.get("last_compatible_version"))
    except (sqlite3.Error, TypeError, ValueError):
        return None, None


# ------------------------------------------------------------------------------------------ history

def history(cra, arc):
    if not os.path.isfile(arc.history_db):
        return unavailable("no History in the Arc copy")
    if not os.path.isfile(cra.history_db):
        return unavailable("no History in Cra's folder (open Cra once, then quit it)")
    try:
        con = open_ro(arc.history_db)
        try:
            _attach(con, cra.history_db, "cra")
            for schema in ("main", "cra"):
                for t in ("urls", "visits"):
                    if not _has_table(con, schema, t):
                        return unavailable("a History file has no %s table" % t)
            out = collections.OrderedDict([("available", True)])
            out["arc_urls"] = _one(con, "SELECT COUNT(*) FROM main.urls")
            out["arc_visits"] = _one(con, "SELECT COUNT(*) FROM main.visits")
            out["cra_urls"] = _one(con, "SELECT COUNT(*) FROM cra.urls")
            out["cra_visits"] = _one(con, "SELECT COUNT(*) FROM cra.visits")
            out["urls_not_in_cra"] = _one(con, "SELECT COUNT(*) FROM main.urls a WHERE NOT EXISTS "
                                               "(SELECT 1 FROM cra.urls c WHERE c.url = a.url)")
            out["visits_not_in_cra"] = _one(con, "SELECT COUNT(*) FROM main.visits v JOIN main.urls u ON u.id = v.url "
                                                 "WHERE NOT EXISTS (SELECT 1 FROM cra.urls cu JOIN cra.visits cv "
                                                 "ON cv.url = cu.id WHERE cu.url = u.url AND cv.visit_time = v.visit_time)")
            av, ac = _meta(con, "main")
            cv, cc = _meta(con, "cra")
            out["arc_schema_version"], out["cra_schema_version"] = av, cv
            out["work"] = out["visits_not_in_cra"]
            return out
        finally:
            con.close()
    except HotJournal:
        return unavailable("a History file has a hot journal (start the browser, quit it, run again)")
    except sqlite3.Error:
        return unavailable("a History file cannot be read")


# ------------------------------------------------------------------------------------------ archive

def _swift_trim(s):
    ws = "\t\n\x0b\x0c\r\x85"

    def is_ws(ch):
        return ch in ws or unicodedata.category(ch) in ("Zs", "Zl", "Zp")
    i, j = 0, len(s)
    while i < j and is_ws(s[i]):
        i += 1
    while j > i and is_ws(s[j - 1]):
        j -= 1
    return s[i:j]


def keeps(url):
    """Cra's ImportedAddress.keeps: what an import brings over (blank and new-tab pages, blob:, place:
    and cra: addresses stay out)."""
    u = _swift_trim(url).lower()
    if u in ("", "about:blank", "about:newtab", "about:home") or u.startswith("about:blank#") \
            or u.startswith("about:blank?"):
        return False
    if u.startswith("blob:") or u.startswith("place:") or u.startswith("cra:"):
        return False
    at = u.find("://")
    if at < 0 or u[:at] in ("http", "https"):
        return True
    rest = u[at + 3:]
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    return not (host in ("newtab", "startpage", "startpageshared") or rest.startswith("vivaldi-webui/startpage"))


def archive(cra, arc):
    try:
        root = load_json(arc.archive_items, "Arc's archive")
    except Unreadable as e:
        return unavailable(str(e))
    items = root.get("items") if isinstance(root, dict) else None
    if not isinstance(items, list):
        return unavailable("Arc's archive has an unexpected shape")
    kept = []
    entries = 0
    for e in items:
        if not isinstance(e, dict):
            continue
        entries += 1
        si = e.get("sidebarItem")
        d = si.get("data") if isinstance(si, dict) else None
        tab = d.get("tab") if isinstance(d, dict) else None
        u = tab.get("savedURL") if isinstance(tab, dict) else None
        t = e.get("archivedAt")
        if isinstance(u, str) and keeps(u) and isinstance(t, (int, float)) and not isinstance(t, bool):
            kept.append((float(t), u))
    kept.sort(key=lambda x: x[0], reverse=True)
    older = kept[ARCHIVE_CUT:]
    cra_archive = load_json_or_none(cra.archive_json)
    if not isinstance(cra_archive, list):
        return unavailable("Cra's archive.json is missing or cannot be read")
    known = set()
    for e in cra_archive:
        tab = (((e.get("item") or {}).get("data") or {}).get("tab") or {}).get("_0") if isinstance(e, dict) else None
        if isinstance(tab, dict) and isinstance(tab.get("url"), str):
            known.add(tab["url"])
    missing = sum(1 for _, u in older if u not in known)
    out = collections.OrderedDict([
        ("available", True), ("arc_entries", entries), ("arc_entries_cra_keeps", len(kept)),
        ("older_than_the_1500_cut", len(older)), ("older_already_in_cra", len(older) - missing),
        ("missing", missing), ("cra_entries", len(cra_archive)),
        ("fits_under_cap", not missing or len(cra_archive) + missing <= ARCHIVE_CAP),
        ("corrupt_file_present", os.path.lexists(cra.archive_json + ".corrupt"))])
    out["work"] = missing
    return out


# ------------------------------------------------------------------------------------------ cmdt

def normalize_query(typed):
    """Swift's query.lowercased().trimmingCharacters(in: .whitespaces)."""
    return "".join(ch.lower() for ch in typed).strip(SWIFT_WHITESPACE)


def classify(q):
    t, sub = q.get("type"), q.get("subtype")
    if t == "chromiumArchetype":
        if sub in PAGE_SUBTYPES:
            return "page"
        if sub in SEARCH_SUBTYPES:
            return "search"
        return "unknown"
    if t == "topDomain":
        return "page"
    if t == "tab":
        return "tab"
    if t == "searchWhatYouTyped":
        return "search_text_only"
    return "unknown"


def cmdt(cra, arc, include_search=False):
    from .arcexport import arc_sidebar
    if not os.path.isfile(arc.ranking):
        return unavailable("no Cmd-T memory file in the Arc copy")
    try:
        ranking = arc_sidebar.read_ranking(pathlib.Path(arc.arc))
    except Exception:
        return unavailable("Arc's Cmd-T memory cannot be read")
    if not isinstance(ranking, dict):
        return unavailable("Arc's Cmd-T memory cannot be read")
    groups = collections.Counter()
    keys = set()
    read = 0
    for prof in ranking.get("profiles") or []:
        for q in prof.get("queries") or []:
            read += 1
            g = classify(q) if q.get("decoded") else "unknown"
            groups[g] += 1
            url = q.get("url") or ""
            if g not in ("page", "tab") and not (g == "search" and include_search):
                continue
            if not url.lower().startswith(("http://", "https://")):
                continue
            k = normalize_query(q.get("typed") or "")
            if k:
                keys.add(unicodedata.normalize("NFC", k))
    bar = load_json_or_none(cra.commandbar_json)
    if not isinstance(bar, dict) or not isinstance(bar.get("queriesToSelected"), dict):
        return unavailable("Cra's commandbar.json is missing or cannot be read")
    cra_keys = {unicodedata.normalize("NFC", k) for k in bar["queriesToSelected"]}
    missing = len(keys - cra_keys)
    room = max(0, CMDT_CAP - len(cra_keys))
    out = collections.OrderedDict([
        ("available", True), ("arc_picks", read), ("page_picks", groups["page"]), ("tab_picks", groups["tab"]),
        ("search_picks", groups["search"]), ("other_picks", read - groups["page"] - groups["tab"] - groups["search"]),
        ("usable_keys", len(keys)), ("keys_cra_has", len(keys & cra_keys)), ("cra_picks", len(cra_keys)),
        ("cap", CMDT_CAP), ("would_add", min(missing, room)), ("over_the_cap", max(0, missing - room)),
        ("search_picks_included", bool(include_search)),
        ("corrupt_file_present", os.path.lexists(cra.commandbar_json + ".corrupt"))])
    out["work"] = out["would_add"]
    return out


# ------------------------------------------------------------------------------------------ icons

def icons(cra, arc):
    for p, what in ((arc.favicons_db, "no Favicons in the Arc copy"), (cra.favicons_db, "no Favicons in Cra's folder"),
                    (cra.history_db, "no History in Cra's folder")):
        if not os.path.isfile(p):
            return unavailable(what)
    try:
        con = open_ro(arc.favicons_db)
        try:
            _attach(con, cra.favicons_db, "cf")
            _attach(con, cra.history_db, "ch")
            have_arc_history = os.path.isfile(arc.history_db)
            if have_arc_history:
                _attach(con, arc.history_db, "ah")
            for schema, t in (("main", "icon_mapping"), ("cf", "icon_mapping"), ("ch", "urls")):
                if not _has_table(con, schema, t):
                    return unavailable("a database has no %s table" % t)
            pages = ("(SELECT DISTINCT page_url AS u FROM main.icon_mapping m WHERE NOT EXISTS "
                     "(SELECT 1 FROM cf.icon_mapping c WHERE c.page_url = m.page_url))")
            in_cra = "EXISTS (SELECT 1 FROM ch.urls u WHERE u.url = p.u)"
            out = collections.OrderedDict([("available", True)])
            out["arc_pages"] = _one(con, "SELECT COUNT(DISTINCT page_url) FROM main.icon_mapping")
            out["pages_cra_maps_already"] = out["arc_pages"] - _one(con, "SELECT COUNT(*) FROM %s p" % pages)
            out["addable_now"] = _one(con, "SELECT COUNT(*) FROM %s p WHERE %s" % (pages, in_cra))
            if have_arc_history:
                out["addable_after_history_step"] = _one(
                    con, "SELECT COUNT(*) FROM %s p WHERE %s OR EXISTS (SELECT 1 FROM ah.urls a WHERE a.url = p.u)"
                    % (pages, in_cra))
            else:
                out["addable_after_history_step"] = out["addable_now"]
            out["arc_favicons_bytes"] = os.path.getsize(arc.favicons_db)
            out["work"] = max(out["addable_now"], out["addable_after_history_step"])
            return out
        finally:
            con.close()
    except HotJournal:
        return unavailable("a database has a hot journal (start the browser, quit it, run again)")
    except sqlite3.Error:
        return unavailable("a Favicons or History file cannot be read")


# ------------------------------------------------------------------------------------------ habits

def arc_prefs(arc):
    try:
        with open(arc.prefs_plist, "rb") as f:
            data = plistlib.load(f)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    return data if isinstance(data, dict) else None


def habits(cra, arc, cra_1_0_1=False):
    prefs = arc_prefs(arc)
    if prefs is None:
        return unavailable("Arc's settings are not in the copy")
    settings = cra_settings(cra)
    out = collections.OrderedDict([("available", True)])
    deltas = 0
    for name, cra_key, default, arc_keys in HABITS:
        arc_value = arc_habit_value(prefs, arc_keys)
        cra_value = cra_habit_value(settings, cra_key, default, cra_1_0_1)
        differs = arc_value is not None and arc_value != cra_value
        deltas += int(differs)
        out[name] = collections.OrderedDict([("cra_key", cra_key), ("arc_set", arc_value is not None),
                                             ("arc", arc_value), ("cra", cra_value), ("differs", differs)])
    out["arc_shortcut_file"] = os.path.isfile(arc.keybindings)
    out["differences"] = deltas
    out["work"] = deltas
    return out


# ------------------------------------------------------------------------------------------ extras

def _profile_extension_settings(profile_dir):
    merged = {}
    for name in ("Preferences", "Secure Preferences"):
        root = load_json_or_none(os.path.join(profile_dir, name))
        s = ((root or {}).get("extensions") or {}).get("settings") if isinstance(root, dict) else None
        if isinstance(s, dict):
            merged.update(s)
    return merged


def _ext_disabled(entry):
    reasons = entry.get("disable_reasons")
    if isinstance(reasons, list) and reasons:
        return any(r != UNSUPPORTED_MANIFEST_VERSION for r in reasons)
    if isinstance(reasons, int) and not isinstance(reasons, bool) and reasons:
        return (reasons & ~UNSUPPORTED_MANIFEST_VERSION) != 0
    return entry.get("state") == 0


def cra_extension(cra, ext_id, name):
    """(installed, on): an extension Cra loads from its Extensions folder, and whether it is on in Default."""
    installed = False
    if os.path.isdir(cra.extensions_dir):
        for folder in os.listdir(cra.extensions_dir):
            m = load_json_or_none(os.path.join(cra.extensions_dir, folder, "manifest.json"))
            if folder == ext_id or (isinstance(m, dict) and m.get("name") == name):
                installed = True
                break
    if not installed:
        return False, False
    entry = _profile_extension_settings(cra.profile).get(ext_id)
    # No entry yet: Chromium installs a --load-extension folder at the next launch, switched on.
    return True, (not _ext_disabled(entry)) if isinstance(entry, dict) else True


def blockers(cra):
    settings = cra_settings(cra)
    lists_on = settings.get("adAwayEnabled", True) is not False or settings.get("anudeepEnabled", True) is not False
    ubo_installed, ubo_on = cra_extension(cra, UBO_ID, "uBlock Origin")
    return collections.OrderedDict([("cra_blocker_on", lists_on), ("ublock_origin_installed", ubo_installed),
                                    ("ublock_origin_on", ubo_on), ("two_blockers", bool(lists_on and ubo_on))])


def password_managers(cra):
    out = collections.OrderedDict()
    count = None
    if os.path.isfile(cra.login_data):
        try:
            con = open_ro(cra.login_data)
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(logins)")}
                if cols:
                    where = " WHERE blacklisted_by_user = 0" if "blacklisted_by_user" in cols else ""
                    count = _one(con, "SELECT COUNT(*) FROM logins" + where)
            finally:
                con.close()
        except (sqlite3.Error, HotJournal):
            count = None
    installed, on = cra_extension(cra, ICLOUD_PASSWORDS_ID, "iCloud Passwords")
    out["cra_saved_passwords"] = count
    out["icloud_passwords_extension"] = installed
    out["icloud_passwords_on"] = on
    out["two_password_managers"] = bool(count and on)
    return out


def _permission_counts(prefs_path):
    root = load_json_or_none(prefs_path)
    if not isinstance(root, dict):
        return None
    ex = ((root.get("profile") or {}).get("content_settings") or {}).get("exceptions") or {}
    out = collections.OrderedDict()
    for t in PERMISSION_TYPES:
        entries = ex.get(t)
        if not isinstance(entries, dict):
            continue
        allow = block = other = 0
        for v in entries.values():
            s = v.get("setting") if isinstance(v, dict) else None
            if s == 1:
                allow += 1
            elif s == 2:
                block += 1
            else:
                other += 1
        if allow or block or other:
            out[t] = collections.OrderedDict([("allow", allow), ("block", block), ("other", other)])
    zoom = 0
    levels = (root.get("partition") or {}).get("per_host_zoom_levels")
    if isinstance(levels, dict):
        for part in levels.values():
            if isinstance(part, dict):
                zoom += len(part)
    pairs = 0
    allowed = (root.get("protocol_handler") or {}).get("allowed_origin_protocol_pairs")
    if isinstance(allowed, dict):
        for v in allowed.values():
            if isinstance(v, dict):
                pairs += sum(1 for x in v.values() if x is True)
    return collections.OrderedDict([("permissions", out), ("zoom_levels", zoom), ("apps_allowed_to_open", pairs)])


def permissions(cra, arc):
    return collections.OrderedDict([("arc", _permission_counts(arc.preferences)),
                                    ("cra", _permission_counts(cra.preferences))])


def _sidebar_urls(arc):
    """Every savedURL in Arc's StorableSidebar.json, as a set (never returned to a report)."""
    root = load_json_or_none(arc.sidebar)
    urls = set()
    stack = [root]
    seen = 0
    while stack and seen < 5000000:
        o = stack.pop()
        seen += 1
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "savedURL" and isinstance(v, str):
                    urls.add(v)
                elif isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(o, list):
            stack.extend(x for x in o if isinstance(x, (dict, list)))
    return urls


def bookmarks(arc):
    """Arc's hidden Chromium bookmarks: is it a one-day import (for example from Safari) never used?"""
    root = load_json_or_none(arc.bookmarks)
    if not isinstance(root, dict) or not isinstance(root.get("roots"), dict):
        return unavailable("no Chromium bookmarks in the Arc copy")
    urls, folders, days, imported_folder = [], 0, collections.Counter(), False
    stack = [(n, 0) for n in root["roots"].values() if isinstance(n, dict)]
    while stack:
        node, depth = stack.pop()
        if depth > 64:
            continue
        if node.get("type") == "url":
            u = node.get("url")
            if isinstance(u, str):
                urls.append(u)
                try:
                    us = int(node.get("date_added", "0"))
                    days[(CHROME_EPOCH + datetime.timedelta(microseconds=us)).date().isoformat()] += 1
                except (TypeError, ValueError, OverflowError):
                    pass
        elif isinstance(node.get("children"), list):
            if depth > 0:
                folders += 1
                n = node.get("name")
                if isinstance(n, str) and n.strip().lower().startswith("imported"):
                    imported_folder = True
            stack.extend((c, depth + 1) for c in node["children"] if isinstance(c, dict))
    distinct = set(urls)
    in_sidebar = len(distinct & _sidebar_urls(arc)) if distinct else 0
    top_day_share = (max(days.values()) / float(sum(days.values()))) if days else 0.0
    one_day = top_day_share >= 0.9
    unused = in_sidebar <= max(3, len(distinct) // 20)
    if not urls:
        verdict = "none"
    elif one_day and unused:
        verdict = "one-day import, likely never used"
    else:
        verdict = "in use"
    return collections.OrderedDict([
        ("available", True), ("bookmarks", len(urls)), ("distinct_addresses", len(distinct)), ("folders", folders),
        ("days_added", len(days)), ("share_added_on_busiest_day", round(top_day_share, 3)),
        ("imported_folder_name", imported_folder), ("also_in_arc_sidebar", in_sidebar), ("verdict", verdict)])


def cookies_left_behind(arc, now):
    """Arc's cookies by kind. Cra's import skips partitioned (embedded) and expired ones by design.
    Counts rows only; nothing is decrypted."""
    path = arc.cookies_db
    if not os.path.isfile(path):
        return unavailable("no Cookies database in the Arc copy")
    try:
        con = open_ro(path)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(cookies)")}
            if not cols:
                return unavailable("the Cookies database has no cookies table")
            now_us = int((now - CHROME_EPOCH).total_seconds() * 1000000)
            out = collections.OrderedDict([("available", True)])
            out["total"] = _one(con, "SELECT COUNT(*) FROM cookies")
            if "top_frame_site_key" in cols:
                out["partitioned"] = _one(con, "SELECT COUNT(*) FROM cookies WHERE top_frame_site_key != ''")
            else:
                out["partitioned"] = 0
            if "has_expires" in cols and "expires_utc" in cols:
                out["expired"] = _one(con, "SELECT COUNT(*) FROM cookies WHERE has_expires = 1 AND expires_utc < ?",
                                      (now_us,))
            return out
        finally:
            con.close()
    except (sqlite3.Error, HotJournal):
        return unavailable("the Cookies database cannot be read")


BUILT_IN = collections.OrderedDict([("history", history), ("archive", archive), ("cmdt", cmdt),
                                    ("icons", icons), ("habits", habits)])


def json_safe(obj):
    """Round-trip through JSON so a report holds plain types only."""
    return json.loads(json.dumps(obj))
