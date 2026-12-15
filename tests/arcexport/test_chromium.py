#!/usr/bin/env python3
"""Synthetic tests for arc_chromium.py.

Run:  python3 -I -B -m unittest discover -s tests -t .   (from the repository folder)

Every fixture is built here from the real Chromium table schemas (as seen in
Arc 1.176.1 / Chromium 158 via PRAGMA table_info). Synthetic data only.
"""

import contextlib
import csv
import datetime
import gzip
import hashlib
import html.parser
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from arc2cra.arcexport import arc_chromium as ac  # noqa: E402

UTC = datetime.timezone.utc


def chrome_us(y, mo, d, h=12, mi=0, s=0):
    dt = datetime.datetime(y, mo, d, h, mi, s, tzinfo=UTC)
    return int(dt.timestamp()) * 1_000_000 + ac.CHROME_US_1970


def unix_of_chrome(v):
    return (v - ac.CHROME_US_1970) / 1e6


T1 = chrome_us(2024, 1, 5)
T2 = chrome_us(2024, 6, 1)
T3 = chrome_us(2025, 3, 3)
T4 = chrome_us(2026, 11, 30)
T5 = chrome_us(2026, 12, 1)

XSS_TITLE = '<script>alert("MARKER-xss")</script> & "quotes", comma'

# ---------------------------------------------------------------------------
# Real Chromium schemas (column lists as in Arc 1.176.1's databases)

HISTORY_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE urls(id INTEGER PRIMARY KEY AUTOINCREMENT,url LONGVARCHAR,title LONGVARCHAR,
  visit_count INTEGER DEFAULT 0 NOT NULL,typed_count INTEGER DEFAULT 0 NOT NULL,
  last_visit_time INTEGER NOT NULL,hidden INTEGER DEFAULT 0 NOT NULL);
CREATE INDEX urls_url_index ON urls (url);
CREATE TABLE visits(id INTEGER PRIMARY KEY AUTOINCREMENT,url INTEGER NOT NULL,visit_time INTEGER NOT NULL,
  from_visit INTEGER,transition INTEGER DEFAULT 0 NOT NULL,segment_id INTEGER,
  visit_duration INTEGER DEFAULT 0 NOT NULL,incremented_omnibox_typed_score BOOLEAN DEFAULT FALSE NOT NULL,
  opener_visit INTEGER,originator_cache_guid TEXT,originator_visit_id INTEGER,originator_from_visit INTEGER,
  originator_opener_visit INTEGER,is_known_to_sync BOOLEAN DEFAULT FALSE NOT NULL,
  consider_for_ntp_most_visited BOOLEAN DEFAULT FALSE NOT NULL,external_referrer_url TEXT,
  visited_link_id INTEGER,app_id TEXT);
CREATE INDEX visits_url_index ON visits (url);
CREATE INDEX visits_from_index ON visits (from_visit);
CREATE INDEX visits_time_index ON visits (visit_time);
CREATE TABLE keyword_search_terms (keyword_id INTEGER NOT NULL,url_id INTEGER NOT NULL,
  term LONGVARCHAR NOT NULL,normalized_term LONGVARCHAR NOT NULL);
CREATE TABLE downloads (id INTEGER PRIMARY KEY,guid VARCHAR NOT NULL,current_path LONGVARCHAR NOT NULL,
  target_path LONGVARCHAR NOT NULL,start_time INTEGER NOT NULL,received_bytes INTEGER NOT NULL,
  total_bytes INTEGER NOT NULL,state INTEGER NOT NULL,danger_type INTEGER NOT NULL,
  interrupt_reason INTEGER NOT NULL,hash BLOB NOT NULL,end_time INTEGER NOT NULL,opened INTEGER NOT NULL,
  last_access_time INTEGER NOT NULL,transient INTEGER NOT NULL,referrer VARCHAR NOT NULL,
  site_url VARCHAR NOT NULL,embedder_download_data VARCHAR NOT NULL,tab_url VARCHAR NOT NULL,
  tab_referrer_url VARCHAR NOT NULL,http_method VARCHAR NOT NULL,by_ext_id VARCHAR NOT NULL,
  by_ext_name VARCHAR NOT NULL,etag VARCHAR NOT NULL,last_modified VARCHAR NOT NULL,
  mime_type VARCHAR(255) NOT NULL,original_mime_type VARCHAR(255) NOT NULL,by_web_app_id VARCHAR);
CREATE TABLE downloads_url_chains (id INTEGER NOT NULL,chain_index INTEGER NOT NULL,
  url LONGVARCHAR NOT NULL, PRIMARY KEY (id, chain_index));
"""

# An older or renamed-column History, to test graceful degradation.
HISTORY_OLD_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE urls(id INTEGER PRIMARY KEY,url LONGVARCHAR,title LONGVARCHAR,visit_count INTEGER,
  typed_count INTEGER,last_visit_time INTEGER);
CREATE TABLE visits(id INTEGER PRIMARY KEY,url INTEGER NOT NULL,visit_time INTEGER NOT NULL,
  from_visit INTEGER,transition INTEGER);
CREATE TABLE keyword_search_terms (keyword_id INTEGER NOT NULL,url_id INTEGER NOT NULL,term LONGVARCHAR NOT NULL);
"""

KEYWORDS_SQL = """CREATE TABLE keywords (id INTEGER PRIMARY KEY,short_name VARCHAR NOT NULL,
  keyword VARCHAR NOT NULL,favicon_url VARCHAR NOT NULL,url VARCHAR NOT NULL,safe_for_autoreplace INTEGER,
  originating_url VARCHAR,date_created INTEGER DEFAULT 0,usage_count INTEGER DEFAULT 0,
  input_encodings VARCHAR,suggest_url VARCHAR,prepopulate_id INTEGER DEFAULT 0,
  created_by_policy INTEGER DEFAULT 0,last_modified INTEGER DEFAULT 0,sync_guid VARCHAR,
  alternate_urls VARCHAR,image_url VARCHAR,search_url_post_params VARCHAR,suggest_url_post_params VARCHAR,
  image_url_post_params VARCHAR,new_tab_url VARCHAR,last_visited INTEGER DEFAULT 0,
  created_from_play_api INTEGER DEFAULT 0,is_active INTEGER DEFAULT 0,starter_pack_id INTEGER DEFAULT 0,
  enforced_by_policy INTEGER DEFAULT 0,featured_by_policy INTEGER DEFAULT 0,url_hash BLOB);"""

WEB_DATA_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
""" + KEYWORDS_SQL + """
CREATE TABLE autofill (name VARCHAR, value VARCHAR, value_lower VARCHAR, date_created INTEGER DEFAULT 0,
  date_last_used INTEGER DEFAULT 0, count INTEGER DEFAULT 1, PRIMARY KEY (name, value));
CREATE TABLE autocomplete (name VARCHAR, label VARCHAR, label_normalized VARCHAR, value VARCHAR,
  value_lower VARCHAR, date_created INTEGER DEFAULT 0, date_last_used INTEGER DEFAULT 0, count INTEGER DEFAULT 1);
CREATE TABLE addresses (guid VARCHAR PRIMARY KEY, use_count INTEGER NOT NULL DEFAULT 0,
  use_date INTEGER NOT NULL DEFAULT 0, date_modified INTEGER NOT NULL DEFAULT 0, language_code VARCHAR,
  label VARCHAR, initial_creator_id INTEGER DEFAULT 0, record_type INTEGER);
CREATE TABLE address_type_tokens (guid VARCHAR, type INTEGER, value VARCHAR,
  verification_status INTEGER DEFAULT 0, observations BLOB, PRIMARY KEY (guid, type));
CREATE TABLE credit_cards (guid VARCHAR PRIMARY KEY, name_on_card VARCHAR, expiration_month INTEGER,
  expiration_year INTEGER, card_number_encrypted BLOB, date_modified INTEGER NOT NULL DEFAULT 0,
  use_count INTEGER NOT NULL DEFAULT 0, use_date INTEGER NOT NULL DEFAULT 0, billing_address_id VARCHAR,
  nickname VARCHAR, is_user_confirmed INTEGER);
CREATE TABLE masked_credit_cards (id VARCHAR, name_on_card VARCHAR, network VARCHAR, last_four VARCHAR,
  exp_month INTEGER DEFAULT 0, exp_year INTEGER DEFAULT 0, bank_name VARCHAR, nickname VARCHAR,
  card_issuer INTEGER DEFAULT 0, instrument_id INTEGER DEFAULT 0);
CREATE TABLE local_ibans (guid VARCHAR, use_count INTEGER NOT NULL DEFAULT 0, use_date INTEGER NOT NULL DEFAULT 0,
  value_encrypted VARCHAR, nickname VARCHAR);
CREATE TABLE autofill_ai_entities (guid TEXT NOT NULL, entity_type TEXT NOT NULL, nickname TEXT NOT NULL,
  record_type INTEGER, attributes_read_only INTEGER, frecency_override TEXT);
"""

ACCOUNT_WEB_DATA_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE credit_cards (guid VARCHAR PRIMARY KEY, name_on_card VARCHAR, expiration_month INTEGER,
  expiration_year INTEGER, card_number_encrypted BLOB, date_modified INTEGER NOT NULL DEFAULT 0,
  use_count INTEGER NOT NULL DEFAULT 0, use_date INTEGER NOT NULL DEFAULT 0, billing_address_id VARCHAR,
  nickname VARCHAR, is_user_confirmed INTEGER);
"""

SHORTCUTS_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE omni_box_shortcuts (id VARCHAR PRIMARY KEY, text VARCHAR, fill_into_edit VARCHAR, url VARCHAR,
  document_type INTEGER, contents VARCHAR, contents_class VARCHAR, description VARCHAR,
  description_class VARCHAR, transition INTEGER, type INTEGER, keyword VARCHAR,
  last_access_time INTEGER, number_of_hits INTEGER);
"""

PREDICTOR_SQL = """
CREATE TABLE network_action_predictor (id TEXT PRIMARY KEY, user_text TEXT, url TEXT,
  number_of_hits INTEGER, number_of_misses INTEGER);
"""

TOP_SITES_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE top_sites(url TEXT NOT NULL PRIMARY KEY,url_rank INTEGER NOT NULL,title TEXT NOT NULL);
"""

LOGINS_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE logins (origin_url VARCHAR NOT NULL, action_url VARCHAR, username_element VARCHAR,
  username_value VARCHAR, password_element VARCHAR, password_value BLOB, submit_element VARCHAR,
  signon_realm VARCHAR NOT NULL, date_created INTEGER NOT NULL, blacklisted_by_user INTEGER NOT NULL,
  scheme INTEGER NOT NULL, password_type INTEGER, times_used INTEGER, form_data BLOB,
  display_name VARCHAR, icon_url VARCHAR, federation_url VARCHAR, skip_zero_click INTEGER,
  generation_upload_status INTEGER, possible_username_pairs BLOB, id INTEGER PRIMARY KEY AUTOINCREMENT,
  date_last_used INTEGER NOT NULL DEFAULT 0, moving_blocked_for BLOB,
  date_password_modified INTEGER NOT NULL DEFAULT 0, keychain_identifier BLOB);
"""

COOKIES_SQL = """
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE cookies(creation_utc INTEGER NOT NULL,host_key TEXT NOT NULL,top_frame_site_key TEXT NOT NULL,
  name TEXT NOT NULL,value TEXT NOT NULL,encrypted_value BLOB NOT NULL,path TEXT NOT NULL,
  expires_utc INTEGER NOT NULL,is_secure INTEGER NOT NULL,is_httponly INTEGER NOT NULL,
  last_access_utc INTEGER NOT NULL,has_expires INTEGER NOT NULL,is_persistent INTEGER NOT NULL,
  priority INTEGER NOT NULL,samesite INTEGER NOT NULL,source_scheme INTEGER NOT NULL,
  source_port INTEGER NOT NULL,last_update_utc INTEGER NOT NULL,source_type INTEGER NOT NULL,
  has_cross_site_ancestor INTEGER NOT NULL);
"""


def make_db(path, script, inserts=(), version=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), isolation_level=None)
    con.executescript(script)
    con.execute("BEGIN")
    if version is not None:
        con.execute("INSERT INTO meta(key, value) VALUES ('version', ?)", (str(version),))
    for sql, rows in inserts:
        con.executemany(sql, rows)
    con.execute("COMMIT")
    con.close()


def make_hot_journal_top_sites(final_path, n_rows):
    """A Top Sites database copied mid-transaction: the main file already holds
    uncommitted pages and the -journal is hot. Returns True if pages spilled."""
    work = Path(tempfile.mkdtemp(prefix="hotj-"))
    try:
        db = work / "x.db"
        con = sqlite3.connect(str(db), isolation_level=None)
        con.execute("PRAGMA journal_mode=TRUNCATE")      # Chromium's default
        con.executescript(TOP_SITES_SQL)
        con.execute("BEGIN")
        con.execute("INSERT INTO meta VALUES ('version', '5')")
        con.executemany("INSERT INTO top_sites VALUES (?,?,?)",
                        [("https://site%d.example/" % i, i, "MARKER-top-" + "t" * 1500) for i in range(n_rows)])
        con.execute("COMMIT")
        before = db.read_bytes()
        con.execute("PRAGMA cache_size=2")
        con.execute("BEGIN")
        con.execute("UPDATE top_sites SET title = 'CHANGED' || title, url_rank = url_rank + 1000")
        mid = db.read_bytes()
        journal = Path(str(db) + "-journal")
        final_path = Path(final_path)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(db, final_path)
        shutil.copyfile(journal, str(final_path) + "-journal")
        con.execute("ROLLBACK")
        con.close()
        return mid != before and journal.exists()
    finally:
        shutil.rmtree(work)


def build_raw(root):
    """Build a synthetic RUN/raw tree. Returns facts the tests check against."""
    raw = Path(root) / "raw"
    ud = raw / "Arc" / "User Data"
    d = ud / "Default"
    p2 = ud / "Profile 2"
    outside = Path(root) / "outside"
    outside.mkdir(parents=True)
    (ud).mkdir(parents=True)
    (ud / "Local State").write_text(json.dumps({"profile": {"info_cache": {
        "Default": {"name": "MARKER-person"}, "Profile 2": {"name": "MARKER-p2"}, "../escape": {}}}}))

    # --- Default / History
    urls = [
        (1, "https://example.com/a", XSS_TITLE, 10, 3, T3, 0),
        (2, "https://example.com/hidden-frame", "MARKER-hidden", 1, 0, T1, 1),
        (3, "https://www.search.example/search?q=MARKER-one", "MARKER-one - Searcher Search", 2, 0, T2, 0),
        (4, "https://one.example/", "ONE\u2028line MARKER", 7, 5, T4, 0),
        (6, "https://nulltitle.example/", None, 0, 0, T1, 0),
    ]
    visits = [
        # id, url, time, from_visit, transition, duration, opener
        (1, 1, T3, 0, 0x30000001, 2_500_000, 0),                  # TYPED | CHAIN_START | CHAIN_END
        (2, 4, T4, 1, 0xA0000000 - 2 ** 32, 0, 0),                 # LINK | CHAIN_END | SERVER_REDIRECT (signed)
        (3, 3, T2, 0, 0x30000005, 0, 1),                           # GENERATED, opened from visit 1
        (4, 2, T1, 0, 3, 0, 0),                                    # AUTO_SUBFRAME
        (5, 1, T1 + 1, 0, 0x00400000, 0, 0),                       # LINK + an unknown qualifier bit
    ]
    make_db(d / "History", HISTORY_SQL, [
        ("INSERT INTO urls VALUES (?,?,?,?,?,?,?)", urls),
        ("INSERT INTO urls VALUES (5,'https://bad.example/',CAST(? AS TEXT),1,0,?,0)", [(b"\xffbad\x00MARKER", T1)]),
        ("INSERT INTO visits (id,url,visit_time,from_visit,transition,visit_duration,opener_visit) "
         "VALUES (?,?,?,?,?,?,?)", visits),
        ("INSERT INTO keyword_search_terms VALUES (?,?,?,?)",
         [(2, 3, "MARKER-one", "marker-one"), (99, 1, "<b>MARKER-term</b>", "marker-term")]),
        ("INSERT INTO downloads (id,guid,current_path,target_path,start_time,received_bytes,total_bytes,state,"
         "danger_type,interrupt_reason,hash,end_time,opened,last_access_time,transient,referrer,site_url,"
         "embedder_download_data,tab_url,tab_referrer_url,http_method,by_ext_id,by_ext_name,etag,last_modified,"
         "mime_type,original_mime_type,by_web_app_id) VALUES "
         "(1,'g','/tmp/x','/Volumes/Data/x/Downloads/MARKER.pdf',?,1000,1000,1,0,0,X'',?,1,0,0,"
         "'https://ref.example/','', '', 'https://tab.example/','','GET','','','','','application/pdf','application/pdf','')",
         [(T2, T2 + 5_000_000)]),
        ("INSERT INTO downloads_url_chains VALUES (?,?,?)",
         [(1, 0, "http://a.example/redirect"), (1, 1, "https://a.example/MARKER.pdf")]),
    ], version=70)
    # A History-journal that is present but NOT hot (all zero header), like the real copy.
    (d / "History-journal").write_bytes(b"\x00" * 4096)

    # --- Default / Web Data, Account Web Data
    make_db(d / "Web Data", WEB_DATA_SQL, [
        ("INSERT INTO keywords (id,short_name,keyword,favicon_url,url,safe_for_autoreplace,date_created,"
         "usage_count,prepopulate_id,created_by_policy,sync_guid,last_visited,is_active,starter_pack_id) "
         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
             (2, "Searcher", "search.example", "", "https://www.search.example/search?q={searchTerms}", 1, T1, 5, 1, 0,
              "guid-searcher", T3, 1, 0),
             (3, "MARKER-site <i>", "gh", "", "https://codehub.example/search?q={searchTerms}", 0, T1, 2, 0, 0,
              "guid-gh", 0, 1, 0),
             (4, "Auto", "auto.example", "", "https://auto.example/?q={searchTerms}", 1, T1, 0, 0, 0,
              "guid-auto", 0, 0, 0),
         ]),
        ("INSERT INTO autofill VALUES (?,?,?,?,?,?)",
         [("email", "MARKER-mail-value", "marker-mail-value", 1_700_000_000, 1_710_000_000, 3)]),
        ("INSERT INTO autocomplete VALUES (?,?,?,?,?,?,?,?)",
         [("name", "Your name", "your name", "MARKER-name", "marker-name", 1_700_000_000, 0, 1)]),
        ("INSERT INTO addresses VALUES (?,?,?,?,?,?,?,?)",
         [("addr-1", 4, 1_710_000_000, 1_700_000_000, "en", "", 0, 0)]),
        ("INSERT INTO address_type_tokens (guid,type,value) VALUES (?,?,?)",
         [("addr-1", 7, "MARKER Test Person"), ("addr-1", 33, "MARKER-city"), ("addr-1", 999, "MARKER-x")]),
        ("INSERT INTO credit_cards (guid,name_on_card,card_number_encrypted) VALUES (?,?,?)",
         [("cc-1", "MARKER", b"\x01\x02")]),
        ("INSERT INTO masked_credit_cards (id,name_on_card,last_four) VALUES (?,?,?)", [("m-1", "MARKER", "1234")]),
        ("INSERT INTO autofill_ai_entities VALUES (?,?,?,?,?,?)", [("e-1", "passport", "", 0, 0, "")]),
    ], version=161)
    make_db(d / "Account Web Data", ACCOUNT_WEB_DATA_SQL, [
        ("INSERT INTO credit_cards (guid,name_on_card) VALUES (?,?)", [("cc-2", "MARKER")])], version=161)

    # --- Default / Shortcuts, Predictor, Top Sites (hot journal)
    make_db(d / "Shortcuts", SHORTCUTS_SQL, [
        ("INSERT INTO omni_box_shortcuts (id,text,fill_into_edit,url,contents,description,last_access_time,"
         "number_of_hits) VALUES (?,?,?,?,?,?,?,?)", [
             ("s1", "MARKER-gh", "codehub.example", "https://codehub.example/", "codehub.example", "CodeHub", T4, 4),
             ("s2", "<i>MARKER</i>", "x", "https://x.example/", "x", "", T1, 1)])], version=2)
    make_db(d / "Network Action Predictor", PREDICTOR_SQL, [
        ("INSERT INTO network_action_predictor VALUES (?,?,?,?,?)",
         [("p1", "MARKER-on", "https://one.example/", 6, 1)])])
    spilled = make_hot_journal_top_sites(d / "Top Sites", 300)

    # --- Default / counts-only databases
    make_db(d / "Login Data", LOGINS_SQL, [
        ("INSERT INTO logins (origin_url,username_value,password_value,signon_realm,date_created,"
         "blacklisted_by_user,scheme) VALUES (?,?,?,?,?,?,0)", [
             ("https://a.example/", "MARKER-user", b"v10secret", "https://a.example/", T1, 0),
             ("https://b.example/", "MARKER-user", b"v10secret", "https://b.example/", T1, 0),
             ("https://never.example/", "", b"", "https://never.example/", T1, 1)])], version=43)
    make_db(d / "Login Data For Account", LOGINS_SQL, [
        ("INSERT INTO logins (origin_url,username_value,password_value,signon_realm,date_created,"
         "blacklisted_by_user,scheme) VALUES (?,?,?,?,?,?,0)",
         [("https://c.example/", "MARKER-user", b"v10secret", "https://c.example/", T1, 0)])], version=43)
    cookie_rows = [(T1, h, "", "n%d" % i, "", b"v10x", "/", 0, 1, 1, T1, 0, 0, 1, -1, 2, 443, T1, 1, 0)
                   for i, h in enumerate([".a.example", ".a.example", "b.example", ".c.example"])]
    make_db(d / "Cookies", COOKIES_SQL, [("INSERT INTO cookies VALUES (%s)" % ",".join("?" * 20), cookie_rows)],
            version=24)
    (d / "Cookies-journal").write_bytes(b"")

    # --- Default / Preferences, Secure Preferences, Extensions
    a_id, b_id, c_id, d_id, e_id, f_id = (ch * 32 for ch in "abcdef")
    (d / "Preferences").write_text(json.dumps({
        "default_search_provider": {"guid": "guid-searcher"}, "extensions": {"pinned_extensions": []}}))
    (d / "Secure Preferences").write_text(json.dumps({"extensions": {"settings": {
        a_id: {"location": 1, "from_webstore": True, "disable_reasons": [], "path": a_id + "/1.0_0",
               "first_install_time": str(T2),
               "manifest": {"name": "__MSG_appName__", "version": "1.0", "default_locale": "en",
                            "update_url": "https://clients2.google.com/service/update2/crx"}},
        b_id: {"location": 5, "from_webstore": False, "path": "/Applications/Arc.app/Contents/x",
               "manifest": {"name": "MARKER builtin", "version": "2"}},
        c_id: {"location": 1, "from_webstore": False, "disable_reasons": [1, 8388608], "path": c_id + "/3_0",
               "manifest": {"name": "MARKER disabled", "version": "3",
                            "update_url": "https://clients2.google.com/service/update2/crx"}},
        d_id: {"commands": {}},
        e_id: {"location": 4, "path": "/Volumes/Data/x/dev/MARKER-ext", "from_webstore": False,
               "manifest": {"name": "MARKER dev", "version": "0.1",
                            "update_url": "https://clients2.google.com/service/update2/crx"}},
        f_id: {"location": 1, "state": 0, "disable_reasons": 0, "from_webstore": True,
               "manifest": {"name": "MARKER old", "version": "9"}},
    }}}))
    loc = d / "Extensions" / a_id / "1.0_0" / "_locales" / "en"
    loc.mkdir(parents=True)
    (loc / "messages.json").write_text(json.dumps({"appName": {"message": "Resolved <MARKER-Name>"}}))

    # --- Default / Bookmarks
    (d / "Bookmarks").write_text(json.dumps({"version": 1, "roots": {
        "bookmark_bar": {"type": "folder", "name": "Bookmarks bar", "date_added": str(T1), "children": [
            {"type": "folder", "name": "F <1> MARKER", "date_added": str(T1), "date_modified": str(T2), "children": [
                {"type": "url", "name": '<img src=x onerror=alert(1)> MARKER', "url": "javascript:alert(1)",
                 "date_added": str(T2)},
                {"type": "url", "name": "B & MARKER", "url": 'https://example.com/b?x="1"&y=<2>', "date_added": str(T3)},
            ]}]},
        "other": {"type": "folder", "name": "Other bookmarks", "children": []},
        "synced": {"type": "folder", "name": "Mobile bookmarks", "children": [
            {"type": "url", "name": "M MARKER", "url": "https://m.example/", "date_added": "0"}]},
    }}))
    (d / "AccountBookmarks").write_text(json.dumps({"version": 1, "roots": {
        "bookmark_bar": {"type": "folder", "children": []}}}))

    # --- Profile 2: older schema, Network/Cookies, a symlink trap
    make_db(p2 / "History", HISTORY_OLD_SQL, [
        ("INSERT INTO urls VALUES (?,?,?,?,?,?)",
         [(1, "https://p2.example/", "MARKER-p2-title", 4, 2, T5), (2, "https://p2b.example/", "", 1, 0, T1)]),
        ("INSERT INTO visits VALUES (?,?,?,?,?)", [(1, 1, T5, 0, 1)]),
        ("INSERT INTO keyword_search_terms VALUES (?,?,?)", [(1, 1, "MARKER-p2-search")]),
    ], version=40)
    make_db(p2 / "Web Data", """CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
        CREATE TABLE keywords (id INTEGER PRIMARY KEY, short_name VARCHAR, keyword VARCHAR, url VARCHAR,
        usage_count INTEGER, date_created INTEGER);""", [
        ("INSERT INTO keywords VALUES (?,?,?,?,?,?)", [(1, "Old engine", "old", "https://old.example/?q=%s", 1, 1_600_000_000)])],
        version=90)
    make_db(p2 / "Network" / "Cookies", COOKIES_SQL, [
        ("INSERT INTO cookies VALUES (%s)" % ",".join("?" * 20),
         [(T1, h, "", "n", "", b"", "/", 0, 1, 1, T1, 0, 0, 1, -1, 2, 443, T1, 1, 0) for h in ("x.example", "y.example")])],
        version=24)
    (p2 / "Bookmarks").write_text(json.dumps({"roots": {"bookmark_bar": {"type": "folder", "children": [
        {"type": "url", "name": "P2 MARKER", "url": "https://p2.example/"}]}}}))
    (p2 / "Preferences").write_text("{not json")
    make_db(outside / "Shortcuts", SHORTCUTS_SQL, [
        ("INSERT INTO omni_box_shortcuts (id,text,url,number_of_hits) VALUES (?,?,?,?)",
         [("o", "MARKER-outside", "https://outside.example/", 99)])], version=2)
    os.symlink(outside / "Shortcuts", p2 / "Shortcuts")

    # --- Profile 3: a symlinked profile folder pointing outside raw (must be ignored)
    o3 = outside / "p3"
    make_db(o3 / "History", HISTORY_SQL, [("INSERT INTO urls VALUES (?,?,?,?,?,?,?)",
                                           [(1, "https://outside.example/", "MARKER-outside", 1, 0, T1, 0)])], version=70)
    os.symlink(o3, ud / "Profile 3")

    return {"raw": raw, "spilled": spilled}


def snapshot(root):
    """(relative path -> (sha256, mode, mtime_ns)) for every entry, symlinks as links."""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for nm in dirnames + filenames:
            p = Path(dirpath) / nm
            rel = str(p.relative_to(root))
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                snap[rel] = ("link", os.readlink(p), st.st_mtime_ns)
            elif stat.S_ISREG(st.st_mode):
                snap[rel] = (hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mode, st.st_mtime_ns)
            else:
                snap[rel] = ("dir", st.st_mode, st.st_mtime_ns)
    return snap


def set_writable(root, writable):
    for dirpath, dirnames, filenames in os.walk(root):
        for nm in dirnames + filenames + [""]:
            p = Path(dirpath) / nm if nm else Path(dirpath)
            if p.is_symlink():
                continue
            m = os.stat(p).st_mode
            os.chmod(p, (m | stat.S_IWUSR) if writable else (m & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)))


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    if sys.version_info >= (3, 11):
        return list(csv.DictReader(io.StringIO(text, newline="")))
    # Python before 3.11 cannot parse a NUL inside a CSV field; the export keeps titles as they are.
    rows = list(csv.DictReader(io.StringIO(text.replace("\x00", "\ue000"), newline="")))
    return [{k: v.replace("\ue000", "\x00") if isinstance(v, str) else v for k, v in r.items()} for r in rows]


def ts(iso):
    return datetime.datetime.fromisoformat(iso).timestamp()


class _Links(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs, self.texts, self.h3, self.scripts, self._in_a, self._in_h3 = [], [], [], 0, False, False

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.hrefs.append(dict(attrs).get("href"))
            self._in_a = True
            self.texts.append("")
        elif tag == "h3":
            self._in_h3 = True
            self.h3.append("")
        elif tag in ("script", "img", "i", "b"):
            self.scripts += 1

    def handle_endtag(self, tag):
        if tag == "a":
            self._in_a = False
        elif tag == "h3":
            self._in_h3 = False

    def handle_data(self, data):
        if self._in_a:
            self.texts[-1] += data
        elif self._in_h3:
            self.h3[-1] += data


class ChromiumExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="arc-chromium-test-"))
        facts = build_raw(cls.tmp)
        cls.raw = facts["raw"]
        cls.spilled = facts["spilled"]
        set_writable(cls.raw, False)
        cls.before = snapshot(cls.raw)
        cls.scratch = cls.tmp / "scratch"
        cls.scratch.mkdir(mode=0o700)
        cls.out = cls.tmp / "out"
        cls.out.mkdir()
        cls.res = ac.run(cls.raw, cls.scratch, cls.out)

    @classmethod
    def tearDownClass(cls):
        set_writable(cls.tmp, True)
        shutil.rmtree(cls.tmp)

    # --- safety -------------------------------------------------------------

    def test_raw_unchanged_and_scratch_clean(self):
        self.assertEqual(snapshot(self.raw), self.before)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_outputs_private(self):
        for p in self.out.rglob("*"):
            if p.is_file():
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)

    def test_hot_journal_rolled_back(self):
        if not self.spilled:
            self.skipTest("this SQLite did not spill pages, so the fixture has no hot journal")
        rows = read_csv(self.out / "top-sites.csv")
        self.assertEqual(len(rows), 300)
        self.assertFalse(any(r["title"].startswith("CHANGED") for r in rows))
        self.assertEqual(rows[0]["rank"], "1")
        notes = " ".join(self.res["notes"])
        self.assertIn("Default/Top Sites: schema version 5; its -journal", notes)
        self.assertIn("was hot and SQLite rolled it back", notes)
        self.assertIn("Default/History: schema version 70; its -journal (4096 bytes) was not hot", notes)

    def test_symlinks_ignored(self):
        self.assertEqual(self.res["counts"]["profiles"], 2)
        self.assertNotIn("Profile 3", " ".join(self.res["notes"][:1]))
        self.assertEqual(self.res["counts"]["shortcuts"], 2)
        for p in self.out.rglob("*"):
            if p.is_file():
                data = p.read_bytes()
                if p.suffix == ".gz":
                    data = gzip.decompress(data)
                self.assertNotIn(b"outside.example", data, p.name)

    # --- contract -----------------------------------------------------------

    def test_result_shape_and_counts(self):
        r = self.res
        self.assertEqual(set(r), {"counts", "find", "not_exported", "notes"})
        required = ["profiles", "history_urls", "visits", "searches", "shortcuts", "predictor_rows",
                    "typed_urls", "top_sites", "search_engines", "extensions", "chromium_bookmarks",
                    "downloads", "autofill_entries", "addresses", "saved_logins", "never_save_sites",
                    "cookies", "cookie_sites", "credit_cards"]
        c = r["counts"]
        for k in required:
            self.assertIn(k, c)
            self.assertIsInstance(c[k], int)
        expect = {"profiles": 2, "history_urls": 8, "hidden_urls": 1, "visits": 6, "visits_typed_core": 2,
                  "searches": 3, "searches_engine_unknown": 1, "shortcuts": 2, "predictor_rows": 1,
                  "typed_urls": 3, "top_sites": 300, "search_engines": 4, "search_engines_active": 2,
                  "extensions": 4, "extensions_builtin": 1, "extensions_leftover": 1,
                  "chromium_bookmarks": 4, "chromium_bookmark_folders": 4, "downloads": 1,
                  "autofill_entries": 2, "addresses": 1, "autofill_ai_entities": 1, "saved_logins": 3,
                  "saved_logins_account_store": 1, "never_save_sites": 1, "cookies": 6, "cookie_sites": 5,
                  "credit_cards": 3, "safari_history_entries": 8, "safari_history_skipped": 0,
                  "find_records": 13}
        for k, v in expect.items():
            self.assertEqual(c[k], v, k)
        for x in r["not_exported"] + r["notes"]:
            self.assertIsInstance(x, str)
            self.assertNotIn("MARKER", x)
            self.assertNotIn("example", x)

    def test_find_records(self):
        f = self.res["find"]
        kinds = {}
        for rec in f:
            self.assertEqual(set(rec), {"kind", "title", "url", "where", "when", "score"})
            self.assertIsInstance(rec["score"], (int, float))
            kinds[rec["kind"]] = kinds.get(rec["kind"], 0) + 1
            if rec["when"]:
                ts(rec["when"])
        self.assertEqual(kinds, {"history": 7, "search": 3, "typed": 3})
        urls = [x["url"] for x in f]
        self.assertNotIn("https://example.com/hidden-frame", urls)
        a = [x for x in f if x["kind"] == "history" and x["url"] == "https://example.com/a"][0]
        self.assertEqual(a["score"], 10 + 5 * 3)
        self.assertEqual(a["title"], XSS_TITLE)
        self.assertEqual(ts(a["when"]), unix_of_chrome(T3))
        self.assertIn("typed 3 times", a["where"])
        s = [x for x in f if x["kind"] == "search" and x["title"] == "MARKER-one"][0]
        self.assertEqual(s["url"], "https://www.search.example/search?q=MARKER-one")
        self.assertIn("Searcher", s["where"])
        t = [x for x in f if x["kind"] == "typed" and x["title"] == "MARKER-on"][0]
        self.assertEqual((t["url"], t["score"]), ("https://one.example/", 30))

    # --- files --------------------------------------------------------------

    def test_history_csv(self):
        rows = read_csv(self.out / "history.csv")
        self.assertEqual(len(rows), 8)
        self.assertEqual(list(rows[0]), ["url", "title", "visit_count", "typed_count", "last_visit",
                                         "hidden", "profile"])
        by = {r["url"]: r for r in rows}
        self.assertEqual(by["https://example.com/a"]["title"], XSS_TITLE)
        self.assertEqual(by["https://one.example/"]["title"], "ONE\u2028line MARKER")
        self.assertIn("\ufffd", by["https://bad.example/"]["title"])
        self.assertIn("\x00", by["https://bad.example/"]["title"])
        self.assertEqual(by["https://example.com/hidden-frame"]["hidden"], "1")
        self.assertEqual(by["https://nulltitle.example/"]["title"], "")
        self.assertEqual(by["https://p2.example/"]["profile"], "Profile 2")
        self.assertEqual(by["https://p2.example/"]["hidden"], "0")
        self.assertEqual(ts(by["https://p2.example/"]["last_visit"]), unix_of_chrome(T5))

    def test_visits_csv(self):
        rows = read_csv(self.out / "visits.csv")
        self.assertEqual(len(rows), 6)
        d = [r for r in rows if r["profile"] == "Default"]
        self.assertEqual([ts(r["visit_time"]) for r in d],
                         sorted((ts(r["visit_time"]) for r in d), reverse=True))
        by = {(r["url"], ts(r["visit_time"])): r for r in rows}
        v1 = by[("https://example.com/a", unix_of_chrome(T3))]
        self.assertEqual((v1["transition"], v1["transition_qualifiers"], v1["duration_seconds"]),
                         ("TYPED", "CHAIN_START|CHAIN_END", "2.500"))
        v2 = by[("https://one.example/", unix_of_chrome(T4))]
        self.assertEqual((v2["transition"], v2["transition_qualifiers"]), ("LINK", "CHAIN_END|SERVER_REDIRECT"))
        self.assertEqual(v2["from_visit_url"], "https://example.com/a")
        v3 = by[("https://www.search.example/search?q=MARKER-one", unix_of_chrome(T2))]
        self.assertEqual((v3["transition"], v3["opener_visit_url"], v3["from_visit_url"]),
                         ("GENERATED", "https://example.com/a", ""))
        v5 = [r for r in rows if r["transition_qualifiers"] == "0x00400000"]
        self.assertEqual(len(v5), 1)
        p2 = [r for r in rows if r["profile"] == "Profile 2"][0]
        self.assertEqual((p2["transition"], p2["duration_seconds"], p2["opener_visit_url"]), ("TYPED", "", ""))

    def test_searches_csv(self):
        rows = read_csv(self.out / "searches.csv")
        self.assertEqual([r["search_term"] for r in rows],
                         ["MARKER-p2-search", "<b>MARKER-term</b>", "MARKER-one"])  # newest first
        one_row = rows[2]
        self.assertEqual((one_row["normalized_term"], one_row["engine"], one_row["engine_keyword"], one_row["times_visited"]),
                         ("marker-one", "Searcher", "search.example", "2"))
        self.assertEqual(rows[1]["engine"], "")
        self.assertEqual((rows[0]["engine"], rows[0]["normalized_term"]), ("Old engine", ""))

    def test_cmd_t_csv(self):
        rows = read_csv(self.out / "cmd-t.csv")
        self.assertEqual(list(rows[0]), ac.CMD_T_HEADER)
        self.assertEqual([(r["source"], r["hits"] or r["typed_count"]) for r in rows], [
            ("Network Action Predictor", "6"), ("History typed URLs", "5"), ("Shortcuts", "4"),
            ("History typed URLs", "3"), ("History typed URLs", "2"), ("Shortcuts", "1")])
        sc = rows[2]
        self.assertEqual((sc["typed_text"], sc["fill_into_edit"], sc["url"], sc["description"]),
                         ("MARKER-gh", "codehub.example", "https://codehub.example/", "CodeHub"))
        self.assertEqual(ts(sc["last_used"]), unix_of_chrome(T4))
        self.assertEqual(rows[0]["misses"], "1")

    def test_search_engines_csv(self):
        rows = read_csv(self.out / "search-engines.csv")
        by = {r["name"]: r for r in rows}
        g = by["Searcher"]
        self.assertEqual((g["active"], g["created_by"], g["default_engine"], g["usage_count"]),
                         ("yes", "built-in (prepopulated)", "yes", "5"))
        self.assertEqual(ts(g["last_visited"]), unix_of_chrome(T3))
        self.assertEqual(by["MARKER-site <i>"]["created_by"], "added by the user or by Arc")
        self.assertEqual(by["Auto"]["created_by"], "auto-added from a site")
        self.assertEqual(by["Auto"]["active"], "not set (auto-added)")
        old = by["Old engine"]
        self.assertEqual((old["active"], old["profile"]), ("", "Profile 2"))
        self.assertEqual(ts(old["date_created"]), 1_600_000_000)
        self.assertEqual(rows[0]["active"], "yes")

    def test_extensions_csv(self):
        rows = read_csv(self.out / "extensions.csv")
        by = {r["id"][0]: r for r in rows}
        a = by["a"]
        self.assertEqual((a["kind"], a["name"], a["enabled"], a["from_web_store"]),
                         ("user", "Resolved <MARKER-Name>", "yes", "yes"))
        self.assertEqual(a["store_link"], "https://chromewebstore.google.com/detail/" + "a" * 32)
        self.assertEqual(ts(a["installed"]), unix_of_chrome(T2))
        self.assertEqual((by["b"]["kind"], by["b"]["store_link"]), ("built-in", ""))
        self.assertEqual(by["b"]["install_location"], "component (part of the browser)")
        self.assertEqual((by["c"]["enabled"], by["c"]["disable_reasons"]),
                         ("no", "turned off by the user; unsupported manifest version"))
        self.assertTrue(by["c"]["store_link"])
        self.assertEqual(by["d"]["kind"], "leftover (no manifest)")
        self.assertEqual((by["e"]["store_link"], by["e"]["unpacked_path"]), ("", "/Volumes/Data/x/dev/MARKER-ext"))
        self.assertEqual(by["f"]["enabled"], "no")
        self.assertEqual([r["kind"] for r in rows][-2:], ["built-in", "leftover (no manifest)"])

    def test_downloads_autofill_addresses(self):
        d = read_csv(self.out / "downloads.csv")[0]
        self.assertEqual((d["url"], d["original_url"], d["state"], d["total_bytes"], d["opened"]),
                         ("https://a.example/MARKER.pdf", "http://a.example/redirect", "complete", "1000", "yes"))
        self.assertEqual(ts(d["end_time"]) - ts(d["start_time"]), 5)
        af = read_csv(self.out / "autofill.csv")
        self.assertEqual(len(af), 2)
        e = [r for r in af if r["table"] == "autofill"][0]
        self.assertEqual((e["field_name"], e["value"], e["count"]), ("email", "MARKER-mail-value", "3"))
        self.assertEqual((ts(e["first_used"]), ts(e["last_used"])), (1_700_000_000, 1_710_000_000))
        lab = [r for r in af if r["table"] == "autocomplete"][0]
        self.assertEqual((lab["label"], lab["last_used"]), ("Your name", ""))
        ad = read_csv(self.out / "addresses.csv")
        self.assertEqual(len(ad), 1)
        self.assertEqual((ad[0]["full_name"], ad[0]["city"], ad[0]["field_999"], ad[0]["use_count"]),
                         ("MARKER Test Person", "MARKER-city", "MARKER-x", "4"))
        self.assertEqual(list(ad[0])[:2], ["full_name", "city"])

    def test_bookmarks_html(self):
        text = (self.out / "chromium-bookmarks.html").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("<!DOCTYPE NETSCAPE-Bookmark-file-1>"))
        self.assertIn("Content-Security-Policy", text)
        self.assertNotIn("<img", text)
        self.assertNotIn("<1>", text)
        p = _Links()
        p.feed(text)
        self.assertEqual(p.scripts, 0)
        self.assertEqual(p.hrefs, ["javascript:alert(1)", 'https://example.com/b?x="1"&y=<2>', "https://m.example/"])
        self.assertEqual(p.texts[0], "<img src=x onerror=alert(1)> MARKER")
        self.assertEqual(p.h3, ["Bookmarks bar", "F <1> MARKER", "Mobile bookmarks"])
        self.assertIn('PERSONAL_TOOLBAR_FOLDER="true"', text)
        self.assertIn('ADD_DATE="%d"' % unix_of_chrome(T3), text)
        self.assertEqual(text.count("<DL><p>"), text.count("</DL><p>"))
        self.assertTrue((self.out / "chromium-bookmarks-Profile-2.html").is_file())

    def test_safari_history_json(self):
        doc = json.loads((self.out / "for-safari" / "History.json").read_text(encoding="utf-8"))
        self.assertEqual(set(doc), {"metadata", "history"})
        m = doc["metadata"]
        self.assertEqual(set(m), {"browser_name", "browser_version", "data_type", "export_time_usec", "schema_version"})
        self.assertEqual(m["data_type"], "history")
        self.assertIsInstance(m["export_time_usec"], int)
        h = {e["url"]: e for e in doc["history"]}
        self.assertEqual(len(h), 6)                           # every URL, hidden included
        a = h["https://example.com/a"]
        self.assertEqual((a["title"], a["time_usec"], a["visit_count"], a["visits_count"]),
                         (XSS_TITLE, T3 - ac.CHROME_US_1970, 10, 10))
        self.assertNotIn("title", h["https://nulltitle.example/"])
        self.assertEqual(h["https://nulltitle.example/"]["visit_count"], 1)   # clamped to >= 1
        for e in doc["history"]:
            self.assertIsInstance(e["time_usec"], int)
            self.assertGreaterEqual(e["visits_count"], 1)
        p2 = json.loads((self.out / "for-safari" / "History - Profile 2.json").read_text(encoding="utf-8"))
        self.assertEqual(len(p2["history"]), 2)

    def test_no_empty_files_and_names(self):
        names = sorted(str(p.relative_to(self.out)) for p in self.out.rglob("*") if p.is_file())
        self.assertEqual(names, sorted([
            "addresses.csv", "autofill.csv", "chromium-bookmarks-Profile-2.html", "chromium-bookmarks.html",
            "cmd-t.csv", "downloads.csv", "extensions.csv", "for-safari/History - Profile 2.json",
            "for-safari/History.json", "history.csv", "search-engines.csv", "searches.csv", "top-sites.csv",
            "visits.csv"]))


class GzipAndCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="arc-chromium-test2-"))
        self.raw = build_raw(self.tmp)["raw"]
        set_writable(self.raw, False)

    def tearDown(self):
        set_writable(self.tmp, True)
        shutil.rmtree(self.tmp)

    def test_visits_gzip_switch(self):
        out = self.tmp / "out"
        out.mkdir()
        scratch = self.tmp / "s"
        scratch.mkdir(mode=0o700)
        old = ac.VISITS_GZ_LIMIT
        ac.VISITS_GZ_LIMIT = 10
        try:
            res = ac.run(self.raw, scratch, out)
        finally:
            ac.VISITS_GZ_LIMIT = old
        self.assertFalse((out / "visits.csv").exists())
        with gzip.open(out / "visits.csv.gz", "rt", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 6)
        self.assertTrue(any("visits.csv.gz" in n for n in res["notes"]))
        self.assertTrue(any("visits.csv.gz" in n and n.startswith("Files written") for n in res["notes"]))

    def test_cli_prints_no_values(self):
        out = self.tmp / "cli-out"
        out.mkdir()
        before = snapshot(self.raw)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ac.main(["arc_chromium.py", str(self.raw), str(out)])
        self.assertEqual(rc, 0)
        printed = buf.getvalue()
        self.assertIn('"history_urls": 8', printed)
        for marker in ("MARKER", "example", "city", "Searcher", "codehub", "javascript", "/Volumes/Data/x"):
            self.assertNotIn(marker, printed)
        self.assertEqual(snapshot(self.raw), before)
        # Its scratch folder sat next to the output folder (not in the system's temp folder) and is gone.
        self.assertEqual([p.name for p in out.parent.iterdir() if p.name.startswith(ac.SCRATCH_PREFIX)], [])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ac.main(["arc_chromium.py", str(self.raw), str(self.raw / "Arc")]), 2)
        self.assertIn("inside raw", err.getvalue())


class HelperTest(unittest.TestCase):
    def test_times(self):
        self.assertEqual(ac.iso_chrome(0), "")
        self.assertEqual(ac.iso_chrome(None), "")
        self.assertEqual(ac.iso_chrome(5), "")                    # before 1970
        self.assertEqual(ts(ac.iso_chrome(T2)), unix_of_chrome(T2))
        self.assertEqual(ts(ac.iso_auto(1_700_000_000)), 1_700_000_000)
        self.assertEqual(ts(ac.iso_auto(1_700_000_000_000)), 1_700_000_000)
        self.assertEqual(ts(ac.iso_auto(1_700_000_000_000_000)), 1_700_000_000)
        self.assertEqual(ts(ac.iso_auto(T2)), unix_of_chrome(T2))
        self.assertEqual(ac.iso_auto(0), "")
        self.assertEqual(ac.iso_auto("junk"), "")
        self.assertEqual(ac.iso_unix(-5), "")
        self.assertEqual(ac.iso_unix(10 ** 13), "")
        iso = ac.iso_chrome(T2)
        self.assertRegex(iso, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")

    def test_disable_reasons(self):
        self.assertEqual(ac.decode_disable_reasons([]), "")
        self.assertEqual(ac.decode_disable_reasons(None), "")
        self.assertEqual(ac.decode_disable_reasons(0), "")
        self.assertEqual(ac.decode_disable_reasons([2]), "permissions increased")
        self.assertEqual(ac.decode_disable_reasons(1 | (1 << 23)), "turned off by the user; unsupported manifest version")
        self.assertEqual(ac.decode_disable_reasons([1 << 29]), "reason %d" % (1 << 29))
        self.assertEqual(ac.decode_disable_reasons(["x", True]), "")

    def test_transitions(self):
        self.assertEqual(ac.decode_transition(0x30000001), ("TYPED", "CHAIN_START|CHAIN_END"))
        self.assertEqual(ac.decode_transition(-2147483648 + 0x08000000 + 8), ("RELOAD", "FROM_API|SERVER_REDIRECT"))
        self.assertEqual(ac.decode_transition(0x0200000A), ("KEYWORD_GENERATED", "FROM_ADDRESS_BAR"))
        self.assertEqual(ac.decode_transition(0x0F), ("CORE_15", ""))
        self.assertEqual(ac.decode_transition(None), ("", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
