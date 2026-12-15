"""The archive step: Cra's small rules (ported), the writer byte for byte, the decoder rules, the build,
and the step end to end. Synthetic data only: hosts under .test or .example, titles "Page n".

Covers the ports of Cra's small rules (ImportedAddress.keeps, URL.host, FaviconKey, FaviconCache.fileName,
dates), the writer byte for byte, the decoder rules, the build (selection, the cut, de-dup, spaces, icons from
Arc's cache and from the Favicons database, ordering, existing entries untouched, refusals, calibration),
idempotence and determinism, and that only counts are printed.
"""

import collections
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import unittest
import uuid

from tests import helpers as h
from arc2cra import _archive_rest as R
from arc2cra import safety as S
from arc2cra.context import CraData

IMPORTED_AT = "2030-01-02T10:00:00Z"   # when "Cra's own import" ran in the fixtures
BUILT_AT = "2030-01-02T18:00:00Z"


MARK = "zqxj"   # in every synthetic URL and title: must never reach stdout or stderr


def png(w, h, tag=b""):
    """A PNG signature and IHDR (all the tool reads), plus a tag so files differ."""
    ihdr = w.to_bytes(4, "big") + h.to_bytes(4, "big") + b"\x08\x06\x00\x00\x00"
    return R.PNG_SIG + (13).to_bytes(4, "big") + b"IHDR" + ihdr + b"\x00\x00\x00\x00" + tag


def ref(day, sec=0.0):
    """Seconds since 2001 for a day in Oct 2026, plus a fraction."""
    return 813_000_000.0 + day * 86400 + sec


SPACES = [("ARC-SPACE-A", "Alpha"), ("ARC-SPACE-B", "Beta"), ("ARC-SPACE-C", "Gamma"), ("ARC-SPACE-D", "beta")]
CRA_SPACES = [("A0000000-0000-4000-8000-00000000000A", "Alpha"), ("B0000000-0000-4000-8000-00000000000B", "Beta"),
              ("C0000000-0000-4000-8000-00000000000C", "Gamma"), ("D0000000-0000-4000-8000-00000000000D", "Beta 2")]


def arc_entry(i, t, url, space="ARC-SPACE-A", title=None, page=None, reason="manual", standalone=False, tab=True):
    tabd = {"savedTitle": page if page is not None else "Page %d %s" % (i, MARK)}
    if url is not None:
        tabd["savedURL"] = url
    src = {"standaloneSidebar": {}} if standalone else {"space": {"_0": space}}
    return "ARC-ITEM-%d" % i, {
        "archivedAt": t, "reason": reason, "source": src,
        "sidebarItem": {"id": "ARC-ITEM-%d" % i, "title": title, "childrenIds": [], "createdAt": t - 100,
                        "isUnread": False, "parentID": None, "originatingDevice": "x",
                        "data": {"tab": tabd} if tab else {"list": {}}}}


class Fixture:
    """An Arc export folder and a Cra folder (in "Application Support"), cut = 3.

    Arc's newest three entries are "the first import" (Cra's archive holds them, built with the same
    rules, plus one entry Cra archived itself). The older ones exercise every rule."""

    CUT = 3

    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.arc = self.root / "export" / "Arc"
        self.cra = self.root / "home" / "Library" / "Application Support" / "Cra"
        self.arc.mkdir(parents=True)
        self.cra.mkdir(parents=True)
        (self.arc / "ArchiveItemsFaviconCache").mkdir()
        (self.cra / "Favicons").mkdir()
        u = "https://%s.test/%s/%d"
        E = []
        # newest three: the first import
        E.append(arc_entry(0, ref(9, 0.5), u % ("one", MARK, 0), "ARC-SPACE-A"))
        E.append(arc_entry(1, ref(8, 0.25), u % ("two", MARK, 1), "ARC-SPACE-D", title="Custom %s" % MARK))
        E.append(arc_entry(2, ref(7), u % ("db", MARK, 2), "ARC-SPACE-B"))
        # left out by Cra's parser: not counted as kept, so they don't move the cut
        E.append(arc_entry(90, ref(6, 0.9), "about:blank"))
        E.append(arc_entry(91, ref(6, 0.8), "blob:https://x.test/" + MARK))
        E.append(arc_entry(92, ref(6, 0.7), None))
        E.append(arc_entry(93, ref(6, 0.6), "chrome://newtab/"))
        E.append(arc_entry(94, ref(6, 0.5), u % ("list", MARK, 94), tab=False))
        # older than the cut
        E.append(arc_entry(3, ref(5, 0.999), u % ("one", MARK, 3), "ARC-SPACE-A"))                  # icon, host icon new
        E.append(arc_entry(4, ref(5, 0.2), u % ("seen", MARK, 4), "ARC-SPACE-B"))                   # URL already in Cra
        E.append(arc_entry(5, ref(4), u % ("one", MARK, 3), "ARC-SPACE-D", reason="auto"))           # same URL as 3: both come
        E.append(arc_entry(6, ref(3), "HTTP://Port.TEST:8080/" + MARK, "ARC-SPACE-C"))              # host keeps its case
        E.append(arc_entry(7, ref(2), "file:///tmp/" + MARK, standalone=True))                       # no host, no space
        E.append(arc_entry(8, ref(1), u % ("db", MARK, 8), "ARC-SPACE-B", page=""))                   # icon from the DB
        E.append(arc_entry(9, ref(0, 0.4), u % ("have", MARK, 9), "ARC-SPACE-GONE"))                  # Cra has the host icon
        E.append(arc_entry(10, ref(0, 0.1), "arc://extensions/" + MARK, "ARC-SPACE-A"))
        self.arc_items = [x for pair in E for x in pair]
        (self.arc / "StorableArchiveItems.json").write_text(json.dumps({"version": 1, "items": self.arc_items}))
        sp = [x for sid, title in SPACES for x in (sid, {"title": title, "containerIDs": []})]
        sidebar = {"sidebar": {"containers": [{"global": {}},
                                              {"spaces": sp, "items": [], "topAppsContainerIDs": []}]}}
        (self.arc / "StorableSidebar.json").write_text(json.dumps(sidebar))
        for i in (0, 1, 3, 9, 10):
            (self.arc / "ArchiveItemsFaviconCache" / hashlib.md5(("ARC-ITEM-%d" % i).encode()).hexdigest()).write_bytes(
                png(32, 32, b"arc%d" % i))
        # Arc's Favicons database: an icon for db.test, under www. (names(of:) adds it)
        ud = self.arc / "User Data" / "Default"
        ud.mkdir(parents=True)
        (self.arc / "User Data" / "Local State").write_text(json.dumps({"profile": {"info_cache": {"Default": {"name": "P"}}}}))
        con = sqlite3.connect(str(ud / "Favicons"))
        con.executescript("""
            CREATE TABLE icon_mapping(id INTEGER PRIMARY KEY, page_url LONGVARCHAR NOT NULL, icon_id INTEGER);
            CREATE TABLE favicon_bitmaps(id INTEGER PRIMARY KEY, icon_id INTEGER NOT NULL, last_updated INTEGER DEFAULT 0,
                                         image_data BLOB, width INTEGER DEFAULT 0, height INTEGER DEFAULT 0);
        """)
        con.execute("INSERT INTO icon_mapping(page_url, icon_id) VALUES (?, 1)", ("https://www.db.test/%s" % MARK,))
        con.execute("INSERT INTO favicon_bitmaps(icon_id, image_data, width, height) VALUES (1, ?, 16, 16)", (png(16, 16, b"db16"),))
        con.execute("INSERT INTO favicon_bitmaps(icon_id, image_data, width, height) VALUES (1, ?, 32, 32)", (png(32, 32, b"db32"),))
        con.commit()
        con.close()
        # Cra: its sidebar, a host icon it already has, and its archive (the first import + one of its own)
        cra_sidebar = {"version": 1, "items": [], "profiles": [], "spaceOrder": [s for s, _ in CRA_SPACES],
                       "spaces": [{"id": s, "title": t} for s, t in CRA_SPACES]}
        (self.cra / "sidebar.json").write_text(json.dumps(cra_sidebar))
        (self.cra / "Favicons" / "have.test.png").write_bytes(png(16, 16, b"cra"))
        self.cra_entries = self.first_import()
        own = {"archivedAt": R.iso_from_ref(ref(10)), "reason": "manual", "wasPinned": False,
               "sourceSpaceID": CRA_SPACES[0][0],
               "item": {"id": "E0000000-0000-4000-8000-0000000000EE", "children": [], "isUnread": False,
                        "createdAt": R.iso_from_ref(ref(10)),
                        "data": {"tab": {"_0": {"url": u % ("seen", MARK, 4), "savedURL": u % ("seen", MARK, 4),
                                                "savedTitle": "Own " + MARK, "muted": False, "faviconKey": "seen.test",
                                                "timeLastActiveAt": R.iso_from_ref(ref(10))}}}}}
        self.cra_entries.insert(0, own)
        self.cra_bytes = R.cra_dumps(self.cra_entries)
        (self.cra / "archive.json").write_bytes(self.cra_bytes)
        (self.cra / "archive.json.bak").write_bytes(self.cra_bytes)

    def first_import(self):
        """What Cra's import of the newest CUT entries wrote, made with the module's own rules."""
        spaces = R.arc_spaces(json.loads((self.arc / "StorableSidebar.json").read_text()))
        kept = R.arc_entries(json.loads((self.arc / "StorableArchiveItems.json").read_text()), spaces,
                             str(self.arc / "ArchiveItemsFaviconCache"), collections.Counter())
        newest = kept[:self.CUT]
        R.attach_db_icons(newest, str(self.arc / "User Data"), collections.Counter(), "")
        ordered = R.cra_ordered_spaces(json.loads((self.cra / "sidebar.json").read_text()))
        out = []
        for x in newest:
            e = R.new_entry(x, IMPORTED_AT, R.space_id_for(x["space_title"], ordered)[0])
            e["item"]["id"] = str(uuid.uuid4()).upper()
            site = R.favicon_site_key(x["url"])
            if R.has_icon(x) and site:
                e["item"]["data"]["tab"]["_0"]["faviconKey"] = R.favicon_tab_key(site, e["item"]["id"])
            out.append(e)
        return out


class Ports(unittest.TestCase):
    def test_keeps(self):
        for u in ("", "  ", "about:blank", "ABOUT:BLANK#x", "about:blank?y", "about:newtab", "about:home",
                  "blob:https://a.test/x", "place:x", "cra://settings", " CRA:x", "chrome://newtab/",
                  "opera://startpage", "x://startpageshared/", "chrome://vivaldi-webui/startpage"):
            self.assertFalse(R.keeps(u), u)
        for u in ("https://a.test/", "http://a.test", "file:///tmp/x", "arc://extensions", "chrome://settings",
                  "https://newtab/", "mailto:nobody", "javascript:void(0)", "about:version"):
            self.assertTrue(R.keeps(u), u)

    def test_url_host(self):
        cases = {"https://a.test/x": "a.test", "https://user:pw" "@A.Test:8443/p?q#f": "A.Test",
                 "file:///tmp/x": None, "about:blank": None, "mailto:nobody": None,
                 "https://[::1]:8080/": "::1", "arc://extensions/x": "extensions", "https://h.test:abc/": None,
                 "https://h.test?x": "h.test", "https://h.test#f": "h.test", "https://xn--bcher-kva.test/": "xn--bcher-kva.test",
                 "https://a%2Eb.test/": "a.b.test", "nonsense": None}
        for u, want in cases.items():
            self.assertEqual(R.url_host(u), want, u)
        self.assertEqual(R.favicon_site_key("HTTP://Port.TEST:8080/"), "port.test")
        self.assertIsNone(R.favicon_site_key("file:///x"))

    def test_favicon_names(self):
        self.assertEqual(R.favicon_tab_key("a.test", "ABCDEF01-0000-4000-8000-000000000000"),
                         "a.test#tab-abcdef01-0000-4000-8000-000000000000")
        self.assertEqual(R.favicon_file_name("a.test#tab-ab-cd"), "a.test_tab-ab-cd.png")
        self.assertEqual(R.favicon_file_name("[::1]:8080/x y"), "___1__8080_x_y.png")

    def test_dates(self):
        self.assertEqual(R.iso_from_ref(812000000.75), "2026-09-25T03:33:20Z")   # whole seconds, dropped fraction
        self.assertEqual(R.iso_from_ref(0.999), "2001-01-01T00:00:00Z")
        self.assertEqual(R.ref_from_iso("2001-01-01T00:00:01Z"), 1.0)
        self.assertIsNone(R.ref_from_iso("2001-01-01 00:00:01Z"))                 # Cra's decoder refuses a space
        self.assertIsNone(R.ref_from_iso("2001-02-30T00:00:00Z"))
        self.assertIsNone(R.ref_from_iso("2001-01-01T00:00:01.5Z"))               # not what Cra writes
        self.assertEqual(R.ref_from_iso("2001-01-01T01:00:01.5+01:00", lenient=True), 1.5)

    def test_writer_layout(self):
        got = R.cra_dumps([{"b": [], "a": "x/y\"\\\n\u0001é", "c": {"d": True, "e": 3, "f": {}}}]).decode()
        want = ('[\n  {\n    "a" : "x\\/y\\"\\\\\\n\\u0001é",\n    "b" : [\n\n    ],\n    "c" : {\n'
                '      "d" : true,\n      "e" : 3,\n      "f" : {\n\n      }\n    }\n  }\n]')
        self.assertEqual(got, want)
        with self.assertRaises(TypeError):
            R.cra_dumps([1.5])

    def test_derive_id(self):
        a = R.derive_id("X", 1.25, "https://a.test/")
        self.assertRegex(a, R.UUID_V4_UPPER_RX)
        self.assertEqual(a, R.derive_id("X", 1.25, "https://a.test/"))
        self.assertNotEqual(a, R.derive_id("X", 1.5, "https://a.test/"))

    def test_fold(self):
        self.assertEqual(R.fold("Beta"), R.fold("bETA"))
        self.assertEqual(R.fold("Caf\u00e9"), R.fold("CAFE\u0301"))


def good_entry(i=1, t="2026-12-01T10:00:00Z"):
    return {"archivedAt": t, "reason": "manual", "wasPinned": False,
            "item": {"id": "%08X-0000-4000-8000-000000000000" % i, "children": [], "isUnread": False,
                     "createdAt": t, "data": {"tab": {"_0": {"url": "https://a.test/", "savedURL": "https://a.test/",
                                                            "savedTitle": "", "muted": False}}}}}


class Validator(unittest.TestCase):
    def errors(self, data, **kw):
        return R.validate_archive(data, **kw)[0]

    def test_good(self):
        self.assertFalse(self.errors([good_entry(2, "2026-12-02T00:00:00Z"), good_entry(1)]))

    def test_each_rule(self):
        def bad(mutate, key, **kw):
            e = good_entry()
            mutate(e)
            errs = self.errors([e], **kw)
            self.assertIn(key, errs, (key, dict(errs)))
        bad(lambda e: e.update(reason="closed"), "entry.enum:reason")
        bad(lambda e: e.update(archivedAt="2026-12-01 10:00:00Z"), "entry.date:archivedAt")
        bad(lambda e: e.pop("wasPinned"), "entry.missing:wasPinned")
        bad(lambda e: e.update(wasPinned="false"), "entry.type:wasPinned")
        bad(lambda e: e.update(sourceSpaceID="not-a-uuid"), "entry.type:sourceSpaceID")
        bad(lambda e: e.update(sourceIndex=True), "entry.type:sourceIndex")
        bad(lambda e: e["item"].pop("isUnread"), "item.missing:isUnread")
        bad(lambda e: e["item"].update(children=["x"]), "item.type:children[]")
        bad(lambda e: e["item"].update(createdAt="yesterday"), "item.date:createdAt")
        bad(lambda e: e["item"].update(folderIcon="red"), "item.enum:folderIcon")
        bad(lambda e: e["item"]["data"].update(folder={}), "data.not_exactly_one_case")
        bad(lambda e: e["item"]["data"]["tab"].pop("_0"), "data.tab.missing:_0")
        bad(lambda e: e["item"]["data"]["tab"]["_0"].update(faviconKey=3), "tab.type:faviconKey")
        bad(lambda e: e["item"]["data"]["tab"]["_0"].update(timeLastActiveAt="2026"), "tab.date:timeLastActiveAt")
        self.assertIn("top_level_not_array", self.errors({"a": 1}))
        self.assertIn("item.duplicate_id", self.errors([good_entry(1), good_entry(1)]))
        self.assertIn("order:not_newest_first", self.errors([good_entry(1), good_entry(2, "2026-12-02T00:00:00Z")]))
        self.assertIn("over_cap_1", self.errors([good_entry(2, "2026-12-02T00:00:00Z"), good_entry(1)], cap=1))

    def test_optional_null_and_unknown(self):
        e = good_entry()
        e["sourceSpaceID"] = None
        e["futureKey"] = 1
        errs, warns, _ = R.validate_archive([e])
        self.assertFalse(errs)
        self.assertIn("entry.unknown_key:futureKey", warns)



class Build(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arc2cra-archive-test-")
        self.fx = Fixture(self.tmp)
        self.out = pathlib.Path(self.tmp) / "work" / "out"

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def build(self, out=None, cra=None, created_at=BUILT_AT, **kw):
        cra = pathlib.Path(cra or self.fx.cra)
        rep = R.build(str(self.fx.arc), str(cra / "archive.json"), str(cra / "sidebar.json"), str(cra / "Favicons"),
                      str(out or self.out), created_at=created_at, cut=kw.pop("cut", 3), **kw)
        self.assertNotIn(MARK, json.dumps(rep))
        return rep

    def refused(self, cls, words, **kw):
        with self.assertRaises(cls) as cm:
            self.build(**kw)
        self.assertIn(words, str(cm.exception))
        self.assertNotIn(MARK, str(cm.exception))

    def test_end_to_end(self):
        rep = self.build()
        c = rep["counts"]
        self.assertEqual((c["arc_kept"], c["arc_older_than_cut"], c["older_already_in_cra"], c["to_add"]), (11, 8, 1, 7))
        self.assertEqual(c["to_add_distinct_urls"], 6)
        self.assertEqual(c["arc_url_left_out"], 4)
        self.assertEqual(c["arc_not_tab"], 1)
        self.assertEqual((c["added_web_address"], c["added_other_address"]), (5, 2))
        cal = rep["calibration_newest"]
        self.assertEqual(cal["matched"], 3)
        self.assertFalse([k for k in cal if k.startswith("mismatch:")])
        self.assertEqual(cal["cra_entries_not_from_newest"], 1)

        raw = (self.out / "archive.json").read_bytes()
        data = json.loads(raw)
        self.assertEqual(raw, R.cra_dumps(data))
        self.assertEqual(len(data), 4 + 7)
        # existing entries: same objects, same bytes, same order
        old_ids = [e["item"]["id"] for e in self.fx.cra_entries]
        self.assertEqual([e for e in data if e["item"]["id"] in old_ids], self.fx.cra_entries)
        for e in self.fx.cra_entries:
            self.assertIn(R._enc(e, 1).encode(), raw)
        self.assertEqual(rep["existing_entries"]["sha256_before"], rep["existing_entries"]["sha256_after"])
        # newest first, unique ids
        times = [R.ref_from_iso(e["archivedAt"]) for e in data]
        self.assertEqual(times, sorted(times, reverse=True))
        self.assertEqual(len({e["item"]["id"] for e in data}), len(data))

        new = {e["item"]["data"]["tab"]["_0"]["url"] + "|" + e["archivedAt"]: e for e in data if e["item"]["id"] not in old_ids}
        u = "https://%s.test/%s/%d"
        by = lambda url, t: new[url + "|" + R.iso_from_ref(t)]
        e3 = by(u % ("one", MARK, 3), ref(5, 0.999))
        self.assertEqual(set(e3), {"archivedAt", "item", "reason", "wasPinned", "sourceSpaceID"})
        self.assertEqual(set(e3["item"]), {"id", "children", "isUnread", "createdAt", "data"})
        self.assertEqual(set(e3["item"]["data"]["tab"]["_0"]), {"url", "savedURL", "savedTitle", "muted", "faviconKey"})
        self.assertEqual(e3["archivedAt"], R.iso_from_ref(ref(5)))      # .999 dropped
        self.assertEqual(e3["item"]["createdAt"], BUILT_AT)
        self.assertEqual(e3["sourceSpaceID"], CRA_SPACES[0][0])
        self.assertEqual(e3["item"]["data"]["tab"]["_0"]["faviconKey"], "one.test#tab-" + e3["item"]["id"].lower())
        self.assertRegex(e3["item"]["id"], R.UUID_V4_UPPER_RX)
        e5 = by(u % ("one", MARK, 3), ref(4))                               # same URL within the batch: kept
        self.assertEqual(e5["reason"], "auto")
        self.assertEqual(e5["sourceSpaceID"], CRA_SPACES[1][0])             # Arc's D ("beta") -> Cra's first "Beta"
        e6 = by("HTTP://Port.TEST:8080/" + MARK, ref(3))
        self.assertEqual(e6["item"]["data"]["tab"]["_0"]["faviconKey"], "Port.TEST")   # URL.host, case kept
        self.assertEqual(e6["sourceSpaceID"], CRA_SPACES[2][0])
        e7 = by("file:///tmp/" + MARK, ref(2))
        self.assertNotIn("faviconKey", e7["item"]["data"]["tab"]["_0"])
        self.assertNotIn("sourceSpaceID", e7)
        e8 = by(u % ("db", MARK, 8), ref(1))
        self.assertEqual(e8["item"]["data"]["tab"]["_0"]["savedTitle"], "")
        self.assertEqual(e8["item"]["data"]["tab"]["_0"]["faviconKey"], "db.test#tab-" + e8["item"]["id"].lower())
        e9 = by(u % ("have", MARK, 9), ref(0, 0.4))
        self.assertNotIn("sourceSpaceID", e9)                               # Arc space id unknown
        e10 = by("arc://extensions/" + MARK, ref(0, 0.1))
        self.assertEqual(e10["item"]["data"]["tab"]["_0"]["faviconKey"], "extensions#tab-" + e10["item"]["id"].lower())

        # icons: a tab key for every entry with an icon; host files only where Cra has none
        icons = (self.out / "icons.tsv").read_text().splitlines()
        kinds = collections.Counter(l.split("\t")[0] for l in icons)
        self.assertEqual(kinds, {"tab": 4, "host": 3})                     # hosts: one, db, extensions (have: Cra has it)
        for l in icons:
            kind, digest, name = l.split("\t")
            self.assertEqual(hashlib.sha256((self.out / "Favicons" / name).read_bytes()).hexdigest(), digest)
        self.assertEqual((self.out / "Favicons" / "db.test.png").read_bytes(), png(32, 32, b"db32"))   # widest bitmap
        self.assertEqual((self.out / "Favicons" / "one.test.png").read_bytes(), png(32, 32, b"arc3"))  # first in the plan
        self.assertFalse((self.out / "Favicons" / "have.test.png").exists())
        self.assertEqual(oct(os.stat(self.out).st_mode & 0o777), "0o700")
        self.assertEqual(rep["output"]["archive_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(rep["inputs"]["cra_archive_sha256"], hashlib.sha256(self.fx.cra_bytes).hexdigest())
        self.assertEqual(rep["output"]["added_entries"], 7)

        chk = R.check(str(self.out / "archive.json"), favicon_dirs=[str(self.out / "Favicons")])
        self.assertEqual(chk["error_count"], 0)
        self.assertTrue(chk["cra_byte_layout"])
        self.assertEqual(chk["stats"]["faviconKey:tab_icon_file_present"], 4)
        self.assertEqual(chk["stats"]["faviconKey:tab_icon_file_missing"], 3)   # the first import's, in Cra's own folder
        self.assertNotIn(MARK, json.dumps(chk))

    def test_created_at_comes_from_cras_own_import(self):
        rep = self.build(created_at=None)
        self.assertEqual(rep["created_at_source"], "Cra's own import")
        data = json.loads((self.out / "archive.json").read_bytes())
        old_ids = {e["item"]["id"] for e in self.fx.cra_entries}
        self.assertEqual({e["item"]["createdAt"] for e in data if e["item"]["id"] not in old_ids}, {IMPORTED_AT})

    def test_idempotent_and_deterministic(self):
        self.build()
        first = (self.out / "archive.json").read_bytes()
        again = pathlib.Path(self.tmp) / "work" / "again"
        self.build(out=again)                                               # same inputs, same created_at
        self.assertEqual((again / "archive.json").read_bytes(), first)
        # feed the result back as Cra's archive: nothing to add, same bytes
        cra2 = pathlib.Path(self.tmp) / "cra2"
        cra2.mkdir()
        shutil.copy(self.out / "archive.json", cra2 / "archive.json")
        shutil.copy(self.fx.cra / "sidebar.json", cra2 / "sidebar.json")
        out2 = pathlib.Path(self.tmp) / "work" / "second"
        rep = self.build(out=out2, cra=cra2, created_at=None)
        self.assertEqual(rep["counts"]["to_add"], 0)
        self.assertEqual((out2 / "archive.json").read_bytes(), first)
        self.assertEqual((out2 / "icons.tsv").read_bytes(), b"")

    def test_never_over_an_existing_output(self):
        self.build()
        self.refused(R.Refusal, "already holds")

    def test_no_import_refused(self):
        own = self.fx.cra_entries[:1]                       # only the entry Cra archived itself
        (self.fx.cra / "archive.json").write_bytes(R.cra_dumps(own))
        self.refused(R.NoImport, "none of Arc's newest")

    def test_calibration_drift_refused(self):
        data = json.loads(self.fx.cra_bytes)
        data[1]["sourceSpaceID"] = CRA_SPACES[3][0]
        (self.fx.cra / "archive.json").write_bytes(R.cra_dumps(data))
        self.refused(R.Drift, "mismatch:sourceSpaceID")
        self.assertEqual(self.build(allow_calibration_drift=True)["counts"]["to_add"], 7)

    def test_bad_input_refused(self):
        data = json.loads(self.fx.cra_bytes)
        data[0]["reason"] = "closed"
        (self.fx.cra / "archive.json").write_bytes(R.cra_dumps(data))
        self.refused(R.Refusal, "entry.enum:reason")

    def test_reformatted_input_refused(self):
        (self.fx.cra / "archive.json").write_text(json.dumps(json.loads(self.fx.cra_bytes)))
        self.refused(R.Refusal, "byte layout")

    def test_cap(self):
        self.refused(R.OverCap, "over Cra's cap", cap=10)

    def test_tab_icon_already_there_refused(self):
        self.build()
        name = next(l.split("\t")[2] for l in (self.out / "icons.tsv").read_text().splitlines() if l.startswith("tab"))
        (self.fx.cra / "Favicons" / name).write_bytes(b"other")
        self.refused(R.Refusal, "per-tab icon", out=pathlib.Path(self.tmp) / "work" / "two")

    def test_check_fails_on_bad_file(self):
        p = pathlib.Path(self.tmp) / "bad.json"
        p.write_bytes(R.cra_dumps([good_entry(1), good_entry(1)]))
        rep = R.check(str(p))
        self.assertEqual(rep["error_count"], 1)
        self.assertEqual(rep["errors"], {"item.duplicate_id": 1})


# ---------------------------------------------------------------------------------------------- the step

def cra_archive_after_import(arc_dir, cra_dir, own=(), cut=R.CUT, created_at=IMPORTED_AT):
    """Cra's archive.json as its own Arc import would have left it (the newest `cut` entries), plus `own`
    entries, in Cra's byte layout. Built with the module's rules from the Arc copy."""
    with open(os.path.join(arc_dir, "StorableSidebar.json"), "rb") as f:
        spaces = R.arc_spaces(json.load(f))
    with open(os.path.join(arc_dir, "StorableArchiveItems.json"), "rb") as f:
        kept = R.arc_entries(json.load(f), spaces, os.path.join(arc_dir, "ArchiveItemsFaviconCache"),
                             collections.Counter())
    newest = kept[:cut]
    R.attach_db_icons(newest, os.path.join(arc_dir, "User Data"), collections.Counter(), "")
    with open(os.path.join(cra_dir, "sidebar.json"), "rb") as f:
        ordered = R.cra_ordered_spaces(json.load(f))
    entries = list(own)
    for x in newest:
        e = R.new_entry(x, created_at, R.space_id_for(x["space_title"], ordered)[0])
        e["item"]["id"] = str(uuid.uuid4()).upper()
        site = R.favicon_site_key(x["url"])
        if R.has_icon(x) and site:
            e["item"]["data"]["tab"]["_0"]["faviconKey"] = R.favicon_tab_key(site, e["item"]["id"])
        entries.append(e)
    entries.sort(key=lambda e: R.ref_from_iso(e["archivedAt"]), reverse=True)
    data = R.cra_dumps(entries)
    with open(os.path.join(cra_dir, "archive.json"), "wb") as f:
        f.write(data)
    return data


class ArchiveStep(h.TempCase):
    """`arc2cra archive` on the shared mini Cra folder and an Arc copy with 1,503 archived tabs: Cra holds the
    newest 1,500 and one of the three older ones. Two of the older ones have icons in Arc's cache."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        run = h.make_arc_copy(self.ctx)
        self.arc = os.path.join(run, "raw", "Arc")
        cache = os.path.join(self.arc, "ArchiveItemsFaviconCache")
        os.makedirs(cache)
        for i in (1500, 1501):
            h.write(os.path.join(cache, hashlib.md5(("ID-%d" % i).encode()).hexdigest()), png(16, 16, b"MARKER%d" % i))
        with open(self.cra.archive_json, "rb") as f:
            own = json.load(f)
        own[0]["item"]["data"]["tab"]["_0"]["url"] = "https://old.example/1502"
        self.original = cra_archive_after_import(self.arc, self.cra_dir, own=own)
        h.write(self.cra.archive_json + ".bak", self.original)
        from arc2cra.arccopy import write_manifest
        os.chmod(os.path.join(run, "raw", "MANIFEST.sha256"), 0o600)
        os.unlink(os.path.join(run, "raw", "MANIFEST.sha256"))
        write_manifest(os.path.join(run, "raw"))

    def test_dry_run(self):
        before = h.snapshot(self.cra_dir)
        code, d, err = self.cli_json("archive")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.snapshot(self.cra_dir), before)
        c = d["counts"]
        self.assertEqual((c["older_than_the_cut"], c["older_already_in_cra"], c["to_add"]), (3, 1, 2))
        self.assertEqual((c["cra_entries_before"], c["cra_entries_after"]), (1501, 1503))
        self.assertEqual((c["calibration_matched"], c["calibration_mismatches"]), (1500, 0))
        self.assertEqual((c["icon_files_host"], c["icon_files_tab"]), (1, 2))
        self.assertEqual(c["created_at_from"], "Cra's own import")
        self.assertEqual(c["recheck_baseline"], {"archive_entries": 1503})
        self.assertClean(h.tree_text(self.ctx.default_runs_root))

    def test_go_and_undo(self):
        self.assertEqual(self.cli("archive")[0], 0)
        code, out, err = self.cli("archive", "--go")
        self.assertEqual(code, 0, err)
        (run, rec), = self.runs_of("archive", "applied")
        with open(self.cra.archive_json, "rb") as f:
            raw = f.read()
        self.assertEqual(len(json.loads(raw)), 1503)
        self.assertEqual(R.check(self.cra.archive_json)["error_count"], 0)
        self.assertEqual(len(os.listdir(self.cra.favicons_dir)), 3)
        self.assertEqual(rec["created_files"], 3)
        self.assertEqual([a["kind"] for a in rec["actions"]], ["made_dir", "installed"])
        with open(self.cra.archive_json + ".bak", "rb") as f:
            self.assertEqual(f.read(), self.original)                    # left as it was
        code, d, err = self.cli_json("recheck")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["steps"]["archive"]["baseline"], {"archive_entries": 1503})
        self.assertTrue(d["steps"]["archive"]["ok"])

        # Cra saves (the .bak rotates) and sets a bad file aside; undo puts both back as before
        h.write(self.cra.archive_json + ".bak", raw)
        h.write(self.cra.archive_json + ".corrupt", b"MARKER")
        code, out, err = self.cli("undo", "--last", "archive")
        self.assertEqual(code, 0, err)
        self.assertIn("move aside 1 file(s) that were not there before", out)
        code, out, err = self.cli("undo", "--last", "archive", "--go")
        self.assertEqual(code, 0, err)
        with open(self.cra.archive_json, "rb") as f:
            self.assertEqual(f.read(), self.original)
        with open(self.cra.archive_json + ".bak", "rb") as f:
            self.assertEqual(f.read(), self.original)
        self.assertFalse(os.path.exists(self.cra.archive_json + ".corrupt"))
        self.assertFalse(os.path.exists(self.cra.favicons_dir))           # made by the run, empty again
        rec = S.read_json(os.path.join(run, "RUN.json"))
        kept = rec["undo_kept_in"]
        self.assertTrue(os.path.isfile(os.path.join(kept, "not-there-before", "archive.json.corrupt")))
        self.assertEqual(len(os.listdir(os.path.join(kept, "made-by-the-run", "Favicons"))), 3)

    def test_second_run_adds_nothing(self):
        self.assertEqual(self.cli("archive")[0], 0)
        self.assertEqual(self.cli("archive", "--go")[0], 0)
        code, d, err = self.cli_json("archive")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["to_add"], 0)
        before = h.snapshot(self.cra_dir)
        self.assertEqual(self.cli("archive", "--go")[0], 0)
        self.assertEqual(h.snapshot(self.cra_dir), before)

    def test_refusals(self):
        h.write(self.cra.archive_json + ".corrupt", b"x")
        self.assertEqual(self.cli("archive")[0], 2)
        os.unlink(self.cra.archive_json + ".corrupt")
        with open(self.cra.archive_json, "rb") as f:
            data = json.loads(f.read())
        h.write_json(self.cra.archive_json, data)                         # not Cra's byte layout
        code, out, err = self.cli("archive")
        self.assertEqual(code, 3)
        self.assertIn("byte layout", err)
        h.write(self.cra.archive_json, R.cra_dumps(data[:1]))             # Cra's import never ran
        code, out, err = self.cli("archive")
        self.assertEqual(code, 3)
        self.assertIn("Cra's own Arc import", err)
        data[1]["item"]["data"]["tab"]["_0"]["savedTitle"] = "MARKER changed"
        h.write(self.cra.archive_json, R.cra_dumps(data))                 # calibration drift
        code, out, err = self.cli("archive")
        self.assertEqual(code, 3)
        self.assertIn("--allow-calibration-drift", err)
        code, d, err = self.cli_json("archive", "--allow-calibration-drift")
        self.assertEqual(code, 0, err)
        self.assertEqual(d["counts"]["calibration_mismatches"], 1)


if __name__ == "__main__":
    unittest.main()
