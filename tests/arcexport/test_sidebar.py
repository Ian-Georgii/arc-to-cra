#!/usr/bin/env python3
"""Synthetic tests for arc_sidebar.py. Run: python3 -I -B -m unittest discover -s tests -t .

Every fixture is built here; no real data is read. Covers both list shapes (flat [id, object, ...] and keyed by
id), containerIDs / newContainerIDs, the sync-mirror Favorites fallback, splits, tabGroup, nested folders, live
folders, more than one profile, archive, Air Traffic Control, Cmd+T ranking, the backups lost-and-found, and the
LevelDB / Snappy / protobuf / Firestore reader behind Boosts.
"""

import contextlib
import csv
import hashlib
import html.parser
import io
import json
import os
import pathlib
import shutil
import struct
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arc2cra.arcexport import arc_sidebar as A  # noqa: E402

T0 = 700000000.0  # Cocoa seconds (2023-03-07)
PROFILE2 = {"custom": {"_0": {"directoryBasename": "Profile 2", "machineID": "m-1"}}}


# ------------------------------------------------------------------------------------------------------------------
# Sidebar fixture builders
# ------------------------------------------------------------------------------------------------------------------

def item(iid, parent, data, children=(), title=None, created=T0):
    return {"id": iid, "parentID": parent, "childrenIds": list(children), "title": title, "createdAt": created,
            "isUnread": False, "originatingDevice": "dev", "data": data}


def tab(iid, parent, url, saved_title, custom=None, last=None, created=T0):
    body = {"savedURL": url, "savedTitle": saved_title, "savedMuteStatus": "allowAudio"}
    if last is not None:
        body["timeLastActiveAt"] = last
    return item(iid, parent, {"tab": body}, title=custom, created=created)


def folder(iid, parent, name, children, live=None):
    body = {}
    if live:
        body["automaticLiveFolderData"] = live
    return item(iid, parent, {"list": body}, children, title=name)


def space_container(iid, sid, children):
    return item(iid, None, {"itemContainer": {"containerType": {"spaceItems": {"_0": sid}}}}, children)


def fav_container(iid, profile, children):
    return item(iid, None, {"itemContainer": {"containerType": {"topApps": {"_0": profile}}}}, children)


def space(sid, title, pinned, today, profile=None, mode="both", emoji=None, theme=False):
    s = {"id": sid, "title": title, "profile": profile or {"default": True}, "customInfo": {}}
    if mode in ("both", "old"):
        s["containerIDs"] = ["pinned", pinned, "unpinned", today]
    if mode in ("both", "new"):
        s["newContainerIDs"] = [{"pinned": {}}, pinned, {"unpinned": {"_0": {"shared": {}}}}, today]
    if emoji:
        s["customInfo"]["iconType"] = {"emoji_v2": emoji}
    if theme:
        s["customInfo"]["windowTheme"] = {"primaryColorPalette": {"midTone": {"red": 1, "green": 0.5, "blue": 0, "alpha": 1}}}
    return s


def flat(objs):
    out = []
    for o in objs:
        out += [o["id"], o]
    return out


def keyed(objs):
    return {o["id"]: o for o in objs}


def rich_items():
    """Space S1 (Default, emoji): pinned F1 > F2 > F3 > deep tab, a split of two tabs, a tabGroup, a live folder,
    a renamed tab; Today: two tabs. Space S2 (Profile 2, containerIDs only): one pinned tab, one Today tab.
    Space S3 (Default, newContainerIDs only): one Today tab. Favorites for both profiles."""
    items = [
        space_container("P1", "S1", ["F1", "SPL", "TG", "LIVE", "RN"]),
        folder("F1", "P1", "Work", ["F2", "T1"]),
        folder("F2", "F1", "Inner", ["F3"]),
        folder("F3", "F2", "Deepest", ["TD"]),
        tab("TD", "F3", "https://deep.example/", "Deep page", last=T0 + 50),
        tab("T1", "F1", "https://work.example/", "Work page"),
        item("SPL", "P1", {"splitView": {"layoutOrientation": "horizontal", "itemWidthFactors": ["SA", 0.5, "SB", 0.5],
                                         "focusItemID": "SA", "timeLastActiveAt": T0 + 5}}, ["SA", "SB"]),
        tab("SA", "SPL", "https://left.example/", "Left"),
        tab("SB", "SPL", "https://right.example/", "Right"),
        item("TG", "P1", {"tabGroup": {"color": "blue"}}, ["TGA"], title="Group"),
        tab("TGA", "TG", "https://group.example/", "Grouped"),
        folder("LIVE", "P1", "PRs", ["LT"], live={"dataSource": {"github": {"_0": {"repo": "x/y"}}}}),
        tab("LT", "LIVE", "https://codehub.example/x/y/pull/1", "PR 1"),
        tab("RN", "P1", "https://renamed.example/", "Original title", custom="My name"),
        space_container("U1", "S1", ["Y1", "Y2"]),
        tab("Y1", "U1", "https://today1.example/", "Today 1", last=T0 + 100),
        tab("Y2", "U1", "https://today2.example/", "Today 2"),
        space_container("P2", "S2", ["Q1"]),
        tab("Q1", "P2", "https://p2pin.example/", "P2 pinned"),
        space_container("U2", "S2", ["Q2"]),
        tab("Q2", "U2", "https://p2today.example/", "P2 today"),
        space_container("P3", "S3", []),
        space_container("U3", "S3", ["Z1"]),
        tab("Z1", "U3", "https://s3.example/", "S3 today"),
        fav_container("FAVD", {"default": True}, ["FV1"]),
        tab("FV1", "FAVD", "https://fav.example/", "Fav default"),
        fav_container("FAV2", PROFILE2, ["FV2"]),
        tab("FV2", "FAV2", "https://fav2.example/", "Fav profile 2"),
    ]
    spaces = [space("S1", "Alpha", "P1", "U1", emoji="\U0001F642", theme=True),
              space("S2", "Beta", "P2", "U2", profile=PROFILE2, mode="old"),
              space("S3", "Gamma", "P3", "U3", mode="new")]
    top = [{"default": True}, "FAVD", PROFILE2, "FAV2"]
    return spaces, items, top


def sidebar_doc(spaces, items, top, shape=flat, mirror=None):
    c1 = {"spaces": shape(spaces), "items": shape(items)}
    if top is not None:
        c1["topAppsContainerIDs"] = top
    doc = {"version": 1, "sidebar": {"containers": [{"global": {}}, c1]}}
    if mirror is not None:
        doc["sidebarSyncState"] = mirror
    return doc


def mirror_doc(spaces, items, ordered, top=None):
    wrap = lambda objs: [x for o in objs for x in (o["id"], {"value": o, "lastChangeDate": T0})]
    value = {"orderedSpaceIDs": ordered, "version": 1}
    if top is not None:
        value["topAppsContainerIDs"] = top
    return {"spaceModels": wrap(spaces), "items": wrap(items), "container": {"value": value}}


# ------------------------------------------------------------------------------------------------------------------
# LevelDB / protobuf fixture builders (writers exist only in tests)
# ------------------------------------------------------------------------------------------------------------------

def uv(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb(fn, wt, payload):
    key = uv(fn << 3 | wt)
    if wt == 0:
        return key + uv(payload)
    if wt == 2:
        return key + uv(len(payload)) + payload
    return key + payload


def fs_val(v):
    if v is None:
        return pb(11, 0, 0)
    if isinstance(v, bool):
        return pb(1, 0, int(v))
    if isinstance(v, int):
        return pb(2, 0, v & 0xFFFFFFFFFFFFFFFF)
    if isinstance(v, float):
        return pb(3, 1, struct.pack("<d", v))
    if isinstance(v, str):
        return pb(17, 2, v.encode())
    if isinstance(v, list):
        return pb(9, 2, b"".join(pb(1, 2, fs_val(x)) for x in v))
    if isinstance(v, dict) and "__ts__" in v:
        return pb(10, 2, pb(1, 0, v["__ts__"]))
    if isinstance(v, dict):
        return pb(6, 2, b"".join(pb(1, 2, pb(1, 2, k.encode()) + pb(2, 2, fs_val(x))) for k, x in v.items()))
    raise TypeError(v)


def fs_doc(bid, fields, update_ts=1700000000):
    name = "projects/bcny-arc-server/databases/(default)/documents/boosts/" + bid
    doc = pb(1, 2, name.encode())
    for k, v in fields.items():
        doc += pb(2, 2, pb(1, 2, k.encode()) + pb(2, 2, fs_val(v)))
    doc += pb(4, 2, pb(1, 0, update_ts))
    return pb(2, 2, doc)


def boost_key(bid, collection="boosts"):
    return A.remote_document_prefix(collection) + A.oc_label(62) + A.oc_string(bid.encode()) + A.oc_label(0)


def ikey(user, seq, typ=1):
    return user + struct.pack("<Q", seq << 8 | typ)


def block(entries):
    out = bytearray()
    restarts = []
    for k, v in entries:
        restarts.append(len(out))
        out += uv(0) + uv(len(k)) + uv(len(v)) + k + v
    for r in restarts or [0]:
        out += struct.pack("<I", r)
    out += struct.pack("<I", len(restarts or [0]))
    return bytes(out)


def snappy_literal(data):
    out = bytearray(uv(len(data)))
    pos = 0
    while pos < len(data):
        chunk = data[pos:pos + 60000]
        out += bytes([61 << 2]) + struct.pack("<H", len(chunk) - 1) + chunk
        pos += len(chunk)
    return bytes(out)


def with_trailer(body, ctype):
    t = bytes([ctype])
    return body + t + struct.pack("<I", A.crc_mask(A.crc32c(body + t)))


def table_bytes(entries, per_block=2, snappy_blocks=(1,)):
    """A .ldb table: data blocks (some Snappy-compressed), an empty metaindex, an index, a footer."""
    entries = sorted(entries, key=lambda e: (e[0][:-8], -int.from_bytes(e[0][-8:], "little")))
    out = bytearray()
    index = []
    for bi, i in enumerate(range(0, len(entries), per_block)):
        chunk = entries[i:i + per_block]
        raw = block(chunk)
        if bi in snappy_blocks:
            data = with_trailer(snappy_literal(raw), 1)
        else:
            data = with_trailer(raw, 0)
        index.append((chunk[-1][0], uv(len(out)) + uv(len(data) - 5)))
        out += data
    meta_off = len(out)
    meta = with_trailer(block([]), 0)
    out += meta
    idx_off = len(out)
    idx = with_trailer(block(index), 0)
    out += idx
    handles = uv(meta_off) + uv(len(meta) - 5) + uv(idx_off) + uv(len(idx) - 5)
    out += handles + b"\x00" * (40 - len(handles)) + A.TABLE_MAGIC
    return bytes(out)


def log_bytes(records):
    """LevelDB log format: records split into FULL / FIRST / MIDDLE / LAST fragments within 32 KiB blocks."""
    out = bytearray()
    for rec in records:
        pos = 0
        first = True
        while True:
            left = A.LOG_BLOCK - len(out) % A.LOG_BLOCK
            if left < 7:
                out += b"\x00" * left
                left = A.LOG_BLOCK
            avail = left - 7
            frag = rec[pos:pos + avail]
            pos += len(frag)
            last = pos >= len(rec)
            rtype = 1 if first and last else 2 if first else 4 if last else 3
            crc = A.crc_mask(A.crc32c(frag, A.crc32c(bytes([rtype]))))
            out += struct.pack("<IHB", crc, len(frag), rtype) + frag
            first = False
            if last:
                break
    return bytes(out)


def batch(seq, ops):
    out = bytearray(struct.pack("<QI", seq, len(ops)))
    for op in ops:
        if op[0] == "put":
            out += b"\x01" + uv(len(op[1])) + op[1] + uv(len(op[2])) + op[2]
        else:
            out += b"\x00" + uv(len(op[1])) + op[1]
    return bytes(out)


def version_edit(log_number, new_files=(), deleted=()):
    e = uv(1) + uv(26) + b"leveldb.BytewiseComparator"
    e += uv(2) + uv(log_number) + uv(3) + uv(100) + uv(4) + uv(50)
    for level, num in deleted:
        e += uv(6) + uv(level) + uv(num)
    for level, num, size, smallest, largest in new_files:
        e += uv(7) + uv(level) + uv(num) + uv(size) + uv(len(smallest)) + smallest + uv(len(largest)) + largest
    return e


# ------------------------------------------------------------------------------------------------------------------
# Netscape tree reader for assertions
# ------------------------------------------------------------------------------------------------------------------

class Tree(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = {"name": "", "folders": [], "links": []}
        self.stack = [self.root]
        self.pending = None
        self.mode = None
        self.buf = ""
        self.attrs = {}

    def handle_starttag(self, tag, attrs):
        if tag == "h3":
            self.mode, self.buf, self.attrs = "h3", "", dict(attrs)
        elif tag == "a":
            self.mode, self.buf, self.attrs = "a", "", dict(attrs)
        elif tag == "dl" and self.pending is not None:
            self.stack.append(self.pending)
            self.pending = None

    def handle_endtag(self, tag):
        if tag == "h3":
            f = {"name": self.buf, "folders": [], "links": [], "attrs": self.attrs}
            self.stack[-1]["folders"].append(f)
            self.pending = f
            self.mode = None
        elif tag == "a":
            self.stack[-1]["links"].append({"title": self.buf, **self.attrs})
            self.mode = None
        elif tag == "dl" and len(self.stack) > 1:
            self.stack.pop()

    def handle_data(self, data):
        if self.mode:
            self.buf += data

    def folder(self, *path):
        node = self.root
        for name in path:
            node = next(f for f in node["folders"] if f["name"] == name)
        return node


def parse_bookmarks(path):
    t = Tree()
    t.feed(path.read_text(encoding="utf-8"))
    return t


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def tree_hash(root: pathlib.Path):
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        h.update(str(p.relative_to(root)).encode())
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


# ------------------------------------------------------------------------------------------------------------------
# Tests
# ------------------------------------------------------------------------------------------------------------------

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.raw = self.tmp / "raw"
        self.arc = self.raw / "Arc"
        (self.arc / "User Data").mkdir(parents=True)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir(mode=0o700)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, obj):
        p = self.raw / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p

    def run_module(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            res = A.run(self.raw, self.scratch, self.out)
        self.assertEqual(buf.getvalue(), "", "run() must print nothing")
        return res


class TestShapesAndTree(Base):
    def check_rich(self, res):
        c = res["counts"]
        self.assertEqual(c["spaces"], 3)
        self.assertEqual(c["profiles"], 2)
        self.assertEqual(c["favorites"], 2)
        self.assertEqual(c["pinned_tabs"], 8)        # TD T1 SA SB TGA LT RN Q1
        self.assertEqual(c["pinned_folders"], 4)     # F1 F2 F3 LIVE
        self.assertEqual(c["today_tabs"], 4)         # Y1 Y2 Q2 Z1
        self.assertEqual(c["splits"], 1)
        self.assertEqual(c["tab_groups"], 1)
        self.assertEqual(c["live_folders"], 1)
        self.assertEqual(c["missing_item_references"], 0)

        spaces = json.loads((self.out / "spaces.json").read_text())
        s1 = spaces["spaces"][0]
        self.assertEqual(s1["display_name"], "\U0001F642 Alpha")
        self.assertEqual(s1["icon"]["emoji"], "\U0001F642")
        self.assertEqual(s1["theme"]["mid_tone"], "#ff8000")
        self.assertEqual(s1["today_variant"], "shared")
        self.assertEqual(spaces["spaces"][1]["profile"], "Profile 2")
        live = next(n for n in s1["pinned"] if n["id"] == "LIVE")
        self.assertEqual(live["live_folder"]["source"], "github")
        split = next(n for n in s1["pinned"] if n["id"] == "SPL")
        self.assertEqual(split["orientation"], "horizontal")
        self.assertEqual([w["item_id"] for w in split["width_factors"]], ["SA", "SB"])
        self.assertEqual({f["profile"] for f in spaces["favorites"]}, {"Default", "Profile 2"})

        tabs = read_csv(self.out / "tabs.csv")
        by_id = {r["item_id"]: r for r in tabs}
        self.assertEqual(len(tabs), 14)
        self.assertEqual(by_id["TD"]["folder_path"], "Work \u203a Inner \u203a Deepest")
        self.assertEqual(by_id["SA"]["folder_path"], "Split")
        self.assertEqual(by_id["TGA"]["folder_path"], "Group")
        self.assertEqual(by_id["RN"]["title"], "My name")
        self.assertEqual(by_id["RN"]["saved_title"], "Original title")
        self.assertEqual(by_id["RN"]["renamed"], "yes")
        self.assertEqual(by_id["FV2"]["section"], "favorite")
        self.assertEqual(by_id["FV2"]["profile"], "Profile 2")
        self.assertEqual(by_id["Q1"]["space"], "Beta")
        self.assertEqual(by_id["Z1"]["section"], "today")

        bm = parse_bookmarks(self.out / "bookmarks.html")
        arc = bm.folder("Arc")
        names = [f["name"] for f in arc["folders"]]
        self.assertEqual(names[:2], ["Favorites \u2014 Person A", "Favorites \u2014 Profile 2"])
        self.assertIn("\U0001F642 Alpha (Person A)", names)
        deep = bm.folder("Arc", "\U0001F642 Alpha (Person A)", "Pinned", "Work", "Inner", "Deepest")
        self.assertEqual([l["href"] for l in deep["links"]], ["https://deep.example/"])
        self.assertEqual(deep["links"][0]["add_date"], str(int(T0 + A.COCOA_EPOCH)))
        sp = bm.folder("Arc", "\U0001F642 Alpha (Person A)", "Pinned", "Split")
        self.assertEqual(len(sp["links"]), 2)
        pinned = bm.folder("Arc", "\U0001F642 Alpha (Person A)", "Pinned")
        self.assertIn("My name", [l["title"] for l in pinned["links"]])
        today = bm.folder("Arc", "Beta (Profile 2)", "Today")
        self.assertEqual([l["title"] for l in today["links"]], ["P2 today"])

        kinds = {f["kind"] for f in res["find"]}
        self.assertTrue({"favorite", "pinned", "today"} <= kinds)
        for f in res["find"]:
            self.assertEqual(set(f), {"kind", "title", "url", "where", "when", "score"})
        td = next(f for f in res["find"] if f["url"] == "https://deep.example/")
        self.assertEqual(td["where"], "\U0001F642 Alpha \u203a Work \u203a Inner \u203a Deepest")
        self.assertEqual(td["score"], 1000)

    def test_flat_shape(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top, flat))
        self.write("Arc/User Data/Local State", {"profile": {"info_cache": {"Default": {"name": "Person A"}}}})
        self.check_rich(self.run_module())

    def test_keyed_by_id_shape(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top, keyed))
        self.write("Arc/User Data/Local State", {"profile": {"info_cache": {"Default": {"name": "Person A"}}}})
        self.check_rich(self.run_module())

    def test_container_id_lists_merge(self):
        spaces, items, top = rich_items()
        # S1 lists a second Today container only in containerIDs; both are read.
        items.append(space_container("U1b", "S1", ["Y3"]))
        items.append(tab("Y3", "U1b", "https://extra.example/", "Extra"))
        spaces[0]["containerIDs"] += ["unpinned", "U1b"]
        model = A.parse_sidebar(sidebar_doc(spaces, items, top))
        s1 = model["spaces"][0]
        self.assertEqual(s1["container_ids"]["unpinned"], ["U1", "U1b"])
        self.assertEqual([n["id"] for n in s1["today"]], ["Y1", "Y2", "Y3"])
        self.assertEqual([n["id"] for n in model["spaces"][2]["today"]], ["Z1"])   # newContainerIDs only
        self.assertEqual([n["id"] for n in model["spaces"][1]["pinned"]], ["Q1"])  # containerIDs only

    def test_sync_mirror_favorites_fallback(self):
        spaces, items, _ = rich_items()
        favs = [i for i in items if i["id"] in ("FAVD", "FV1")]
        rest = [i for i in items if i["id"] not in ("FAVD", "FV1", "FAV2", "FV2")]
        mirror = mirror_doc([], favs, [], top=[{"default": True}, "FAVD"])
        model = A.parse_sidebar(sidebar_doc(spaces, rest, None, mirror=mirror))
        self.assertEqual(len(model["favorites"]), 1)
        self.assertEqual(model["favorites"][0]["origin"], "sync-mirror")
        self.assertEqual([n["id"] for n in model["favorites"][0]["nodes"]], ["FV1"])
        self.assertEqual(model["chosen_copy"], "sidebar.containers[1]")

    def test_item_scan_favorites(self):
        spaces, items, _ = rich_items()
        model = A.parse_sidebar(sidebar_doc(spaces, items, None))
        self.assertEqual(sorted(f["profile"] for f in model["favorites"]), ["Default", "Profile 2"])
        self.assertTrue(all(f["origin"] == "item-scan" for f in model["favorites"]))

    def test_classic_preferred_over_fuller_mirror(self):
        spaces, items, top = rich_items()
        stale = [dict(i) for i in items]
        for i in stale:
            if i["id"] == "U1":
                i["childrenIds"] = ["Y1"]            # the mirror lags: one Today tab fewer
        stale += [tab("OLD%d" % n, None, "https://old%d.example/" % n, "old") for n in range(50)]
        gone = space("SX", "Deleted", "PX", "UX")
        stale += [space_container("PX", "SX", ["XT"]), tab("XT", "PX", "https://gone.example/", "Gone"),
                  space_container("UX", "SX", [])]
        mirror = mirror_doc(spaces + [gone], stale, ["S1", "S2", "S3"], top=top)
        model = A.parse_sidebar(sidebar_doc(spaces, items, top, mirror=mirror))
        self.assertEqual(model["chosen_copy"], "sidebar.containers[1]")
        self.assertEqual([n["id"] for n in model["spaces"][0]["today"]], ["Y1", "Y2"])
        self.assertEqual([s["id"] for s in model["hidden_mirror_spaces"]], ["SX"])
        self.assertEqual(model["hidden_mirror_spaces"][0]["pinned"][0]["url"], "https://gone.example/")

    def test_mirror_only_file(self):
        spaces, items, top = rich_items()
        doc = {"version": 1, "sidebarSyncState": mirror_doc(spaces, items, ["S3", "S1"], top=top)}
        model = A.parse_sidebar(doc)
        self.assertEqual(model["chosen_copy"], "sidebarSyncState")
        self.assertEqual([s["id"] for s in model["spaces"]], ["S3", "S1"])
        self.assertEqual([s["id"] for s in model["hidden_mirror_spaces"]], ["S2"])

    def test_borrow_orphan_cycle_missing_depth(self):
        spaces, items, top = rich_items()
        items = [i for i in items if i["id"] != "Y2"]                       # missing child
        items.append(tab("ORPH", "F1", "https://orphan.example/", "Orphan"))  # parentID only
        for i in items:
            if i["id"] == "F3":
                i["childrenIds"] = ["TD", "F1"]                               # cycle back to F1
        chain = []
        parent = "P3"
        for d in range(A.MAX_DEPTH + 3):
            chain.append(folder("D%d" % d, parent, "d%d" % d, ["D%d" % (d + 1)]))
            parent = "D%d" % d
        for i in items:
            if i["id"] == "P3":
                i["childrenIds"] = ["D0"]
        items += chain
        mirror = mirror_doc([], [tab("Y2", "U1", "https://borrowed.example/", "Borrowed")], [])
        model = A.parse_sidebar(sidebar_doc(spaces, items, top, mirror=mirror))
        st = model["stats"]
        self.assertEqual(st["borrowed_items"], 1)
        self.assertEqual([n["url"] for n in model["spaces"][0]["today"]][1], "https://borrowed.example/")
        self.assertGreaterEqual(st["cycles_or_duplicates"], 1)
        self.assertEqual(st["too_deep"], 1)
        self.assertEqual(st["too_deep_descendants"], 2)  # D65 and D66 are skipped with D64, never adopted
        self.assertEqual(st["missing_items"], 0)
        self.assertEqual([o["node"]["id"] for o in model["orphans"]], ["ORPH"])

    def test_unknown_kinds_kept_under_other(self):
        spaces, items, top = rich_items()
        items.append(item("EZ", "U3", {"easel": {"title": "x"}}))
        items.append(item("WEIRD", "U3", {"somethingNew": {"a": 1}}, ["Z9"]))
        items.append(tab("Z9", "WEIRD", "https://under-weird.example/", "Under"))
        for i in items:
            if i["id"] == "U3":
                i["childrenIds"] += ["EZ", "WEIRD"]
        spaces[2]["extraField"] = {"k": 1}
        spaces[2]["containerIDs"] = ["pinned", "P3", "unpinned", "U3", "mystery", "U3x"]
        items.append(space_container("U3x", "S3", []))
        model = A.parse_sidebar(sidebar_doc(spaces, items, top))
        s3 = model["spaces"][2]
        kinds = [(n["type"], n.get("kind")) for n in s3["today"]]
        self.assertIn(("other", "easel"), kinds)
        self.assertIn(("other", "somethingNew"), kinds)
        weird = next(n for n in s3["today"] if n.get("kind") == "somethingNew")
        self.assertEqual(weird["children"][0]["url"], "https://under-weird.example/")
        self.assertEqual(s3["other"]["extra_fields"], {"extraField": {"k": 1}})
        self.assertIn("mystery", s3["other"]["unknown_sections"])


class TestEscapingAndTimes(Base):
    def test_html_escaping(self):
        evil = '<script>alert(1)</script> & "q"'
        spaces = [space("S1", "<b>Space</b>", "P1", "U1")]
        items = [space_container("P1", "S1", ["E1"]), space_container("U1", "S1", []),
                 tab("E1", "P1", 'https://x.example/?a="b"&c=<d>', evil)]
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, []))
        self.run_module()
        text = (self.out / "bookmarks.html").read_text()
        self.assertNotIn("<script>", text)
        self.assertNotIn("<b>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn('HREF="https://x.example/?a=&quot;b&quot;&amp;c=&lt;d&gt;"', text)
        bm = parse_bookmarks(self.out / "bookmarks.html")
        link = bm.folder("Arc", "<b>Space</b>", "Pinned")["links"][0]
        self.assertEqual(link["title"], evil)
        self.assertEqual(link["href"], 'https://x.example/?a="b"&c=<d>')

    def test_control_characters_removed(self):
        self.assertEqual(A.clean("a\x00b\nc\u2028d"), "ab c d")

    def test_times(self):
        self.assertEqual(A.iso_cocoa(0), "")
        self.assertEqual(A.iso_cocoa(None), "")
        self.assertEqual(A.iso_cocoa("x"), "")
        self.assertEqual(A.iso_cocoa(float("nan")), "")
        import datetime
        s = A.iso_cocoa(T0)
        self.assertRegex(s, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertEqual(datetime.datetime.fromisoformat(s).timestamp(), T0 + A.COCOA_EPOCH)
        self.assertEqual(A.unix_from_cocoa(T0), int(T0 + A.COCOA_EPOCH))
        self.assertIsNone(A.unix_from_cocoa(0))


class TestCompanions(Base):
    def base_sidebar(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))

    def test_archive(self):
        self.base_sidebar()
        arch = {"version": 1, "items": [
            "A1", {"sidebarItem": tab("A1", None, "https://a1.example/", "A one"), "reason": "manual",
                   "archivedAt": T0 + 86400 * 40, "source": {"space": {"_0": "S1"}}},
            "A2", {"sidebarItem": tab("A2", None, "https://a2.example/", "A two"), "reason": {"auto": {}},
                   "archivedAt": T0, "source": {"space": {"_0": "S1"}}},
            "A3", {"sidebarItem": tab("A3", None, "https://a3.example/", "A three", custom="Renamed"), "reason": "auto",
                   "archivedAt": T0, "source": {"littleArc": {}}},
            "A4", {"sidebarItem": tab("A4", None, "https://a4.example/", "A four"), "reason": "auto",
                   "archivedAt": T0, "source": {"space": {"_0": "UNKNOWNSPACE1"}}},
        ]}
        self.write("Arc/StorableArchiveItems.json", arch)
        res = self.run_module()
        self.assertEqual(res["counts"]["archive_items"], 4)
        rows = read_csv(self.out / "archive.csv")
        by = {r["item_id"]: r for r in rows}
        self.assertEqual(by["A1"]["space"], "Alpha")
        self.assertEqual(by["A2"]["reason"], "auto")
        self.assertEqual(by["A3"]["space"], "Little Arc")
        self.assertEqual(by["A3"]["title"], "Renamed")
        self.assertTrue(by["A4"]["space"].startswith("Unknown Space"))
        bm = parse_bookmarks(self.out / "archive-bookmarks.html")
        alpha = bm.folder("Arc Archive", "Alpha")
        months = [f["name"] for f in alpha["folders"]]
        self.assertEqual(months, sorted(months, reverse=True))
        self.assertEqual(len(months), 2)
        arch_finds = [f for f in res["find"] if f["kind"] == "archive"]
        self.assertEqual(len(arch_finds), 4)
        self.assertTrue(all(f["score"] < 1000 for f in arch_finds))

    def test_air_traffic_control(self):
        self.base_sidebar()
        self.write("Arc/StorableLinkRouting.json", {"version": 1, "rules": [
            {"id": "R1", "sourceComponents": [{"id": "C1", "componentType": {"urlMatch": {"_0": {"contains": {}}, "_1": "codehub.example"}}}],
             "destination": {"space": {"_0": {"space": {"_0": "S2"}}}}},
            {"id": "R2", "sourceComponents": [{"id": "C2", "componentType": {"urlMatch": {"_0": {"isEqualTo": {}}, "_1": "x.com"}}},
                                               {"id": "C3", "componentType": {"sourceApp": {"_0": "com.tinyspeck.slackmacgap"}}}],
             "destination": {"littleArc": {"_0": {"mostRecent": {}}}}},
        ], "defaultDestination": {"space": {"_0": {"mostRecent": {}}}}})
        res = self.run_module()
        self.assertEqual(res["counts"]["atc_rules"], 2)
        rows = read_csv(self.out / "air-traffic-control.csv")
        self.assertEqual(len(rows), 4)
        self.assertEqual((rows[0]["match"], rows[0]["text"], rows[0]["destination_space"]), ("contains", "codehub.example", "Beta"))
        self.assertEqual(rows[2]["condition_type"], "sourceApp")
        self.assertIn("slackmacgap", rows[2]["raw_condition"])
        self.assertEqual(rows[3]["rule"], "default")
        self.assertEqual(rows[3]["destination"], "most recent Space")
        spaces = json.loads((self.out / "spaces.json").read_text())
        self.assertEqual(len(spaces["air_traffic_control"]["rules"]), 2)

    def test_ranking(self):
        self.base_sidebar()
        self.write("Arc/StorableArchiveItems.json", {"version": 1, "items": [
            "A9", {"sidebarItem": tab("A9", None, "https://archived.example/", "Archived"), "reason": "manual",
                   "archivedAt": T0, "source": {"space": {"_0": "S1"}}}]})
        q = {
            "gh": {"archetype": {"type": "chromiumArchetype", "associatedValues": {"associatedValue0": {
                "type": "chromiumHistory", "associatedValues": {"url": "https://codehub.example/", "query": "gh", "title": "CodeHub"}}}},
                "selectedAt": T0},
            "wor": {"archetype": {"type": "tab", "associatedValues": {"associatedValue0": {
                "tabID": "T1", "url": "https://work.example/", "title": "Work page", "customTitle": "", "isVisible": True}}},
                "selectedAt": T0 + 1},
            "weather": {"archetype": {"type": "searchWhatYouTyped", "associatedValues": {"search": "weather"}}, "selectedAt": T0},
            "zz": {"archetype": {"type": "brandNew", "associatedValues": {"x": 1}}, "selectedAt": T0},
        }
        self.write("Arc/StorableCommandBarAdditionalRanking.json", {"version": 2, "dataByProfile": {"Default": {
            "queriesToSelectedArchetype": q,
            "recentlySwitchedToTabs": ["Y1", {"maxSize": 10, "elements": [T0, T0 + 9]}, "A9", {"maxSize": 10, "elements": [T0]},
                                       "NOPE", {"maxSize": 10, "elements": []}],
            "typeTravelUsage": [{"typeTravel": {"_0": "newNote"}}, {"executed": {"maxSize": 15, "elements": [T0]}, "frequency": 3}],
            "futureKey": [1, 2]}}})
        res = self.run_module()
        self.assertEqual(res["counts"]["ranking_queries"], 4)
        self.assertEqual(res["counts"]["ranking_queries_undecoded"], 1)
        rows = read_csv(self.out / "cmdt-arc-ranking.csv")
        by = {(r["kind"], r["typed"] or r["tab_id"]): r for r in rows}
        self.assertEqual(by[("query", "gh")]["url"], "https://codehub.example/")
        self.assertEqual(by[("query", "gh")]["chosen_subtype"], "chromiumHistory")
        self.assertEqual(by[("query", "weather")]["search_text"], "weather")
        self.assertEqual(by[("query", "wor")]["space"], "\U0001F642 Alpha")
        self.assertEqual(by[("query", "wor")]["folder_path"], "Work")
        self.assertEqual(by[("recent_tab_switch", "Y1")]["url"], "https://today1.example/")
        self.assertEqual(by[("recent_tab_switch", "Y1")]["count"], "2")
        self.assertEqual(by[("recent_tab_switch", "A9")]["resolved_from"], "archive")
        self.assertEqual(by[("recent_tab_switch", "NOPE")]["url"], "")
        self.assertEqual(by[("type_travel", "newNote")]["count"], "3")
        j = json.loads((self.out / "cmdt-arc-ranking.json").read_text())
        zz = next(x for x in j["profiles"][0]["queries"] if x["typed"] == "zz")
        self.assertFalse(zz["decoded"])
        self.assertEqual(zz["raw"]["archetype"]["type"], "brandNew")
        self.assertEqual(j["profiles"][0]["other"], {"futureKey": [1, 2]})

    def test_ranking_flat_profile_list(self):
        self.base_sidebar()
        self.write("Arc/StorableCommandBarAdditionalRanking.json", {"version": 2, "dataByProfile": [
            PROFILE2, {"queriesToSelectedArchetype": {"a": {"archetype": {"type": "topDomain", "associatedValues": {
                "associatedValue0": {"url": "https://a.example/", "siteName": "A"}}}, "selectedAt": T0}}}]})
        self.run_module()
        rows = read_csv(self.out / "cmdt-arc-ranking.csv")
        self.assertEqual((rows[0]["profile"], rows[0]["title"]), ("Profile 2", "A"))


class TestLostAndFound(Base):
    def test_backups(self):
        spaces, items, top = rich_items()
        old = [dict(i) for i in items] + [tab("GONE", "F1", "https://gone.example/", "Gone tab"),
                                         folder("OLDF", "P1", "Old folder", [])]
        for i in old:
            if i["id"] == "F1":
                i["childrenIds"] = ["F2", "T1", "GONE"]
            if i["id"] == "P1":
                i["childrenIds"] = i["childrenIds"] + ["OLDF"]
        self.write("Arc/StorableSidebar.2024-01-02-03-04-05-006.json", sidebar_doc(spaces, old, top))
        self.write("Arc/StorableSidebar.2024-02-02-03-04-05-006.json", sidebar_doc(spaces, old, top))
        self.write("Arc/StorableSidebar.2024-03-02-03-04-05-006.json", {"not": "a sidebar"})
        (self.arc / "StorableSidebar.2024-04-02-03-04-05-006.json").write_text("{broken", encoding="utf-8")
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))
        res = self.run_module()
        c = res["counts"]
        self.assertEqual(c["backups_found"], 4)
        self.assertEqual(c["backups_read"], 3)
        self.assertEqual(c["backups_failed"], 1)
        rows = read_csv(self.out / "sidebar-history.csv")
        gone = [r for r in rows if r["url"] == "https://gone.example/"]
        self.assertEqual(len(gone), 1)
        g = gone[0]
        self.assertEqual(g["in_current"], "no")
        self.assertEqual(g["folder_path"], "Work")
        self.assertTrue(g["first_seen"].startswith("2024-01-02T03:04:05"))
        self.assertTrue(g["last_seen"].startswith("2024-02-02T03:04:05"))
        self.assertEqual(g["snapshots_seen"], "2")
        oldf = [r for r in rows if r["item_type"] == "folder" and r["title"] == "Old folder"]
        self.assertEqual(oldf[0]["in_current"], "no")
        cur = [r for r in rows if r["url"] == "https://deep.example/"][0]
        self.assertEqual((cur["in_current"], cur["snapshots_seen"]), ("yes", "3"))
        lost = [f for f in res["find"] if f["kind"] == "lost"]
        self.assertEqual([f["url"] for f in lost], ["https://gone.example/"])
        self.assertEqual(lost[0]["score"], 10)
        self.assertEqual(c["lost_and_found_rows"], len(rows))

    def test_backup_order_does_not_matter(self):
        # The newer backup is much larger, so it is read first; title, first/last seen and Space name must still
        # come out by time.
        spaces, items, top = rich_items()
        def with_gone(title, space_title, pad):
            sp = [dict(s) for s in spaces]
            sp[0]["title"] = space_title
            its = [dict(i) for i in items] + [tab("GONE", "F1", "https://gone.example/", title)]
            for i in its:
                if i["id"] == "F1":
                    i["childrenIds"] = ["F2", "T1", "GONE"]
            doc = sidebar_doc(sp, its, top)
            if pad:
                doc["sidebarSyncState"] = mirror_doc([], [tab("PAD%d" % n, None, "https://pad.example/", "x" * 200)
                                                          for n in range(pad)], [])
            return doc
        self.write("Arc/StorableSidebar.2024-01-01-00-00-00-000.json", with_gone("Old title", "Old space name", 0))
        self.write("Arc/StorableSidebar.2024-06-01-00-00-00-000.json", with_gone("New title", "Old space name", 300))
        self.write("Arc/StorableSidebar.2024-03-01-00-00-00-000.json", with_gone("Mid title", "Mid space name", 50))
        sp = [dict(s) for s in spaces]
        self.write("Arc/StorableSidebar.json", sidebar_doc(sp, items, top))
        self.run_module()
        g = [r for r in read_csv(self.out / "sidebar-history.csv") if r["url"] == "https://gone.example/"]
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["title"], "New title")
        self.assertTrue(g[0]["first_seen"].startswith("2024-01-01T00:00:00"))
        self.assertTrue(g[0]["last_seen"].startswith("2024-06-01T00:00:00"))
        self.assertEqual(g[0]["snapshots_seen"], "3")
        self.assertEqual(g[0]["space"], "\U0001F642 Alpha")   # the current file is the newest snapshot

    def test_history_merge_is_order_independent(self):
        spaces, items, top = rich_items()
        m_old = A.parse_sidebar(sidebar_doc(spaces, items, top))
        sp2 = [dict(s) for s in spaces]
        sp2[0]["title"] = "Renamed"
        m_new = A.parse_sidebar(sidebar_doc(sp2, items, top))
        a, b = A.History(), A.History()
        a.add_snapshot(m_old, "t1", 1.0)
        a.add_snapshot(m_new, "t2", 2.0)
        b.add_snapshot(m_new, "t2", 2.0)
        b.add_snapshot(m_old, "t1", 1.0)
        self.assertEqual(a.rows, b.rows)
        self.assertEqual(a.space_names, b.space_names)
        self.assertEqual(a.space_names["S1"][2], "\U0001F642 Renamed")


class TestCodecs(unittest.TestCase):
    def test_crc32c(self):
        self.assertEqual(A.crc32c(b"123456789"), 0xE3069283)
        self.assertEqual(A.crc32c(b"6789", A.crc32c(b"12345")), 0xE3069283)
        self.assertEqual(A.crc_unmask(A.crc_mask(0x12345678)), 0x12345678)

    def test_snappy(self):
        # literal "abcd", overlapping 2-byte-offset copy of 12, 1-byte-offset copy, 4-byte-offset copy, long literal
        lit60 = bytes(range(70))
        stream = uv(4 + 12 + 5 + 3 + 70)
        stream += bytes([(4 - 1) << 2]) + b"abcd"
        stream += bytes([((12 - 1) << 2) | 2]) + struct.pack("<H", 4)
        stream += bytes([((5 - 4) << 2) | 1 | (0 << 5)]) + bytes([8])
        stream += bytes([((3 - 1) << 2) | 3]) + struct.pack("<I", 21)
        stream += bytes([60 << 2, 70 - 1]) + lit60
        out = A.snappy_decompress(stream)
        exp = b"abcd" + b"abcd" * 3
        exp += exp[-8:-8 + 5]
        exp += exp[0:3]
        exp += lit60
        self.assertEqual(out, exp)
        with self.assertRaises(A.FormatError):
            A.snappy_decompress(uv(10) + bytes([((4 - 1) << 2) | 2]) + struct.pack("<H", 1))
        with self.assertRaises(A.FormatError):
            A.snappy_decompress(uv(5) + bytes([(4 - 1) << 2]) + b"abcd")

    def test_ordered_code(self):
        s = b"a\x00b\xffc"
        enc = A.oc_string(s)
        self.assertEqual(A.oc_read_string(enc + b"rest", 0), (s, len(enc)))
        for n in (0, 5, 62, 63):
            self.assertEqual(A.oc_read_signed(A.oc_label(n), 0), (n, 1))
        self.assertEqual(A.oc_read_signed(bytes([0xC0 | 0x01, 0x00]), 0), (256, 2))   # 2-byte positive
        self.assertEqual(A.oc_read_signed(bytes([0x7F]), 0), (-1, 1))
        self.assertEqual(A.decode_remote_document_key(boost_key("abc")), ["boosts", "abc"])
        self.assertIsNone(A.decode_remote_document_key(A.oc_label(5) + A.oc_string(b"target") + A.oc_label(0)))

    def test_protobuf(self):
        doc = fs_doc("b1", {"s": "x", "n": -5, "f": 1.5, "b": True, "z": None, "l": [1, "two"], "m": {"k": "v"},
                            "t": {"__ts__": 1700000000}})
        kind, d = A.fs_maybe_document(doc)
        self.assertEqual(kind, "document")
        f = d["fields"]
        self.assertEqual((f["s"], f["n"], f["f"], f["b"], f["z"], f["l"], f["m"]), ("x", -5, 1.5, True, None, [1, "two"], {"k": "v"}))
        self.assertEqual(f["t"], {"__timestamp__": 1700000000})
        self.assertEqual(d["update_time"], 1700000000)
        with self.assertRaises(A.FormatError):
            A.pb_fields(b"\x0a\x05ab")       # length beyond end
        with self.assertRaises(A.FormatError):
            A.pb_fields(b"\x0b")             # group wire type

    def test_log_fragments_and_crc(self):
        big = bytes(range(256)) * 300           # > 32 KiB, forces FIRST/MIDDLE/LAST
        recs = [b"small", big, b"tail"]
        data = log_bytes(recs)
        st = {}
        self.assertEqual(list(A.log_records(data, st)), recs)
        self.assertEqual(st, {})
        bad = bytearray(data)
        bad[10] ^= 0xFF
        st = {}
        got = list(A.log_records(bytes(bad), st))
        self.assertEqual(st.get("crc_failures"), 1)
        self.assertNotIn(b"small", got)
        st = {}
        self.assertEqual(list(A.log_records(data[:-2], st)), recs[:2])
        self.assertEqual(st.get("log_torn_tail"), 1)


class TestBoosts(Base):
    def make_db(self, corrupt_table=False):
        db = self.raw / "firestore-Arc" / "bcny-arc-server" / "main"
        db.mkdir(parents=True)
        k1, k2, k3, k4 = boost_key("B1"), boost_key("B2"), boost_key("B3"), boost_key("B4")
        other = boost_key("U1", "users")
        sub = A.remote_document_prefix("boosts") + A.oc_label(62) + A.oc_string(b"B1") + A.oc_label(62) + \
            A.oc_string(b"versions") + A.oc_label(62) + A.oc_string(b"v1") + A.oc_label(0)
        data1 = json.dumps({"css": "body{color:red}", "js": "console.log(1)", "zaps": ["div.ad"],
                            "font": {"family": "Inter"}, "textTransform": "lowercase", "html": "<p>x</p>"})
        t5 = table_bytes([
            (ikey(k1, 10), fs_doc("B1", {"title": "First", "hostPattern": "example.com", "isActive": "true",
                                          "createdDate": "2024-01-01T00:00:00Z", "creatorID": "USER1", "data": data1})),
            (ikey(k2, 11), fs_doc("B2", {"title": "Second v1", "hostPattern": "two.example", "isActive": "false",
                                          "creatorID": "USER1", "data": "{}"})),
            (ikey(k3, 12), fs_doc("B3", {"title": "Third", "hostPattern": "three.example", "isActive": False,
                                          "creatorID": "OTHER", "data": "not json"})),
            (ikey(sub, 13), fs_doc("v1", {"x": 1})),
            (ikey(other, 14), b"\x00garbage-not-read"),
        ], per_block=2, snappy_blocks=(0, 2))
        if corrupt_table:
            t5 = bytearray(t5)
            t5[12] ^= 0xFF
            t5 = bytes(t5)
        (db / "000005.ldb").write_bytes(t5)
        stale = table_bytes([(ikey(k4, 1), fs_doc("B4", {"title": "Stale", "hostPattern": "stale.example", "data": "{}"}))])
        (db / "000004.ldb").write_bytes(stale)      # on disk, but deleted from the live set by the manifest
        # The log updates B2 (newer sequence), deletes B3, and adds B4 then deletes it in a later batch.
        log = log_bytes([
            batch(20, [("put", k2, fs_doc("B2", {"title": "Second v2", "hostPattern": "two.example", "isActive": "true",
                                                 "creatorID": "USER1", "data": "{\"css\": \"a{}\"}"}))]),
            batch(21, [("del", k3), ("put", k4, fs_doc("B4", {"title": "Temp", "data": "{}"}))]),
            batch(23, [("del", k4)]),
        ])
        (db / "000007.log").write_bytes(log)
        (db / "000003.log").write_bytes(log_bytes([batch(5, [("put", k1, b"old log, ignored")])]))
        smallest, largest = ikey(k1, 10), ikey(other, 14)
        man = log_bytes([
            version_edit(1, new_files=[(0, 4, len(stale), ikey(k4, 1), ikey(k4, 1))]),
            version_edit(7, new_files=[(1, 5, len(t5), smallest, largest)], deleted=[(0, 4)]),
        ])
        (db / "MANIFEST-000009").write_bytes(man)
        (db / "CURRENT").write_text("MANIFEST-000009\n")
        (db / "LOCK").write_bytes(b"")
        return db

    def test_leveldb_newest_wins_and_deletions(self):
        db = self.make_db()
        st = {}
        lo = A.remote_document_prefix("boosts")
        got = A.leveldb_range(db, lo, lo + b"\xff", st)
        ids = sorted(A.decode_remote_document_key(k)[1] for k in got)
        self.assertEqual(ids, ["B1", "B1", "B2"])   # B1, its subcollection doc, B2; B3 and B4 deleted
        names = {tuple(A.decode_remote_document_key(k)): A.fs_maybe_document(v)[1]["fields"].get("title") for k, v in got.items()}
        self.assertEqual(names, {("boosts", "B1"): "First", ("boosts", "B2"): "Second v2",
                                 ("boosts", "B1", "versions", "v1"): None})
        self.assertEqual(st.get("crc_failures", 0), 0)
        self.assertEqual(st["tables_read"], 1)
        self.assertEqual(st["logs_read"], 1)

    def test_export(self):
        self.make_db()
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))
        self.write("Arc/StorableAuthState.json", {"version": 1, "user": {"user": {"id": "USER1", "name": "n"}}})
        before = tree_hash(self.raw)
        res = self.run_module()
        self.assertEqual(tree_hash(self.raw), before)
        self.assertEqual(res["counts"]["boosts"], 2)
        self.assertEqual(res["counts"]["boosts_with_js"], 1)
        self.assertEqual(res["counts"]["boosts_by_owner"], 2)
        idx = json.loads((self.out / "boosts" / "boosts.json").read_text())["boosts"]
        b1 = next(b for b in idx if b["id"] == "B1")
        b2 = next(b for b in idx if b["id"] == "B2")
        self.assertEqual((b1["name"], b1["domain"], b1["enabled"], b1["created"]), ("First", "example.com", True, "2024-01-01T00:00:00Z"))
        self.assertEqual(b1["files"], sorted(["arc-data.json", "boost.json", "content.html", "script.js", "settings.json",
                                              "style.css", "zaps.json"]))
        folder = self.out / b1["folder"]
        self.assertEqual((folder / "style.css").read_text(), "body{color:red}")
        self.assertEqual((folder / "script.js").read_text(), "console.log(1)")
        self.assertEqual(json.loads((folder / "settings.json").read_text()), {"font": {"family": "Inter"}, "textTransform": "lowercase"})
        self.assertEqual((b2["name"], b2["enabled"], b2["has_css"]), ("Second v2", True, True))
        self.assertTrue(all((self.out / b["folder"]).resolve().parent == (self.out / "boosts").resolve() for b in idx))

    def test_corrupt_table_is_not_trusted(self):
        self.make_db(corrupt_table=True)
        st = {}
        lo = A.remote_document_prefix("boosts")
        got = A.leveldb_range(self.raw / "firestore-Arc" / "bcny-arc-server" / "main", lo, lo + b"\xff", st)
        self.assertGreaterEqual(st.get("crc_failures", 0) + st.get("tables_unreadable", 0), 1)
        titles = {A.fs_maybe_document(v)[1]["fields"].get("title") for v in got.values()}
        self.assertNotIn("First", titles)  # the damaged block is skipped, never half-read

    def test_no_firestore_writes_nothing(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))
        res = self.run_module()
        self.assertEqual(res["counts"]["boosts"], 0)
        self.assertFalse((self.out / "boosts").exists())
        self.assertTrue(any(s.startswith("Boosts: nothing written") for s in res["not_exported"]))


class TestContract(Base):
    def test_contract_and_raw_unchanged(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))
        before = tree_hash(self.raw)
        res = self.run_module()
        self.assertEqual(tree_hash(self.raw), before)
        self.assertEqual(set(res), {"counts", "find", "not_exported", "notes"})
        for k in ("spaces", "favorites", "pinned_tabs", "pinned_folders", "today_tabs", "archive_items", "atc_rules",
                  "ranking_queries", "lost_and_found_rows", "backups_read", "boosts"):
            self.assertIsInstance(res["counts"][k], int, k)
        self.assertTrue(all(isinstance(x, str) for x in res["not_exported"] + res["notes"]))
        for f in res["find"]:
            self.assertIsInstance(f["score"], (int, float))
            self.assertIsInstance(f["when"], str)
        for name in ("spaces.json", "bookmarks.html", "tabs.csv", "air-traffic-control.csv", "cmdt-arc-ranking.csv",
                     "sidebar-history.csv"):
            self.assertTrue((self.out / name).is_file(), name)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_broken_companions_do_not_stop_the_run(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))
        for name in ("StorableArchiveItems.json", "StorableLinkRouting.json", "StorableCommandBarAdditionalRanking.json"):
            (self.arc / name).write_text("{not json", encoding="utf-8")
        res = self.run_module()
        self.assertEqual(res["counts"]["spaces"], 3)
        self.assertEqual(res["counts"]["archive_items"], 0)
        self.assertEqual(sum("could not be read" in s for s in res["not_exported"]), 3)

    def test_refuses_out_inside_raw(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))
        inside = self.raw / "out"
        inside.mkdir()
        with self.assertRaises(RuntimeError):
            A.run(self.raw, self.scratch, inside)

    def test_standalone_cli(self):
        spaces, items, top = rich_items()
        self.write("Arc/StorableSidebar.json", sidebar_doc(spaces, items, top))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = A.main(["arc_sidebar.py", str(self.raw), str(self.out)])
        self.assertEqual(rc, 0)
        printed = json.loads(buf.getvalue())
        self.assertIn("counts", printed)
        self.assertNotIn("example", buf.getvalue())   # counts only, never URLs or titles


if __name__ == "__main__":
    unittest.main(verbosity=1)
