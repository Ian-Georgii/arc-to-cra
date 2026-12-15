"""The cmdt step: key normalisation as Swift does it, the encoder byte for byte against Swift's own output, the
decoder's rules (cases measured with a Swift replica of Cra's RankingData), Arc pick selection, collisions, the
merge (Cra always wins, the cap, pass-through), and the step end to end. Synthetic data only.

fixtures/cmdt-swift-encoded-*.json hold synthetic values encoded by that replica with JSONStore's coder settings.
"""

import datetime
import json
import os
import unittest

from tests import helpers as h
from arc2cra import _cmdt_merge as M
from arc2cra.context import CraData

U1 = "D0000000-0000-0000-0000-000000000001"
U2 = "A0000000-0000-0000-0000-00000000000B"
MARK = "zqxj"  # every synthetic key/URL/title carries this; it must never reach stdout, stderr or a log


# ------------------------------------------------------------------------------------------------------------------
# Builders
# ------------------------------------------------------------------------------------------------------------------

def pick(typed, kind, url="", when="2026-10-01T10:00:00+01:00", subtype=None, decoded=True, tab_id=""):
    """One query as arc2cra.arcexport.arc_sidebar.decode_selection writes it."""
    kinds = {"history": ("chromiumArchetype", "chromiumHistory"),
             "typed_nav": ("chromiumArchetype", "chromiumNavigateWhatYouTyped"),
             "suggest_nav": ("chromiumArchetype", "chromiumNavigateSuggestion"),
             "search_typed": ("chromiumArchetype", "chromiumSearchWhatYouTyped"),
             "search_suggest": ("chromiumArchetype", "chromiumSearchSuggestion"),
             "search_history": ("chromiumArchetype", "chromiumSearchHistory"),
             "top_domain": ("topDomain", ""), "tab": ("tab", ""), "search_text": ("searchWhatYouTyped", ""),
             "odd": ("chromiumArchetype", "somethingNew"), "alien": ("alienType", "")}
    t, sub = kinds[kind]
    return {"typed": typed, "selected_at": when, "type": t, "subtype": sub if subtype is None else subtype,
            "title": MARK + " title", "url": url, "search_text": MARK if kind.startswith("search") else "",
            "tab_id": tab_id, "decoded": decoded, "resolved": None}


def arc_doc(queries, profiles=1):
    per = [queries] if profiles == 1 else [queries[i::profiles] for i in range(profiles)]
    return {"version": 1, "other": {},
            "profiles": [{"profile": "Default" if i == 0 else "Profile %d" % (i + 1), "queries": qs,
                          "recently_switched_to_tabs": [], "type_travel_usage": [], "other": {}}
                         for i, qs in enumerate(per)]}


def cra_doc(q=None, cu=None, rs=None):
    return {"commandUsage": {"newTab": 4} if cu is None else cu,
            "queriesToSelected": {} if q is None else q,
            "recentlySwitchedToTabs": [U1, ["2026-10-31T09:00:00Z"]] if rs is None else rs}


def url(n):
    return "https://%s%d.example.test/page" % (MARK, n)


def when(day, hour=10):
    return "2026-10-%02dT%02d:00:00+01:00" % (day, hour)


# ------------------------------------------------------------------------------------------------------------------
# Keys
# ------------------------------------------------------------------------------------------------------------------

class TestKeys(unittest.TestCase):
    def test_lower_and_trim_like_swift(self):
        self.assertEqual(M.normalize_query("  GitHub\t"), "github")
        self.assertEqual(M.normalize_query("\u00a0Foo\u3000"), "foo")
        self.assertEqual(M.normalize_query("\u200bfoo\u200b"), "foo")       # CharacterSet.whitespaces has U+200B
        self.assertEqual(M.normalize_query("\u2028foo"), "\u2028foo")       # ... but not U+2028
        self.assertEqual(M.normalize_query("\nfoo\n"), "\nfoo\n")           # ... nor newlines
        self.assertEqual(M.normalize_query("   "), "")
        self.assertEqual(M.normalize_query("a  b"), "a  b")

    def test_lowercase_is_per_scalar(self):
        # Swift's lowercased() maps each scalar alone (measured); Python's str.lower() applies final sigma.
        self.assertEqual(M.normalize_query("\u039f\u0394\u039f\u03a3"), "\u03bf\u03b4\u03bf\u03c3")
        self.assertNotEqual("\u039f\u0394\u039f\u03a3".lower(), "\u03bf\u03b4\u03bf\u03c3")
        self.assertEqual(M.normalize_query("\u0130"), "i\u0307")

    def test_whitespace_set_is_tab_zs_and_zwsp(self):
        self.assertEqual(len(M.SWIFT_WHITESPACE), 19)
        self.assertIn("\u200b", M.SWIFT_WHITESPACE)
        self.assertIn("\t", M.SWIFT_WHITESPACE)

    def test_canonical_equivalence(self):
        self.assertEqual(M.key_identity("\u00e9"), M.key_identity("e\u0301"))
        self.assertNotEqual(M.key_identity("e"), M.key_identity("\u00e9"))


# ------------------------------------------------------------------------------------------------------------------
# Encoder, against Swift's own bytes
# ------------------------------------------------------------------------------------------------------------------

def cocoa_iso(seconds):
    t = datetime.datetime(2001, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(seconds=int(seconds))
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestEncoder(unittest.TestCase):
    def golden(self, name):
        with open(os.path.join(h.FIXTURES, name), "rb") as f:
            return f.read()

    def test_empty_matches_swift(self):
        obj = {"commandUsage": {}, "queriesToSelected": {}, "recentlySwitchedToTabs": []}
        self.assertEqual(M.encode_cra_style(obj), self.golden("cmdt-swift-encoded-empty.json"))

    def test_mixed_matches_swift(self):
        u = "https://example.test/p?q=\u00e9&x=/y"
        keys = ["a10", "a9", "B", "a", "_x", "\u00e9", "a-b", "a b", "ab", "Z", "z", "10", "9", "\u2028k",
                "q\"\\/\t\x01\x7f", "c\b\f\x1b\x1f\x00\r\n", "e\u0301a", "\uff01", "\U0001F600"]
        obj = {"commandUsage": {"newTab": 3, "closeTab": -2, "big": 2 ** 63 - 1},
               "queriesToSelected": {k: u for k in keys},
               # Swift writes whole seconds, truncated: 812000060.75 -> ...:20Z of the next minute.
               "recentlySwitchedToTabs": [U1, [cocoa_iso(812000000), cocoa_iso(812000060.75)]]}
        self.assertEqual(M.encode_cra_style(obj), self.golden("cmdt-swift-encoded-mixed.json"))

    def test_goldens_reencode_and_pass(self):
        for name in ("cmdt-swift-encoded-empty.json", "cmdt-swift-encoded-mixed.json"):
            data = self.golden(name)
            res = M.check_bytes(data, 500)
            self.assertTrue(res["ok"], name)
            self.assertTrue(res["canonical_cra_encoding"], name)

    def test_pair_order_is_kept(self):
        obj = cra_doc(rs=[U2, ["2026-10-31T09:00:00Z"], U1, ["2026-10-30T09:00:00Z"]])
        data = M.encode_cra_style(obj)
        self.assertLess(data.index(U2.encode()), data.index(U1.encode()))


# ------------------------------------------------------------------------------------------------------------------
# The decoder's rules. Expected results measured with a Swift replica of RankingData (Swift 6.4, macOS 27).
# ------------------------------------------------------------------------------------------------------------------

def decoder_cases():
    def base(**kw):
        d = {"commandUsage": {"newTab": 4}, "queriesToSelected": {"gh": "https://example.test/"},
             "recentlySwitchedToTabs": [U1, ["2026-10-31T09:00:00Z"]]}
        d.update(kw)
        return json.dumps(d, indent=2).encode()

    def rs(dates, uuid=U1):
        return base(recentlySwitchedToTabs=[uuid, dates])

    full = json.loads(base())
    c = {
        "valid": base(), "missing_q": json.dumps({k: v for k, v in full.items() if k != "queriesToSelected"}).encode(),
        "missing_cu": json.dumps({k: v for k, v in full.items() if k != "commandUsage"}).encode(),
        "missing_rs": json.dumps({k: v for k, v in full.items() if k != "recentlySwitchedToTabs"}).encode(),
        "rs_dict": base(recentlySwitchedToTabs={}), "rs_odd": base(recentlySwitchedToTabs=[U1]),
        "uuid_lower": rs(["2026-10-31T09:00:00Z"], U1.lower()), "uuid_bad": rs(["2026-10-31T09:00:00Z"], "not-a-uuid"),
        "uuid_nodash": rs(["2026-10-31T09:00:00Z"], U1.replace("-", "")),
        "date_frac": rs(["2026-10-31T09:00:00.123Z"]), "date_offset": rs(["2026-10-31T09:00:00+01:00"]),
        "date_space": rs(["2026-10-31 09:00:00Z"]), "date_notz": rs(["2026-10-31T09:00:00"]),
        "date_only": rs(["2026-10-31"]), "date_number": rs([812000000]),
        "cu_bool": base(commandUsage={"newTab": True}), "cu_float_int": base(commandUsage={"newTab": 1.0}),
        "cu_float": base(commandUsage={"newTab": 1.5}), "cu_string": base(commandUsage={"newTab": "1"}),
        "cu_negative": base(commandUsage={"newTab": -1}), "q_null": base(queriesToSelected={"gh": None}),
        "q_number": base(queriesToSelected={"gh": 1}), "extra_key": json.dumps(dict(full, extra=1)).encode(),
        "q_empty_key": base(queriesToSelected={"": "https://example.test/"}), "rs_empty_dates": rs([]),
        "toplevel_list": b"[]", "date_lower_z": rs(["2026-10-31t09:00:00z"]), "date_bad_month": rs(["2026-13-31T09:00:00Z"]),
        "date_offset_nocolon": rs(["2026-10-31T09:00:00+0100"]), "date_leap_2026": rs(["2026-02-29T09:00:00Z"]),
        "q_dup_key": b'{"commandUsage":{},"queriesToSelected":{"gh":"https://a.test/","gh":"https://b.test/"},"recentlySwitchedToTabs":[]}',
        "q_canon_equiv": b'{"commandUsage":{},"queriesToSelected":{"\\u00e9":"https://a.test/","e\\u0301":"https://b.test/"},"recentlySwitchedToTabs":[]}',
        "rs_dup_uuid": ('{"commandUsage":{},"queriesToSelected":{},"recentlySwitchedToTabs":["%s",["2026-10-31T09:00:00Z"],"%s",["2026-10-31T09:00:00Z"]]}' % (U1, U1.lower())).encode(),
        "bom": b'\xef\xbb\xbf{"commandUsage":{},"queriesToSelected":{},"recentlySwitchedToTabs":[]}',
        "trailing_nl": b'{"commandUsage":{},"queriesToSelected":{},"recentlySwitchedToTabs":[]}\n',
        "lone_surrogate": b'{"commandUsage":{},"queriesToSelected":{"a":"\\ud800"},"recentlySwitchedToTabs":[]}',
        "cu_overflow": b'{"commandUsage":{"x":9223372036854775808},"queriesToSelected":{},"recentlySwitchedToTabs":[]}',
        "cu_exp": b'{"commandUsage":{"x":1e2},"queriesToSelected":{},"recentlySwitchedToTabs":[]}',
        "escaped_slash": b'{"commandUsage":{},"queriesToSelected":{"a":"https:\\/\\/a.test\\/"},"recentlySwitchedToTabs":[]}',
        "cu_dup_key": b'{"commandUsage":{"x":1,"x":2},"queriesToSelected":{},"recentlySwitchedToTabs":[]}',
        "top_dup_key": b'{"commandUsage":{},"commandUsage":{},"queriesToSelected":{},"recentlySwitchedToTabs":[]}',
        "rs_nested_null": ('{"commandUsage":{},"queriesToSelected":{},"recentlySwitchedToTabs":["%s",null]}' % U1).encode(),
        "date_frac_offset": rs(["2026-10-31T09:00:00.5+01:00"]), "date_year5": rs(["12026-10-31T09:00:00Z"]),
        "date_sec60": rs(["2026-10-31T09:00:60Z"]), "nan": b'{"commandUsage":{"x":NaN},"queriesToSelected":{},"recentlySwitchedToTabs":[]}',
        "not_utf8": b'{"commandUsage":{},"queriesToSelected":{"a":"\xff"},"recentlySwitchedToTabs":[]}',
    }
    return c


# What Swift's JSONDecoder refused (replica run). --check must refuse every one of these.
SWIFT_FAILS = {"missing_q", "missing_cu", "missing_rs", "rs_dict", "rs_odd", "uuid_bad", "uuid_nodash", "date_space",
               "date_notz", "date_only", "date_number", "cu_bool", "cu_float", "cu_string", "q_null", "q_number",
               "toplevel_list", "date_lower_z", "date_bad_month", "lone_surrogate", "cu_overflow", "rs_nested_null"}
# Swift decoded these, but --check is stricter on purpose (ambiguous, lossy, or never written by Cra).
STRICTER = {"date_frac", "cu_float_int", "extra_key", "date_offset_nocolon", "q_dup_key", "q_canon_equiv",
            "rs_dup_uuid", "bom", "cu_exp", "cu_dup_key", "top_dup_key", "date_frac_offset", "date_year5", "date_sec60",
            "date_leap_2026"}
# Swift decoded these and --check passes them.
PASSES = {"valid", "uuid_lower", "date_offset", "cu_negative", "q_empty_key", "rs_empty_dates", "trailing_nl",
          "escaped_slash"}
# Not measured with Swift (JSON itself is invalid or not UTF-8); --check refuses them.
NOT_JSON = {"nan", "not_utf8"}


class TestDecoderRules(unittest.TestCase):
    def test_every_case_is_classified(self):
        self.assertEqual(set(decoder_cases()), SWIFT_FAILS | STRICTER | PASSES | NOT_JSON)

    def test_check_refuses_what_swift_refuses(self):
        for name, data in decoder_cases().items():
            if name in SWIFT_FAILS:
                self.assertFalse(M.check_bytes(data, 500)["ok"], name)

    def test_check_is_stricter_where_intended(self):
        for name, data in decoder_cases().items():
            if name in STRICTER or name in NOT_JSON:
                self.assertFalse(M.check_bytes(data, 500)["ok"], name)

    def test_check_passes_plain_valid_files(self):
        for name, data in decoder_cases().items():
            if name in PASSES:
                res = M.check_bytes(data, 500)
                self.assertTrue(res["ok"], (name, res["violations"]))

    def test_cap(self):
        data = M.encode_cra_style(cra_doc(q={"k%d" % i: url(i) for i in range(501)}))
        self.assertFalse(M.check_bytes(data, 500)["ok"])
        self.assertTrue(M.check_bytes(data, 501)["ok"])
        self.assertTrue(M.check_bytes(data, None)["ok"])

    def test_warnings_do_not_fail(self):
        data = M.encode_cra_style(cra_doc(q={"Upper": "https://x.test/", "chrome://x": "ftp://x.test/"}))
        res = M.check_bytes(data, 500)
        self.assertTrue(res["ok"])
        self.assertEqual(res["warnings"]["q_key_not_normalized"], 1)
        self.assertEqual(res["warnings"]["q_key_chrome_scheme"], 1)
        self.assertEqual(res["warnings"]["q_value_not_web"], 1)


# ------------------------------------------------------------------------------------------------------------------
# Arc picks
# ------------------------------------------------------------------------------------------------------------------

class TestArcPicks(unittest.TestCase):
    def read(self, queries, include_search=False, include_tabs=True):
        kept, excluded, st = M.read_arc(arc_doc(queries), include_search, include_tabs)
        return kept, excluded, st

    def test_groups_and_drops(self):
        qs = [pick("a", "history", url(1)), pick("b", "typed_nav", url(2)), pick("c", "suggest_nav", url(3)),
              pick("d", "top_domain", url(4)), pick("e", "tab", url(5), tab_id="T1"), pick("f", "tab", "", tab_id="T2"),
              pick("g", "search_typed", url(7)), pick("h", "search_suggest", url(8)), pick("i", "search_history", url(9)),
              pick("j", "search_text"), pick("k", "history", "arc://x"), pick("l", "history", "file:///x"),
              pick("m", "history", url(13), decoded=False), pick("n", "odd", url(14)), pick("o", "alien", url(15)),
              pick("   ", "history", url(16)), pick("p", "history", "https://x.test/a b"), {"typed": 5}, "junk"]
        kept, _, st = self.read(qs)
        self.assertEqual(sorted(p[1] for p in kept), ["a", "b", "c", "d", "e"])
        self.assertEqual(st["kept_by_group"], {"page": 4, "tab": 1})
        self.assertEqual(dict(st["dropped"]), {"no_url": 2, "search_left_out": 3, "non_web": 2, "undecoded": 1,
                                               "unknown_type": 2, "empty_key": 1, "bad_url": 1, "malformed": 2})
        self.assertEqual(st["picks_read"], len(qs))

    def test_tabs_can_be_left_out_and_search_let_in(self):
        qs = [pick("e", "tab", url(5)), pick("g", "search_typed", url(7))]
        kept, _, st = self.read(qs, include_search=True, include_tabs=False)
        self.assertEqual([(p[1], p[3]) for p in kept], [("g", "search")])
        self.assertEqual(st["dropped"]["tab_left_out"], 1)

    def test_key_normalised(self):
        kept, _, _ = self.read([pick("  GitHub ", "history", url(1))])
        self.assertEqual(kept[0][1], "github")

    def test_collisions_newest_wins(self):
        qs = [pick("Foo", "history", url(1), when(1)), pick("foo", "history", url(2), when(3)),
              pick(" foo", "tab", url(3), when(2)), pick("bar", "history", url(4), when(1)),
              pick("BAR", "history", url(4), when(1))]
        kept, _, _ = self.read(qs)
        winners, st = M.resolve_collisions(kept)
        got = {p[1]: p[2] for p in winners}
        self.assertEqual(got, {"foo": url(2), "bar": url(4)})
        self.assertEqual(st["collision_keys"], 2)
        self.assertEqual(st["collision_picks_dropped"], 3)
        self.assertEqual(st["collision_keys_same_url"], 1)
        self.assertEqual(st["collision_keys_cross_group"], 1)

    def test_collision_tie_prefers_page_then_order(self):
        qs = [pick("x", "tab", url(1), when(1)), pick("X", "history", url(2), when(1))]
        winners, _ = M.resolve_collisions(self.read(qs)[0])
        self.assertEqual(winners[0][2], url(2))

    def test_canonically_equivalent_keys_collide(self):
        qs = [pick("\u00e9t\u00e9", "history", url(1), when(1)), pick("e\u0301te\u0301", "history", url(2), when(2))]
        winners, st = M.resolve_collisions(self.read(qs)[0])
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0][2], url(2))

    def test_undated_sorts_last(self):
        qs = [pick("k", "history", url(1), when=""), pick("K", "history", url(2), when(1))]
        kept, _, st = self.read(qs)
        self.assertEqual(st["undated"], 1)
        winners, _ = M.resolve_collisions(kept)
        self.assertEqual(winners[0][2], url(2))

    def test_newer_left_out_pick_is_counted(self):
        qs = [pick("q", "history", url(1), when(1)), pick("Q", "search_typed", url(2), when(5))]
        kept, excluded, _ = self.read(qs)
        winners, _ = M.resolve_collisions(kept)
        self.assertEqual(sum(1 for p in winners if excluded.get(p[0], float("-inf")) > p[4]), 1)

    def test_bad_shape_stops(self):
        with self.assertRaises(M.Invalid):
            M.read_arc({"profiles": "x"}, False, True)
        with self.assertRaises(M.Invalid):
            M.read_arc({"profiles": [{"queries": None}]}, False, True)


# ------------------------------------------------------------------------------------------------------------------
# The merge
# ------------------------------------------------------------------------------------------------------------------

class TestMerge(unittest.TestCase):
    def winners(self, queries, include_search=False, include_tabs=True):
        kept, _, _ = M.read_arc(arc_doc(queries), include_search, include_tabs)
        return M.resolve_collisions(kept)[0]

    def test_cra_always_wins(self):
        cra = cra_doc(q={"gh": url(100), "\u00e9t\u00e9": url(101)})
        w = self.winners([pick("GH", "history", url(1)), pick("e\u0301te\u0301", "history", url(2)),
                          pick("gh2", "history", url(100))])
        out, st = M.merge(cra, w, 500)
        self.assertEqual(out["queriesToSelected"], {"gh": url(100), "\u00e9t\u00e9": url(101), "gh2": url(100)})
        self.assertEqual(st["already_in_cra"], 2)
        self.assertEqual(st["cra_wins_different_url"], 2)
        self.assertEqual(st["added"], 1)

    def test_same_url_already_in_cra(self):
        out, st = M.merge(cra_doc(q={"gh": url(1)}), self.winners([pick("gh", "history", url(1))]), 500)
        self.assertEqual(st["already_in_cra_same_url"], 1)
        self.assertEqual(st["added"], 0)

    def test_cap_fills_newest_first(self):
        cra = cra_doc(q={"c%d" % i: url(i) for i in range(495)})
        w = self.winners([pick("a%d" % d, "history", url(1000 + d), when(d)) for d in range(1, 11)])
        out, st = M.merge(cra, w, 500)
        self.assertEqual(len(out["queriesToSelected"]), 500)
        self.assertEqual(st["added"], 5)
        self.assertEqual(st["over_cap"], 5)
        self.assertEqual(sorted(k for k in out["queriesToSelected"] if k.startswith("a")),
                         ["a10", "a6", "a7", "a8", "a9"])

    def test_full_or_over_cap_adds_nothing_and_drops_nothing(self):
        for n in (500, 600):
            cra = cra_doc(q={"c%d" % i: url(i) for i in range(n)})
            out, st = M.merge(cra, self.winners([pick("new", "history", url(9999))]), 500)
            self.assertEqual(out["queriesToSelected"], cra["queriesToSelected"])
            self.assertEqual(st["added"], 0)

    def test_url_picks_before_search_picks(self):
        cra = cra_doc(q={"c%d" % i: url(i) for i in range(497)})
        w = self.winners([pick("s1", "search_typed", url(1), when(9)), pick("p1", "history", url(2), when(1)),
                          pick("t1", "tab", url(3), when(2)), pick("s2", "search_suggest", url(4), when(8))],
                         include_search=True)
        out, st = M.merge(cra, w, 500)
        added = set(out["queriesToSelected"]) - set(cra["queriesToSelected"])
        self.assertEqual(added, {"p1", "t1", "s1"})
        self.assertEqual(dict(st["added_by_group"]), {"page": 1, "tab": 1, "search": 1})

    def test_pass_through_untouched(self):
        rs = [U2, ["2026-10-31T09:00:00Z", "2026-10-31T09:05:00Z"], U1.lower(), ["2026-10-30T09:00:00+01:00"]]
        cra = cra_doc(cu={"newTab": 4, "closeTab": 0}, rs=rs)
        out, _ = M.merge(cra, self.winners([pick("a", "history", url(1))]), 500)
        self.assertIs(out["recentlySwitchedToTabs"], cra["recentlySwitchedToTabs"])
        self.assertEqual(out["recentlySwitchedToTabs"], rs)
        self.assertEqual(out["commandUsage"], {"newTab": 4, "closeTab": 0})
        p = M.preservation(cra, out)
        self.assertTrue(M.preservation_ok(p))

    def test_preservation_catches_changes(self):
        cra = cra_doc(q={"gh": url(1)})
        bad = cra_doc(q={"gh": url(2), "Bad": "ftp://x.test/"}, cu={"newTab": 5})
        p = M.preservation(cra, bad)
        self.assertFalse(M.preservation_ok(p))
        self.assertEqual(p["cra_entries_changed"], 1)
        self.assertEqual(p["added_not_valid_url_picks"], 1)
        self.assertFalse(p["commandUsage_unchanged"])


# ------------------------------------------------------------------------------------------------------------------
# The command line, end to end, with python3 -I
# ------------------------------------------------------------------------------------------------------------------

class TestBuild(unittest.TestCase):
    """build(): Arc's picks into Cra's bytes, end to end, as the step calls it."""

    def setUp(self):
        self.queries = [pick("GitHub", "history", url(1), when(1)), pick("gh", "typed_nav", url(2), when(2)),
                        pick("Gh ", "history", url(3), when(3)), pick("tabby", "tab", url(4), when(4)),
                        pick("srch", "search_typed", url(5), when(5)), pick("noweb", "history", "arc://x", when(6)),
                        pick(MARK + " phrase", "top_domain", url(7), when(7)), pick("nothing", "search_text")]
        self.cra = M.encode_cra_style(cra_doc(q={"gh": url(50)}))

    def build(self, queries=None, cra=None, raw=None, **kw):
        queries = self.queries if queries is None else queries
        out, log = M.build(arc_doc(queries), len(queries) if raw is None else raw, cra or self.cra, **kw)
        text = json.dumps(log)
        self.assertNotIn(MARK, text)
        self.assertNotIn("example.test", text)
        return out, log

    def test_merge_check_and_idempotence(self):
        out1, res = self.build()
        self.assertEqual(res["merge"]["added"], 3)              # gh kept as Cra's; tabby; the top domain
        self.assertEqual(res["merge"]["already_in_cra"], 1)
        self.assertEqual(res["merge"]["cra_wins_different_url"], 1)
        self.assertEqual(res["arc"]["dropped"], {"no_url": 1, "non_web": 1, "search_left_out": 1})
        self.assertEqual(res["arc"]["collisions"]["collision_keys"], 1)
        self.assertTrue(res["output_check"]["ok"])
        got = json.loads(out1.decode())
        self.assertEqual(got["queriesToSelected"]["gh"], url(50))
        self.assertEqual(got["queriesToSelected"]["tabby"], url(4))
        chk = M.check_bytes(out1, 500)
        self.assertTrue(chk["ok"])
        self.assertTrue(chk["canonical_cra_encoding"])
        self.assertEqual(M.check_bytes(out1, 500, json.loads(self.cra))["against_cra_in"]["added"], 3)
        # Same inputs again: the same bytes. The output fed back in: nothing added, the same bytes.
        out2, _ = self.build()
        self.assertEqual(out1, out2)
        out3, res = self.build(cra=out1)
        self.assertEqual(res["merge"]["added"], 0)
        self.assertTrue(res["output"]["identical_to_cra_in"])
        self.assertEqual(out3, out1)

    def test_nothing_to_add_keeps_cra_bytes(self):
        rs = [U2, ["2026-10-31T09:00:00Z"], U1, ["2026-10-30T09:00:00Z"]]
        cra = M.encode_cra_style(cra_doc(q={"a": url(1)}, rs=rs))
        out, res = self.build(queries=[pick("s", "search_typed", url(2))], cra=cra)
        self.assertEqual(out, cra)
        self.assertEqual(res["merge"]["added"], 0)

    def test_include_search_and_no_tabs(self):
        out, res = self.build(include_search=True, include_tabs=False)
        self.assertEqual(dict(res["merge"]["added_by_group"]), {"page": 2, "search": 1})

    def test_counts_disagree_stops(self):
        with self.assertRaises(M.Invalid) as cm:
            self.build(raw=len(self.queries) + 1)
        self.assertEqual(str(cm.exception), "arc_counts_disagree")

    def test_raw_total(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="arc2cra-test-") as d:
            raw = os.path.join(d, "StorableCommandBarAdditionalRanking.json")
            h.write_json(raw, {"version": 1, "dataByProfile": {"Default": {"queriesToSelectedArchetype":
                                                                          {"k%d" % i: {} for i in range(8)}}}})
            self.assertEqual(M.arc_raw_total(raw), 8)
            h.write_json(raw, {"version": 1, "dataByProfile": [{"default": True},
                                                               {"queriesToSelectedArchetype": ["k", {}] * 7}]})
            self.assertEqual(M.arc_raw_total(raw), 7)
            h.write(raw, b"not json")
            with self.assertRaises(M.Invalid):
                M.arc_raw_total(raw)

    def test_bad_cra_input_stops(self):
        for bad in (b'{"commandUsage":{},"queriesToSelected":{}}', b"not json",
                    b'{"commandUsage":{},"queriesToSelected":{"a":"https://x.test/"},"recentlySwitchedToTabs":["x",[]]}'):
            with self.assertRaises(M.Invalid) as cm:
                self.build(cra=bad)
            self.assertTrue(str(cm.exception).startswith("cra_in_"), str(cm.exception))

    def test_check_reports_rule_names_only(self):
        bad = ('{"commandUsage":{"%s":true},"queriesToSelected":{"%s":null},'
               '"recentlySwitchedToTabs":["%s"]}' % (MARK, MARK, MARK)).encode()
        res = M.check_bytes(bad, 500)
        self.assertFalse(res["ok"])
        self.assertEqual(res["violations"], {"cu_value_not_int": 1, "q_value_not_string": 1, "rs_odd_length": 1})
        self.assertNotIn(MARK, json.dumps(res))


# ---------------------------------------------------------------------------------------------- the step

class CmdtStep(h.TempCase):
    """`arc2cra cmdt` on the shared mini Cra folder (one pick) and Arc copy (seven picks)."""

    def setUp(self):
        h.TempCase.setUp(self)
        self.cra_dir = h.make_cra(self.ctx)
        self.cra = CraData(self.cra_dir)
        h.make_arc_copy(self.ctx)
        with open(self.cra.commandbar_json, "rb") as f:
            self.original = f.read()
        h.write(self.cra.commandbar_json + ".bak", self.original)

    def picks(self):
        with open(self.cra.commandbar_json, "rb") as f:
            return json.loads(f.read())["queriesToSelected"]

    def test_dry_run(self):
        before = h.snapshot(self.cra_dir)
        code, d, err = self.cli_json("cmdt")
        self.assertEqual(code, 0, err)
        self.assertEqual(h.snapshot(self.cra_dir), before)
        c = d["counts"]
        self.assertEqual((c["arc_picks"], c["arc_picks_used"], c["keys_cra_has"], c["added"]), (7, 4, 1, 3))
        self.assertEqual((c["cra_picks_before"], c["cra_picks_after"]), (1, 4))
        self.assertEqual(c["added_by_kind"], {"page": 2, "tab": 1})
        self.assertEqual(c["recheck_baseline"], {"cmdt_picks": 4})
        self.assertFalse(c["cra_file_in_cra_byte_form"])
        code, d, err = self.cli_json("cmdt", "--include-search")
        self.assertEqual(d["counts"]["added"], 4)
        self.assertIn("--include-search", d["go_command"])
        self.assertClean(h.tree_text(self.ctx.default_runs_root))

    def test_go_and_undo(self):
        self.assertEqual(self.cli("cmdt")[0], 0)
        code, out, err = self.cli("cmdt", "--go")
        self.assertEqual(code, 0, err)
        picks = self.picks()
        self.assertEqual(sorted(picks), ["mk", "pa", "pb", "tb"])
        self.assertEqual(picks["mk"], "https://page.example/1")                   # Cra's own entry, unchanged
        with open(self.cra.commandbar_json, "rb") as f:
            data = f.read()
        self.assertTrue(M.check_bytes(data, 500)["canonical_cra_encoding"])
        code, d, err = self.cli_json("recheck")
        self.assertEqual(code, 0, err)
        self.assertTrue(d["steps"]["cmdt"]["ok"])
        h.write(self.cra.commandbar_json + ".bak", data)                         # Cra saved since
        h.write(self.cra.commandbar_json + ".corrupt", b"MARKER")
        code, out, err = self.cli("undo", "--last", "cmdt", "--go")
        self.assertEqual(code, 0, err)
        for suffix in ("", ".bak"):
            with open(self.cra.commandbar_json + suffix, "rb") as f:
                self.assertEqual(f.read(), self.original)
        self.assertFalse(os.path.exists(self.cra.commandbar_json + ".corrupt"))

    def test_nothing_to_add(self):
        self.assertEqual(self.cli("cmdt")[0], 0)
        self.assertEqual(self.cli("cmdt", "--go")[0], 0)
        code, d, err = self.cli_json("cmdt")
        self.assertEqual(d["counts"]["added"], 0)
        before = h.snapshot(self.cra_dir)
        self.assertEqual(self.cli("cmdt", "--go")[0], 0)
        self.assertEqual(h.snapshot(self.cra_dir), before)

    def test_refusals(self):
        h.write_json(self.cra.commandbar_json, {"commandUsage": {}, "queriesToSelected": {}})
        code, out, err = self.cli("cmdt")
        self.assertEqual(code, 3)
        self.assertIn("cra_in_breaks_rules", err)
        h.write(self.cra.commandbar_json, self.original)
        self.ctx.probe.patterns.add("/Arc\\.app/")
        self.assertEqual(self.cli("cmdt")[0], 4)
        self.ctx.probe.patterns.clear()
        self.assertEqual(self.cli("cmdt")[0], 0)
        self.assertEqual(self.cli("cmdt", "--go", "--no-tab-picks")[0], 2)          # not what the dry run showed


if __name__ == "__main__":
    unittest.main()
