#!/usr/bin/env python3
"""Arc's own sidebar data and Boosts -> readable, importable files.

Reads (only) from RUN/raw:
  Arc/StorableSidebar.json and its dated backups StorableSidebar.<YYYY-MM-DD-HH-MM-SS-mmm>.json
  Arc/StorableArchiveItems.json, Arc/StorableLinkRouting.json, Arc/StorableCommandBarAdditionalRanking.json
  Arc/StorableWindows.json (last-active fallback), Arc/StorableAuthState.json (user id only, for Boost ownership)
  Arc/User Data/Local State (profile display names only)
  firestore-Arc/bcny-arc-server/main (Firestore's LevelDB cache: Boosts)

Writes into <out>: spaces.json, bookmarks.html, tabs.csv, archive-bookmarks.html, archive.csv,
air-traffic-control.csv, cmdt-arc-ranking.csv, cmdt-arc-ranking.json, sidebar-history.csv, boosts/.

Contract: run(raw, scratch, out) -> {"counts", "find", "not_exported", "notes"}.
Part of arc2cra (copy --readable). read_ranking() also feeds the cmdt step.

Python standard library only. No network, no subprocess. Prints counts only, never your data.
Arc writes Swift Codable values: ordered dictionaries as flat [key, value, ...] lists, enum cases as one-key
objects with the payload under "_0", dates as seconds since 2001-01-01 (Cocoa). The LevelDB, Snappy, protobuf
and Firestore readers below were written from the public format descriptions (LevelDB's doc/table_format.md and
doc/log_format.md, Snappy's format_description.txt, the protobuf wire-format spec, Firestore's leveldb_key and
MaybeDocument definitions); no code was copied from any importer.
"""

from __future__ import annotations

import csv
import datetime
import gc
import html
import json
import math
import os
import pathlib
import re
import shutil
import struct
import sys
import tempfile

COCOA_EPOCH = 978307200  # 2001-01-01T00:00:00Z in Unix seconds
PATH_SEP = " › "     # " › "
MAX_DEPTH = 64            # safety limit for nested folders
BACKUP_RE = re.compile(r"^StorableSidebar\.(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{3})\.json$")


# --------------------------------------------------------------------------------------------------------------
# Small helpers: times, text, files
# --------------------------------------------------------------------------------------------------------------

def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def iso_unix(ts) -> str:
    """Unix seconds -> ISO 8601 in local time with offset. Empty for missing, zero or absurd values."""
    v = _num(ts)
    if v is None or v == 0:
        return ""
    try:
        return datetime.datetime.fromtimestamp(v, tz=datetime.timezone.utc).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def iso_cocoa(ts) -> str:
    """Seconds since 2001-01-01 UTC (Arc's sidebar JSON) -> ISO 8601 local. Zero or missing -> empty."""
    v = _num(ts)
    if v is None or v == 0:
        return ""
    return iso_unix(v + COCOA_EPOCH)


def unix_from_cocoa(ts):
    v = _num(ts)
    if v is None or v == 0:
        return None
    try:
        u = int(v + COCOA_EPOCH)
    except (OverflowError, ValueError):
        return None
    return u if 0 < u < 32503680000 else None  # before year 3000


_CTRL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LINE_RE = re.compile("[\r\n\t  ]+")


def clean(s) -> str:
    """Text for an output cell or element: a string, no NUL/control characters, no line breaks."""
    if s is None:
        return ""
    if not isinstance(s, str):
        s = str(s)
    return _LINE_RE.sub(" ", _CTRL_RE.sub("", s)).strip()


def h(s) -> str:
    """HTML-escape untrusted text (titles and URLs are web content; a title can contain '<script>')."""
    return html.escape(clean(s), quote=True)


def safe_name(s, limit=60) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", clean(s)).strip("._-")
    return s[:limit] or "x"


def write_csv(path: pathlib.Path, header, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            w.writerow(["" if c is None else (clean(c) if isinstance(c, str) else c) for c in r])


def write_json(path: pathlib.Path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=False)
        f.write("\n")


def load_json(path: pathlib.Path):
    """Reads UTF-8 JSON. Decodes to str first: json.loads(bytes) was measured to keep far more memory alive per
    call than json.loads(str), which made a pass over many sidebar backups grow without bound."""
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        s = data.decode("utf-8")
    except UnicodeDecodeError:
        s = data.decode("utf-8", "surrogatepass")
    del data
    return json.loads(s)


# --------------------------------------------------------------------------------------------------------------
# Arc's Codable shapes
# --------------------------------------------------------------------------------------------------------------

def entries(value):
    """(id, object) pairs of a record list. Accepts Arc's flat [id, object, id, object, ...] list, a plain list of
    objects, or an object keyed by id. A {"value": {...}} wrapper without its own id is unwrapped (sync mirror).
    Returns (list, keyed_by_id)."""
    out = []
    if isinstance(value, list):
        pending = None
        for el in value:
            if isinstance(el, str):
                pending = el
            elif isinstance(el, dict):
                obj = unwrap(el)
                iid = obj.get("id") if isinstance(obj.get("id"), str) and obj.get("id") else pending
                out.append((iid, obj))
                pending = None
            else:
                pending = None
        return out, False
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, dict):
                obj = unwrap(v)
                iid = obj.get("id") if isinstance(obj.get("id"), str) and obj.get("id") else k
                out.append((iid, obj))
        return out, True
    return out, False


def unwrap(obj: dict) -> dict:
    if "id" not in obj and isinstance(obj.get("value"), dict):
        return obj["value"]
    return obj


def pairs(value):
    """[(key, value)] from a flat [k, v, k, v, ...] list. Returns (pairs, odd_length)."""
    if not isinstance(value, list):
        return [], False
    return [(value[i], value[i + 1]) for i in range(0, len(value) - 1, 2)], len(value) % 2 == 1


def case_name(v):
    if isinstance(v, str):
        return v
    if isinstance(v, dict) and len(v) == 1:
        return next(iter(v))
    return None


def payload(v):
    if isinstance(v, dict) and len(v) == 1:
        inner = next(iter(v.values()))
        if isinstance(inner, dict):
            return inner.get("_0")
    return None


def dig(v, *keys):
    for k in keys:
        if isinstance(v, dict):
            v = v.get(k)
        elif isinstance(v, list) and isinstance(k, int) and -len(v) <= k < len(v):
            v = v[k]
        else:
            return None
    return v


def text(v):
    return v if isinstance(v, str) and v != "" else None


def profile_of(descriptor):
    """Arc profile descriptor -> (key, machine_id) or None. {"default": true} -> "Default";
    {"custom": {"_0": {"directoryBasename": "Profile 2", "machineID": ...}}} -> "Profile 2"."""
    if not isinstance(descriptor, dict):
        return None
    if "default" in descriptor and descriptor.get("default") is not False:
        return ("Default", None)
    custom = descriptor.get("custom")
    if isinstance(custom, dict):
        details = custom.get("_0") if isinstance(custom.get("_0"), dict) else custom
        d = details.get("directoryBasename")
        if isinstance(d, str) and d and "/" not in d and "\\" not in d and "\x00" not in d and d not in (".", ".."):
            return (d, text(details.get("machineID")))
    return None


def emoji_of(icon_type):
    if not isinstance(icon_type, dict):
        return None
    e = text(icon_type.get("emoji_v2"))
    if e:
        return e
    e = icon_type.get("emoji")
    if isinstance(e, str) and e:
        return e
    if isinstance(e, int) and not isinstance(e, bool) and 0 < e <= 0x10FFFF and not 0xD800 <= e <= 0xDFFF:
        return chr(e)
    return None


def colour_hex(c):
    if not isinstance(c, dict):
        return None
    vals = [_num(c.get(k)) for k in ("red", "green", "blue")]
    if any(v is None for v in vals):
        return None
    scale = 255 if max(vals) <= 1.0 else 1
    r, g, b = (max(0, min(255, round(v * scale))) for v in vals)
    out = "#%02x%02x%02x" % (r, g, b)
    a = _num(c.get("alpha"))
    if a is not None and a < 1:
        out += "%02x" % max(0, min(255, round(a * 255)))
    return out


def find_key(v, key, depth=16):
    if depth <= 0:
        return None
    if isinstance(v, dict):
        if key in v:
            return v[key]
        for x in v.values():
            r = find_key(x, key, depth - 1)
            if r is not None:
                return r
    elif isinstance(v, list):
        for x in v:
            r = find_key(x, key, depth - 1)
            if r is not None:
                return r
    return None


# --------------------------------------------------------------------------------------------------------------
# StorableSidebar.json -> model
# --------------------------------------------------------------------------------------------------------------

NODE_KINDS = ("tab", "list", "splitView", "tabGroup", "itemContainer", "easel", "arcDocument")


def _copies(top: dict):
    """Every copy of the sidebar in the file: classic `sidebar.containers[i]` with spaces or items, then the sync
    mirrors `sidebarSyncState` and `firebaseSyncState.syncData`."""
    copies = []
    keyed_lists = 0
    sidebar = top.get("sidebar")
    containers = sidebar.get("containers") if isinstance(sidebar, dict) else None
    if isinstance(containers, list):
        for i, c in enumerate(containers):
            if not isinstance(c, dict) or ("spaces" not in c and "items" not in c):
                continue
            prev = containers[i - 1] if i > 0 and isinstance(containers[i - 1], dict) else {}
            sp, k1 = entries(c.get("spaces"))
            it, k2 = entries(c.get("items"))
            keyed_lists += int(k1) + int(k2)
            copies.append({"origin": "sidebar.containers[%d]" % i, "classic": True, "after_global": "global" in prev,
                           "after_little": "littleBrowser" in prev, "spaces": sp, "items": it,
                           "top_apps": c.get("topAppsContainerIDs"), "shown": None})
    fss = top.get("firebaseSyncState")
    for origin, val in (("sidebarSyncState", top.get("sidebarSyncState")),
                        ("firebaseSyncState.syncData", fss.get("syncData") if isinstance(fss, dict) else None)):
        if not isinstance(val, dict) or ("spaceModels" not in val and "items" not in val):
            continue
        cont = val.get("container")
        cv = cont.get("value", cont) if isinstance(cont, dict) else {}
        cv = cv if isinstance(cv, dict) else {}
        ordered = cv.get("orderedSpaceIDs", val.get("orderedSpaceIDs"))
        if isinstance(ordered, dict):
            ordered = ordered.get("value")
        sp, k1 = entries(val.get("spaceModels"))
        it, k2 = entries(val.get("items"))
        keyed_lists += int(k1) + int(k2)
        copies.append({"origin": origin, "classic": False, "after_global": False, "after_little": False,
                       "spaces": sp, "items": it, "top_apps": cv.get("topAppsContainerIDs", val.get("topAppsContainerIDs")),
                       "shown": [s for s in ordered if isinstance(s, str)] if isinstance(ordered, list) else None})
    return copies, keyed_lists


def _shown_spaces(copy):
    ids = [i for i, _ in copy["spaces"] if i]
    if copy["shown"] is None:
        return ids
    present = set(ids)
    out = []
    for i in copy["shown"]:
        if i in present and i not in out:
            out.append(i)
    return out


class SidebarParser:
    """One parse of one StorableSidebar.json document.

    Copy choice: the classic `sidebar.containers` entry with the most Spaces (ties: the one after the `global`
    marker, then one not after `littleBrowser`, then the first). A sync mirror is used for Spaces only when no
    classic container has any. Reason: on a real copy the classic container was the newest local state; the
    sync mirror lags (fewer Today tabs) and keeps thousands of stale items, so a "most items wins" rule would pick
    stale data. Items missing from the chosen copy are borrowed from the other copies and counted."""

    def __init__(self, root, last_active_fallback=None):
        self.root = root if isinstance(root, dict) else {}
        self.fallback_last_active = last_active_fallback or {}
        self.stats = {"borrowed_items": 0, "cycles_or_duplicates": 0, "missing_items": 0, "too_deep": 0,
                      "odd_pair_lists": 0, "keyed_lists": 0, "unknown_section_labels": 0, "orphans": 0,
                      "unreachable_items": 0, "other_nodes": 0}
        self.visited = set()

    # -- entry --
    def parse(self) -> dict:
        top = self.root
        copies, keyed = _copies(top)
        self.stats["keyed_lists"] = keyed
        classic = [c for c in copies if c["classic"] and _shown_spaces(c)]
        mirrors = [c for c in copies if not c["classic"] and _shown_spaces(c)]
        chosen = None
        if classic:
            chosen = max(enumerate(classic), key=lambda e: (len(_shown_spaces(e[1])), e[1]["after_global"],
                                                            not e[1]["after_little"], -e[0]))[1]
        elif mirrors:
            chosen = max(enumerate(mirrors), key=lambda e: (len(_shown_spaces(e[1])), len(e[1]["items"]), -e[0]))[1]
        self.copies = copies
        self.chosen = chosen
        # item tables: chosen first, then other copies (classic before mirrors, fuller first)
        order = [chosen] if chosen else []
        order += sorted([c for c in copies if c is not chosen], key=lambda c: (not c["classic"], -len(c["items"])))
        self.tables = []
        for c in order:
            t = {}
            for iid, obj in c["items"]:
                if iid:
                    t[iid] = obj
            self.tables.append((c["origin"], t))
        self.main_table = self.tables[0][1] if self.tables else {}

        # Space titles from every copy (used to name archive sources and ATC destinations)
        self.space_titles = {}
        for c in copies:
            for sid, sp in c["spaces"]:
                if sid and sid not in self.space_titles and text(sp.get("title")):
                    self.space_titles[sid] = sp["title"]

        spaces = []
        if chosen:
            by_id = {}
            for sid, sp in chosen["spaces"]:
                if sid and sid not in by_id:
                    by_id[sid] = sp
            for sid in _shown_spaces(chosen):
                spaces.append(self._space(sid, by_id[sid]))
        favorites = self._favorites(chosen, copies)
        orphans = self._orphans()
        hidden = self._hidden_mirror_spaces(copies, chosen)
        self.stats["unreachable_items"] = sum(1 for i in self.main_table if i not in self.visited)

        profiles = []
        for s in spaces:
            if s["profile"] not in profiles:
                profiles.append(s["profile"])
        for f in favorites:
            if f["profile"] not in profiles:
                profiles.append(f["profile"])
        return {
            "version": top.get("version"),
            "chosen_copy": chosen["origin"] if chosen else None,
            "copies": [{"origin": c["origin"], "spaces": len(c["spaces"]), "shown_spaces": len(_shown_spaces(c)),
                        "items": len(c["items"]), "chosen": c is chosen} for c in copies],
            "profiles": profiles,
            "spaces": spaces,
            "favorites": favorites,
            "orphans": orphans,
            "hidden_mirror_spaces": hidden,
            "space_titles": self.space_titles,
            "stats": dict(self.stats),
        }

    # -- lookups --
    def item(self, iid):
        if iid in self.main_table:
            return self.main_table[iid]
        for _, t in self.tables[1:]:
            if iid in t:
                self.stats["borrowed_items"] += 1
                return t[iid]
        return None

    # -- spaces --
    def _sections(self, space):
        ids = {}
        variants = {}
        for key in ("newContainerIDs", "containerIDs"):
            ps, odd = pairs(space.get(key))
            self.stats["odd_pair_lists"] += int(odd)
            for label_v, id_v in ps:
                label = case_name(label_v)
                if not label or not isinstance(id_v, str) or not id_v:
                    continue
                if isinstance(label_v, dict):
                    variant = case_name(dig(label_v, label, "_0"))
                    if variant and label not in variants:
                        variants[label] = variant
                lst = ids.setdefault(label, [])
                if id_v not in lst:
                    lst.append(id_v)
        unknown = {k: v for k, v in ids.items() if k not in ("pinned", "unpinned")}
        self.stats["unknown_section_labels"] += len(unknown)
        return ids, variants, unknown

    def _space(self, sid, sp):
        prof = profile_of(sp.get("profile")) or ("Default", None)
        ci = sp.get("customInfo") if isinstance(sp.get("customInfo"), dict) else {}
        icon_type = ci.get("iconType")
        icon = {}
        e = emoji_of(icon_type)
        if e:
            icon["emoji"] = e
        if isinstance(icon_type, dict) and text(icon_type.get("icon")):
            icon["symbol"] = icon_type["icon"]
        ids, variants, unknown = self._sections(sp)
        loc = {"space_id": sid}
        pinned = self._section(ids.get("pinned", []), dict(loc, section="pinned"))
        today = self._section(ids.get("unpinned", []), dict(loc, section="today"))
        other = {}
        if unknown:
            other["unknown_sections"] = {k: self._section(v, dict(loc, section=k)) for k, v in unknown.items()}
        extra_keys = [k for k in sp.keys() if k not in ("id", "title", "profile", "customInfo", "containerIDs", "newContainerIDs")]
        if extra_keys:
            other["extra_fields"] = {k: sp[k] for k in extra_keys}
        title = text(sp.get("title"))
        return {
            "id": sid,
            "title": title or "",
            "display_name": " ".join(x for x in (icon.get("emoji"), title or "Untitled Space") if x),
            "profile": prof[0],
            "profile_machine_id": prof[1],
            "icon": icon,
            "theme": self._theme(ci.get("windowTheme")),
            "container_ids": {"pinned": ids.get("pinned", []), "unpinned": ids.get("unpinned", [])},
            "today_variant": variants.get("unpinned"),
            "pinned": pinned,
            "today": today,
            "other": other,
        }

    @staticmethod
    def _theme(theme):
        if not isinstance(theme, dict):
            return None
        palette = theme.get("primaryColorPalette") if isinstance(theme.get("primaryColorPalette"), dict) else {}
        base = find_key(theme, "baseColors")
        return {
            "mid_tone": colour_hex(palette.get("midTone")),
            "palette": {k: colour_hex(v) for k, v in palette.items() if colour_hex(v)},
            "base_colors": [x for x in (colour_hex(c) for c in base) if x] if isinstance(base, list) else [],
            "raw": theme,
        }

    def _section(self, container_ids, loc):
        nodes = []
        for cid in container_ids:
            if cid in self.visited:
                self.stats["cycles_or_duplicates"] += 1
                continue
            container = self.item(cid)
            if container is None:
                self.stats["missing_items"] += 1
                continue
            self.visited.add(cid)
            nodes += self._children(container, 1, loc)
        return nodes

    # -- favorites --
    def _favorites(self, chosen, copies):
        out = []
        lists = []
        if chosen:
            lists.append(("topAppsContainerIDs", chosen["top_apps"]))
        for c in sorted([c for c in copies if c is not chosen], key=lambda c: (c["classic"], len(c["items"])), reverse=True):
            lists.append(("sync-mirror" if not c["classic"] else "other-container", c["top_apps"]))
        used = None
        for origin, lst in lists:
            ps, odd = pairs(lst)
            self.stats["odd_pair_lists"] += int(odd)
            ps = [(d, i) for d, i in ps if isinstance(i, str) and i]
            if ps:
                used = (origin, ps)
                break
        if used:
            origin, ps = used
            for desc, cid in ps:
                prof = profile_of(desc)
                if prof is None or cid in self.visited:
                    continue
                container = self.item(cid)
                if container is None:
                    self.stats["missing_items"] += 1
                    continue
                self.visited.add(cid)
                out.append({"profile": prof[0], "profile_machine_id": prof[1], "container_id": cid, "origin": origin,
                            "nodes": self._children(container, 1, {"space_id": None, "section": "favorite", "profile": prof[0]})})
        # A topApps container that no list names, for a profile that has none yet (item scan)
        for _, table in self.tables:
            for iid, it in table.items():
                if iid in self.visited:
                    continue
                ct = dig(it, "data", "itemContainer", "containerType")
                if case_name(ct) != "topApps":
                    continue
                prof = profile_of(dig(ct, "topApps", "_0"))
                if prof is None or any(f["profile"] == prof[0] for f in out):
                    continue
                self.visited.add(iid)
                out.append({"profile": prof[0], "profile_machine_id": prof[1], "container_id": iid, "origin": "item-scan",
                            "nodes": self._children(it, 1, {"space_id": None, "section": "favorite", "profile": prof[0]})})
        return out

    # -- tree --
    def _children(self, parent, depth, loc):
        kids = parent.get("childrenIds")
        if not isinstance(kids, list):
            return []
        out = []
        for cid in kids:
            if not isinstance(cid, str) or not cid:
                continue
            if cid in self.visited:
                self.stats["cycles_or_duplicates"] += 1
                continue
            it = self.item(cid)
            if it is None:
                self.stats["missing_items"] += 1
                continue
            node = self._node(cid, it, depth, loc)
            if node is not None:
                out.append(node)
        return out

    def _node(self, iid, it, depth, loc):
        if depth > MAX_DEPTH:
            self.stats["too_deep"] += 1
            self.stats["too_deep_descendants"] = self.stats.get("too_deep_descendants", 0) + self._mark_subtree(iid)
            return None
        self.visited.add(iid)
        data = it.get("data") if isinstance(it.get("data"), dict) else {}
        kind = next((k for k in NODE_KINDS if k in data), None) or (next(iter(data)) if data else None)
        body = data.get(kind) if kind else None
        body = body if isinstance(body, dict) else {}
        children = self._children(it, depth + 1, loc)
        base = {"id": iid, "title": text(it.get("title")) or "", "created": iso_cocoa(it.get("createdAt")),
                "created_unix": unix_from_cocoa(it.get("createdAt"))}
        if kind == "tab":
            last = body.get("timeLastActiveAt")
            if _num(last) is None:
                last = self.fallback_last_active.get(iid)
            node = dict(type="tab", **base)
            node.update({
                "saved_title": text(body.get("savedTitle")) or "",
                "url": text(body.get("savedURL")) or "",
                "last_active": iso_cocoa(last),
                "is_unread": it.get("isUnread") if isinstance(it.get("isUnread"), bool) else None,
                "emoji": emoji_of(dig(body, "customInfo", "iconType")),
                "mute": body.get("savedMuteStatus") if isinstance(body.get("savedMuteStatus"), str) else case_name(body.get("savedMuteStatus")),
                "live_item": body.get("liveItemID"),
            })
            if children:
                node["children"] = children
            return node
        if kind == "list":
            live = body.get("automaticLiveFolderData")
            node = dict(type="folder", **base)
            node.update({"emoji": emoji_of(dig(body, "customInfo", "iconType")),
                         "live_folder": {"source": case_name(live.get("dataSource")), "raw": live} if isinstance(live, dict) else None,
                         "children": children})
            return node
        if kind == "splitView":
            factors = []
            ps, odd = pairs(body.get("itemWidthFactors"))
            self.stats["odd_pair_lists"] += int(odd)
            for k, v in ps:
                if isinstance(k, str) and _num(v) is not None:
                    factors.append({"item_id": k, "factor": v})
            orient = body.get("layoutOrientation", body.get("layout"))
            node = dict(type="split", **base)
            node.update({"orientation": orient if isinstance(orient, str) else case_name(orient),
                         "width_factors": factors, "focus_item_id": text(body.get("focusItemID")),
                         "last_active": iso_cocoa(body.get("timeLastActiveAt")), "children": children})
            return node
        if kind == "tabGroup":
            node = dict(type="tabGroup", **base)
            node.update({"raw": body, "children": children})
            return node
        self.stats["other_nodes"] += 1
        node = dict(type="other", kind=kind or "none", **base)
        node.update({"raw_data": data, "children": children})
        return node

    def _mark_subtree(self, root):
        """Marks an item and everything under it as read without placing it; returns the number of descendants."""
        self.visited.add(root)
        stack, n = [root], 0
        while stack:
            it = self.main_table.get(stack.pop()) or {}
            for c in it.get("childrenIds") or []:
                if isinstance(c, str) and c not in self.visited and c in self.main_table:
                    self.visited.add(c)
                    n += 1
                    stack.append(c)
        return n

    # -- leftovers --
    def _orphans(self):
        """Items in the chosen copy that name a placed parent in parentID but are missing from its childrenIds."""
        out = []
        changed = True
        while changed:
            changed = False
            for iid, it in self.main_table.items():
                if iid in self.visited:
                    continue
                parent = it.get("parentID")
                if isinstance(parent, str) and parent in self.visited and parent != iid:
                    node = self._node(iid, it, 1, {})
                    if node is not None:
                        out.append({"parent_id": parent, "node": node})
                        self.stats["orphans"] += 1
                        changed = True
        return out

    def _hidden_mirror_spaces(self, copies, chosen):
        """Spaces a sync mirror keeps but does not show (most likely deleted Spaces), with their trees."""
        out = []
        shown = set(_shown_spaces(chosen)) if chosen else set()
        seen = set(shown)
        for c in copies:
            if c["classic"]:
                continue
            table = {i: o for i, o in c["items"] if i}
            for sid, sp in c["spaces"]:
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                sub = SidebarParser.__new__(SidebarParser)
                sub.stats = dict.fromkeys(self.stats, 0)
                sub.visited = set()
                sub.fallback_last_active = self.fallback_last_active
                sub.tables = [(c["origin"], table)]
                sub.main_table = table
                s = sub._space(sid, sp)
                s["mirror"] = c["origin"]
                out.append(s)
        return out


def parse_sidebar(root, last_active_fallback=None) -> dict:
    return SidebarParser(root, last_active_fallback).parse()


# --------------------------------------------------------------------------------------------------------------
# Flattening the tree into rows
# --------------------------------------------------------------------------------------------------------------

def display_title(node) -> str:
    return node.get("title") or node.get("saved_title") or node.get("url") or ""


def folder_label(node) -> str:
    t = node.get("type")
    if t == "folder":
        return " ".join(x for x in (node.get("emoji"), node.get("title") or "Untitled folder") if x)
    if t == "split":
        return "Split"
    if t == "tabGroup":
        return node.get("title") or "Tab group"
    return "[%s]" % (node.get("kind") or "other")


def walk_rows(nodes, path=()):
    """Yields (kind, node, folder_path_tuple) for every tab and folder-like node, depth first, in sidebar order."""
    for n in nodes:
        t = n.get("type")
        if t == "tab":
            yield ("tab", n, path)
            if n.get("children"):
                yield from walk_rows(n["children"], path)
        else:
            yield (t, n, path)
            yield from walk_rows(n.get("children") or [], path + (folder_label(n),))


def sidebar_rows(model):
    """(profile, space_id, space_name, section, kind, node, path) for every node in Favorites, Pinned and Today."""
    for fav in model["favorites"]:
        for kind, n, path in walk_rows(fav["nodes"]):
            yield (fav["profile"], "", "", "favorite", kind, n, path)
    for s in model["spaces"]:
        for section, key in (("pinned", "pinned"), ("today", "today")):
            for kind, n, path in walk_rows(s[key]):
                yield (s["profile"], s["id"], s["display_name"], section, kind, n, path)


# --------------------------------------------------------------------------------------------------------------
# Netscape bookmark file
# --------------------------------------------------------------------------------------------------------------

class Netscape:
    HEADER = ("<!DOCTYPE NETSCAPE-Bookmark-file-1>\n"
              "<!-- This is an automatically generated file.\n"
              "     It will be read and overwritten.\n"
              "     DO NOT EDIT! -->\n"
              '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">\n'
              "<TITLE>Bookmarks</TITLE>\n"
              "<H1>Bookmarks</H1>\n"
              "<DL><p>\n")

    def __init__(self):
        self.parts = [self.HEADER]
        self.depth = 1
        self.links = 0
        self.folders = 0
        self.skipped_no_url = 0

    def _ind(self):
        return "    " * self.depth

    def open(self, name, add_date=None):
        attrs = ' ADD_DATE="%d"' % add_date if isinstance(add_date, int) else ""
        self.parts.append('%s<DT><H3%s>%s</H3>\n%s<DL><p>\n' % (self._ind(), attrs, h(name), self._ind()))
        self.depth += 1
        self.folders += 1

    def close(self):
        self.depth -= 1
        self.parts.append("%s</DL><p>\n" % self._ind())

    def link(self, url, title, add_date=None, last_visit=None):
        if not url:
            self.skipped_no_url += 1
            return
        attrs = ' HREF="%s"' % h(url)
        if isinstance(add_date, int):
            attrs += ' ADD_DATE="%d"' % add_date
        if isinstance(last_visit, int):
            attrs += ' LAST_VISIT="%d"' % last_visit
        self.parts.append("%s<DT><A%s>%s</A>\n" % (self._ind(), attrs, h(title or url)))
        self.links += 1

    def text(self):
        assert self.depth == 1, "unbalanced folders"
        return "".join(self.parts) + "</DL><p>\n"


def _nodes_to_bookmarks(nb: Netscape, nodes, stats):
    for n in nodes:
        t = n.get("type")
        if t == "tab":
            nb.link(n.get("url"), display_title(n), n.get("created_unix"))
            if n.get("children"):
                _nodes_to_bookmarks(nb, n["children"], stats)
        elif t in ("folder", "split", "tabGroup"):
            nb.open(folder_label(n), n.get("created_unix"))
            _nodes_to_bookmarks(nb, n.get("children") or [], stats)
            nb.close()
        else:
            stats["bookmarks_other_nodes_skipped"] = stats.get("bookmarks_other_nodes_skipped", 0) + 1
            if n.get("children"):
                nb.open(folder_label(n), n.get("created_unix"))
                _nodes_to_bookmarks(nb, n["children"], stats)
                nb.close()


def bookmarks_html(model, profile_names) -> tuple:
    nb = Netscape()
    stats = {}
    nb.open("Arc")
    favs = model["favorites"]
    multi = len({f["profile"] for f in favs} | set(model["profiles"])) > 1
    for f in favs:
        name = "Favorites"
        if multi:
            name += " — " + (profile_names.get(f["profile"]) or f["profile"])
        nb.open(name)
        _nodes_to_bookmarks(nb, f["nodes"], stats)
        nb.close()
    for s in model["spaces"]:
        name = s["display_name"]
        if multi:
            name += " (" + (profile_names.get(s["profile"]) or s["profile"]) + ")"
        nb.open(name)
        nb.open("Pinned")
        _nodes_to_bookmarks(nb, s["pinned"], stats)
        nb.close()
        nb.open("Today")
        _nodes_to_bookmarks(nb, s["today"], stats)
        nb.close()
        nb.close()
    nb.close()
    stats["links"] = nb.links
    stats["skipped_no_url"] = nb.skipped_no_url
    return nb.text(), stats


# --------------------------------------------------------------------------------------------------------------
# Companion files
# --------------------------------------------------------------------------------------------------------------

def read_last_active_fallback(arc: pathlib.Path) -> dict:
    """StorableWindows.json windows[].itemLastActiveDates: flat [itemID, cocoaSeconds, ...]. Newest wins."""
    out = {}
    p = arc / "StorableWindows.json"
    if not p.is_file():
        return out
    try:
        root = load_json(p)
    except (OSError, ValueError):
        return out
    wins, _ = entries(root.get("windows") if isinstance(root, dict) else None)
    for _, w in wins:
        ps, _ = pairs(w.get("itemLastActiveDates"))
        for k, v in ps:
            if isinstance(k, str) and _num(v) is not None and (k not in out or v > out[k]):
                out[k] = v
    return out


def read_profile_names(arc: pathlib.Path) -> dict:
    """Chromium `Local State` profile.info_cache.<folder>.name. Nothing else in that file is read."""
    p = arc / "User Data" / "Local State"
    out = {}
    try:
        cache = dig(load_json(p), "profile", "info_cache")
    except (OSError, ValueError):
        return out
    if isinstance(cache, dict):
        for k, v in cache.items():
            if isinstance(v, dict) and text(v.get("name")):
                out[k] = v["name"].strip()
    return out


def archive_source(v):
    name = case_name(v)
    if name == "space":
        sid = payload(v)
        return ("space", sid if isinstance(sid, str) else None)
    return (name or "unknown", None)


def read_archive(arc: pathlib.Path):
    """StorableArchiveItems.json: {"version", "items": [id, {sidebarItem, reason, archivedAt, source}, ...]}."""
    p = arc / "StorableArchiveItems.json"
    if not p.is_file():
        return None, {"archive_file_missing": 1}
    root = load_json(p)
    lst, keyed = entries(root.get("items") if isinstance(root, dict) else None)
    rows = []
    unreadable = 0
    for eid, e in lst:
        item = e.get("sidebarItem")
        if not isinstance(item, dict):
            unreadable += 1
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        tab = data.get("tab") if isinstance(data.get("tab"), dict) else {}
        kind = next(iter(data), None)
        src_kind, src_space = archive_source(e.get("source"))
        rows.append({
            "item_id": text(item.get("id")) or eid or "",
            "kind": kind or "",
            "title": text(item.get("title")) or "",
            "saved_title": text(tab.get("savedTitle")) or "",
            "url": text(tab.get("savedURL")) or "",
            "created": iso_cocoa(item.get("createdAt")),
            "last_active": iso_cocoa(tab.get("timeLastActiveAt")),
            "archived_at": iso_cocoa(e.get("archivedAt")),
            "archived_unix": unix_from_cocoa(e.get("archivedAt")),
            "reason": case_name(e.get("reason")) or "",
            "source": src_kind,
            "space_id": src_space or "",
            "raw_other": {k: v for k, v in e.items() if k not in ("sidebarItem", "reason", "archivedAt", "source")} or None,
            "data_other": None if kind == "tab" else data,
        })
    return rows, {"archive_unreadable": unreadable, "archive_keyed_by_id": int(keyed)}


def atc_target(p):
    """Destination payload -> (kind, space_id, detail)."""
    if p is None:
        return ("", "", "")
    if isinstance(p, str):
        return ("space", p, "")
    if isinstance(p, dict):
        prof = profile_of(p) if ("default" in p or "custom" in p) else None
        if prof:
            return ("profile", "", prof[0])
        if len(p) == 1:
            k = next(iter(p))
            if k == "mostRecent":
                return ("most recent Space", "", "")
            if k == "space":
                sid = dig(p, "space", "_0")
                return ("space", sid if isinstance(sid, str) else "", "")
            if isinstance(p[k], dict):
                return ("space", k, "")
    return ("other", "", json.dumps(p, ensure_ascii=False)[:500])


def atc_destination(v):
    if v is None:
        return ("", "", "")
    name = case_name(v)
    if name in ("space", "littleArc") and isinstance(v, dict):
        kind, sid, detail = atc_target(payload(v))
        if name == "littleArc":
            return ("Little Arc" + (" (" + kind + ")" if kind and kind != "space" else ""), sid, detail)
        return (kind or "space", sid, detail)
    return (name or "other", "", json.dumps(v, ensure_ascii=False)[:500])


def read_link_routing(arc: pathlib.Path):
    p = arc / "StorableLinkRouting.json"
    if not p.is_file():
        return None
    root = load_json(p)
    if not isinstance(root, dict):
        return None
    rules = []
    for idx, r in enumerate(root.get("rules") if isinstance(root.get("rules"), list) else [], 1):
        if not isinstance(r, dict):
            continue
        conds = []
        for c in r.get("sourceComponents") if isinstance(r.get("sourceComponents"), list) else []:
            if not isinstance(c, dict):
                continue
            ct = c.get("componentType")
            cname = case_name(ct)
            match, txt = "", ""
            if cname == "urlMatch":
                match = case_name(dig(ct, "urlMatch", "_0")) or ""
                txt = dig(ct, "urlMatch", "_1") if isinstance(dig(ct, "urlMatch", "_1"), str) else ""
            conds.append({"id": text(c.get("id")), "type": cname or "", "match": match, "text": txt,
                          "raw": None if cname == "urlMatch" else ct})
        kind, sid, detail = atc_destination(r.get("destination"))
        rules.append({"number": idx, "id": text(r.get("id")), "conditions": conds,
                      "destination": {"kind": kind, "space_id": sid, "detail": detail}, "raw_destination": r.get("destination")})
    dk, dsid, ddetail = atc_destination(root.get("defaultDestination"))
    return {"version": root.get("version"), "rules": rules,
            "default_destination": {"kind": dk, "space_id": dsid, "detail": ddetail},
            "raw_default_destination": root.get("defaultDestination"),
            "other": {k: v for k, v in root.items() if k not in ("version", "rules", "defaultDestination")}}


def _ring_times(v):
    """Arc's ring buffer {"maxSize": n, "elements": [cocoaSeconds...]} -> sorted list of floats."""
    el = v.get("elements") if isinstance(v, dict) else None
    return sorted(x for x in (el if isinstance(el, list) else []) if _num(x) is not None)


def read_ranking(arc: pathlib.Path):
    """StorableCommandBarAdditionalRanking.json: {"version", "dataByProfile": {"Default": {...}} or
    [profileDescriptor, {...}, ...]} with queriesToSelectedArchetype, recentlySwitchedToTabs, typeTravelUsage."""
    p = arc / "StorableCommandBarAdditionalRanking.json"
    if not p.is_file():
        return None
    root = load_json(p)
    if not isinstance(root, dict):
        return None
    dbp = root.get("dataByProfile")
    profiles = []
    if isinstance(dbp, dict):
        for k, v in dbp.items():
            if isinstance(v, dict):
                profiles.append((k, v))
    elif isinstance(dbp, list):
        ps, _ = pairs(dbp)
        for d, v in ps:
            prof = profile_of(d)
            if isinstance(v, dict):
                profiles.append((prof[0] if prof else json.dumps(d)[:100], v))
    out = {"version": root.get("version"), "profiles": [],
           "other": {k: v for k, v in root.items() if k not in ("version", "dataByProfile")}}
    for prof, data in profiles:
        entry = {"profile": prof, "queries": [], "recently_switched_to_tabs": [], "type_travel_usage": [],
                 "other": {k: v for k, v in data.items()
                           if k not in ("queriesToSelectedArchetype", "recentlySwitchedToTabs", "typeTravelUsage")}}
        q = data.get("queriesToSelectedArchetype")
        qitems = q.items() if isinstance(q, dict) else (pairs(q)[0] if isinstance(q, list) else [])
        for typed, sel in qitems:
            entry["queries"].append(decode_selection(typed, sel))
        ps, _ = pairs(data.get("recentlySwitchedToTabs"))
        for tab_id, ring in ps:
            times = _ring_times(ring)
            entry["recently_switched_to_tabs"].append({
                "tab_id": tab_id if isinstance(tab_id, str) else json.dumps(tab_id)[:200],
                "count": len(times), "last": iso_cocoa(times[-1]) if times else "",
                "times": [iso_cocoa(t) for t in times]})
        ps, _ = pairs(data.get("typeTravelUsage"))
        for key, usage in ps:
            name = dig(key, "typeTravel", "_0") if case_name(key) == "typeTravel" else None
            times = _ring_times(usage.get("executed") if isinstance(usage, dict) else None)
            freq = usage.get("frequency") if isinstance(usage, dict) else None
            entry["type_travel_usage"].append({
                "key_type": case_name(key) or "", "name": name if isinstance(name, str) else "",
                "raw_key": None if isinstance(name, str) else key,
                "frequency": freq if isinstance(freq, int) and not isinstance(freq, bool) else None,
                "count": len(times), "last": iso_cocoa(times[-1]) if times else "",
                "times": [iso_cocoa(t) for t in times]})
        out["profiles"].append(entry)
    return out


def decode_selection(typed, sel):
    """One queriesToSelectedArchetype entry: typed text -> {archetype: {type, associatedValues}, selectedAt}."""
    rec = {"typed": typed if isinstance(typed, str) else json.dumps(typed, ensure_ascii=False)[:500],
           "selected_at": "", "type": "", "subtype": "", "title": "", "url": "", "search_text": "",
           "tab_id": "", "decoded": False}
    if not isinstance(sel, dict):
        rec["raw"] = sel
        return rec
    rec["selected_at"] = iso_cocoa(sel.get("selectedAt"))
    arch = sel.get("archetype")
    if not isinstance(arch, dict):
        rec["raw"] = sel
        return rec
    t = arch.get("type") if isinstance(arch.get("type"), str) else ""
    rec["type"] = t
    av = arch.get("associatedValues") if isinstance(arch.get("associatedValues"), dict) else {}
    x = av.get("associatedValue0")
    known = True
    if t == "searchWhatYouTyped" or (isinstance(av.get("search"), str) and x is None):
        rec["search_text"] = av.get("search") if isinstance(av.get("search"), str) else ""
    elif isinstance(x, dict):
        rec["subtype"] = x.get("type") if isinstance(x.get("type"), str) else ""
        inner = x.get("associatedValues") if isinstance(x.get("associatedValues"), dict) else {}
        rec["url"] = text(x.get("url")) or text(inner.get("url")) or text(x.get("originalURL")) or ""
        rec["title"] = (text(x.get("customTitle")) or text(x.get("title")) or text(inner.get("title"))
                        or text(x.get("siteName")) or "")
        rec["search_text"] = text(inner.get("query")) or ""
        rec["tab_id"] = text(x.get("tabID")) or ""
        if text(x.get("originalURL")) and text(x.get("originalURL")) != rec["url"]:
            rec["original_url"] = x["originalURL"]
        if text(x.get("savedContext")) or isinstance(x.get("savedContext"), dict):
            rec["saved_context"] = x.get("savedContext")
        known = t in ("chromiumArchetype", "tab", "topDomain")
    else:
        known = False
    rec["decoded"] = known
    if not known:
        rec["raw"] = sel
    extra = {k: v for k, v in sel.items() if k not in ("archetype", "selectedAt")}
    if extra:
        rec["raw_other"] = extra
    return rec


# --------------------------------------------------------------------------------------------------------------
# CRC32C, Snappy, LevelDB (read-only, no lock), protobuf wire format, Firestore documents
# --------------------------------------------------------------------------------------------------------------

class FormatError(Exception):
    pass


def _crc_table():
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        t.append(c)
    return t


_CRC32C = _crc_table()


def crc32c(data, crc=0) -> int:
    crc ^= 0xFFFFFFFF
    tab = _CRC32C
    for b in data:
        crc = tab[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def crc_unmask(masked: int) -> int:
    rot = (masked - 0xA282EAD8) & 0xFFFFFFFF
    return ((rot >> 17) | (rot << 15)) & 0xFFFFFFFF


def crc_mask(crc: int) -> int:
    return ((((crc >> 15) | (crc << 17)) & 0xFFFFFFFF) + 0xA282EAD8) & 0xFFFFFFFF


def uvarint(buf, pos):
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise FormatError("truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise FormatError("varint too long")


def snappy_decompress(src) -> bytes:
    """Snappy raw format (format_description.txt): varint length, then literals and copies."""
    n, pos = uvarint(src, 0)
    if n > 256 * 1024 * 1024:
        raise FormatError("snappy length too large")
    out = bytearray()
    end = len(src)
    while pos < end:
        tag = src[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            ln = tag >> 2
            if ln >= 60:
                nb = ln - 59
                if pos + nb > end:
                    raise FormatError("snappy literal length truncated")
                ln = int.from_bytes(src[pos:pos + nb], "little")
                pos += nb
            ln += 1
            if pos + ln > end:
                raise FormatError("snappy literal truncated")
            out += src[pos:pos + ln]
            pos += ln
            continue
        if kind == 1:
            if pos >= end:
                raise FormatError("snappy copy truncated")
            ln = ((tag >> 2) & 7) + 4
            off = ((tag >> 5) << 8) | src[pos]
            pos += 1
        elif kind == 2:
            if pos + 2 > end:
                raise FormatError("snappy copy truncated")
            ln = (tag >> 2) + 1
            off = src[pos] | (src[pos + 1] << 8)
            pos += 2
        else:
            if pos + 4 > end:
                raise FormatError("snappy copy truncated")
            ln = (tag >> 2) + 1
            off = int.from_bytes(src[pos:pos + 4], "little")
            pos += 4
        if off == 0 or off > len(out):
            raise FormatError("snappy bad offset")
        start = len(out) - off
        if off >= ln:
            out += out[start:start + ln]
        else:
            pattern = bytes(out[start:])
            out += (pattern * (ln // off + 1))[:ln]
        if len(out) > n:
            raise FormatError("snappy output too long")
    if len(out) != n:
        raise FormatError("snappy length mismatch")
    return bytes(out)


LOG_BLOCK = 32768
TABLE_MAGIC = struct.pack("<Q", 0xDB4775248B80FB57)


def log_records(data: bytes, stats: dict):
    """Logical records of a LevelDB log file (doc/log_format.md). Bad checksums and a torn tail are counted."""
    pos = 0
    frag = None
    n = len(data)
    while pos + 7 <= n:
        left = LOG_BLOCK - (pos % LOG_BLOCK)
        if left < 7:
            pos += left
            continue
        crc, length, rtype = struct.unpack_from("<IHB", data, pos)
        if rtype == 0 and length == 0:
            pos += left
            continue
        start = pos + 7
        end = start + length
        if end > n or length > left - 7:
            stats["log_torn_tail"] = stats.get("log_torn_tail", 0) + 1
            break
        body = data[start:end]
        pos = end
        if crc32c(body, crc32c(bytes([rtype]))) != crc_unmask(crc):
            stats["crc_failures"] = stats.get("crc_failures", 0) + 1
            frag = None
            continue
        if rtype == 1:
            frag = None
            yield body
        elif rtype == 2:
            frag = bytearray(body)
        elif rtype == 3:
            if frag is not None:
                frag += body
        elif rtype == 4:
            if frag is not None:
                frag += body
                yield bytes(frag)
            frag = None
        else:
            stats["log_unknown_record_types"] = stats.get("log_unknown_record_types", 0) + 1
            frag = None


def batch_entries(rec: bytes):
    """A WriteBatch: seq (8 LE), count (4 LE), then {1, key, value} or {0, key} records."""
    if len(rec) < 12:
        raise FormatError("short batch")
    seq, count = struct.unpack_from("<QI", rec, 0)
    pos = 12
    for i in range(count):
        if pos >= len(rec):
            raise FormatError("batch truncated")
        tag = rec[pos]
        pos += 1
        kl, pos = uvarint(rec, pos)
        key = rec[pos:pos + kl]
        pos += kl
        if len(key) != kl:
            raise FormatError("batch key truncated")
        if tag == 1:
            vl, pos = uvarint(rec, pos)
            val = rec[pos:pos + vl]
            pos += vl
            if len(val) != vl:
                raise FormatError("batch value truncated")
            yield key, seq + i, 1, val
        elif tag == 0:
            yield key, seq + i, 0, None
        else:
            raise FormatError("bad batch tag")


def read_manifest(db: pathlib.Path, stats: dict) -> dict:
    """CURRENT -> MANIFEST-n; replays VersionEdits (doc/impl.md; version_edit.cc tags 1-7, 9)."""
    cur = (db / "CURRENT").read_text(encoding="ascii", errors="replace").strip()
    if not re.fullmatch(r"MANIFEST-\d{1,12}", cur):
        raise FormatError("CURRENT does not name a manifest")
    files = {}
    log_number = 0
    prev_log = 0
    last_seq = 0
    for rec in log_records((db / cur).read_bytes(), stats):
        pos = 0
        while pos < len(rec):
            tag, pos = uvarint(rec, pos)
            if tag == 1:
                ln, pos = uvarint(rec, pos)
                pos += ln
            elif tag == 2:
                log_number, pos = uvarint(rec, pos)
            elif tag == 3:
                _, pos = uvarint(rec, pos)
            elif tag == 4:
                last_seq, pos = uvarint(rec, pos)
            elif tag == 5:
                _, pos = uvarint(rec, pos)
                ln, pos = uvarint(rec, pos)
                pos += ln
            elif tag == 6:
                _, pos = uvarint(rec, pos)
                num, pos = uvarint(rec, pos)
                files.pop(num, None)
            elif tag == 7:
                level, pos = uvarint(rec, pos)
                num, pos = uvarint(rec, pos)
                _, pos = uvarint(rec, pos)
                ln, pos = uvarint(rec, pos)
                smallest = rec[pos:pos + ln]
                pos += ln
                ln, pos = uvarint(rec, pos)
                largest = rec[pos:pos + ln]
                pos += ln
                files[num] = (level, smallest, largest)
            elif tag == 9:
                prev_log, pos = uvarint(rec, pos)
            else:
                raise FormatError("unknown manifest tag")
            if pos > len(rec):
                raise FormatError("manifest record truncated")
    return {"manifest": cur, "files": files, "log_number": log_number, "prev_log": prev_log, "last_sequence": last_seq}


def _read_block(f, offset, size, stats):
    f.seek(offset)
    raw = f.read(size + 5)
    if len(raw) != size + 5:
        raise FormatError("block truncated")
    ctype = raw[size]
    (crc,) = struct.unpack_from("<I", raw, size + 1)
    if crc32c(raw[:size + 1]) != crc_unmask(crc):
        stats["crc_failures"] = stats.get("crc_failures", 0) + 1
        raise FormatError("block checksum mismatch")
    body = raw[:size]
    if ctype == 0:
        return body
    if ctype == 1:
        return snappy_decompress(body)
    raise FormatError("unsupported block compression %d" % ctype)


def block_entries(block: bytes):
    """Key/value entries of a LevelDB block (prefix-compressed keys, restart array at the end)."""
    if len(block) < 4:
        raise FormatError("short block")
    (nr,) = struct.unpack_from("<I", block, len(block) - 4)
    limit = len(block) - 4 - 4 * nr
    if limit < 0:
        raise FormatError("bad restart count")
    pos = 0
    key = b""
    while pos < limit:
        shared, pos = uvarint(block, pos)
        non_shared, pos = uvarint(block, pos)
        vlen, pos = uvarint(block, pos)
        if shared > len(key) or pos + non_shared + vlen > limit:
            raise FormatError("bad block entry")
        key = key[:shared] + block[pos:pos + non_shared]
        pos += non_shared
        yield key, block[pos:pos + vlen]
        pos += vlen


def table_entries(path: pathlib.Path, lo: bytes, hi: bytes, stats: dict):
    """Entries (user_key, seq, type, value) of one .ldb table whose user key is in [lo, hi). Data blocks whose key
    range cannot meet [lo, hi) are not read (index separators bound each block)."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        if size < 48:
            raise FormatError("table too small")
        f.seek(size - 48)
        footer = f.read(48)
        if footer[40:] != TABLE_MAGIC:
            raise FormatError("bad table magic")
        _, p = uvarint(footer, 0)
        _, p = uvarint(footer, p)
        idx_off, p = uvarint(footer, p)
        idx_size, p = uvarint(footer, p)
        index = _read_block(f, idx_off, idx_size, stats)
        prev_user = None
        for sep, handle in block_entries(index):
            sep_user = sep[:-8]
            if sep_user < lo:
                prev_user = sep_user
                continue
            if prev_user is not None and prev_user >= hi:
                break
            off, q = uvarint(handle, 0)
            sz, q = uvarint(handle, q)
            stats["blocks_read"] = stats.get("blocks_read", 0) + 1
            try:
                got = list(block_entries(_read_block(f, off, sz, stats)))
            except FormatError:
                stats["blocks_unreadable"] = stats.get("blocks_unreadable", 0) + 1
                prev_user = sep_user
                continue
            for ikey, val in got:
                if len(ikey) < 8:
                    continue
                user = ikey[:-8]
                if lo <= user < hi:
                    trailer = int.from_bytes(ikey[-8:], "little")
                    yield user, trailer >> 8, trailer & 0xFF, val
            prev_user = sep_user


def leveldb_range(db: pathlib.Path, lo: bytes, hi: bytes, stats: dict) -> dict:
    """The live value of every key in [lo, hi): newest sequence wins, deletions remove. Reads the live tables named
    by the manifest and the log files at or after the manifest's log number. Takes no lock, writes nothing."""
    man = read_manifest(db, stats)
    best = {}

    def put(k, seq, typ, val):
        old = best.get(k)
        if old is None or seq > old[0]:
            best[k] = (seq, typ, val)

    for num, (level, smallest, largest) in sorted(man["files"].items()):
        if largest[:-8] < lo or smallest[:-8] >= hi:
            continue
        p = None
        for ext in (".ldb", ".sst"):
            cand = db / ("%06d%s" % (num, ext))
            if cand.is_file():
                p = cand
                break
        if p is None:
            stats["tables_missing"] = stats.get("tables_missing", 0) + 1
            continue
        stats["tables_read"] = stats.get("tables_read", 0) + 1
        try:
            for k, seq, typ, val in table_entries(p, lo, hi, stats):
                put(k, seq, typ, val)
        except FormatError:
            stats["tables_unreadable"] = stats.get("tables_unreadable", 0) + 1
    logs = []
    for p in db.iterdir():
        m = re.fullmatch(r"(\d{1,12})\.log", p.name)
        if m and (int(m.group(1)) >= man["log_number"] or int(m.group(1)) == man["prev_log"]):
            logs.append((int(m.group(1)), p))
    for _, p in sorted(logs):
        stats["logs_read"] = stats.get("logs_read", 0) + 1
        for rec in log_records(p.read_bytes(), stats):
            try:
                for k, seq, typ, val in batch_entries(rec):
                    if lo <= k < hi:
                        put(k, seq, typ, val)
            except FormatError:
                stats["log_batches_unreadable"] = stats.get("log_batches_unreadable", 0) + 1
    return {k: v[2] for k, v in best.items() if v[1] == 1}


# -- OrderedCode (Firestore's LevelDB key encoding) --

def oc_string(s: bytes) -> bytes:
    out = bytearray()
    for c in s:
        if c == 0x00:
            out += b"\x00\xff"
        elif c == 0xFF:
            out += b"\xff\x00"
        else:
            out.append(c)
    return bytes(out) + b"\x00\x01"


def oc_label(n: int) -> bytes:
    if not 0 <= n < 64:
        raise ValueError("label out of range")
    return bytes([0x80 | n])


def oc_read_string(b: bytes, i: int):
    out = bytearray()
    n = len(b)
    while i < n:
        c = b[i]
        if c == 0x00:
            if i + 1 >= n:
                break
            if b[i + 1] == 0x01:
                return bytes(out), i + 2
            if b[i + 1] == 0xFF:
                out.append(0)
                i += 2
                continue
            raise FormatError("bad ordered-code escape")
        if c == 0xFF:
            if i + 1 < n and b[i + 1] == 0x00:
                out.append(0xFF)
                i += 2
                continue
            raise FormatError("bad ordered-code escape")
        out.append(c)
        i += 1
    raise FormatError("unterminated ordered-code string")


def oc_read_signed(b: bytes, i: int):
    """OrderedCode::ReadSignedNumIncreasing."""
    if i >= len(b):
        raise FormatError("truncated number")
    first = b[i]
    neg = not first & 0x80
    def ones(x):
        c = 0
        while c < 8 and x & (0x80 >> c):
            c += 1
        return c
    fb = first ^ 0xFF if neg else first
    length = ones(fb)
    if length == 8:
        if i + 1 >= len(b):
            raise FormatError("truncated number")
        sb = b[i + 1] ^ 0xFF if neg else b[i + 1]
        length = 8 + ones(sb)
    if length == 0 or i + length > len(b):
        raise FormatError("bad number")
    raw = bytearray(b[i:i + length])
    if neg:
        raw = bytearray(x ^ 0xFF for x in raw)
    if length <= 8:
        raw[0] &= (0xFF >> length)
    else:
        raw[0] = 0
        raw[1] &= (0xFF >> (length - 8))
    v = int.from_bytes(raw, "big")
    return (~v if neg else v), i + length


FS_TABLE, FS_PATH_SEGMENT, FS_TERMINATOR = 5, 62, 0


def remote_document_prefix(collection: str) -> bytes:
    return oc_label(FS_TABLE) + oc_string(b"remote_document") + oc_label(FS_PATH_SEGMENT) + oc_string(collection.encode())


def decode_remote_document_key(k: bytes):
    """[TableName "remote_document"] [PathSegment s]... [Terminator] -> list of path segments, or None."""
    try:
        label, i = oc_read_signed(k, 0)
        if label != FS_TABLE:
            return None
        table, i = oc_read_string(k, i)
        if table != b"remote_document":
            return None
        segs = []
        while i < len(k):
            label, i = oc_read_signed(k, i)
            if label == FS_TERMINATOR:
                break
            if label != FS_PATH_SEGMENT:
                return None
            s, i = oc_read_string(k, i)
            segs.append(s.decode("utf-8"))
        return segs
    except (FormatError, UnicodeDecodeError):
        return None


# -- protobuf wire format --

def pb_fields(buf: bytes):
    """[(field_number, wire_type, value)] for one message; raises on anything malformed or left over."""
    out = []
    pos = 0
    n = len(buf)
    while pos < n:
        key, pos = uvarint(buf, pos)
        fn, wt = key >> 3, key & 7
        if fn == 0:
            raise FormatError("field number 0")
        if wt == 0:
            v, pos = uvarint(buf, pos)
        elif wt == 1:
            if pos + 8 > n:
                raise FormatError("fixed64 truncated")
            v = buf[pos:pos + 8]
            pos += 8
        elif wt == 2:
            ln, pos = uvarint(buf, pos)
            if pos + ln > n:
                raise FormatError("length-delimited truncated")
            v = buf[pos:pos + ln]
            pos += ln
        elif wt == 5:
            if pos + 4 > n:
                raise FormatError("fixed32 truncated")
            v = buf[pos:pos + 4]
            pos += 4
        else:
            raise FormatError("unsupported wire type %d" % wt)
        out.append((fn, wt, v))
    return out


def _int64(v: int) -> int:
    return v - (1 << 64) if v >= 1 << 63 else v


def pb_timestamp(buf: bytes):
    secs, nanos = 0, 0
    for fn, wt, v in pb_fields(buf):
        if fn == 1 and wt == 0:
            secs = _int64(v)
        elif fn == 2 and wt == 0:
            nanos = _int64(v)
    return secs + nanos / 1e9


def fs_value(buf: bytes, depth=0):
    """google.firestore.v1.Value -> Python. Timestamps become {"__timestamp__": unix}, bytes/refs/geo are tagged."""
    if depth > 64:
        raise FormatError("value nested too deep")
    fields = pb_fields(buf)
    if not fields:
        return None
    fn, wt, v = fields[-1]
    if fn == 11 and wt == 0:
        return None
    if fn == 1 and wt == 0:
        return bool(v)
    if fn == 2 and wt == 0:
        return _int64(v)
    if fn == 3 and wt == 1:
        return struct.unpack("<d", v)[0]
    if fn == 10 and wt == 2:
        return {"__timestamp__": pb_timestamp(v)}
    if fn == 17 and wt == 2:
        return v.decode("utf-8")
    if fn == 18 and wt == 2:
        return {"__bytes_hex__": v.hex()}
    if fn == 5 and wt == 2:
        return {"__reference__": v.decode("utf-8")}
    if fn == 8 and wt == 2:
        ll = {f: struct.unpack("<d", x)[0] for f, w, x in pb_fields(v) if w == 1}
        return {"__geo__": [ll.get(1, 0.0), ll.get(2, 0.0)]}
    if fn == 9 and wt == 2:
        return [fs_value(x, depth + 1) for f, w, x in pb_fields(v) if f == 1 and w == 2]
    if fn == 6 and wt == 2:
        return fs_map(v, depth + 1)
    raise FormatError("unknown Value field %d" % fn)


def fs_map(buf: bytes, depth=0) -> dict:
    out = {}
    for fn, wt, v in pb_fields(buf):
        if fn == 1 and wt == 2:
            key, val = None, None
            for f, w, x in pb_fields(v):
                if f == 1 and w == 2:
                    key = x.decode("utf-8")
                elif f == 2 and w == 2:
                    val = fs_value(x, depth + 1)
            if key is not None:
                out[key] = val
    return out


def fs_document(buf: bytes) -> dict:
    """google.firestore.v1.Document: 1 name, 2 fields (map entries), 3 create_time, 4 update_time."""
    doc = {"name": "", "fields": {}, "create_time": None, "update_time": None}
    for fn, wt, v in pb_fields(buf):
        if fn == 1 and wt == 2:
            doc["name"] = v.decode("utf-8")
        elif fn == 2 and wt == 2:
            key, val = None, None
            for f, w, x in pb_fields(v):
                if f == 1 and w == 2:
                    key = x.decode("utf-8")
                elif f == 2 and w == 2:
                    val = fs_value(x)
            if key is not None:
                doc["fields"][key] = val
        elif fn == 3 and wt == 2:
            doc["create_time"] = pb_timestamp(v)
        elif fn == 4 and wt == 2:
            doc["update_time"] = pb_timestamp(v)
    return doc


def fs_maybe_document(buf: bytes):
    """firestore.client.MaybeDocument: 1 no_document, 2 document, 3 unknown_document, 4 has_committed_mutations.
    Returns ("document", doc) / ("deleted", None) / ("unknown", None)."""
    kind, doc = "unknown", None
    for fn, wt, v in pb_fields(buf):
        if fn == 2 and wt == 2:
            kind, doc = "document", fs_document(v)
        elif fn == 1 and wt == 2:
            kind = "deleted"
        elif fn == 3 and wt == 2:
            kind = "unknown"
    return kind, doc


def plain(v):
    """Firestore-decoded value -> JSON-friendly (timestamps as ISO)."""
    if isinstance(v, dict):
        if set(v) == {"__timestamp__"}:
            return iso_unix(v["__timestamp__"])
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [plain(x) for x in v]
    return v


# --------------------------------------------------------------------------------------------------------------
# Boosts (Firestore cache)
# --------------------------------------------------------------------------------------------------------------

def _boolish(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    if isinstance(v, int):
        return bool(v)
    return None


def read_owner_ids(arc: pathlib.Path) -> set:
    """User id strings from StorableAuthState.json (values of keys named id/uid/userID). Nothing else is kept."""
    ids = set()
    try:
        root = load_json(arc / "StorableAuthState.json")
    except (OSError, ValueError):
        return ids

    def walk(v, depth=0):
        if depth > 12:
            return
        if isinstance(v, dict):
            for k, x in v.items():
                if k in ("id", "uid", "userID", "userId") and isinstance(x, str) and x:
                    ids.add(x)
                walk(x, depth + 1)
        elif isinstance(v, list):
            for x in v:
                walk(x, depth + 1)
    walk(root)
    return ids


def read_boosts(db: pathlib.Path, stats: dict):
    """Decoded Boost documents from Firestore's remote_document table (collection `boosts`)."""
    lo = remote_document_prefix("boosts")
    raw_docs = leveldb_range(db, lo, lo + b"\xff", stats)
    out = []
    for k, v in sorted(raw_docs.items()):
        segs = decode_remote_document_key(k)
        if not segs or segs[0] != "boosts":
            stats["boost_keys_other"] = stats.get("boost_keys_other", 0) + 1
            continue
        if len(segs) != 2:
            stats["boost_subcollection_docs"] = stats.get("boost_subcollection_docs", 0) + 1
            continue
        try:
            kind, doc = fs_maybe_document(v)
        except (FormatError, UnicodeDecodeError, struct.error):
            stats["boost_docs_undecodable"] = stats.get("boost_docs_undecodable", 0) + 1
            continue
        if kind == "deleted":
            stats["boost_docs_deleted"] = stats.get("boost_docs_deleted", 0) + 1
            continue
        if kind != "document" or not doc["name"].endswith("/boosts/" + segs[1]):
            stats["boost_docs_undecodable"] = stats.get("boost_docs_undecodable", 0) + 1
            continue
        out.append((segs[1], doc))
    return out


def export_boosts(db: pathlib.Path, out_dir: pathlib.Path, owner_ids: set):
    """Writes boosts/<folder>/ per Boost plus boosts/boosts.json. Returns (index, stats)."""
    stats = {}
    docs = read_boosts(db, stats)
    if not docs:
        return None, stats
    base = out_dir / "boosts"
    base.mkdir(exist_ok=True)
    index = []
    used = set()
    for bid, doc in docs:
        f = doc["fields"]
        data_raw = f.get("data")
        data = None
        if isinstance(data_raw, str):
            try:
                data = json.loads(data_raw)
            except ValueError:
                stats["boost_data_not_json"] = stats.get("boost_data_not_json", 0) + 1
        elif isinstance(data_raw, dict):
            data = data_raw
        data = data if isinstance(data, dict) else None
        host = f.get("hostPattern") if isinstance(f.get("hostPattern"), str) else ""
        folder = safe_name(host or "boost", 40) + "-" + safe_name(bid, 24)
        while folder in used:
            folder += "_"
        used.add(folder)
        d = base / folder
        if d.resolve().parent != base.resolve():
            raise RuntimeError("unsafe boost folder name")
        d.mkdir()
        files = []

        def put(name, content):
            (d / name).write_text(content, encoding="utf-8")
            files.append(name)

        css = data.get("css") if data else None
        js = data.get("js") if data else None
        html_part = data.get("html") if data else None
        zaps = data.get("zaps") if data else None
        if isinstance(css, str) and css.strip():
            put("style.css", css)
        if isinstance(js, str) and js.strip():
            put("script.js", js)
        if isinstance(html_part, str) and html_part.strip():
            put("content.html", html_part)
        if isinstance(zaps, list) and zaps:
            put("zaps.json", json.dumps(zaps, ensure_ascii=False, indent=1) + "\n")
        if data is not None:
            settings = {k: v for k, v in data.items() if k not in ("css", "js", "html", "zaps")}
            put("settings.json", json.dumps(settings, ensure_ascii=False, indent=1) + "\n")
        if isinstance(data_raw, str):
            put("arc-data.json", data_raw)
        creator = f.get("creatorID") if isinstance(f.get("creatorID"), str) else None
        by_owner = (creator in owner_ids) if (creator and owner_ids) else None
        meta = {
            "id": bid,
            "name": f.get("title") if isinstance(f.get("title"), str) else "",
            "host_pattern": host,
            "enabled": _boolish(f.get("isActive")),
            "is_active_raw": f.get("isActive"),
            "type": f.get("type"),
            "created": plain(f.get("createdDate")) if f.get("createdDate") is not None else iso_unix(doc["create_time"]),
            "last_modified": plain(f.get("lastModified")) if f.get("lastModified") is not None else "",
            "server_update_time": iso_unix(doc["update_time"]),
            "creator_id": creator,
            "by_owner": by_owner,
            "author": f.get("author"),
            "features_used": plain(f.get("featuresUsed")),
            "other_fields": plain({k: v for k, v in f.items() if k not in (
                "title", "hostPattern", "isActive", "type", "createdDate", "lastModified", "creatorID", "author",
                "featuresUsed", "data")}),
            "firestore_document": doc["name"],
        }
        put("boost.json", json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
        index.append({"id": bid, "name": meta["name"], "domain": host, "enabled": meta["enabled"],
                      "created": meta["created"], "last_modified": meta["last_modified"], "by_owner": by_owner,
                      "has_css": "style.css" in files, "has_js": "script.js" in files,
                      "zaps": len(zaps) if isinstance(zaps, list) else 0, "folder": "boosts/" + folder,
                      "files": sorted(files)})
    write_json(base / "boosts.json", {
        "source": "firestore-Arc/bcny-arc-server/main (Firestore local cache, collection boosts)",
        "note": "Files are inert copies. Nothing here runs by itself. Review script.js before using it anywhere.",
        "boosts": index})
    return index, stats


# --------------------------------------------------------------------------------------------------------------
# Backups: lost and found
# --------------------------------------------------------------------------------------------------------------

def backup_files(arc: pathlib.Path):
    out = []
    for p in arc.iterdir():
        m = BACKUP_RE.match(p.name)
        if not m or not p.is_file():
            continue
        y, mo, d, hh, mi, ss, ms = (int(x) for x in m.groups())
        try:
            dt = datetime.datetime(y, mo, d, hh, mi, ss, ms * 1000).astimezone()  # file names: local time [Assumed]
        except ValueError:
            continue
        out.append((dt, p))
    return sorted(out)


class History:
    """Every distinct (profile, Space, section, folder path, URL) seen across snapshots."""

    def __init__(self):
        self.rows = {}
        self.space_names = {}

    def add_snapshot(self, model, when_iso: str, when_ts: float = 0.0):
        """Order-independent: snapshots may arrive in any order (the caller reads backups largest first)."""
        seen = set()
        for rank, group in ((1, model["spaces"]), (0, model.get("hidden_mirror_spaces", []))):
            for s in group:
                old = self.space_names.get(s["id"])
                if old is None or (rank, when_ts) >= (old[0], old[1]):
                    self.space_names[s["id"]] = (rank, when_ts, s["display_name"])
        sources = [("sidebar", sidebar_rows(model))]
        hidden = {"favorites": [], "spaces": model.get("hidden_mirror_spaces", [])}
        sources.append(("sync mirror (Space not shown)", sidebar_rows(hidden)))
        for source, rows in sources:
            for profile, sid, sname, section, kind, node, path in rows:
                if kind == "tab":
                    url = node.get("url") or ""
                    if not url:
                        continue
                    key = (profile, sid, section, PATH_SEP.join(path), url)
                    title = display_title(node)
                    itype = "tab"
                elif kind in ("folder", "tabGroup"):
                    key = (profile, sid, section, PATH_SEP.join(path + (folder_label(node),)), "")
                    title = folder_label(node)
                    itype = "folder"
                else:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                r = self.rows.get(key)
                if r is None:
                    self.rows[key] = {"title": title, "first": when_iso, "last": when_iso, "first_ts": when_ts,
                                      "last_ts": when_ts, "times": 1, "type": itype, "source": source}
                else:
                    r["times"] += 1
                    if when_ts >= r["last_ts"]:
                        r["title"] = title or r["title"]
                        r["last"], r["last_ts"] = when_iso, when_ts
                    if when_ts < r["first_ts"]:
                        r["first"], r["first_ts"] = when_iso, when_ts
                    if source == "sidebar":
                        r["source"] = source
        return len(seen)


# --------------------------------------------------------------------------------------------------------------
# run()
# --------------------------------------------------------------------------------------------------------------

def _count_nodes(nodes, counts, section):
    for n in nodes:
        t = n.get("type")
        if t == "tab":
            counts[section + "_tabs"] = counts.get(section + "_tabs", 0) + 1
        elif t == "folder":
            counts[section + "_folders"] = counts.get(section + "_folders", 0) + 1
            if n.get("live_folder"):
                counts["live_folders"] = counts.get("live_folders", 0) + 1
        elif t == "split":
            counts["splits"] = counts.get("splits", 0) + 1
        elif t == "tabGroup":
            counts["tab_groups"] = counts.get("tab_groups", 0) + 1
        else:
            counts["other_nodes"] = counts.get("other_nodes", 0) + 1
        _count_nodes(n.get("children") or [], counts, section)


def _where(space_name, section, path):
    if section == "favorite":
        parts = ["Favorites"]
    else:
        parts = [space_name or "Space"]
        if section == "today":
            parts.append("Today")
    return PATH_SEP.join(parts + list(path))


def run(raw: pathlib.Path, scratch: pathlib.Path, out: pathlib.Path) -> dict:
    raw = pathlib.Path(raw).resolve()
    out = pathlib.Path(out).resolve()
    if out == raw or raw in out.parents:
        raise RuntimeError("refusing to write inside the raw copy")
    arc = raw / "Arc"
    counts = {}
    finds = []
    not_exported = []
    notes = []

    fallback = read_last_active_fallback(arc)
    profile_names = read_profile_names(arc)
    owner_ids = read_owner_ids(arc)

    # -- current sidebar --
    side_path = arc / "StorableSidebar.json"
    parser = SidebarParser(load_json(side_path), fallback)
    model = parser.parse()
    cur_when = iso_unix(side_path.stat().st_mtime)

    # -- archive, ATC, ranking --
    def guarded(fn, label):
        try:
            return fn(arc)
        except (OSError, ValueError, RecursionError, TypeError, AttributeError, KeyError) as e:
            not_exported.append("%s could not be read (%s); its outputs are empty and the raw file stays the fallback."
                                % (label, type(e).__name__))
            return None
    archive, archive_stats = guarded(read_archive, "StorableArchiveItems.json") or (None, {"archive_unreadable_file": 1})
    atc = guarded(read_link_routing, "StorableLinkRouting.json")
    ranking = guarded(read_ranking, "StorableCommandBarAdditionalRanking.json")

    # -- ranking ids to resolve --
    wanted = set()
    if ranking:
        for p in ranking["profiles"]:
            wanted |= {q["tab_id"] for q in p["queries"] if q.get("tab_id")}
            wanted |= {t["tab_id"] for t in p["recently_switched_to_tabs"] if t.get("tab_id")}
    resolved = {}
    cur_place = {}
    for profile, sid, sname, section, kind, node, path in sidebar_rows(model):
        cur_place[node["id"]] = (sname, section, PATH_SEP.join(path))
    for origin, table in parser.tables:
        for iid in wanted:
            if iid in resolved or iid not in table:
                continue
            tab = dig(table[iid], "data", "tab")
            if isinstance(tab, dict):
                where = "current sidebar" if origin == model["chosen_copy"] else "current file, " + origin
                resolved[iid] = (text(table[iid].get("title")) or text(tab.get("savedTitle")) or "",
                                 text(tab.get("savedURL")) or "", where)
    if archive:
        for a in archive:
            if a["item_id"] in wanted and a["item_id"] not in resolved:
                resolved[a["item_id"]] = (a["title"] or a["saved_title"], a["url"], "archive")
    space_titles = dict(model["space_titles"])
    del parser
    gc.collect()

    # -- backups --
    hist = History()
    backups = backup_files(arc)
    backups_read = 0
    backups_failed = 0
    from_backups = {}
    backup_titles = {}
    # Largest file first: reading the backups oldest-first (each a little larger than the last) was measured to grow
    # memory far beyond one file, because freed buffers could not be reused for the next, larger file; largest-first
    # stays near the size of one parsed file. Every merge below is keyed on the snapshot time, so order does not matter.
    for dt, p in sorted(backups, key=lambda b: (-b[1].stat().st_size, b[0])):
        try:
            root = load_json(p)
            bp = SidebarParser(root, None)
            bmodel = bp.parse()
        except (OSError, ValueError, RecursionError, TypeError, AttributeError, KeyError):
            backups_failed += 1
            continue
        del root
        when = dt.isoformat(timespec="seconds")
        hist.add_snapshot(bmodel, when, dt.timestamp())
        ts = dt.timestamp()
        for sid, t in bmodel["space_titles"].items():
            if sid not in backup_titles or ts > backup_titles[sid][0]:
                backup_titles[sid] = (ts, t)
        missing = wanted - set(resolved)
        if missing:
            for origin, table in bp.tables:
                for iid in missing:
                    if iid in table and (iid not in from_backups or ts > from_backups[iid][0]):
                        tab = dig(table[iid], "data", "tab")
                        if isinstance(tab, dict):
                            from_backups[iid] = (ts, (text(table[iid].get("title")) or text(tab.get("savedTitle")) or "",
                                                      text(tab.get("savedURL")) or "", "backup " + dt.strftime("%Y-%m-%d")))
        backups_read += 1
        del bp, bmodel
        gc.collect()
    for iid, v in from_backups.items():
        resolved.setdefault(iid, v[1])
    for sid, v in backup_titles.items():
        space_titles.setdefault(sid, v[1])
    hist.add_snapshot(model, cur_when, side_path.stat().st_mtime)

    # -- spaces.json --
    profiles = [{"key": p, "directory": p, "name": profile_names.get(p)} for p in model["profiles"]]
    write_json(out / "spaces.json", {
        "format": "arc-sidebar-export/1",
        "times": "ISO 8601, local time with offset; *_unix fields are Unix seconds",
        "source": {"file": "Arc/StorableSidebar.json", "file_modified": cur_when, "sidebar_version": model["version"],
                   "chosen_copy": model["chosen_copy"], "copies": model["copies"]},
        "profiles": profiles,
        "favorites": model["favorites"],
        "spaces": model["spaces"],
        "air_traffic_control": atc,
        "other": {"orphans": model["orphans"], "hidden_mirror_spaces": model["hidden_mirror_spaces"],
                  "parse_stats": model["stats"]},
    })

    # -- bookmarks.html --
    btext, bstats = bookmarks_html(model, profile_names)
    (out / "bookmarks.html").write_text(btext, encoding="utf-8")

    # -- tabs.csv and current find records --
    tab_rows = []
    cur_urls = set()
    for profile, sid, sname, section, kind, node, path in sidebar_rows(model):
        if kind != "tab":
            continue
        cur_urls.add(node.get("url") or "")
        title = display_title(node)
        tab_rows.append([profile, sname, section, PATH_SEP.join(path), title, node.get("saved_title"), node.get("url"),
                         node.get("created"), node.get("last_active"), "yes" if node.get("title") else "no", node["id"]])
        finds.append({"kind": section, "title": clean(title), "url": node.get("url") or "",
                      "where": _where(sname, section, path), "when": node.get("last_active") or node.get("created") or "",
                      "score": 1000})
    write_csv(out / "tabs.csv", ["profile", "space", "section", "folder_path", "title", "saved_title", "url", "created",
                                 "last_active", "renamed", "item_id"], tab_rows)

    # -- archive --
    archive_urls = set()
    if archive is not None:
        def aspace(a):
            if a["source"] == "space":
                return space_titles.get(a["space_id"]) or ("Unknown Space " + a["space_id"][:8] if a["space_id"] else "Unknown Space")
            return {"littleArc": "Little Arc", "standaloneSidebar": "Standalone sidebar"}.get(a["source"], a["source"] or "Unknown")
        arows = sorted(archive, key=lambda a: (aspace(a).lower(), -(a["archived_unix"] or 0)))
        write_csv(out / "archive.csv", ["space", "space_id", "source", "reason", "archived_at", "title", "saved_title",
                                        "url", "created", "last_active", "item_id"],
                  [[aspace(a), a["space_id"], a["source"], a["reason"], a["archived_at"], a["title"] or a["saved_title"],
                    a["saved_title"], a["url"], a["created"], a["last_active"], a["item_id"]] for a in arows])
        nb = Netscape()
        nb.open("Arc Archive")
        by_space = {}
        for a in arows:
            by_space.setdefault(aspace(a), []).append(a)
        for sname in sorted(by_space, key=str.lower):
            nb.open(sname)
            months = {}
            for a in by_space[sname]:
                months.setdefault(a["archived_at"][:7] or "Undated", []).append(a)
            for m in sorted(months, reverse=True):
                nb.open(m)
                for a in sorted(months[m], key=lambda a: -(a["archived_unix"] or 0)):
                    nb.link(a["url"], a["title"] or a["saved_title"], a["archived_unix"])
                nb.close()
            nb.close()
        nb.close()
        (out / "archive-bookmarks.html").write_text(nb.text(), encoding="utf-8")
        counts["archive_bookmark_links"] = nb.links
        for a in archive:
            archive_urls.add(a["url"])
            finds.append({"kind": "archive", "title": clean(a["title"] or a["saved_title"] or a["url"]), "url": a["url"],
                          "where": clean(aspace(a)), "when": a["archived_at"], "score": 100})
    else:
        if "archive_file_missing" in archive_stats:
            not_exported.append("StorableArchiveItems.json was not found, so archive.csv and archive-bookmarks.html were not written.")

    # -- Air Traffic Control --
    atc_rows = []
    if atc:
        def dest_cols(dest):
            sid = dest["space_id"]
            return [dest["kind"], space_titles.get(sid, "") if sid else "", sid, dest["detail"]]
        for r in atc["rules"]:
            conds = r["conditions"] or [{"id": None, "type": "", "match": "", "text": "", "raw": None}]
            for ci, c in enumerate(conds, 1):
                atc_rows.append([r["number"], r["id"], ci, c["type"], c["match"], c["text"]] + dest_cols(r["destination"])
                                + [json.dumps(c["raw"], ensure_ascii=False)[:500] if c.get("raw") is not None else ""])
        atc_rows.append(["default", "", "", "", "", ""] + dest_cols(atc["default_destination"]) + [""])
    write_csv(out / "air-traffic-control.csv", ["rule", "rule_id", "condition", "condition_type", "match", "text",
                                                "destination", "destination_space", "destination_space_id", "detail",
                                                "raw_condition"], atc_rows)

    # -- Cmd+T ranking --
    rk_rows = []
    if ranking:
        for p in ranking["profiles"]:
            for q in p["queries"]:
                rt, ru, rfrom = resolved.get(q["tab_id"], ("", "", "")) if q.get("tab_id") else ("", "", "")
                place = cur_place.get(q.get("tab_id"), ("", "", ""))
                q["resolved"] = {"title": rt, "url": ru, "from": rfrom} if rfrom else None
                rk_rows.append(["query", p["profile"], q["typed"], q["type"], q["subtype"], q["title"] or rt, q["url"] or ru,
                                q["search_text"], q["tab_id"], rfrom, place[0], place[1], place[2], q["selected_at"], ""])
            for t in p["recently_switched_to_tabs"]:
                rt, ru, rfrom = resolved.get(t["tab_id"], ("", "", ""))
                place = cur_place.get(t["tab_id"], ("", "", ""))
                t["resolved"] = {"title": rt, "url": ru, "from": rfrom} if rfrom else None
                rk_rows.append(["recent_tab_switch", p["profile"], "", "tab", "", rt, ru, "", t["tab_id"], rfrom,
                                place[0], place[1], place[2], t["last"], t["count"]])
            for u in p["type_travel_usage"]:
                rk_rows.append(["type_travel", p["profile"], u["name"], u["key_type"], "", "", "", "", "", "", "", "", "",
                                u["last"], u["frequency"] if u["frequency"] is not None else u["count"]])
        write_json(out / "cmdt-arc-ranking.json", ranking)
        counts["ranking_queries"] = sum(len(p["queries"]) for p in ranking["profiles"])
        counts["ranking_queries_undecoded"] = sum(1 for p in ranking["profiles"] for q in p["queries"] if not q["decoded"])
        counts["ranking_recent_tabs"] = sum(len(p["recently_switched_to_tabs"]) for p in ranking["profiles"])
        counts["ranking_recent_tabs_resolved"] = sum(1 for p in ranking["profiles"] for t in p["recently_switched_to_tabs"] if t.get("resolved"))
        counts["ranking_type_travel"] = sum(len(p["type_travel_usage"]) for p in ranking["profiles"])
    else:
        counts["ranking_queries"] = 0
        not_exported.append("StorableCommandBarAdditionalRanking.json was not found or not an object; no Cmd+T ranking written.")
    write_csv(out / "cmdt-arc-ranking.csv", ["kind", "profile", "typed", "chosen_type", "chosen_subtype", "title", "url",
                                             "search_text", "tab_id", "resolved_from", "space", "section", "folder_path",
                                             "last_used", "count"], rk_rows)

    # -- sidebar-history.csv --
    cur_keys = set()
    for profile, sid, sname, section, kind, node, path in sidebar_rows(model):
        if kind == "tab" and node.get("url"):
            cur_keys.add((profile, sid, section, PATH_SEP.join(path), node["url"]))
        elif kind in ("folder", "tabGroup"):
            cur_keys.add((profile, sid, section, PATH_SEP.join(path + (folder_label(node),)), ""))
    hrows = []
    lost_by_url = {}
    for key, r in hist.rows.items():
        profile, sid, section, fpath, url = key
        sname = hist.space_names.get(sid, (0, 0, ""))[2] if sid else ""
        in_cur = key in cur_keys
        hrows.append([profile, sname, sid, section, fpath, r["type"], r["title"], url, r["first"], r["last"], r["times"],
                      "yes" if in_cur else "no", ("yes" if url in cur_urls else "no") if url else "",
                      ("yes" if url in archive_urls else "no") if url else "", r["source"]])
        if r["type"] == "tab" and not in_cur and url not in cur_urls and url not in archive_urls:
            prev = lost_by_url.get(url)
            if prev is None or r["last_ts"] > prev[0]:
                where = PATH_SEP.join(x for x in ([sname or "Space"] if section != "favorite" else ["Favorites"])
                                      + ([fpath] if fpath else []))
                lost_by_url[url] = (r["last_ts"], {"kind": "lost", "title": clean(r["title"]), "url": url,
                                                   "where": clean(where), "when": r["last"], "score": 10})
    hrows.sort(key=lambda x: (x[1].lower(), x[3], x[4].lower(), x[6].lower()))
    write_csv(out / "sidebar-history.csv", ["profile", "space", "space_id", "section", "folder_path", "item_type",
                                            "title", "url", "first_seen", "last_seen", "snapshots_seen", "in_current",
                                            "url_in_current_sidebar", "url_in_archive", "source"], hrows)
    finds.extend(v[1] for v in lost_by_url.values())

    # -- Boosts --
    fs_db = raw / "firestore-Arc" / "bcny-arc-server" / "main"
    boost_index, bst = (None, {})
    if fs_db.is_dir():
        try:
            boost_index, bst = export_boosts(fs_db, out, owner_ids)
        except (OSError, FormatError, struct.error) as e:
            if (out / "boosts").exists():
                shutil.rmtree(out / "boosts")
            boost_index = None
            bst = {"boost_export_error": type(e).__name__}
    else:
        bst = {"firestore_folder_missing": 1}

    # -- counts --
    c = {}
    for s in model["spaces"]:
        _count_nodes(s["pinned"], c, "pinned")
        _count_nodes(s["today"], c, "today")
    fav = {}
    for f in model["favorites"]:
        _count_nodes(f["nodes"], fav, "favorite")
    hidden_tabs = {}
    for s in model["hidden_mirror_spaces"]:
        _count_nodes(s["pinned"], hidden_tabs, "pinned")
        _count_nodes(s["today"], hidden_tabs, "today")
    counts.update({
        "profiles": len(model["profiles"]),
        "spaces": len(model["spaces"]),
        "favorites": fav.get("favorite_tabs", 0),
        "favorite_folders": fav.get("favorite_folders", 0),
        "pinned_tabs": c.get("pinned_tabs", 0),
        "pinned_folders": c.get("pinned_folders", 0),
        "today_tabs": c.get("today_tabs", 0),
        "today_folders": c.get("today_folders", 0),
        "splits": c.get("splits", 0) + fav.get("splits", 0),
        "tab_groups": c.get("tab_groups", 0) + fav.get("tab_groups", 0),
        "live_folders": c.get("live_folders", 0) + fav.get("live_folders", 0),
        "other_nodes": c.get("other_nodes", 0) + fav.get("other_nodes", 0),
        "orphans": len(model["orphans"]),
        "hidden_mirror_spaces": len(model["hidden_mirror_spaces"]),
        "hidden_mirror_tabs": hidden_tabs.get("pinned_tabs", 0) + hidden_tabs.get("today_tabs", 0),
        "items_borrowed_from_other_copies": model["stats"]["borrowed_items"],
        "missing_item_references": model["stats"]["missing_items"],
        "tabs_csv_rows": len(tab_rows),
        "bookmarks_links": bstats["links"],
        "bookmarks_skipped_no_url": bstats["skipped_no_url"],
        "archive_items": len(archive) if archive else 0,
        "atc_rules": len(atc["rules"]) if atc else 0,
        "lost_and_found_rows": len(hrows),
        "lost_and_found_not_in_current": sum(1 for r in hrows if r[11] == "no"),
        "lost_find_records": len(lost_by_url),
        "backups_found": len(backups),
        "backups_read": backups_read,
        "backups_failed": backups_failed,
        "boosts": len(boost_index) if boost_index else 0,
        "boosts_with_js": sum(1 for b in boost_index if b["has_js"]) if boost_index else 0,
        "boosts_with_css": sum(1 for b in boost_index if b["has_css"]) if boost_index else 0,
        "boosts_by_owner": sum(1 for b in boost_index if b["by_owner"]) if boost_index else 0,
        "boost_docs_undecodable": bst.get("boost_docs_undecodable", 0),
        "leveldb_crc_failures": bst.get("crc_failures", 0),
        "leveldb_blocks_unreadable": bst.get("blocks_unreadable", 0) + bst.get("tables_unreadable", 0),
    })
    finds = [f for f in finds if f["url"] or f["title"]]
    counts["find_records"] = len(finds)
    counts.update({k: v for k, v in archive_stats.items() if v})

    # -- not exported --
    if counts["other_nodes"]:
        not_exported.append("%d sidebar item(s) of kinds other than tab/folder/split/tabGroup (for example Easels or Notes) "
                            "are kept raw in spaces.json under the node's raw_data, but have no URL, so they are not in "
                            "bookmarks.html or tabs.csv. Easel and Note contents live on Arc's servers, not on disk." % counts["other_nodes"])
    unplaced = sum(cp["items"] for cp in model["copies"] if not cp["chosen"])
    not_exported.append("Arc's sync mirrors in StorableSidebar.json hold %d item records in total; only the trees of the "
                        "Spaces they keep but do not show (%d Spaces) are exported (spaces.json other.hidden_mirror_spaces "
                        "and sidebar-history.csv). The rest are stale or duplicate copies and stay in the raw file."
                        % (unplaced, counts["hidden_mirror_spaces"]))
    not_exported.append("Sidebar favicons (SidebarItemsFaviconCache) are not embedded in bookmarks.html; browsers fetch icons again.")
    if boost_index is None:
        not_exported.append("Boosts: nothing written (%s). The raw Firestore cache in firestore-Arc stays the fallback."
                            % (", ".join("%s=%s" % kv for kv in sorted(bst.items())) or "no boost documents found"))
    elif counts["boost_docs_undecodable"]:
        not_exported.append("Boosts: %d boost document(s) could not be decoded and were skipped; the raw cache stays the fallback."
                            % counts["boost_docs_undecodable"])
    if (arc / "boosts").is_dir() and not any((arc / "boosts").iterdir()):
        notes.append("Verified: Arc/boosts (the 2022 unpacked-extension Boost folder) is empty in this copy.")
    if counts["ranking_queries"] and ranking:
        not_exported.append("Arc's Cmd+T ranking weights and its trained model are not in these files; only what was typed and "
                            "chosen, recent tab switches and command usage are exported.")

    # -- notes --
    notes += [
        "Verified (data structure): StorableSidebar.json has a classic sidebar.containers copy plus sync mirrors "
        "(sidebarSyncState, firebaseSyncState.syncData). Exported from %s; mirrors used only to borrow missing items, for "
        "the Favorites fallback and for the Spaces they keep but do not show." % model["chosen_copy"],
        "Verified (on a real copy): the classic container held more Today tabs than the sync mirror, so a "
        "'copy with the most items wins' rule would pick the lagging sync mirror and lose Today tabs.",
        "Verified (data): every timestamp in the sidebar, archive, windows and ranking files is Cocoa seconds (since 2001-01-01 UTC).",
        "Assumed: backup file names (StorableSidebar.<YYYY-MM-DD-HH-MM-SS-mmm>.json) are in local time; first_seen/last_seen use them.",
        "Measured: reading many sidebar backups oldest-first grew the process's memory far beyond one file "
        "(macOS malloc kept each freed buffer, and the next, larger file could not reuse it); reading them largest-first keeps it "
        "near the size of one parsed file. Results are merged by snapshot time, so the order does not change any output.",
        "Assumed: a tab's last_active falls back to StorableWindows.json itemLastActiveDates when the tab has no timeLastActiveAt.",
        "Verified (data): Boosts are documents boosts/<id> in Firestore's remote_document table; fields title, hostPattern, "
        "isActive (a string 'true'/'false'), createdDate, lastModified, creatorID, data (a JSON string). Decoded with the "
        "module's own LevelDB, Snappy and protobuf readers; every block and log record checksum was verified.",
        "Assumed: a Boost is yours when its creatorID equals a user id in StorableAuthState.json.",
        "Needs the app: whether Arc's Cmd+T actually used queriesToSelectedArchetype for ranking (its consumer was not traced).",
        "Assumed: archive-bookmarks.html uses the archive time as ADD_DATE and groups by archive month in local time.",
        "Assumed: 'lost' find records are backup tabs whose URL is in neither the current sidebar nor the archive.",
        "The scratch folder was not needed: this module opens no SQLite database.",
        "Measured: json.loads(bytes) can keep much more memory alive after the result is freed than json.loads(str). "
        "This module decodes to str first.",
    ]
    return {"counts": counts, "find": finds, "not_exported": not_exported, "notes": notes}


def main(argv):
    if len(argv) != 3:
        print("usage: arc_sidebar <raw> <out>", file=sys.stderr)
        return 2
    raw, out = pathlib.Path(argv[1]), pathlib.Path(argv[2])
    out.mkdir(parents=True, exist_ok=True)
    # Next to the output folder, never in the system's temporary folder (see arc_chromium.make_scratch).
    scratch = pathlib.Path(tempfile.mkdtemp(prefix=".arc2cra-scratch-", dir=str(out.resolve().parent)))
    os.chmod(scratch, 0o700)
    try:
        result = run(raw, scratch, out)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    # counts only: never print titles, URLs or other data values
    print(json.dumps({"counts": result["counts"], "find_records": len(result["find"]),
                      "not_exported": len(result["not_exported"]), "notes": len(result["notes"])}, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
