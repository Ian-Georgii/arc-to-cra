"""Arc's Cmd-T memory into Cra's commandbar.json (queriesToSelected), as a new file. Internal to arc2cra:
the `cmdt` step (arc2cra/cmdt.py) calls these functions; it does the backup and the swap.

What is merged: Arc's page-address picks and Arc's tab picks that carry an address, both as address
picks. Search-address picks only when asked (include_search). Command, no-address and non-web picks
are dropped. Cra's entries always win, are never dropped or changed, and the result stays within
Cra's 500-pick cap. commandUsage and recentlySwitchedToTabs pass through untouched.

Everything returned is counts, hashes and booleans: never a key, an address, a title, a domain or
any other row content.

What Cra's decoder accepts (Cra's MIT source, https://github.com/VictorKildahl/cra at tags v0.1.71, v1.0.0 and
v1.0.1, where the type, the coder and the pick recording are the same):
  - Type: RankingData, Packages/CraCore/Sources/CraCore/SidebarModel.swift:1360-1370 (1405-1415 at v1.0.0).
    Synthesized Codable, no custom init(from:), no extension: every one of the three keys is required.
      recentlySwitchedToTabs: [UUID: [Date]]   queriesToSelected: [String: String]   commandUsage: [String: Int]
  - Coder: JSONStore in Sources/Cra/Services/Persistence.swift. Encoder outputFormatting [.prettyPrinted,
    .sortedKeys], dateEncodingStrategy .iso8601; decoder dateDecodingStrategy .iso8601. A file that fails to
    decode is renamed <name>.corrupt and Cra starts with an empty RankingData (SidebarStore.swift:197, 205 at
    v1.0.0).
  - A [UUID: [Date]] dictionary encodes as a flat [uuid, [dates], uuid, [dates], ...] array (UUID is not a
    String/Int key). Recorded fixture: Packages/CraCore/Tests/CraCoreTests/Fixtures/Model/recorded/commandbar.json.
  - Measured with a replica of RankingData and the same coder settings, compiled with swiftc (Swift 6.4,
    macOS 27), on synthetic files (run again for v1.0.0, with the same results):
      fails: a missing key; recentlySwitchedToTabs as an object; an odd-length array; a non-UUID or dash-less
        UUID; a date with a space for T, no zone, date only, lowercase t/z, month 13, or a number; commandUsage
        true, 1.5, "1" or above Int64; a null or a number in queriesToSelected; a lone surrogate; a top-level array.
      decodes: lowercase UUIDs, +01:00 and +0100 offsets, fractional seconds (precision lost on re-save), 1.0 and
        1e2 as Int, an extra top-level key, a BOM, a trailing newline, an empty key, duplicate keys (silently one
        kept), two canonically equivalent keys (silently collapse into one: Swift String equality is Unicode
        canonical equivalence), two UUIDs differing only in case (collapse into one).
    check_bytes() accepts a strict subset of what decodes: it also refuses duplicates, canonically equivalent
    keys, extra keys, floats, fractional seconds, a BOM and case-duplicate UUIDs.
  - Byte form: the replica's encoder re-encodes a commandbar.json byte for byte, except that the order of the
    recentlySwitchedToTabs pairs is random per process (Swift's hash seed), so Cra's own saves vary there too.
    Measured on synthetic data: keys sorted by Unicode code point (UTF-8 byte order; "10" < "9" < "B" < "_" < "a"),
    `"key" : value`, two-space indent, empty containers as "{\\n\\n<indent>}", "/" written as "\\/", \\b \\f \\n
    \\r \\t short escapes, other controls as \\u00xx (lowercase hex), everything else raw UTF-8 (DEL and U+2028
    too), no trailing newline. This module writes exactly that form, so Cra's next save changes nothing but the
    pair order.
  - Keys: Cra records picks with query.lowercased().trimmingCharacters(in: .whitespaces)
    (SidebarStore.swift:4260-4268, 4326-4334 at v1.0.0). Measured: Swift's lowercased() maps each scalar on its
    own (no final-sigma rule, unlike Python's str.lower()), and CharacterSet.whitespaces is U+0009, the 17 Zs code
    points and U+200B.
  - Cap: recordQuerySelection removes keys.first (an arbitrary key; Swift dictionaries are unordered, so the pick
    just made can be the one removed) whenever a new pick takes the count past 500. Loading never trims. So a file
    over 500 keeps losing random picks; this never writes more than the cap (500), and never removes Cra's own.
  - Cra 1.0.1's own Arc import brings Arc's picks too (ImportedCommandBarPicks, SidebarStore.adoptCommandBarPicks,
    SidebarStore.swift:4392-4401): page picks and tab picks with a web address, under the same key
    (ImportedCommandBarPicks.key) and only for keys Cra lacks, newest first, into the room under the same 500
    (ImportedCommandBarPicks.cap). Searches stay behind. After it, this merge finds those keys in Cra and adds none.

Python standard library only. No network, no subprocess. Inputs are read, never written.
"""

import collections
import datetime
import hashlib
import json
import re
import time
import unicodedata

TOOL_VERSION = 1
DEFAULT_CAP = 500
TOP_KEYS = ("commandUsage", "queriesToSelected", "recentlySwitchedToTabs")
INT64_MIN, INT64_MAX = -(2 ** 63), 2 ** 63 - 1

# Swift CharacterSet.whitespaces on macOS 27, enumerated with swiftc: U+0009, the 17 Zs code points, and U+200B.
SWIFT_WHITESPACE = ("\t\u0020\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
                    "\u200a\u200b\u202f\u205f\u3000")

PAGE_SUBTYPES = frozenset({"chromiumHistory", "chromiumNavigateWhatYouTyped", "chromiumNavigateSuggestion"})
SEARCH_SUBTYPES = frozenset({"chromiumSearchWhatYouTyped", "chromiumSearchSuggestion", "chromiumSearchHistory"})
GROUP_RANK = {"page": 0, "tab": 1, "search": 2}

UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d+)?(Z|([+-])(\d{2}):(\d{2}))$")


class Refused(Exception):
    """Bad usage or an unsafe request: nothing is written. The message is a reason code, never data."""


class Invalid(Exception):
    """An input or output breaks the rules. The message is a reason code, never data."""


# --------------------------------------------------------------------------------------------------------------
# Keys, as Cra makes them
# --------------------------------------------------------------------------------------------------------------

def normalize_query(typed):
    """Swift's query.lowercased().trimmingCharacters(in: .whitespaces): per-scalar lowercase, then trim."""
    return "".join(ch.lower() for ch in typed).strip(SWIFT_WHITESPACE)


def key_identity(key):
    """Swift String equality is canonical equivalence: two keys equal under NFC are one dictionary key."""
    return unicodedata.normalize("NFC", key)


def utf8_ok(s):
    try:
        s.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def is_chrome_key(key):
    """Cra looks a query up as ChromePageAddress.query(...), chrome:// -> cra://, so such a key is never found."""
    return key.startswith("chrome://")


def is_web_url(url):
    low = url.lower()
    return low.startswith("http://") or low.startswith("https://")


def url_clean(url):
    """A canonical URL has no whitespace or control characters."""
    return not any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch in SWIFT_WHITESPACE or ch in "\u0085\u2028\u2029"
                   for ch in url)


# --------------------------------------------------------------------------------------------------------------
# Cra's encoder, byte for byte (JSONEncoder [.prettyPrinted, .sortedKeys])
# --------------------------------------------------------------------------------------------------------------

_SHORT_ESCAPES = {'"': '\\"', "\\": "\\\\", "/": "\\/", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r",
                  "\t": "\\t"}


def _enc_str(s):
    out = ['"']
    for ch in s:
        esc = _SHORT_ESCAPES.get(ch)
        if esc is not None:
            out.append(esc)
        elif ord(ch) < 0x20:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _enc(v, level):
    pad, inner = "  " * level, "  " * (level + 1)
    if isinstance(v, _JSONFloat):
        raise Invalid("float_value")
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return _enc_str(v)
    if v is None:
        return "null"
    if isinstance(v, dict):
        if not v:
            return "{\n\n" + pad + "}"
        return "{\n" + ",\n".join(inner + _enc_str(k) + " : " + _enc(v[k], level + 1) for k in sorted(v)) + "\n" + pad + "}"
    if isinstance(v, list):
        if not v:
            return "[\n\n" + pad + "]"
        return "[\n" + ",\n".join(inner + _enc(x, level + 1) for x in v) + "\n" + pad + "]"
    raise Invalid("unencodable_value")


def encode_cra_style(obj):
    return _enc(obj, 0).encode("utf-8")


# --------------------------------------------------------------------------------------------------------------
# Strict JSON reading and the decoder's rules
# --------------------------------------------------------------------------------------------------------------

class _JSONFloat(str):
    """A JSON number with a fraction or exponent, kept apart from ints (Cra's file has none)."""


class _DupKeys(dict):
    """An object that had a repeated key."""


def _pairs_hook(pairs):
    d = {}
    dup = False
    for k, v in pairs:
        if k in d:
            dup = True
        d[k] = v
    if dup:
        d = _DupKeys(d)
    return d


def _bad_constant(_name):
    raise ValueError("non_finite_number")


def parse_strict(data):
    """Bytes -> (object, violations). Rejects non-UTF-8, a BOM, NaN/Infinity; marks floats and duplicate keys."""
    v = collections.Counter()
    if data.startswith(b"\xef\xbb\xbf"):
        v["bom"] += 1
        return None, v
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        v["not_utf8"] += 1
        return None, v
    try:
        obj = json.loads(text, object_pairs_hook=_pairs_hook, parse_float=_JSONFloat, parse_constant=_bad_constant)
    except ValueError:
        v["json_syntax"] += 1
        return None, v
    return obj, v


def _walk_dups(o, v):
    if isinstance(o, _DupKeys):
        v["duplicate_key"] += 1
    if isinstance(o, dict):
        for x in o.values():
            _walk_dups(x, v)
    elif isinstance(o, list):
        for x in o:
            _walk_dups(x, v)


def date_ok(s):
    """Returns (ok, fractional). Cra writes YYYY-MM-DDTHH:MM:SSZ; offsets with a colon are accepted too."""
    m = DATE_RE.match(s)
    if not m:
        return False, False
    y, mo, d, h, mi, se = (int(m.group(i)) for i in range(1, 7))
    try:
        datetime.datetime(y, mo, d, h, mi, se)
    except ValueError:
        return False, False
    if m.group(9) is not None and (int(m.group(10)) > 23 or int(m.group(11)) > 59):
        return False, False
    return True, m.group(7) is not None


def validate_ranking(obj, cap=None):
    """The decoder's rules for RankingData, made stricter (see the module notes). Returns (violations, warnings, stats).
    Every count, never a value."""
    v = collections.Counter()
    w = collections.Counter()
    st = {"queriesToSelected": 0, "commandUsage": 0, "recentlySwitchedToTabs_tabs": 0, "recentlySwitchedToTabs_dates": 0}
    _walk_dups(obj, v)
    if not isinstance(obj, dict):
        v["top_not_object"] += 1
        return v, w, st
    for k in TOP_KEYS:
        if k not in obj:
            v["top_missing_key"] += 1
    if any(k not in TOP_KEYS for k in obj):
        v["top_extra_key"] += 1

    q = obj.get("queriesToSelected")
    if "queriesToSelected" in obj:
        if not isinstance(q, dict):
            v["q_not_object"] += 1
        else:
            st["queriesToSelected"] = len(q)
            ids = collections.Counter()
            for key, url in q.items():
                if not utf8_ok(key):
                    v["q_text_not_utf8"] += 1
                    continue
                ids[key_identity(key)] += 1
                if not isinstance(url, str) or isinstance(url, _JSONFloat):
                    v["q_value_not_string"] += 1
                    continue
                if not utf8_ok(url):
                    v["q_text_not_utf8"] += 1
                    continue
                if key == "":
                    w["q_key_empty"] += 1
                elif normalize_query(key) != key:
                    w["q_key_not_normalized"] += 1
                if is_chrome_key(key):
                    w["q_key_chrome_scheme"] += 1
                if not is_web_url(url):
                    w["q_value_not_web"] += 1
            dups = sum(n - 1 for n in ids.values() if n > 1)
            if dups:
                v["q_canonical_duplicate_key"] += dups
            if cap is not None and len(q) > cap:
                v["q_over_cap"] += 1

    cu = obj.get("commandUsage")
    if "commandUsage" in obj:
        if not isinstance(cu, dict):
            v["cu_not_object"] += 1
        else:
            st["commandUsage"] = len(cu)
            for key, n in cu.items():
                if not utf8_ok(key):
                    v["cu_text_not_utf8"] += 1
                elif isinstance(n, bool) or not isinstance(n, int):
                    v["cu_value_not_int"] += 1
                elif not INT64_MIN <= n <= INT64_MAX:
                    v["cu_value_out_of_range"] += 1

    rs = obj.get("recentlySwitchedToTabs")
    if "recentlySwitchedToTabs" in obj:
        if not isinstance(rs, list):
            v["rs_not_list"] += 1
        elif len(rs) % 2:
            v["rs_odd_length"] += 1
        else:
            seen = set()
            for i in range(0, len(rs), 2):
                tab, dates = rs[i], rs[i + 1]
                st["recentlySwitchedToTabs_tabs"] += 1
                if not isinstance(tab, str) or isinstance(tab, _JSONFloat) or not UUID_RE.match(tab):
                    v["rs_uuid_invalid"] += 1
                elif tab.upper() in seen:
                    v["rs_uuid_duplicate"] += 1
                else:
                    seen.add(tab.upper())
                if not isinstance(dates, list):
                    v["rs_dates_not_list"] += 1
                    continue
                if len(dates) > 10:
                    w["rs_more_than_10_dates"] += 1
                for d in dates:
                    st["recentlySwitchedToTabs_dates"] += 1
                    if not isinstance(d, str) or isinstance(d, _JSONFloat):
                        v["rs_date_not_string"] += 1
                        continue
                    ok, frac = date_ok(d)
                    if not ok:
                        v["rs_date_invalid"] += 1
                    elif frac:
                        v["rs_date_fractional"] += 1
    return +v, +w, st


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def load_cra(path, cap_for_rules=None):
    """Reads and validates a Cra commandbar.json. Raises Invalid (reason code) if it breaks a rule."""
    data = read_bytes(path)
    obj, v = parse_strict(data)
    if obj is None:
        raise Invalid("cra_in_unreadable:" + ",".join(sorted(v)))
    v2, w, st = validate_ranking(obj, cap_for_rules)
    v = +(v + v2)
    if v:
        raise Invalid("cra_in_breaks_rules:" + ",".join("%s=%d" % kv for kv in sorted(v.items())))
    return obj, data, w, st


# --------------------------------------------------------------------------------------------------------------
# Arc's picks (readable/cmdt-arc-ranking.json, written by tools/arc-export/arc_sidebar.py read_ranking)
# --------------------------------------------------------------------------------------------------------------

def parse_selected_at(s):
    """readable selected_at: ISO 8601 local with offset, whole seconds. -> UTC seconds, or None."""
    if not isinstance(s, str) or not s:
        return None
    t = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.timestamp()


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


def read_arc(arc_obj, include_search, include_tabs):
    """-> (kept picks, stats). A pick is (identity, key, url, group, when). Counts only in stats."""
    st = {"profiles": 0, "picks_read": 0, "by_group_read": collections.Counter(), "dropped": collections.Counter(),
          "undated": 0, "kept_by_group": collections.Counter()}
    if not isinstance(arc_obj, dict) or not isinstance(arc_obj.get("profiles"), list):
        raise Invalid("arc_ranking_not_readable_shape")
    kept = []
    excluded_dates = {}  # identity -> newest date among picks left out by choice (search/tab), for a count only
    for prof in arc_obj["profiles"]:
        if not isinstance(prof, dict) or not isinstance(prof.get("queries"), list):
            raise Invalid("arc_ranking_profile_shape")
        st["profiles"] += 1
        for q in prof["queries"]:
            st["picks_read"] += 1
            if not isinstance(q, dict) or not isinstance(q.get("typed"), str):
                st["dropped"]["malformed"] += 1
                continue
            group = classify(q)
            st["by_group_read"][group] += 1
            if q.get("decoded") is not True:
                st["dropped"]["undecoded"] += 1
                continue
            if group == "unknown":
                st["dropped"]["unknown_type"] += 1
                continue
            typed = q["typed"]
            key = normalize_query(typed) if utf8_ok(typed) else None
            when = parse_selected_at(q.get("selected_at"))
            if (group == "search" and not include_search) or (group == "tab" and not include_tabs):
                st["dropped"]["search_left_out" if group == "search" else "tab_left_out"] += 1
                if key:
                    ident = key_identity(key)
                    if when is not None and when > excluded_dates.get(ident, float("-inf")):
                        excluded_dates[ident] = when
                continue
            url = q.get("url")
            if group == "search_text_only" or url in (None, ""):
                st["dropped"]["no_url"] += 1
                continue
            if not isinstance(url, str) or not utf8_ok(url):
                st["dropped"]["bad_url"] += 1
                continue
            if not is_web_url(url):
                st["dropped"]["non_web"] += 1
                continue
            if not url_clean(url):
                st["dropped"]["bad_url"] += 1
                continue
            if key is None:
                st["dropped"]["bad_key_text"] += 1
                continue
            if key == "":
                st["dropped"]["empty_key"] += 1
                continue
            if when is None:
                st["undated"] += 1
            kept.append((key_identity(key), key, url, group, when))
            st["kept_by_group"][group] += 1
    return kept, excluded_dates, st


def _newest_first(p):
    ident, key, url, group, when = p
    return (-(when if when is not None else float("-inf")), GROUP_RANK[group], key, url)


def resolve_collisions(kept):
    """One pick per key (identity): the newest selected_at wins; ties go page, tab, search, then key and URL order."""
    by_id = collections.defaultdict(list)
    for p in kept:
        by_id[p[0]].append(p)
    winners, st = [], {"keys": len(by_id), "collision_keys": 0, "collision_picks_dropped": 0,
                       "collision_keys_same_url": 0, "collision_keys_cross_group": 0}
    for ident in by_id:
        group = sorted(by_id[ident], key=_newest_first)
        winners.append(group[0])
        if len(group) > 1:
            st["collision_keys"] += 1
            st["collision_picks_dropped"] += len(group) - 1
            if len({p[2] for p in group}) == 1:
                st["collision_keys_same_url"] += 1
            if len({p[3] for p in group}) > 1:
                st["collision_keys_cross_group"] += 1
    return winners, st


# --------------------------------------------------------------------------------------------------------------
# The merge
# --------------------------------------------------------------------------------------------------------------

def merge(cra_obj, winners, cap):
    """Cra's queriesToSelected plus Arc's picks for keys Cra lacks, URL picks first, newest first, up to cap.
    Returns (new object, stats). Cra's entries, commandUsage and recentlySwitchedToTabs are kept as they are."""
    cra_q = cra_obj["queriesToSelected"]
    cra_ids = {key_identity(k): v for k, v in cra_q.items()}
    tier = {"page": 0, "tab": 0, "search": 1}
    order = sorted(winners, key=lambda p: (tier[p[3]],) + _newest_first(p))
    out_q = dict(cra_q)
    st = {"cap": cap, "cra_entries": len(cra_q), "already_in_cra": 0, "already_in_cra_same_url": 0,
          "cra_wins_different_url": 0, "over_cap": 0, "added": 0, "added_by_group": collections.Counter()}
    room = max(0, cap - len(cra_q))
    for ident, key, url, group, when in order:
        if ident in cra_ids:
            st["already_in_cra"] += 1
            if cra_ids[ident] == url:
                st["already_in_cra_same_url"] += 1
            else:
                st["cra_wins_different_url"] += 1
            continue
        if st["added"] >= room:
            st["over_cap"] += 1
            continue
        out_q[key] = url
        st["added"] += 1
        st["added_by_group"][group] += 1
    st["final"] = len(out_q)
    out = {"commandUsage": cra_obj["commandUsage"], "queriesToSelected": out_q,
           "recentlySwitchedToTabs": cra_obj["recentlySwitchedToTabs"]}
    return out, st


def preservation(cra_obj, out_obj):
    """Counts of how the output relates to the Cra file it came from. Every Cra entry must be there, unchanged."""
    cq, oq = cra_obj.get("queriesToSelected"), out_obj.get("queriesToSelected") if isinstance(out_obj, dict) else None
    if not isinstance(cq, dict) or not isinstance(oq, dict):
        return {"cra_entries_missing": -1, "cra_entries_changed": -1, "added": -1, "added_not_valid_url_picks": -1,
                "commandUsage_unchanged": False, "recentlySwitchedToTabs_unchanged": False}
    missing = sum(1 for k in cq if k not in oq)
    changed = sum(1 for k in cq if k in oq and oq[k] != cq[k])
    added_keys = [k for k in oq if k not in cq]
    bad_added = sum(1 for k in added_keys
                    if k == "" or normalize_query(k) != k or not isinstance(oq[k], str) or not is_web_url(oq[k])
                    or not url_clean(oq[k]))
    return {"cra_entries_missing": missing, "cra_entries_changed": changed, "added": len(added_keys),
            "added_not_valid_url_picks": bad_added,
            "commandUsage_unchanged": out_obj.get("commandUsage") == cra_obj.get("commandUsage"),
            "recentlySwitchedToTabs_unchanged": out_obj.get("recentlySwitchedToTabs") == cra_obj.get("recentlySwitchedToTabs")}


def preservation_ok(p):
    return (p["cra_entries_missing"] == 0 and p["cra_entries_changed"] == 0 and p["added_not_valid_url_picks"] == 0
            and p["commandUsage_unchanged"] and p["recentlySwitchedToTabs_unchanged"])


# --------------------------------------------------------------------------------------------------------------
# The merge, end to end
# --------------------------------------------------------------------------------------------------------------

def _plain(o):
    if isinstance(o, collections.Counter):
        return {k: o[k] for k in sorted(o)}
    if isinstance(o, dict):
        return {k: _plain(v) for k, v in o.items()}
    return o


def arc_raw_total(path):
    """Entries of queriesToSelectedArchetype over all profiles in Arc's raw StorableCommandBarAdditionalRanking.json."""
    try:
        o = json.loads(read_bytes(path).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        raise Invalid("arc_raw_unreadable")
    dbp = o.get("dataByProfile") if isinstance(o, dict) else None
    profiles = list(dbp.values()) if isinstance(dbp, dict) else (dbp[1::2] if isinstance(dbp, list) else None)
    if profiles is None:
        raise Invalid("arc_raw_shape")
    total = 0
    for p in profiles:
        q = p.get("queriesToSelectedArchetype") if isinstance(p, dict) else None
        if isinstance(q, dict):
            total += len(q)
        elif isinstance(q, list):
            total += len(q) // 2
    return total


def build(arc_obj, raw_total, cra_bytes, include_search=False, include_tabs=True, cap=DEFAULT_CAP):
    """Arc's picks (arc_obj: the structure arc_sidebar.read_ranking returns) merged into Cra's
    commandbar.json (cra_bytes). raw_total is the pick count of Arc's raw file, a cross-check.
    Returns (out_bytes, log): the new file's bytes and a counts-only log. Raises Invalid or Refused."""
    t0 = time.monotonic()
    timings = {}
    log = {"tool": "arc2cra cmdt merge", "tool_version": TOOL_VERSION,
           "options": {"cap": cap, "include_search": bool(include_search), "include_tab_picks": bool(include_tabs)}}
    if cap < 0:
        raise Refused("cap_negative")

    # Arc
    kept, excluded_dates, arc_st = read_arc(arc_obj, include_search, include_tabs)
    cross = {"raw_picks": raw_total, "readable_picks": arc_st["picks_read"],
             "readable_matches_raw": raw_total == arc_st["picks_read"]}
    log["arc_cross_check"] = cross
    if not cross["readable_matches_raw"]:
        raise Invalid("arc_counts_disagree")
    winners, col_st = resolve_collisions(kept)
    shadowed = sum(1 for p in winners if p[4] is not None and excluded_dates.get(p[0], float("-inf")) > p[4])
    log["arc"] = dict(arc_st, collisions=col_st, url_picks_kept=len(kept), distinct_keys=len(winners),
                      keys_with_a_newer_pick_left_out=shadowed,
                      keys_chrome_scheme=sum(1 for p in winners if is_chrome_key(p[1])))
    timings["arc_ms"] = round((time.monotonic() - t0) * 1000, 1)

    # Cra
    t1 = time.monotonic()
    obj, v = parse_strict(cra_bytes)
    if obj is None:
        raise Invalid("cra_in_unreadable:" + ",".join(sorted(v)))
    v2, cra_w, cra_st = validate_ranking(obj, None)
    v = +(v + v2)
    if v:
        raise Invalid("cra_in_breaks_rules:" + ",".join("%s=%d" % kv for kv in sorted(v.items())))
    cra_obj = obj
    log["cra_in"] = dict(cra_st, warnings=cra_w, canonical_cra_encoding=encode_cra_style(cra_obj) == cra_bytes)
    log["inputs_sha256"] = {"cra_in": sha256(cra_bytes)}

    # Merge
    out_obj, m_st = merge(cra_obj, winners, cap)
    log["merge"] = m_st
    out_bytes = encode_cra_style(out_obj)
    timings["merge_ms"] = round((time.monotonic() - t1) * 1000, 1)

    # Validate what would be written. A merge that adds nothing keeps Cra's own bytes.
    t2 = time.monotonic()
    if m_st["added"] == 0:
        out_bytes = cra_bytes
    effective_cap = max(cap, len(cra_obj["queriesToSelected"]))
    check = check_bytes(out_bytes, effective_cap, cra_obj)
    log["output_check"] = check
    if not check["ok"]:
        raise Invalid("output_breaks_rules")
    log["output"] = {"sha256": sha256(out_bytes), "bytes": len(out_bytes),
                     "identical_to_cra_in": out_bytes == cra_bytes}
    timings["check_ms"] = round((time.monotonic() - t2) * 1000, 1)
    timings["total_ms"] = round((time.monotonic() - t0) * 1000, 1)
    log["timings"] = timings
    log["result"] = "ok"
    return out_bytes, _plain(log)


def check_bytes(data, cap, cra_obj=None):
    """The decoder's rules (stricter), the byte form, and with cra_obj: every Cra entry kept, unchanged."""
    obj, v = parse_strict(data)
    res = {"bytes": len(data), "sha256": sha256(data)}
    if obj is None:
        res.update(ok=False, violations=dict(v))
        return res
    v2, w, st = validate_ranking(obj, cap)
    v = +(v + v2)
    res.update(st)
    res["violations"] = {k: v[k] for k in sorted(v)}
    res["warnings"] = {k: w[k] for k in sorted(w)}
    res["cap"] = cap
    res["decoder_rules_ok"] = not v
    try:
        res["canonical_cra_encoding"] = encode_cra_style(obj) == data
    except (Invalid, UnicodeEncodeError):
        res["canonical_cra_encoding"] = False
    ok = not v
    if cra_obj is not None:
        p = preservation(cra_obj, obj)
        res["against_cra_in"] = p
        ok = ok and preservation_ok(p)
    res["ok"] = ok
    return res
