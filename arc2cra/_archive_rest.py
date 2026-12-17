"""The Arc archived tabs Cra's import left out, written into a new copy of Cra's archive.json.
Internal to arc2cra: the `archive` step (arc2cra/archive.py) calls build() and check().

build() reads (never writes) Arc's StorableArchiveItems.json, StorableSidebar.json and
ArchiveItemsFaviconCache/ in the Arc copy, and copies of Cra's archive.json and sidebar.json, and
lists Cra's Favicons/ folder. It writes a new folder: archive.json, Favicons/ (only the icon files
Cra's importer would have added) and icons.tsv. It refuses to write over an existing archive.json.

check() re-validates every entry of an archive.json against the rules of Cra's decoders and
returns counts.

Everything returned is counts, hashes and key names: never a URL, a title or a space name.

What it mirrors, in Cra's MIT source (https://github.com/VictorKildahl/cra) at tags v0.1.71 and v1.0.0,
where all of it is the same. Line numbers are v0.1.71's, with v1.0.0's after them where they differ.
  * selection   Sources/Cra/Services/Import/Importers.swift:368-394 (parse, newest 1,500 kept),
                :804-817 (de-dup by exact URL against archive.json, computed once; 802-815 at v1.0.0)
  * new entry   Importers.swift:807-814 (805-812 at v1.0.0), SidebarItem.tab and TabData.init
                (Packages/CraCore/Sources/CraCore/SidebarModel.swift). v1.0.0's TabData adds an optional
                containerID (a tab container); the importer sets none, and neither does this module.
  * spaces      Importers.swift:768-772 (766-770 at v1.0.0; first of orderedSpaces with the same title,
                ignoring case), BlankWindow.spaceOrder
  * icons       Importers.swift:655-679 (host key if absent, then the tab's own key),
                FaviconKey.swift, FaviconCache.fileName
  * file format JSONStore (Sources/Cra/Services/Persistence.swift): JSONEncoder with
                [.prettyPrinted, .sortedKeys] and .iso8601 dates; reproduced byte for byte
  * decoders    ArchivedItem (synthesized), SidebarItem.init(from:), ItemData (synthesized enum),
                TabData.init(from:)
At v1.0.1 every rule above is the same but one: the importer keeps the newest ArchiveLimit.kept (10,000), not
1,500 (Importers.swift:406-413), and adds them at once (SidebarStore.appendArchived(contentsOf:), which does not trim
to the cap, so after an import archive.json can hold more than 10,000 until Cra next archives a tab). The 1,500 split
here stays: the older entries are matched by exact address, as Cra's importer matches them, so those a 1.0.1 import
brought are found in Cra and never added again, whichever Cra version ran the import.
No code was copied; the format is reproduced.
"""

import collections
import datetime as _dt
import hashlib
import json
import math
import os
import re
import unicodedata
import urllib.parse
import uuid

CUT = 1500            # Importers.swift: `if plan.archive.count > 1500`
CAP = 10_000          # Core/ArchiveLimit.swift: `kept`
REASONS = ("manual", "auto", "clear", "spaceDeleted")       # ArchiveReason raw values
FOLDER_ICON_STYLES = ("white", "black")                     # FolderIconStyle raw values
ITEM_KINDS = ("tab", "folder", "container", "split")        # ItemData cases
CONTAINER_KINDS = ("favorites", "pinned", "today")          # ContainerKind cases
REF = _dt.datetime(2001, 1, 1, tzinfo=_dt.timezone.utc)     # Foundation's reference date
ID_NAMESPACE = b"arc2cra/archive/v1"

ISO_RX = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$")
ISO_LENIENT_RX = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
UUID_RX = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")
UUID_V4_UPPER_RX = re.compile(r"^[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$")
SCHEME_RX = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")


class Refusal(Exception):
    """A precondition failed; nothing was written. The message is fixed text, key names and counts."""


class NoImport(Refusal):
    """Cra's archive holds none of Arc's newest entries: Cra's own Arc import has not run (or its archive
    was emptied). Adding only the older entries would leave the newest out."""


class Drift(Refusal):
    """The rules here do not reproduce Cra's own import of the newest entries."""


class OverCap(Refusal):
    """The result would hold more entries than Cra keeps."""


# ---------------------------------------------------------------------------------------------
# Ports of Cra's small rules
# ---------------------------------------------------------------------------------------------

def _is_swift_ws(ch):
    """CharacterSet.whitespacesAndNewlines: Unicode Z*, U+0009-U+000D and U+0085."""
    return ch in "\t\n\x0b\x0c\r\x85" or unicodedata.category(ch) in ("Zs", "Zl", "Zp")


def _swift_trim(s):
    i, j = 0, len(s)
    while i < j and _is_swift_ws(s[i]):
        i += 1
    while j > i and _is_swift_ws(s[j - 1]):
        j -= 1
    return s[i:j]


def keeps(url):
    """ImportedAddress.keeps (Core/ImportedAddress.swift): what an import brings over."""
    u = _swift_trim(url).lower()
    # AppLinks.isBlank, about:newtab, about:home: never a tab.
    if u == "" or u == "about:blank" or u.startswith("about:blank#") or u.startswith("about:blank?"):
        return False
    if u == "about:newtab" or u == "about:home":
        return False
    if u.startswith("blob:") or u.startswith("place:") or u.startswith("cra:"):
        return False
    at = u.find("://")
    if at < 0 or u[:at] in ("http", "https"):
        return True
    rest = u[at + 3:]
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if host in ("newtab", "startpage", "startpageshared") or rest.startswith("vivaldi-webui/startpage"):
        return False
    return True


def url_host(url):
    """Foundation's `URL(string: url)?.host` for the absolute URLs an Arc archive holds.

    nil (None) without an authority ("about:", "mailto:", "file:" with an empty host). The host is
    percent-decoded, keeps its case, and loses the brackets of an IP literal. Checked against every
    faviconKey Cra's own import wrote (build's calibration)."""
    m = SCHEME_RX.match(url)
    if not m:
        return None
    rest = url[m.end():]
    if not rest.startswith("//"):
        return None
    auth = re.split(r"[/?#]", rest[2:], maxsplit=1)[0]
    userinfo, at, hostport = auth.rpartition("@")
    if hostport.startswith("["):
        end = hostport.find("]")
        if end < 0:
            return None
        host, after = hostport[1:end], hostport[end + 1:]
        port = after[1:] if after.startswith(":") else None
        if after and not after.startswith(":"):
            return None
    else:
        host, colon, port = hostport.partition(":")
        port = port if colon else None
    if port is not None and port != "" and not port.isdigit():
        return None   # URL(string:) refuses a non-numeric port
    if host == "" and not at and not port:
        return None   # Foundation keeps nil for "scheme:///path"
    return urllib.parse.unquote(host, errors="replace")


def favicon_site_key(url):
    """FaviconKey.key(for:): the page's host, lowercased; None when there is none."""
    h = url_host(url)
    if not h:
        return None
    return h.lower()


def favicon_tab_key(site, tab_id):
    """FaviconKey.key(site:tabID:)."""
    return site + "#tab-" + tab_id.lower()


def favicon_file_name(key):
    """FaviconCache.fileName: letters, digits, '.' and '-' stay, anything else is '_'; then .png."""
    return "".join(c if (c.isalpha() or c.isnumeric() or c in ".-") else "_" for c in key) + ".png"


def iso_from_ref(t):
    """Date(timeIntervalSinceReferenceDate: t) as JSONEncoder's .iso8601 writes it: UTC, whole
    seconds, the fraction dropped (calibrated against Cra's own import of the same entries)."""
    return (REF + _dt.timedelta(seconds=math.floor(t))).strftime("%Y-%m-%dT%H:%M:%SZ")


def ref_from_iso(s, lenient=False):
    """Seconds since 2001 for an ISO-8601 string JSONDecoder's .iso8601 reads; None if it can't."""
    if not isinstance(s, str):
        return None
    m = (ISO_LENIENT_RX if lenient else ISO_RX).match(s)
    if not m:
        return None
    try:
        d = _dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                         int(m.group(4)), int(m.group(5)), int(m.group(6)), tzinfo=_dt.timezone.utc)
    except ValueError:
        return None
    secs = (d - REF).total_seconds()
    if lenient:
        if m.group(7):
            secs += float(m.group(7))
        tz = m.group(8)
        if tz != "Z":
            sign = 1 if tz[0] == "+" else -1
            secs -= sign * (int(tz[1:3]) * 3600 + int(tz[4:6]) * 60)
    return secs


def fold(s):
    """String.caseInsensitiveCompare(_:) == .orderedSame, as a key: canonical equivalence and case folding."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", s).casefold())


def derive_id(arc_item_id, archived_at, url):
    """A new item id in Cra's format (UUID().uuidString: uppercase, version 4). Cra draws it at random;
    this one is derived from the Arc entry so a rebuild gives the same file."""
    h = hashlib.sha256(ID_NAMESPACE + b"\0" + (arc_item_id or "").encode("utf-8") + b"\0"
                       + repr(float(archived_at)).encode("ascii") + b"\0" + url.encode("utf-8")).digest()
    b = bytearray(h[:16])
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(b))).upper()


# ---------------------------------------------------------------------------------------------
# Cra's writer: JSONEncoder, outputFormatting [.prettyPrinted, .sortedKeys]
# ---------------------------------------------------------------------------------------------

_ESC = {'"': '\\"', "\\": "\\\\", "/": "\\/", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


def _jstr(s):
    out = []
    for ch in s:
        e = _ESC.get(ch)
        if e is not None:
            out.append(e)
        elif ord(ch) < 0x20:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _enc(v, depth):
    pad = "  " * depth
    if isinstance(v, dict):
        if not v:
            return "{\n\n" + pad + "}"
        return ("{\n" + ",\n".join(pad + "  " + _jstr(k) + " : " + _enc(v[k], depth + 1) for k in sorted(v))
                + "\n" + pad + "}")
    if isinstance(v, list):
        if not v:
            return "[\n\n" + pad + "]"
        return "[\n" + ",\n".join(pad + "  " + _enc(x, depth + 1) for x in v) + "\n" + pad + "]"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return _jstr(v)
    raise TypeError("no Cra encoding for a %s here" % type(v).__name__)


def cra_dumps(obj):
    """The bytes Cra's JSONStore writes for `obj` (no trailing newline)."""
    return _enc(obj, 0).encode("utf-8")


def sha256(b):
    return hashlib.sha256(b).hexdigest()


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------------------------
# Validation: the rules of Cra's decoders for [ArchivedItem]
# ---------------------------------------------------------------------------------------------

def _is_bool(v):
    return v is True or v is False


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_uuid(v):
    return isinstance(v, str) and bool(UUID_RX.match(v))


def _is_date(v):
    return ref_from_iso(v) is not None


TYPE_CHECKS = {"bool": _is_bool, "int": _is_int, "str": lambda v: isinstance(v, str),
               "uuid": _is_uuid, "date": _is_date, "dict": lambda v: isinstance(v, dict)}

ENTRY_REQUIRED = {"archivedAt": "date", "reason": "str", "wasPinned": "bool", "item": "dict"}
ENTRY_OPTIONAL = {"sourceSpaceID": "uuid", "fromLittleWindow": "bool", "sourceFolderID": "uuid",
                  "sourceIndex": "int", "sourceProfile": "str", "clearBatchID": "uuid"}
ITEM_REQUIRED = {"id": "uuid", "children": "list", "isUnread": "bool", "createdAt": "date", "data": "dict"}
ITEM_OPTIONAL = {"parentID": "uuid", "title": "str", "folderIcon": "str", "folderSymbol": "str",
                 "folderSystemSymbol": "str", "folderEmoji": "str", "folderIconReplaces": "bool",
                 "liveFolder": "dict", "pluginFolder": "dict", "tabGroup": "bool", "linkGroup": "bool",
                 "linkGroupSource": "uuid", "groupColor": "str", "groupIconKey": "str", "groupShowsFolder": "bool"}
TAB_OPTIONAL = {"url": "str", "savedURL": "str", "savedTitle": "str", "muted": "bool", "timeLastActiveAt": "date",
                "activeTabBeforeCreationID": "uuid", "referrerID": "uuid", "faviconKey": "str", "customIconKey": "str",
                "tileColor": "str", "liveItemURL": "str", "liveSubtitle": "str", "liveGoneAt": "date",
                "themeColor": "str", "homeTitle": "str", "containerID": "uuid"}


def _check_fields(obj, required, optional, where, errors, warnings):
    for k, t in required.items():
        if k not in obj or obj[k] is None:
            errors[where + ".missing:" + k] += 1
        elif t == "list":
            if not isinstance(obj[k], list):
                errors[where + ".type:" + k] += 1
        elif not TYPE_CHECKS[t](obj[k]):
            errors[where + (".date:" if t == "date" else ".type:") + k] += 1
    for k, t in optional.items():
        if k in obj and obj[k] is not None and not TYPE_CHECKS[t](obj[k]):
            errors[where + (".date:" if t == "date" else ".type:") + k] += 1
    for k in obj:
        if k not in required and k not in optional:
            warnings[where + ".unknown_key:" + k] += 1


def validate_archive(data, cap=CAP, favicon_dirs=()):
    """Every rule Cra's decoders apply to archive.json, plus the file's own invariants (ids unique,
    newest first, within the cap; cap=None leaves the cap out). Returns (errors, warnings, stats): Counters of key
    names only."""
    errors, warnings, stats = collections.Counter(), collections.Counter(), collections.Counter()
    if not isinstance(data, list):
        errors["top_level_not_array"] += 1
        return errors, warnings, stats
    stats["entries"] = len(data)
    if cap is not None and len(data) > cap:
        errors["over_cap_%d" % cap] += 1
    seen = set()
    prev = None
    icon_names = set()
    for d in favicon_dirs:
        if os.path.isdir(d):
            icon_names.update(os.listdir(d))
    for e in data:
        if not isinstance(e, dict):
            errors["entry_not_object"] += 1
            continue
        _check_fields(e, ENTRY_REQUIRED, ENTRY_OPTIONAL, "entry", errors, warnings)
        r = e.get("reason")
        if isinstance(r, str):
            if r in REASONS:
                stats["reason:" + r] += 1
            else:
                errors["entry.enum:reason"] += 1
        if e.get("sourceSpaceID") is not None:
            stats["with_sourceSpaceID"] += 1
        if e.get("wasPinned") is True:
            stats["wasPinned_true"] += 1
        t = ref_from_iso(e.get("archivedAt"))
        if t is not None:
            if prev is not None and t > prev:
                errors["order:not_newest_first"] += 1
            prev = t
        item = e.get("item")
        if not isinstance(item, dict):
            continue
        _check_fields(item, ITEM_REQUIRED, ITEM_OPTIONAL, "item", errors, warnings)
        ch = item.get("children")
        if isinstance(ch, list) and not all(_is_uuid(x) for x in ch):
            errors["item.type:children[]"] += 1
        fi = item.get("folderIcon")
        if isinstance(fi, str) and fi not in FOLDER_ICON_STYLES:
            errors["item.enum:folderIcon"] += 1
        if item.get("folderSymbol") is not None:
            warnings["item.folderSymbol_raw_value_not_checked"] += 1
        if item.get("title") is not None:
            stats["with_title"] += 1
        iid = item.get("id")
        if _is_uuid(iid):
            if iid.upper() in seen:
                errors["item.duplicate_id"] += 1
            seen.add(iid.upper())
            if UUID_V4_UPPER_RX.match(iid):
                stats["id_uppercase_v4"] += 1
        data_ = item.get("data")
        if not isinstance(data_, dict):
            continue
        kinds = [k for k in data_ if k in ITEM_KINDS]
        for k in data_:
            if k not in ITEM_KINDS:
                warnings["data.unknown_key:" + k] += 1
        if len(kinds) != 1:
            errors["data.not_exactly_one_case"] += 1
            continue
        kind = kinds[0]
        stats["kind:" + kind] += 1
        payload = data_[kind]
        if not isinstance(payload, dict):
            errors["data.%s.not_object" % kind] += 1
            continue
        if kind == "folder":
            continue
        inner = payload.get("_0")
        if not isinstance(inner, dict):
            errors["data.%s.missing:_0" % kind] += 1
            continue
        if kind == "tab":
            _check_fields(inner, {}, TAB_OPTIONAL, "tab", errors, warnings)
            fk = inner.get("faviconKey")
            if isinstance(fk, str):
                if "#tab-" in fk:
                    stats["faviconKey:tab"] += 1
                    if favicon_dirs:
                        stats["faviconKey:tab_icon_file_" + ("present" if favicon_file_name(fk) in icon_names else "missing")] += 1
                else:
                    stats["faviconKey:host"] += 1
            else:
                stats["faviconKey:absent"] += 1
        elif kind == "container":
            ck = [k for k in inner if k in CONTAINER_KINDS]
            if len(ck) != 1 or not isinstance(inner[ck[0]], dict):
                errors["data.container.bad_kind"] += 1
            else:
                sp = inner[ck[0]].get("spaceID")
                if (sp is None and ck[0] != "favorites") or (sp is not None and not _is_uuid(sp)):
                    errors["data.container.spaceID"] += 1
        elif kind == "split":
            warnings["data.split_shape_checked_only"] += 1
    stats["distinct_ids"] = len(seen)
    return errors, warnings, stats


# ---------------------------------------------------------------------------------------------
# Reading Arc's and Cra's files
# ---------------------------------------------------------------------------------------------

def arc_pairs(lst):
    """Importers.swift `pairs`: Arc's `[id, object, id, object…]`, skipping what doesn't pair up."""
    out = []
    if not isinstance(lst, list):
        return out
    i = 0
    while i + 1 < len(lst):
        if isinstance(lst[i], str) and isinstance(lst[i + 1], dict):
            out.append((lst[i], lst[i + 1]))
            i += 2
        else:
            i += 1
    return out


def arc_spaces(sidebar_root):
    """Arc space id -> (title, ordinal), from the spaces container holding the most items (the first
    of equals), as ArcImporter.plan(sidebar:) reads it."""
    sb = sidebar_root.get("sidebar") if isinstance(sidebar_root, dict) else None
    containers = sb.get("containers") if isinstance(sb, dict) else None
    if not isinstance(containers, list) or not all(isinstance(c, dict) for c in containers):
        raise Refusal("Arc's StorableSidebar.json: no sidebar.containers list (Cra: unreadable)")
    cands = [c for c in containers if "spaces" in c]
    if not cands:
        return {}
    main = cands[0]
    for c in cands[1:]:
        if len(arc_pairs(c.get("items"))) > len(arc_pairs(main.get("items"))):
            main = c
    out = {}
    for n, (sid, sp) in enumerate(arc_pairs(main.get("spaces"))):
        title = sp.get("title")
        out[sid] = (title if isinstance(title, str) else "Space", n)
    return out


def _letter(n):
    return chr(ord("A") + n) if n < 26 else "S%d" % (n + 1)


def arc_entries(archive_root, spaces, icon_dir, counts):
    """ArcImporter's archive parse: tab entries whose savedURL Cra keeps, newest first."""
    items = archive_root.get("items") if isinstance(archive_root, dict) else None
    if not isinstance(items, list):
        raise Refusal("Arc's StorableArchiveItems.json: no items list")
    kept = []
    for e in items:
        if not isinstance(e, dict):
            continue
        counts["arc_entries"] += 1
        si = e.get("sidebarItem")
        d = si.get("data") if isinstance(si, dict) else None
        tab = d.get("tab") if isinstance(d, dict) else None
        if not isinstance(tab, dict):
            counts["arc_not_tab"] += 1
            continue
        u = tab.get("savedURL")
        if not isinstance(u, str) or not keeps(u):
            counts["arc_url_left_out"] += 1
            continue
        t = e.get("archivedAt")
        if not (isinstance(t, (int, float)) and not isinstance(t, bool)) or not math.isfinite(t):
            # Cra would date it "now" (refDate); no faithful copy of that exists.
            raise Refusal("an Arc entry Cra keeps has no numeric archivedAt")
        space_title, space_n = None, None
        src = e.get("source")
        sp = src.get("space") if isinstance(src, dict) else None
        sid = sp.get("_0") if isinstance(sp, dict) else None
        if isinstance(sid, str) and sid in spaces:
            space_title, space_n = spaces[sid]
        arc_id = si.get("id") if isinstance(si.get("id"), str) else None
        icon = None
        if arc_id is not None and icon_dir:
            p = os.path.join(icon_dir, hashlib.md5(arc_id.encode("utf-8")).hexdigest())
            if os.path.islink(p):
                counts["arc_icon_symlink_ignored"] += 1
            elif os.path.isfile(p):
                icon = p
        kept.append({
            "t": float(t), "url": u, "reason": "auto" if e.get("reason") == "auto" else "manual",
            "custom": si.get("title") if isinstance(si.get("title"), str) else None,
            "page": tab.get("savedTitle") if isinstance(tab.get("savedTitle"), str) else "",
            "space_title": space_title, "space_n": space_n, "arc_id": arc_id, "icon": icon, "icon_db": None,
        })
    kept.sort(key=lambda x: x["t"], reverse=True)
    return kept


PNG_SIG = b"\x89PNG\r\n\x1a\n"
LARGEST_SOURCE = 1024       # FaviconCache.largestSource


def png_size(data):
    """(width, height) from a PNG's IHDR, read without decoding the image; None if not a PNG."""
    if not isinstance(data, bytes) or len(data) < 24 or data[:8] != PNG_SIG or data[12:16] != b"IHDR":
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _natural_key(name):
    """localizedStandardCompare, near enough for profile folder names: case-insensitive, numbers by value."""
    return [(0, int(t), "") if t.isdigit() else (1, 0, t.casefold()) for t in re.split(r"(\d+)", name) if t != ""]


def chromium_profiles(user_data):
    """ChromiumImporter.profiles(userData:): Local State's profiles and the profile-looking folders,
    Default first. Cra keeps the ones with a data file; here, the ones with a Favicons database
    (the only file read), which is the same set for a real profile."""
    listed = set()
    try:
        with open(os.path.join(user_data, "Local State"), "rb") as f:
            root = json.loads(f.read().decode("utf-8"))
        cache = root.get("profile", {}).get("info_cache", {}) if isinstance(root, dict) else {}
        if isinstance(cache, dict):
            listed = {k for k, v in cache.items() if isinstance(v, dict) and isinstance(v.get("name"), str)}
    except (OSError, ValueError, UnicodeDecodeError, AttributeError):
        listed = set()
    listed -= {"System Profile", "Guest Profile"}
    try:
        found = {n for n in os.listdir(user_data)
                 if n == "Default" or n.startswith(("Profile ", "space-", "Crest-"))}
    except OSError:
        found = set()
    dirs = [d for d in (listed | found) if d and "/" not in d and d not in (".", "..")]
    dirs.sort(key=lambda d: (0, []) if d == "Default" else (1, _natural_key(d)))
    return [d for d in dirs if os.path.isfile(os.path.join(user_data, d, "Favicons"))
            and not os.path.islink(os.path.join(user_data, d, "Favicons"))]


def _sql_quote(s):
    return "'" + s.replace("'", "''") + "'"


def favicon_pages_condition(host, column):
    """ImportFavicons.pages(of:column:)."""
    names = [host, host[4:] if host.startswith("www.") else "www." + host]
    return " OR ".join("(%s >= %s AND %s < %s)" % (column, _sql_quote(scheme + "://" + name + end), column,
                                                  _sql_quote(scheme + "://" + name + nxt))
                       for name in names for scheme in ("http", "https") for end, nxt in (("/", "0"), (":", ";")))


def chromium_favicons(user_data, hosts, counts, prefix):
    """ChromiumImporter.favicons(userData:hosts:): each host's widest cached bitmap, profile by profile."""
    import sqlite3
    out = {}
    for prof in chromium_profiles(user_data):
        path = os.path.join(user_data, prof, "Favicons")
        try:
            con = sqlite3.connect("file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro", uri=True)
        except sqlite3.Error:
            counts[prefix + "db_unopenable"] += 1
            continue
        try:
            con.execute("PRAGMA query_only=ON")
            con.execute("PRAGMA trusted_schema=OFF")
            for host in sorted(hosts):
                if host in out:
                    continue
                sql = ("SELECT fb.image_data FROM favicon_bitmaps fb JOIN icon_mapping im ON fb.icon_id = im.icon_id\n"
                       "WHERE %s\nORDER BY fb.width DESC LIMIT 1" % favicon_pages_condition(host, "im.page_url"))
                try:
                    row = con.execute(sql).fetchone()
                except (sqlite3.Error, ValueError):
                    counts[prefix + "db_query_failed"] += 1
                    continue
                if row is not None and isinstance(row[0], bytes):
                    out[host] = row[0]
        finally:
            con.close()
    return out


def attach_db_icons(plan, user_data, counts, prefix):
    """ImportFavicons.attach for Arc (no files of its own by URL): a plan entry with no cached Arc icon
    takes its host's icon from the Favicons databases. Cra re-encodes it as a PNG of at most 64 px
    (FaviconCache.png, ImageIO); stdlib can't, so a PNG of at most LARGEST_SOURCE px is kept as it is
    and anything else is left without an icon, as Cra leaves bytes ImageIO can't read."""
    if not user_data or not os.path.isdir(user_data):
        return
    need = [x for x in plan if x["icon"] is None]
    hosts = {h for h in (favicon_site_key(x["url"]) for x in need) if h}
    if not hosts:
        return
    counts[prefix + "db_hosts_looked_up"] = len(hosts)
    found = chromium_favicons(user_data, hosts, counts, prefix)
    counts[prefix + "db_hosts_found"] = len(found)
    usable = {}
    for h, data in found.items():
        size = png_size(data)
        if size is None:
            counts[prefix + "db_icon_not_png"] += 1
        elif not (0 < size[0] <= LARGEST_SOURCE and 0 < size[1] <= LARGEST_SOURCE):
            counts[prefix + "db_icon_too_large"] += 1
        else:
            usable[h] = data
            if max(size) > 64:
                counts[prefix + "db_icon_over_64px_kept_as_is"] += 1
    for x in need:
        h = favicon_site_key(x["url"])
        if h in usable:
            x["icon_db"] = usable[h]
            counts[prefix + "db_icon_entries"] += 1


def has_icon(x):
    return x["icon"] is not None or x.get("icon_db") is not None


def icon_source(x):
    return x["icon_db"] if x["icon"] is None else x["icon"]


def cra_ordered_spaces(sidebar):
    """SidebarStore.orderedSpaces after load: BlankWindow.spaceOrder(saved:spaces:)."""
    spaces = sidebar.get("spaces") if isinstance(sidebar, dict) else None
    order = sidebar.get("spaceOrder") if isinstance(sidebar, dict) else None
    if not isinstance(spaces, list) or not isinstance(order, list):
        raise Refusal("Cra's sidebar.json: no spaces/spaceOrder lists")
    listed = [s for s in spaces if isinstance(s, dict) and _is_uuid(s.get("id")) and isinstance(s.get("title"), str)
              and s.get("standaloneWindowID") is None]
    by_id = {s["id"].upper(): s for s in listed}
    out, seen = [], set()
    for x in order:
        if isinstance(x, str) and x.upper() in by_id and x.upper() not in seen:
            out.append(by_id[x.upper()])
            seen.add(x.upper())
    for s in listed:
        if s["id"].upper() not in seen:
            out.append(s)
            seen.add(s["id"].upper())
    return out


def space_id_for(title, ordered):
    """`orderedSpaces.first { $0.title.caseInsensitiveCompare(title) == .orderedSame }?.id`
    (`imported` is empty: no space is created by this route). Returns (UUID string, ordinal)."""
    if title is None:
        return None, None
    f = fold(title)
    for n, s in enumerate(ordered):
        if fold(s["title"]) == f:
            return s["id"].upper(), n
    return None, None


def _load_json(path, what):
    try:
        with open(path, "rb") as f:
            raw = f.read()
        return raw, json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as e:
        raise Refusal("%s: unreadable (%s)" % (what, type(e).__name__))


def _inside(path, folder):
    p, f = os.path.realpath(path), os.path.realpath(folder)
    return p == f or p.startswith(f.rstrip(os.sep) + os.sep)


# ---------------------------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------------------------

def new_entry(x, created_at, space_id):
    """One ArchivedItem as Cra's importer makes it from an Arc entry (Importers.swift:807-814, 805-812 at v1.0.0)."""
    item_id = derive_id(x["arc_id"], x["t"], x["url"])
    tab = {"url": x["url"], "savedURL": x["url"], "savedTitle": x["page"], "muted": False}
    host = url_host(x["url"])                 # TabData.init: faviconKey = URL(string: url)?.host
    if host is not None:
        tab["faviconKey"] = host
    item = {"id": item_id, "children": [], "isUnread": False, "createdAt": created_at, "data": {"tab": {"_0": tab}}}
    if x["custom"] is not None:
        item["title"] = x["custom"]
    entry = {"archivedAt": iso_from_ref(x["t"]), "reason": x["reason"], "wasPinned": False, "item": item}
    if space_id is not None:
        entry["sourceSpaceID"] = space_id
    return entry


def _write_atomic(path, data):
    d = os.path.dirname(path) or "."
    tmp = os.path.join(d, ".%s.tmp-%d" % (os.path.basename(path), os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _copy_new(src, dst):
    """Copy a file (or bytes) to a file that must not exist yet (Cra's copyItem fails on an existing file)."""
    if isinstance(src, bytes):
        b = src
    else:
        with open(src, "rb") as f:
            b = f.read()
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(b)
        f.flush()
        os.fsync(f.fileno())
    return sha256(b)


def import_created_at(newest, cra):
    """The createdAt Cra's own import gave the newest Arc entries (the import's moment): the most common
    one among the Cra entries that match them, or None when none match. New entries get the same, so
    the build depends on its inputs only."""
    by_key = collections.defaultdict(list)
    for e in cra:
        tab = e["item"]["data"].get("tab")
        if isinstance(tab, dict):
            by_key[(e["archivedAt"], tab["_0"].get("url", ""))].append(e)
    seen = collections.Counter()
    for x in newest:
        hits = by_key.get((iso_from_ref(x["t"]), x["url"]))
        if hits and _is_date(hits[0]["item"].get("createdAt")):
            seen[hits[0]["item"]["createdAt"]] += 1
    if not seen:
        return None
    top = max(seen.values())
    return max(k for k, n in seen.items() if n == top)


def build(arc_dir, cra_archive, cra_sidebar, cra_favicons_dir, out_dir, created_at=None, cut=CUT, cap=CAP,
          allow_calibration_drift=False):
    """Build out_dir/archive.json (Cra's archive plus the Arc entries its import left out), the icon files
    in out_dir/Favicons/ and out_dir/icons.tsv. cra_archive and cra_sidebar are copies of Cra's files;
    cra_favicons_dir is Cra's Favicons folder (only listed). Returns a counts-only report."""
    counts = collections.Counter()
    out_archive = os.path.join(out_dir, "archive.json")
    if os.path.lexists(out_archive):
        raise Refusal("the build folder already holds an archive.json")
    out_icons = os.path.join(out_dir, "Favicons")
    if os.path.isdir(out_icons) and os.listdir(out_icons):
        raise Refusal("the build folder's Favicons is not empty")
    if created_at is not None and ref_from_iso(created_at) is None:
        raise Refusal("created_at must be YYYY-MM-DDTHH:MM:SSZ")

    # Inputs.
    arc_archive_path = os.path.join(arc_dir, "StorableArchiveItems.json")
    arc_sidebar_path = os.path.join(arc_dir, "StorableSidebar.json")
    arc_archive_raw, arc_archive = _load_json(arc_archive_path, "Arc StorableArchiveItems.json")
    arc_sidebar_raw, arc_sidebar = _load_json(arc_sidebar_path, "Arc StorableSidebar.json")
    cra_raw, cra = _load_json(cra_archive, "Cra archive.json")
    cra_sidebar_raw, cra_sidebar = _load_json(cra_sidebar, "Cra sidebar.json")
    # The cap is not a decoder rule: Cra's own import can leave more (see the module notes).
    errors, warnings, _ = validate_archive(cra, cap=None)
    if errors:
        raise Refusal("Cra's archive.json fails Cra's decoder rules: %s" % ", ".join(sorted(errors)))
    roundtrip = cra_dumps(cra) == cra_raw
    if not roundtrip:
        # Cra writes this file with one encoder. Any other byte form means another writer, or a changed
        # encoder: fail closed rather than re-encode what Cra wrote.
        raise Refusal("Cra's archive.json is not in the byte layout this tool reproduces (Cra's own writer)")

    # Arc side: what Cra's parser keeps, newest first, and the 1,500 cut.
    spaces = arc_spaces(arc_sidebar)
    icon_dir = os.path.join(arc_dir, "ArchiveItemsFaviconCache")
    kept = arc_entries(arc_archive, spaces, icon_dir if os.path.isdir(icon_dir) else None, counts)
    times = [x["t"] for x in kept]
    counts["arc_kept"] = len(kept)
    counts["arc_time_ties"] = len(times) - len(set(times))
    counts["cra_entries_over_cap"] = max(0, len(cra) - cap)

    # Cra side: `known` is computed once, before adding (duplicates within the batch all come in).
    known = set()
    for e in cra:
        tab = e["item"]["data"].get("tab")
        if isinstance(tab, dict):
            known.add(tab["_0"].get("url", ""))

    if len(kept) > cut and kept[cut - 1]["t"] == kept[cut]["t"]:
        # Which of the tied entries Cra's import kept is not deterministic. It matters only when Cra lacks one of
        # them: after Cra 1.0.1's import (no cut at 1,500) it has them all.
        if not all(x["url"] in known for x in kept if x["t"] == kept[cut]["t"]):
            raise Refusal("two Arc entries share archivedAt across the %d cut; the cut is not deterministic" % cut)
        counts["cut_tie_all_in_cra"] = 1
    newest, older = kept[:cut], kept[cut:]
    counts["arc_older_than_cut"] = len(older)
    if len(kept) > cut:
        counts["cut_gap_ms"] = int(round((kept[cut - 1]["t"] - kept[cut]["t"]) * 1000))
    missing = [x for x in older if x["url"] not in known]
    counts["older_already_in_cra"] = len(older) - len(missing)
    counts["to_add"] = len(missing)
    counts["to_add_distinct_urls"] = len({x["url"] for x in missing})
    ordered = cra_ordered_spaces(cra_sidebar)
    counts["cra_spaces"] = len(ordered)

    # Icons Arc's caches lack come from its Favicons databases, per plan (ArcImporter.plan(favicons:)):
    # the first import's plan was the newest entries; this run's plan is the missing ones.
    user_data = os.path.join(arc_dir, "User Data")
    cal_counts = collections.Counter()
    attach_db_icons(newest, user_data, cal_counts, "")
    attach_db_icons(missing, user_data, counts, "icons_")

    # Calibration: Cra's own import of the newest entries, rebuilt with the same rules.
    calibration = calibrate(newest, cra, ordered)
    calibration.update(cal_counts)
    if missing and newest and not calibration.get("matched"):
        raise NoImport("Cra's archive holds none of Arc's newest archived tabs")
    drift = {k: v for k, v in calibration.items() if k.startswith("mismatch:") and v}
    if drift and not allow_calibration_drift:
        raise Drift("the rules here do not reproduce Cra's own import of the newest entries: %s"
                    % ", ".join("%s=%d" % kv for kv in sorted(drift.items())))
    if created_at is None:
        created_at = import_created_at(newest, cra) or "2001-01-01T00:00:00Z"

    # New entries, as Cra's importer makes them.
    existing_ids = {e["item"]["id"].upper() for e in cra}
    new, icon_jobs = [], []
    host_icon_names = set(os.listdir(cra_favicons_dir)) if os.path.isdir(cra_favicons_dir) else set()
    planned_host = set()
    # copyFavicon for every plan entry first (newest first): the host's icon when Cra has none yet.
    for x in missing:
        site = favicon_site_key(x["url"])
        if has_icon(x) and site:
            name = favicon_file_name(site)
            if name not in host_icon_names and name not in planned_host:
                planned_host.add(name)
                icon_jobs.append(("host", icon_source(x), name))
    for x in missing:
        sid, sn = space_id_for(x["space_title"], ordered)
        e = new_entry(x, created_at, sid)
        site = favicon_site_key(x["url"])
        if has_icon(x) and site:
            key = favicon_tab_key(site, e["item"]["id"])
            name = favicon_file_name(key)
            if name in host_icon_names:
                raise Refusal("a per-tab icon file the build would add exists already in Cra's Favicons")
            e["item"]["data"]["tab"]["_0"]["faviconKey"] = key
            icon_jobs.append(("tab", icon_source(x), name))
            counts["added_icon:tab_key"] += 1
            counts["added_icon_source:" + ("arc_cache" if x["icon"] is not None else "favicons_db")] += 1
        elif "faviconKey" in e["item"]["data"]["tab"]["_0"]:
            counts["added_icon:host_key_only"] += 1
        else:
            counts["added_icon:no_key"] += 1
        counts["added_by_arc_space:" + (_letter(x["space_n"]) if x["space_n"] is not None else "none")] += 1
        counts["added_by_cra_space:" + ("S%d" % (sn + 1) if sn is not None else "none")] += 1
        m = SCHEME_RX.match(x["url"])
        web = bool(m) and m.group(1).lower() in ("http", "https")
        counts["added_web_address" if web else "added_other_address"] += 1
        if x["reason"] == "auto":
            counts["added_reason:auto"] += 1
        if x["custom"] is not None:
            counts["added_with_custom_title"] += 1
        if x["page"] == "":
            counts["added_empty_savedTitle"] += 1
        new.append(e)
    for x in older:
        counts["older_by_arc_space:" + (_letter(x["space_n"]) if x["space_n"] is not None else "none")] += 1
    new_ids = [e["item"]["id"] for e in new]
    if len(set(new_ids)) != len(new_ids) or existing_ids.intersection(new_ids):
        raise Refusal("a derived id collides; nothing written")
    counts["icon_files_host"] = sum(1 for j in icon_jobs if j[0] == "host")
    counts["icon_files_tab"] = sum(1 for j in icon_jobs if j[0] == "tab")

    # Merge: existing entries pass through untouched; Cra appends and re-sorts newest first.
    keyed = [(ref_from_iso(e["archivedAt"]), e) for e in cra] + [(x["t"], e) for x, e in zip(missing, new)]
    keyed.sort(key=lambda p: p[0], reverse=True)        # stable: equal keys keep their order
    merged = [e for _, e in keyed]
    if new and len(merged) > cap:
        raise OverCap("the merged archive would hold %d entries, over Cra's cap of %d" % (len(merged), cap))
    # Nothing added: Cra's archive goes through as it is, even past the cap.
    out_cap = cap if new else max(cap, len(cra))
    out_bytes = cra_dumps(merged)

    errors, warnings, stats = validate_archive(json.loads(out_bytes.decode("utf-8")), cap=out_cap)
    if errors:
        raise Refusal("the merged archive fails Cra's decoder rules: %s" % ", ".join(sorted(errors)))
    existing_hash_in = sha256(cra_dumps(cra))
    ids = set(existing_ids)
    reread = json.loads(out_bytes.decode("utf-8"))
    existing_hash_out = sha256(cra_dumps([e for e in reread if e["item"]["id"].upper() in ids]))
    if existing_hash_in != existing_hash_out:
        raise Refusal("the existing entries changed in the merge")
    # Byte level: the output is exactly its entries' texts joined, and every existing entry's text
    # (as it stands in the input file) is one of them.
    out_chunks = [_enc(e, 1) for e in reread]
    if out_bytes != ("[\n" + ",\n".join("  " + c for c in out_chunks) + "\n]").encode("utf-8") and reread:
        raise Refusal("the output does not split into entries")
    in_count = collections.Counter(_enc(e, 1) for e in cra)
    out_count = collections.Counter(out_chunks)
    unchanged = sum(min(n, out_count[c]) for c, n in in_count.items())
    if unchanged != len(cra):
        raise Refusal("an existing entry's bytes changed in the merge")

    report = {
        "tool": "arc2cra archive build", "cra_source": "Cra 0.1.71, 1.0.0, 1.0.1",
        "created_at_source": "Cra's own import" if import_created_at(newest, cra) == created_at else "given",
        "inputs": {"cra_archive_sha256": sha256(cra_raw), "cra_archive_bytes": len(cra_raw),
                   "cra_sidebar_sha256": sha256(cra_sidebar_raw), "arc_archive_sha256": sha256(arc_archive_raw),
                   "arc_sidebar_sha256": sha256(arc_sidebar_raw),
                   "input_roundtrip_byte_identical": roundtrip},
        "counts": dict(sorted(counts.items())),
        "calibration_newest": calibration,
        "existing_entries": {"count": len(cra), "sha256_before": existing_hash_in, "sha256_after": existing_hash_out,
                             "byte_identical_in_output": unchanged},
        "output": {"archive_sha256": sha256(out_bytes), "bytes": len(out_bytes), "entries": len(merged),
                   "added_entries": len(new), "check_errors": 0, "check_warnings": dict(warnings),
                   "check_stats": dict(sorted(stats.items()))},
    }

    # Write: icons first, then archive.json, then icons.tsv.
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    os.chmod(out_dir, 0o700)
    icon_lines = []
    if icon_jobs:
        os.makedirs(out_icons, mode=0o700, exist_ok=True)
        os.chmod(out_icons, 0o700)
        for kind, src, name in icon_jobs:
            digest = _copy_new(src, os.path.join(out_icons, name))
            icon_lines.append("%s\t%s\t%s\n" % (kind, digest, name))
    _write_atomic(out_archive, out_bytes)
    with open(out_archive, "rb") as f:
        written = f.read()
    if written != out_bytes:
        raise Refusal("archive.json reads back different from what was written")
    errors2, _, stats2 = validate_archive(json.loads(written.decode("utf-8")), cap=out_cap,
                                          favicon_dirs=[out_icons, cra_favicons_dir])
    if errors2:
        raise Refusal("archive.json as written fails Cra's decoder rules: %s" % ", ".join(sorted(errors2)))
    icons_tsv = "".join(icon_lines).encode("utf-8")
    _write_atomic(os.path.join(out_dir, "icons.tsv"), icons_tsv)

    out_sha = sha256(written)
    report["output"].update({"archive_sha256": out_sha, "icons_tsv_sha256": sha256(icons_tsv),
                             "icon_files": len(icon_lines), "check_errors": sum(errors2.values()),
                             "check_stats": dict(sorted(stats2.items()))})
    return report


def calibrate(newest, cra, ordered):
    """Rebuild each of the newest Arc entries with this file's rules and compare with the entry Cra's
    own import wrote for it, matched on (archivedAt to the second, URL). Counts only."""
    c = collections.Counter()
    by_key = collections.defaultdict(list)
    for e in cra:
        tab = e["item"]["data"].get("tab")
        if isinstance(tab, dict):
            by_key[(e["archivedAt"], tab["_0"].get("url", ""))].append(e)
    for x in newest:
        hits = by_key.get((iso_from_ref(x["t"]), x["url"]))
        if not hits:
            c["arc_newest_not_in_cra"] += 1
            continue
        e = hits[0]
        c["matched"] += 1
        it, tab = e["item"], e["item"]["data"]["tab"]["_0"]
        sid, _ = space_id_for(x["space_title"], ordered)
        checks = {
            "reason": e["reason"] == x["reason"],
            "wasPinned": e["wasPinned"] is False,
            "isUnread": it["isUnread"] is False,
            "children": it["children"] == [],
            "title": it.get("title") == x["custom"],
            "savedTitle": tab.get("savedTitle") == x["page"],
            "savedURL": tab.get("savedURL") == x["url"],
            "muted": tab.get("muted") is False,
            "sourceSpaceID": e.get("sourceSpaceID") == sid,
            "id_uppercase_v4": bool(UUID_V4_UPPER_RX.match(it["id"])),
            "keys_entry": set(e) <= {"archivedAt", "item", "reason", "wasPinned", "sourceSpaceID"},
            "keys_item": set(it) <= {"id", "children", "isUnread", "createdAt", "data", "title"},
            "keys_tab": set(tab) <= {"url", "savedURL", "savedTitle", "muted", "faviconKey"},
        }
        site = favicon_site_key(x["url"])
        if has_icon(x) and site:
            checks["faviconKey"] = tab.get("faviconKey") == favicon_tab_key(site, it["id"])
            c["faviconKey:tab_expected"] += 1
        else:
            host = url_host(x["url"])
            checks["faviconKey"] = tab.get("faviconKey") == host if host is not None else "faviconKey" not in tab
            c["faviconKey:%s_expected" % ("host" if host is not None else "absent")] += 1
        for k, ok in checks.items():
            c[("ok:" if ok else "mismatch:") + k] += 1
    c["cra_entries_not_from_newest"] = len(cra) - c["matched"]
    return dict(sorted(c.items()))


def check(path, favicon_dirs=(), cap=None):
    """Cra's decoder rules for an archive.json. The cap is left out unless given: Cra's own import can leave the
    archive past it (Cra 1.0.1), and Cra reads such a file."""
    raw, data = _load_json(path, "archive.json")
    errors, warnings, stats = validate_archive(data, cap=cap, favicon_dirs=favicon_dirs)
    return {"file_sha256": sha256(raw), "bytes": len(raw),
            "entries_over_cap": max(0, len(data) - CAP) if isinstance(data, list) else 0,
            "cra_byte_layout": isinstance(data, list) and _layout_ok(data, raw),
            "errors": dict(sorted(errors.items())), "error_count": sum(errors.values()),
            "warnings": dict(sorted(warnings.items())), "stats": dict(sorted(stats.items()))}


def _layout_ok(data, raw):
    try:
        return cra_dumps(data) == raw
    except TypeError:
        return False
