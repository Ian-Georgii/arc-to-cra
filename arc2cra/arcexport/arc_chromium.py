#!/usr/bin/env python3
"""Export the Chromium profile databases in a read-only copy of Arc's data.

Part of arc2cra (copy --readable).

Module contract (used by the integrator):
    run(raw, scratch, out) -> {"counts": {...}, "find": [...], "not_exported": [...], "notes": [...]}

What it reads: <raw>/Arc/User Data/<Default | Profile N>/ only (History, Web Data,
Account Web Data, Shortcuts, Network Action Predictor, Top Sites, Bookmarks,
AccountBookmarks, Preferences, Secure Preferences, Extensions/*/_locales, and a
COUNT(*) of Login Data, Login Data For Account and Cookies).

Safety rules it keeps:
  * Never writes into <raw>. Each SQLite database, with any -journal/-wal/-shm
    side file, is copied into a private 0700 folder under <scratch>, made
    writable and opened read-write there, so SQLite rolls back a hot journal on
    the copy. The copy is deleted as soon as that database is done.
  * Refuses symlinks and anything that resolves outside <raw>.
  * Cookies, logins and payment cards: counts only, nothing decrypted.
  * Standard library only, no network modules, no subprocesses.
  * Prints counts and schema facts only; never a URL, title or other value.
"""

import csv
import datetime
import gzip
import html
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


def _is_relative_to(p, root):
    """Path.is_relative_to, which Python 3.8 lacks."""
    try:
        Path(p).relative_to(root)
        return True
    except ValueError:
        return False


#: Name start of a scratch folder. It always sits inside the dated copy folder, next to raw/.
SCRATCH_PREFIX = ".arc2cra-scratch-"


def make_scratch(parent):
    """A new private (0700) scratch folder inside `parent`. Never in the system's temporary folder: the
    scratch holds copies of databases, and a crash must not leave them outside the folder you chose."""
    p = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=str(parent)))
    os.chmod(str(p), 0o700)
    return p


# --------------------------------------------------------------------------
# Constants

VISITS_GZ_LIMIT = 250 * 1000 * 1000          # "about 250 MB": above this, visits.csv.gz
FIND_URL_MAX = 8192                          # longer URLs (data: etc.) stay out of find records
JSON_MAX_BYTES = 256 * 1024 * 1024           # refuse absurdly large JSON files
WINDOWS_EPOCH_DELTA_S = 11_644_473_600       # 1601-01-01 -> 1970-01-01, seconds
CHROME_US_1970 = WINDOWS_EPOCH_DELTA_S * 1_000_000
MAX_UNIX_S = 253_402_300_799                 # 9999-12-31T23:59:59Z

# Safari "History.json" (see notes for sources and what is Assumed).
SAFARI_BROWSER_NAME = "Safari"
SAFARI_BROWSER_VERSION = "18.2"
SAFARI_SCHEMA_VERSION = 1

STORE_URL = "https://chromewebstore.google.com/detail/"
GOOGLE_UPDATE_HOST = "clients2.google.com/service/update2/crx"
EXT_ID_RE = re.compile(r"[a-p]{32}")
PROFILE_DIR_RE = re.compile(r"Profile \d+")

# ui/base/page_transition_types.h (Chromium source).
TRANSITION_CORE = {
    0: "LINK", 1: "TYPED", 2: "AUTO_BOOKMARK", 3: "AUTO_SUBFRAME",
    4: "MANUAL_SUBFRAME", 5: "GENERATED", 6: "AUTO_TOPLEVEL", 7: "FORM_SUBMIT",
    8: "RELOAD", 9: "KEYWORD", 10: "KEYWORD_GENERATED",
}
TRANSITION_QUALIFIERS = (
    (0x00800000, "BLOCKED"),
    (0x01000000, "FORWARD_BACK"),
    (0x02000000, "FROM_ADDRESS_BAR"),
    (0x04000000, "HOME_PAGE"),
    (0x08000000, "FROM_API"),
    (0x10000000, "CHAIN_START"),
    (0x20000000, "CHAIN_END"),
    (0x40000000, "CLIENT_REDIRECT"),
    (0x80000000, "SERVER_REDIRECT"),
)
_KNOWN_QUAL_BITS = 0
for _bit, _ in TRANSITION_QUALIFIERS:
    _KNOWN_QUAL_BITS |= _bit

# components/history/core/browser/download_constants.h
DOWNLOAD_STATE = {0: "in progress", 1: "complete", 2: "cancelled", 3: "interrupted (old)", 4: "interrupted"}
DOWNLOAD_DANGER = {
    0: "", 1: "dangerous file", 2: "dangerous URL", 3: "dangerous content",
    4: "maybe dangerous content", 5: "uncommon content", 6: "user validated",
    7: "dangerous host", 8: "potentially unwanted", 9: "allowlisted by policy",
}

# extensions/common/mojom/manifest.mojom ManifestLocation
EXT_LOCATION = {
    0: "invalid", 1: "internal (user or store install)", 2: "external (prefs)",
    3: "external (registry)", 4: "unpacked (loaded from a folder)",
    5: "component (part of the browser)", 6: "external (prefs, update URL)",
    7: "external policy (download)", 8: "command line", 9: "external policy",
    10: "external component",
}
EXT_BUILTIN_LOCATIONS = {5, 10}
EXT_NOT_FROM_STORE_LOCATIONS = {4, 8}      # unpacked, --load-extension: id comes from the path

# extensions/browser/disable_reason.h (Chromium source). Prefs keep
# either a list of these values (newer) or one int bitmask (older); both decode here.
EXT_DISABLE_REASONS = {
    1 << 0: "turned off by the user", 1 << 1: "permissions increased", 1 << 2: "reload",
    1 << 3: "unsupported requirement", 1 << 4: "sideload wipeout", 1 << 5: "unknown from sync",
    1 << 8: "install not verified", 1 << 9: "greylisted", 1 << 10: "corrupted",
    1 << 11: "remote install", 1 << 13: "external extension awaiting approval",
    1 << 14: "update required by policy", 1 << 15: "custodian approval required",
    1 << 16: "blocked by policy", 1 << 19: "reinstall", 1 << 20: "not on Safe Browsing allowlist",
    1 << 21: "not keeplisted", 1 << 22: "unpublished from the store (policy)",
    1 << 23: "unsupported manifest version", 1 << 24: "developer extension while developer mode is off",
    1 << 25: "unknown reason", 1 << 26: "failed cloud policy check", 1 << 27: "turned off by another extension",
}


def decode_disable_reasons(reasons):
    """disable_reasons pref (list of enum values, or an int bitmask) -> readable text."""
    if isinstance(reasons, bool) or reasons is None:
        return ""
    items = reasons if isinstance(reasons, list) else [reasons]
    names = []
    for v in items:
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            continue
        bit = 1
        while bit <= v:
            if v & bit:
                name = EXT_DISABLE_REASONS.get(bit, "reason %d" % bit)
                if name not in names:
                    names.append(name)
            bit <<= 1
    return "; ".join(names)

# components/search_engines/template_url_data.h
KEYWORD_ACTIVE = {0: "not set (auto-added)", 1: "yes", 2: "no (turned off)"}
KEYWORD_POLICY = {1: "policy: default search provider", 2: "policy: site search", 3: "policy: search aggregator"}

# components/autofill/core/browser/field_types.h (subset, Chromium main).
FIELD_TYPES = {
    3: "first_name", 4: "middle_name", 5: "last_name", 6: "middle_initial", 7: "full_name",
    8: "name_suffix", 9: "email", 10: "phone_number", 11: "phone_city_code",
    12: "phone_country_code", 13: "phone_city_and_number", 14: "phone",
    30: "address_line1", 31: "address_line2", 32: "apt_num", 33: "city", 34: "state",
    35: "zip", 36: "country", 60: "company", 77: "street_address", 79: "sorting_code",
    81: "dependent_locality", 83: "address_line3", 93: "phone_extension",
    103: "street_name", 104: "house_number", 105: "subpremise", 106: "other_subunit",
    107: "last_name_first", 108: "last_name_conjunction", 109: "last_name_second",
    110: "honorific_prefix", 114: "address", 115: "address_with_name", 116: "floor",
    133: "delivery_instructions", 135: "address_overflow", 136: "landmark",
    141: "admin_level2", 156: "apt", 157: "apt_type",
    163: "alternative_full_name", 164: "alternative_given_name", 165: "alternative_family_name",
}
FIELD_ORDER = [7, 110, 3, 4, 5, 8, 60, 9, 14, 10, 77, 30, 31, 83, 32, 33, 34, 35, 36]

CMD_T_HEADER = ["source", "typed_text", "fill_into_edit", "url", "title_or_contents",
                "description", "hits", "misses", "typed_count", "visit_count",
                "last_used", "profile"]


# --------------------------------------------------------------------------
# Small helpers

def _s(v):
    """Text value -> str ('' for NULL). BLOB-typed text is decoded leniently."""
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return v if isinstance(v, str) else str(v)


def _i(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def iso_unix(sec):
    """Unix seconds -> ISO 8601 in local time with offset; '' for empty or zero."""
    if sec is None:
        return ""
    try:
        sec = float(sec)
    except (TypeError, ValueError):
        return ""
    if not (0 < sec <= MAX_UNIX_S):
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(sec, datetime.timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.isoformat(timespec="seconds")


def chrome_us_to_unix_us(v):
    """Chromium time (microseconds since 1601-01-01 UTC) -> Unix microseconds, or None."""
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    if v <= CHROME_US_1970:
        return None
    return v - CHROME_US_1970


def iso_chrome(v):
    us = chrome_us_to_unix_us(v)
    return iso_unix(us / 1e6) if us is not None else ""


def iso_auto(v):
    """Web Data mixes units (keywords: microseconds since 1601; autofill: time_t).
    Decide per value by magnitude."""
    try:
        v = int(v)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    if v > CHROME_US_1970:
        return iso_chrome(v)
    if v >= 10 ** 14:
        return iso_unix(v / 1e6)       # Unix microseconds
    if v >= 10 ** 11:
        return iso_unix(v / 1e3)       # Unix milliseconds
    if v >= 10 ** 8:
        return iso_unix(v)             # Unix seconds
    return ""


_TRANSITION_CACHE = {}


def decode_transition(t):
    """Chromium page-transition bitfield -> (core name, 'QUAL|QUAL')."""
    if t is None:
        return "", ""
    t = _i(t) & 0xFFFFFFFF            # stored as signed 32-bit
    hit = _TRANSITION_CACHE.get(t)
    if hit is not None:
        return hit
    core = TRANSITION_CORE.get(t & 0xFF, "CORE_%d" % (t & 0xFF))
    quals = [name for bit, name in TRANSITION_QUALIFIERS if t & bit]
    unknown = t & 0xFFFFFF00 & ~_KNOWN_QUAL_BITS
    if unknown:
        quals.append("0x%08X" % unknown)
    res = (core, "|".join(quals))
    _TRANSITION_CACHE[t] = res
    return res


def _open_private(path, binary=False):
    """Create or truncate a file only you can read (mode 0600)."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if binary:
        return os.fdopen(fd, "wb")
    return os.fdopen(fd, "w", encoding="utf-8", errors="replace", newline="")


class CsvOut:
    """CSV with a header row; removed again on close if no rows were written."""

    def __init__(self, path, header):
        self.path = Path(path)
        self.f = _open_private(self.path)
        self.w = csv.writer(self.f)
        self.w.writerow(header)
        self.n = 0

    def row(self, values):
        self.w.writerow(values)
        self.n += 1

    def close(self):
        if self.f is None:
            return
        self.f.close()
        self.f = None
        if self.n == 0:
            self.path.unlink()


def _cols(con, table):
    try:
        return {r[1] for r in con.execute('PRAGMA table_info("%s")' % table)}
    except sqlite3.DatabaseError:
        return set()


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _c(alias, col, cols, default="NULL"):
    """Column reference if the column exists, else a constant (schema drift)."""
    return '%s."%s"' % (alias, col) if col in cols else default


def _has_index_on(con, table, col):
    for r in con.execute('PRAGMA index_list("%s")' % table):
        first = [x[2] for x in con.execute('PRAGMA index_info("%s")' % r[1])]
        if first and first[0] == col:
            return True
    return False


def _meta_version(con):
    try:
        row = con.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        return _s(row[0]) if row else ""
    except sqlite3.DatabaseError:
        return ""


def _decode_text(b):
    return b.decode("utf-8", "replace")


class Clone:
    """A private, writable copy of one SQLite database (plus side files)."""

    SIDE = ("-journal", "-wal", "-shm")

    def __init__(self, src, scratch):
        self.dir = Path(tempfile.mkdtemp(prefix="db-", dir=str(scratch)))
        os.chmod(self.dir, 0o700)
        self.path = self.dir / "db.sqlite"
        self.con = None
        try:
            self._copy(src, self.path)
            self.side = []
            for suf in self.SIDE:
                s = Path(str(src) + suf)
                if s.is_file() and not s.is_symlink():
                    self._copy(s, Path(str(self.path) + suf))
                    self.side.append(suf)
            journal = Path(str(self.path) + "-journal")
            self.journal_before = journal.stat().st_size if journal.exists() else 0
            self.con = sqlite3.connect(str(self.path), isolation_level=None)
            self.con.text_factory = _decode_text
            # First read on a read-write connection: SQLite rolls back a hot journal here.
            self.con.execute("SELECT count(*) FROM sqlite_master").fetchone()
            self.journal_after = journal.stat().st_size if journal.exists() else 0
            self.con.execute("PRAGMA query_only = ON")
            self.con.execute("PRAGMA temp_store = MEMORY")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _copy(src, dst):
        shutil.copyfile(str(src), str(dst))
        os.chmod(str(dst), 0o600)

    @property
    def rolled_back(self):
        return self.journal_before > 0 and self.journal_after != self.journal_before

    def close(self):
        if self.con is not None:
            try:
                self.con.close()
            except sqlite3.Error:
                pass
            self.con = None
        shutil.rmtree(str(self.dir), ignore_errors=True)


# --------------------------------------------------------------------------
# Safari History.json

class SafariHistory:
    """Streams one History.json in the shape of Safari's own browsing-data export."""

    def __init__(self, path):
        self.path = Path(path)
        self.f = _open_private(self.path)
        meta = {
            "browser_name": SAFARI_BROWSER_NAME,
            "browser_version": SAFARI_BROWSER_VERSION,
            "data_type": "history",
            "export_time_usec": int(time.time() * 1_000_000),
            "schema_version": SAFARI_SCHEMA_VERSION,
        }
        self.f.write('{"metadata":' + json.dumps(meta) + ',"history":[\n')
        self.n = 0
        self.skipped = 0

    def add(self, url, title, last_visit_chrome_us, visit_count):
        unix_us = chrome_us_to_unix_us(last_visit_chrome_us)
        if not url or unix_us is None:
            self.skipped += 1
            return
        entry = {"url": url}
        if title:
            entry["title"] = title
        entry["time_usec"] = unix_us
        count = max(1, _i(visit_count))
        entry["visit_count"] = count       # what Chromium's Safari importer reads
        entry["visits_count"] = count      # what Apple's documentation names
        self.f.write((",\n" if self.n else "") + json.dumps(entry, ensure_ascii=False))
        self.n += 1

    def close(self):
        if self.f is None:
            return
        self.f.write("\n]}\n")
        self.f.close()
        self.f = None
        if self.n == 0:
            self.path.unlink()


# --------------------------------------------------------------------------
# The exporter

class Exporter:
    def __init__(self, raw, scratch, out):
        self.raw = Path(raw)
        self.raw_root = self.raw.resolve()
        self.scratch = Path(scratch)
        self.out = Path(out)
        self.counts = {k: 0 for k in (
            "profiles", "history_urls", "hidden_urls", "visits", "visits_typed_core",
            "searches", "searches_engine_unknown", "shortcuts", "predictor_rows",
            "typed_urls", "top_sites", "search_engines", "search_engines_active",
            "extensions", "extensions_builtin", "extensions_leftover",
            "chromium_bookmarks", "chromium_bookmark_folders", "downloads",
            "autofill_entries", "addresses", "autofill_ai_entities", "saved_logins",
            "saved_logins_account_store", "never_save_sites", "cookies", "cookie_sites",
            "credit_cards", "ibans", "safari_history_entries", "safari_history_skipped",
            "find_records", "find_skipped_long_url")}
        self.find = []
        self.notes = []
        self.not_exported = []
        self.files = []
        self.searches = []
        self.cmdt = []
        self.addresses = []
        self.db_facts = []
        self.ext_sources = []
        self.bookmark_files = []

    # ---- raw access guards ------------------------------------------------

    def _raw_file(self, p):
        """p if it is a regular file inside raw (no symlink, no escape), else None."""
        p = Path(p)
        try:
            if p.is_symlink() or not p.is_file():
                return None
            rp = p.resolve(strict=True)
        except OSError:
            return None
        return p if _is_relative_to(rp, self.raw_root) else None

    def _load_json(self, p):
        f = self._raw_file(p)
        if f is None:
            return None
        try:
            if f.stat().st_size > JSON_MAX_BYTES:
                self.notes.append("Skipped %s: larger than %d bytes." % (f.name, JSON_MAX_BYTES))
                return None
            return json.loads(f.read_bytes().decode("utf-8-sig", "replace"))
        except (OSError, ValueError):
            self.notes.append("Could not parse %s as JSON (left out)." % f.name)
            return None

    def _clone(self, prof, name):
        """Open a scratch clone of <profile>/<name>, or None. Caller closes it."""
        src = self._raw_file(prof / name)
        if src is None:
            return None
        try:
            cl = Clone(src, self.scratch)
        except (sqlite3.Error, OSError) as e:
            self.notes.append("%s/%s: could not open the scratch copy (%s); left out."
                              % (prof.name, name, type(e).__name__))
            return None
        fact = "%s/%s: schema version %s" % (prof.name, name, _meta_version(cl.con) or "n/a")
        if cl.journal_before:
            if cl.rolled_back:
                fact += ("; its -journal (%d bytes) was hot and SQLite rolled it back on the "
                         "scratch copy (Verified, this run)" % cl.journal_before)
            else:
                fact += ("; its -journal (%d bytes) was not hot: unchanged after a read-write "
                         "open of the copy, so the main file was consistent (Verified, this run)"
                         % cl.journal_before)
        if "-wal" in cl.side:
            fact += "; a -wal file was copied and read with it"
        self.db_facts.append(fact)
        return cl

    # ---- output helpers ---------------------------------------------------

    def _csv(self, name, header):
        return CsvOut(self.out / name, header)

    def _add_find(self, kind, title, url, where, when, score):
        if len(url) > FIND_URL_MAX:
            self.counts["find_skipped_long_url"] += 1
            return
        self.find.append({"kind": kind, "title": title, "url": url, "where": where,
                          "when": when, "score": score})

    # ---- main -------------------------------------------------------------

    def run(self):
        user_data = self.raw / "Arc" / "User Data"
        profiles = self._profiles(user_data)
        self.counts["profiles"] = len(profiles)
        if not profiles:
            self.notes.append("No Chromium profile folder found under Arc/User Data (Verified: none on disk).")

        self.w_history = self._csv("history.csv", ["url", "title", "visit_count", "typed_count",
                                                   "last_visit", "hidden", "profile"])
        self.w_visits = self._csv("visits.csv", ["visit_time", "url", "title", "transition",
                                                 "transition_qualifiers", "from_visit_url",
                                                 "opener_visit_url", "duration_seconds", "profile"])
        self.w_top = self._csv("top-sites.csv", ["rank", "url", "title", "profile"])
        self.w_engines = self._csv("search-engines.csv", [
            "name", "keyword", "url_template", "usage_count", "last_visited", "active",
            "created_by", "default_engine", "date_created", "suggest_url", "profile"])
        self.w_ext = self._csv("extensions.csv", [
            "kind", "id", "name", "version", "enabled", "disable_reasons", "install_location",
            "from_web_store", "store_link", "installed", "unpacked_path", "profile"])
        self.w_downloads = self._csv("downloads.csv", [
            "start_time", "end_time", "target_path", "url", "original_url", "referrer",
            "tab_url", "total_bytes", "received_bytes", "state", "danger", "mime_type",
            "opened", "profile"])
        self.w_autofill = self._csv("autofill.csv", [
            "field_name", "label", "value", "count", "first_used", "last_used",
            "table", "database", "profile"])
        writers = [self.w_history, self.w_visits, self.w_top, self.w_engines, self.w_ext,
                   self.w_downloads, self.w_autofill]
        try:
            for prof in profiles:
                self._profile(prof)
        finally:
            for w in writers:
                w.close()
        self._write_searches()
        self._write_cmdt()
        self._write_addresses()
        self._maybe_gzip_visits()
        for w in writers:
            if w.n:
                self.files.append(w.path.name)
        self.counts["find_records"] = len(self.find)
        self._final_notes(profiles)
        return {"counts": dict(self.counts), "find": self.find,
                "not_exported": self.not_exported, "notes": self.notes}

    def _profiles(self, user_data):
        found = {}
        try:
            entries = list(user_data.iterdir()) if user_data.is_dir() else []
        except OSError:
            entries = []
        for p in entries:
            if p.is_symlink() or not p.is_dir():
                continue
            if p.name == "Default" or PROFILE_DIR_RE.fullmatch(p.name):
                found[p.name] = p
        local_state = self._load_json(user_data / "Local State") or {}
        cache = ((local_state.get("profile") or {}).get("info_cache") or {}) if isinstance(local_state, dict) else {}
        if isinstance(cache, dict):
            for name in cache:
                if (isinstance(name, str) and name not in found and "/" not in name
                        and name not in (".", "..")):
                    p = user_data / name
                    if p.is_dir() and not p.is_symlink():
                        found[name] = p

        def key(n):
            if n == "Default":
                return (0, 0, n)
            m = re.fullmatch(r"Profile (\d+)", n)
            return (1, int(m.group(1)), n) if m else (2, 0, n)

        return [found[n] for n in sorted(found, key=key)]

    def _profile(self, prof):
        name = prof.name
        engines = self._web_data(prof, name)
        self._history(prof, name, engines)
        self._shortcuts(prof, name)
        self._predictor(prof, name)
        self._top_sites(prof, name)
        self._secret_counts(prof, name)
        self._extensions(prof, name)
        self._bookmarks(prof, name)

    # ---- Web Data ---------------------------------------------------------

    def _default_engine_guids(self, prof):
        guids = set()
        prefs = self._load_json(prof / "Preferences") or {}
        secure = self._load_json(prof / "Secure Preferences") or {}
        for d in (prefs, secure):
            if not isinstance(d, dict):
                continue
            dsp = d.get("default_search_provider")
            if isinstance(dsp, dict):
                for k in ("guid", "synced_guid"):
                    if isinstance(dsp.get(k), str) and dsp[k]:
                        guids.add(dsp[k])
            data = d.get("default_search_provider_data")
            if isinstance(data, dict):
                for k in ("template_url_data", "mirrored_template_url_data"):
                    t = data.get(k)
                    if isinstance(t, dict) and isinstance(t.get("synced_guid"), str) and t["synced_guid"]:
                        guids.add(t["synced_guid"])
        return guids

    def _web_data(self, prof, name):
        engines = {}
        for dbname in ("Web Data", "Account Web Data"):
            cl = self._clone(prof, dbname)
            if cl is None:
                continue
            try:
                con = cl.con
                tables = _tables(con)
                if dbname == "Web Data" and "keywords" in tables:
                    engines.update(self._keywords(con, prof, name))
                for t in ("autofill", "autocomplete"):
                    if t in tables:
                        self._autofill(con, t, dbname, name)
                self._address_tables(con, tables, dbname, name)
                for t in ("credit_cards", "masked_credit_cards"):
                    if t in tables:
                        self.counts["credit_cards"] += con.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0]
                for t in ("local_ibans", "masked_ibans"):
                    if t in tables:
                        self.counts["ibans"] += con.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0]
                if "autofill_ai_entities" in tables:
                    self.counts["autofill_ai_entities"] += con.execute(
                        "SELECT COUNT(*) FROM autofill_ai_entities").fetchone()[0]
            except sqlite3.DatabaseError as e:
                self.notes.append("%s/%s: read error (%s); partly exported." % (name, dbname, type(e).__name__))
            finally:
                cl.close()
        return engines

    def _keywords(self, con, prof, name):
        cols = _cols(con, "keywords")
        if "id" not in cols:
            self.notes.append("%s/Web Data: keywords table has no id column; search engines left out." % name)
            return {}
        defaults = self._default_engine_guids(prof)
        sql = "SELECT %s FROM keywords k" % ", ".join([
            "k.id", _c("k", "short_name", cols), _c("k", "keyword", cols), _c("k", "url", cols),
            _c("k", "usage_count", cols, "0"), _c("k", "last_visited", cols, "0"),
            _c("k", "is_active", cols), _c("k", "created_by_policy", cols, "0"),
            _c("k", "prepopulate_id", cols, "0"), _c("k", "starter_pack_id", cols, "0"),
            _c("k", "safe_for_autoreplace", cols, "0"), _c("k", "date_created", cols, "0"),
            _c("k", "sync_guid", cols), _c("k", "suggest_url", cols)])
        engines, rows = {}, []
        for (kid, short, kw, url, usage, last, active, policy, prepop, starter,
             safe, created, guid, suggest) in con.execute(sql):
            short, kw = _s(short), _s(kw)
            engines[kid] = (short, kw)
            if _i(policy):
                origin = KEYWORD_POLICY.get(_i(policy), "policy %d" % _i(policy))
            elif _i(starter) > 0:
                origin = "built-in starter pack"
            elif _i(prepop) > 0:
                origin = "built-in (prepopulated)"
            elif _i(safe):
                origin = "auto-added from a site"
            else:
                origin = "added by the user or by Arc"
            active_label = "" if active is None else KEYWORD_ACTIVE.get(_i(active), str(active))
            is_default = "yes" if (_s(guid) and _s(guid) in defaults) else ""
            rows.append((0 if _i(active) == 1 else 1, -_i(usage), [
                short, kw, _s(url), _i(usage), iso_auto(last), active_label, origin, is_default,
                iso_auto(created), _s(suggest), name]))
            if _i(active) == 1:
                self.counts["search_engines_active"] += 1
        rows.sort(key=lambda r: (r[0], r[1]))
        for _, _, r in rows:
            self.w_engines.row(r)
        self.counts["search_engines"] += len(rows)
        return engines

    def _autofill(self, con, table, dbname, name):
        cols = _cols(con, table)
        if not {"name", "value"} <= cols:
            self.notes.append("%s/%s: table %s lacks name/value columns; left out." % (name, dbname, table))
            return
        sql = "SELECT %s FROM \"%s\" a" % (", ".join([
            "a.name", _c("a", "label", cols), "a.value", _c("a", "count", cols, "0"),
            _c("a", "date_created", cols, "0"), _c("a", "date_last_used", cols, "0")]), table)
        for fname, label, value, count, first, last in con.execute(sql):
            self.w_autofill.row([_s(fname), _s(label), _s(value), _i(count), iso_auto(first),
                                 iso_auto(last), table, dbname, name])
            self.counts["autofill_entries"] += 1

    def _address_tables(self, con, tables, dbname, name):
        """Whatever address tables this schema version has, one output row per address."""
        pairs = (("addresses", "address_type_tokens"),
                 ("local_addresses", "local_addresses_type_tokens"),
                 ("contact_info", "contact_info_type_tokens"))
        for base, tok in pairs:
            if base not in tables:
                continue
            bcols = _cols(con, base)
            if "guid" not in bcols:
                continue
            fields = {}
            if tok in tables and {"guid", "type", "value"} <= _cols(con, tok):
                for guid, ftype, value in con.execute('SELECT guid, type, value FROM "%s"' % tok):
                    if _s(value):
                        fields.setdefault(_s(guid), {})[_i(ftype)] = _s(value)
            sql = 'SELECT %s FROM "%s" b' % (", ".join([
                "b.guid", _c("b", "use_count", bcols, "0"), _c("b", "use_date", bcols, "0"),
                _c("b", "date_modified", bcols, "0"), _c("b", "label", bcols),
                _c("b", "language_code", bcols), _c("b", "record_type", bcols)]), base)
            for guid, use_count, use_date, modified, label, lang, rtype in con.execute(sql):
                rec = {"profile": name, "database": dbname, "table": base,
                       "use_count": _i(use_count), "last_used": iso_auto(use_date),
                       "modified": iso_auto(modified), "label": _s(label),
                       "language_code": _s(lang), "record_type": _s(rtype)}
                rec["_fields"] = fields.get(_s(guid), {})
                self.addresses.append(rec)
        if "autofill_profiles" in tables:           # pre-2023 schema
            pcols = _cols(con, "autofill_profiles")
            if "guid" in pcols:
                aux = {}
                for t in ("autofill_profile_names", "autofill_profile_emails",
                          "autofill_profile_phones", "autofill_profile_addresses"):
                    if t in tables and "guid" in _cols(con, t):
                        cur = con.execute('SELECT * FROM "%s"' % t)
                        names = [d[0] for d in cur.description]
                        for row in cur:
                            d = dict(zip(names, row))
                            g = _s(d.pop("guid", ""))
                            for k, v in d.items():
                                if v not in (None, "") and not isinstance(v, bytes):
                                    key = "%s.%s" % (t.replace("autofill_profile_", ""), k)
                                    prev = aux.setdefault(g, {}).get(key)
                                    aux[g][key] = _s(v) if not prev else prev + "; " + _s(v)
                cur = con.execute("SELECT * FROM autofill_profiles")
                names = [d[0] for d in cur.description]
                for row in cur:
                    d = dict(zip(names, row))
                    g = _s(d.pop("guid", ""))
                    rec = {"profile": name, "database": dbname, "table": "autofill_profiles",
                           "use_count": _i(d.pop("use_count", 0)),
                           "last_used": iso_auto(d.pop("use_date", 0)),
                           "modified": iso_auto(d.pop("date_modified", 0)),
                           "label": _s(d.pop("label", "")),
                           "language_code": _s(d.pop("language_code", "")), "record_type": ""}
                    extra = {k: _s(v) for k, v in d.items() if v not in (None, "") and not isinstance(v, bytes)}
                    extra.update(aux.get(g, {}))
                    rec["_extra"] = extra
                    self.addresses.append(rec)

    # ---- History ----------------------------------------------------------

    def _history(self, prof, name, engines):
        cl = self._clone(prof, "History")
        if cl is None:
            self.notes.append("%s: no History database (Verified: file absent or not a regular file)." % name)
            return
        try:
            tables = _tables(cl.con)
            if "urls" in tables:
                self._urls(cl.con, prof, name)
            if "visits" in tables and "urls" in tables:
                self._visits(cl.con, name)
            if "keyword_search_terms" in tables and "urls" in tables:
                self._search_terms(cl.con, name, engines)
            if "downloads" in tables:
                self._downloads(cl.con, tables, name)
        except sqlite3.DatabaseError as e:
            self.notes.append("%s/History: read error (%s); partly exported." % (name, type(e).__name__))
        finally:
            cl.close()

    def _urls(self, con, prof, name):
        cols = _cols(con, "urls")
        if not {"id", "url"} <= cols:
            self.notes.append("%s/History: urls table lacks id/url; history left out." % name)
            return
        for c in ("title", "visit_count", "typed_count", "last_visit_time", "hidden"):
            if c not in cols:
                self.notes.append("%s/History: urls has no %s column (schema drift); written blank." % (name, c))
        sql = "SELECT %s FROM urls u ORDER BY u.id" % ", ".join([
            "u.url", _c("u", "title", cols), _c("u", "visit_count", cols, "0"),
            _c("u", "typed_count", cols, "0"), _c("u", "last_visit_time", cols, "0"),
            _c("u", "hidden", cols, "0")])
        safari_dir = self.out / "for-safari"
        safari_dir.mkdir(mode=0o700, exist_ok=True)
        fname = "History.json" if name == "Default" else "History - %s.json" % name
        safari = SafariHistory(safari_dir / fname)
        where_plain = "Arc history (%s)" % name
        try:
            for url, title, vc, tc, lv, hidden in con.execute(sql):
                url, title, vc, tc, hidden = _s(url), _s(title), _i(vc), _i(tc), _i(hidden)
                when = iso_chrome(lv)
                self.w_history.row([url, title, vc, tc, when, hidden, name])
                self.counts["history_urls"] += 1
                safari.add(url, title, lv, vc)
                if tc > 0:
                    self.counts["typed_urls"] += 1
                    self.cmdt.append((tc, ["History typed URLs", "", "", url, title, "", "", "",
                                           tc, vc, when, name]))
                if hidden:
                    self.counts["hidden_urls"] += 1
                    continue
                where = where_plain if not tc else "%s; typed %d times" % (where_plain, tc)
                self._add_find("history", title, url, where, when, vc + 5 * tc)
        finally:
            safari.close()
        self.counts["safari_history_entries"] += safari.n
        self.counts["safari_history_skipped"] += safari.skipped
        if safari.n:
            self.files.append("for-safari/" + fname)
        else:
            try:
                safari_dir.rmdir()          # only succeeds if empty
            except OSError:
                pass

    def _visits(self, con, name):
        vcols, ucols = _cols(con, "visits"), _cols(con, "urls")
        if not {"id", "url", "visit_time"} <= vcols or not {"id", "url"} <= ucols:
            self.notes.append("%s/History: visits table lacks id/url/visit_time; visits left out." % name)
            return
        has_from = "from_visit" in vcols
        has_opener = "opener_visit" in vcols
        joins = ["LEFT JOIN urls u ON u.id = v.url"]
        if has_from:
            joins.append("LEFT JOIN visits fv ON fv.id = v.from_visit LEFT JOIN urls fu ON fu.id = fv.url")
        if has_opener:
            joins.append("LEFT JOIN visits ov ON ov.id = v.opener_visit LEFT JOIN urls ou ON ou.id = ov.url")
        order = "v.visit_time DESC" if _has_index_on(con, "visits", "visit_time") else "v.id DESC"
        sql = "SELECT %s FROM visits v %s ORDER BY %s" % (", ".join([
            "v.visit_time", "u.url", _c("u", "title", ucols), _c("v", "transition", vcols),
            "fu.url" if has_from else "NULL", "ou.url" if has_opener else "NULL",
            _c("v", "visit_duration", vcols)]), " ".join(joins), order)
        for vt, url, title, tr, from_url, opener_url, dur in con.execute(sql):
            core, quals = decode_transition(tr)
            if core == "TYPED":
                self.counts["visits_typed_core"] += 1
            d = _i(dur)
            self.w_visits.row([iso_chrome(vt), _s(url), _s(title), core, quals, _s(from_url),
                               _s(opener_url), ("%.3f" % (d / 1e6)) if d > 0 else "", name])
            self.counts["visits"] += 1

    def _search_terms(self, con, name, engines):
        kcols, ucols = _cols(con, "keyword_search_terms"), _cols(con, "urls")
        if not {"keyword_id", "url_id", "term"} <= kcols:
            self.notes.append("%s/History: keyword_search_terms lacks keyword_id/url_id/term; searches left out." % name)
            return
        sql = "SELECT %s FROM keyword_search_terms k LEFT JOIN urls u ON u.id = k.url_id" % ", ".join([
            "k.keyword_id", "k.term", _c("k", "normalized_term", kcols), "u.url",
            _c("u", "last_visit_time", ucols, "0"), _c("u", "visit_count", ucols, "0"),
            _c("u", "hidden", ucols, "0")])
        for kid, term, norm, url, lv, vc, hidden in con.execute(sql):
            eng = engines.get(kid)
            if eng is None:
                self.counts["searches_engine_unknown"] += 1
                eng = ("", "")
            term, url, when = _s(term), _s(url), iso_chrome(lv)
            self.searches.append((_i(lv), [term, _s(norm), eng[0], eng[1], url, when, _i(vc), name]))
            self.counts["searches"] += 1
            if not _i(hidden):
                where = "Search on %s (%s)" % (eng[0], name) if eng[0] else "Search (%s)" % name
                self._add_find("search", term, url, where, when, 2 + _i(vc))

    def _downloads(self, con, tables, name):
        dcols = _cols(con, "downloads")
        if "id" not in dcols:
            return
        chains = {}
        if "downloads_url_chains" in tables and {"id", "chain_index", "url"} <= _cols(con, "downloads_url_chains"):
            for did, _, url in con.execute("SELECT id, chain_index, url FROM downloads_url_chains ORDER BY id, chain_index"):
                chains.setdefault(did, []).append(_s(url))
        order = "d.start_time DESC" if "start_time" in dcols else "d.id"
        sql = "SELECT %s FROM downloads d ORDER BY %s" % (", ".join([
            "d.id", _c("d", "start_time", dcols, "0"), _c("d", "end_time", dcols, "0"),
            _c("d", "target_path", dcols), _c("d", "referrer", dcols), _c("d", "tab_url", dcols),
            _c("d", "total_bytes", dcols), _c("d", "received_bytes", dcols), _c("d", "state", dcols),
            _c("d", "danger_type", dcols), _c("d", "mime_type", dcols), _c("d", "opened", dcols)]), order)
        for (did, start, end, target, ref, tab, total, received, state, danger,
             mime, opened) in con.execute(sql):
            chain = chains.get(did, [])
            final = chain[-1] if chain else ""
            original = chain[0] if len(chain) > 1 else ""
            st = "" if state is None else DOWNLOAD_STATE.get(_i(state), "state %d" % _i(state))
            dg = "" if danger is None else DOWNLOAD_DANGER.get(_i(danger), "danger type %d" % _i(danger))
            self.w_downloads.row([iso_chrome(start), iso_chrome(end), _s(target), final, original,
                                  _s(ref), _s(tab), "" if total is None else _i(total),
                                  "" if received is None else _i(received), st, dg, _s(mime),
                                  "" if opened is None else ("yes" if _i(opened) else "no"), name])
            self.counts["downloads"] += 1

    # ---- Cmd+T sources ----------------------------------------------------

    def _shortcuts(self, prof, name):
        cl = self._clone(prof, "Shortcuts")
        if cl is None:
            return
        try:
            cols = _cols(cl.con, "omni_box_shortcuts")
            if not {"text", "url"} <= cols:
                return
            sql = "SELECT %s FROM omni_box_shortcuts s" % ", ".join([
                "s.text", _c("s", "fill_into_edit", cols), "s.url", _c("s", "contents", cols),
                _c("s", "description", cols), _c("s", "number_of_hits", cols, "0"),
                _c("s", "last_access_time", cols, "0")])
            for text, fill, url, contents, desc, hits, last in cl.con.execute(sql):
                text, url, hits, when = _s(text), _s(url), _i(hits), iso_auto(last)
                self.cmdt.append((hits, ["Shortcuts", text, _s(fill), url, _s(contents), _s(desc),
                                         hits, "", "", "", when, name]))
                self.counts["shortcuts"] += 1
                self._add_find("typed", text, url, "Typed, then opened (Shortcuts, %s; %d hits)" % (name, hits),
                               when, 5 * hits)
        except sqlite3.DatabaseError as e:
            self.notes.append("%s/Shortcuts: read error (%s)." % (name, type(e).__name__))
        finally:
            cl.close()

    def _predictor(self, prof, name):
        cl = self._clone(prof, "Network Action Predictor")
        if cl is None:
            return
        try:
            cols = _cols(cl.con, "network_action_predictor")
            if not {"user_text", "url"} <= cols:
                return
            sql = "SELECT %s FROM network_action_predictor p" % ", ".join([
                "p.user_text", "p.url", _c("p", "number_of_hits", cols, "0"),
                _c("p", "number_of_misses", cols, "0")])
            for text, url, hits, misses in cl.con.execute(sql):
                text, url, hits, misses = _s(text), _s(url), _i(hits), _i(misses)
                self.cmdt.append((hits, ["Network Action Predictor", text, "", url, "", "",
                                         hits, misses, "", "", "", name]))
                self.counts["predictor_rows"] += 1
                self._add_find("typed", text, url,
                               "Typed, then opened (Network Action Predictor, %s; %d hits, %d misses)"
                               % (name, hits, misses), "", 5 * hits)
        except sqlite3.DatabaseError as e:
            self.notes.append("%s/Network Action Predictor: read error (%s)." % (name, type(e).__name__))
        finally:
            cl.close()

    def _top_sites(self, prof, name):
        cl = self._clone(prof, "Top Sites")
        if cl is None:
            return
        try:
            cols = _cols(cl.con, "top_sites")
            if "url" not in cols:
                return
            order = "t.url_rank" if "url_rank" in cols else "rowid"
            sql = "SELECT %s FROM top_sites t ORDER BY %s" % (", ".join([
                "t.url", _c("t", "url_rank", cols), _c("t", "title", cols)]), order)
            for url, rank, title in cl.con.execute(sql):
                r = "" if rank is None else ("forced" if _i(rank) < 0 else _i(rank) + 1)
                self.w_top.row([r, _s(url), _s(title), name])
                self.counts["top_sites"] += 1
        except sqlite3.DatabaseError as e:
            self.notes.append("%s/Top Sites: read error (%s)." % (name, type(e).__name__))
        finally:
            cl.close()

    # ---- counts only: logins, cookies -------------------------------------

    def _secret_counts(self, prof, name):
        for dbname, key in (("Login Data", "saved_logins"), ("Login Data For Account", "saved_logins_account_store")):
            cl = self._clone(prof, dbname)
            if cl is None:
                continue
            try:
                if "logins" not in _tables(cl.con):
                    continue
                if "blacklisted_by_user" in _cols(cl.con, "logins"):
                    saved = cl.con.execute("SELECT COUNT(*) FROM logins WHERE blacklisted_by_user = 0").fetchone()[0]
                    never = cl.con.execute("SELECT COUNT(*) FROM logins WHERE blacklisted_by_user <> 0").fetchone()[0]
                else:
                    saved = cl.con.execute("SELECT COUNT(*) FROM logins").fetchone()[0]
                    never = 0
                    self.notes.append("%s/%s: no blacklisted_by_user column; all rows counted as saved." % (name, dbname))
                self.counts["saved_logins"] += saved
                if key != "saved_logins":
                    self.counts[key] += saved
                self.counts["never_save_sites"] += never
            except sqlite3.DatabaseError as e:
                self.notes.append("%s/%s: count failed (%s)." % (name, dbname, type(e).__name__))
            finally:
                cl.close()
        for rel in ("Cookies", "Network/Cookies"):
            cl = self._clone(prof, rel)
            if cl is None:
                continue
            try:
                if "cookies" not in _tables(cl.con):
                    continue
                self.counts["cookies"] += cl.con.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
                if "host_key" in _cols(cl.con, "cookies"):
                    self.counts["cookie_sites"] += cl.con.execute(
                        "SELECT COUNT(DISTINCT host_key) FROM cookies").fetchone()[0]
            except sqlite3.DatabaseError as e:
                self.notes.append("%s/%s: count failed (%s)." % (name, rel, type(e).__name__))
            finally:
                cl.close()

    # ---- Preferences: extensions ------------------------------------------

    def _extensions(self, prof, name):
        merged = {}
        for fname in ("Preferences", "Secure Preferences"):   # Secure Preferences wins
            d = self._load_json(prof / fname)
            st = (((d or {}).get("extensions") or {}).get("settings")) if isinstance(d, dict) else None
            if isinstance(st, dict):
                self.ext_sources.append("%s/%s: %d entries" % (name, fname, len(st)))
                for ext_id, entry in st.items():
                    if isinstance(entry, dict):
                        merged.setdefault(ext_id, {}).update(entry)
        rows = []
        for ext_id, e in merged.items():
            manifest = e.get("manifest") if isinstance(e.get("manifest"), dict) else None
            loc = e.get("location")
            if not isinstance(loc, int) or isinstance(loc, bool):
                loc = None
            builtin = (isinstance(loc, int) and loc in EXT_BUILTIN_LOCATIONS) or bool(e.get("was_installed_by_default"))
            if manifest is None:
                kind = "leftover (no manifest)"
                self.counts["extensions_leftover"] += 1
            elif builtin:
                kind = "built-in"
                self.counts["extensions_builtin"] += 1
            else:
                kind = "user"
                self.counts["extensions"] += 1
            manifest = manifest or {}
            reasons = e.get("disable_reasons")
            if "state" in e:
                enabled = e.get("state") == 1 and not reasons
            else:
                enabled = not reasons
            reasons_txt = decode_disable_reasons(reasons)
            fws = e.get("from_webstore")
            update_url = manifest.get("update_url") if isinstance(manifest.get("update_url"), str) else ""
            link = ""
            if (kind == "user" and isinstance(ext_id, str) and EXT_ID_RE.fullmatch(ext_id)
                    and loc not in EXT_NOT_FROM_STORE_LOCATIONS
                    and (fws is True or GOOGLE_UPDATE_HOST in update_url)):
                link = STORE_URL + ext_id
            path = e.get("path")
            unpacked = path if (loc == 4 and isinstance(path, str)) else ""
            installed = ""
            if isinstance(e.get("first_install_time"), str) and e["first_install_time"].isdigit():
                installed = iso_chrome(int(e["first_install_time"]))
            rows.append(({"user": 0, "built-in": 1}.get(kind, 2), [
                kind, ext_id, self._ext_name(prof, e, manifest), _s(manifest.get("version")),
                "yes" if enabled else "no", reasons_txt,
                EXT_LOCATION.get(loc, "" if loc is None else "location %s" % loc),
                "" if fws is None else ("yes" if fws else "no"), link, installed, unpacked, name]))
        rows.sort(key=lambda r: (r[0], r[1][2].lower()))
        for _, r in rows:
            self.w_ext.row(r)

    def _ext_name(self, prof, entry, manifest):
        name = manifest.get("name")
        if not isinstance(name, str):
            return ""
        m = re.fullmatch(r"__MSG_(\w+)__", name)
        if not m:
            return name
        rel = entry.get("path")
        if not isinstance(rel, str) or rel.startswith("/") or ".." in Path(rel).parts:
            return name
        key = m.group(1).lower()
        for loc in (manifest.get("current_locale"), manifest.get("default_locale"), "en_US", "en"):
            if not isinstance(loc, str) or not re.fullmatch(r"[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]{2,8})*", loc):
                continue
            msgs = self._load_json(prof / "Extensions" / rel / "_locales" / loc / "messages.json")
            if isinstance(msgs, dict):
                for k, v in msgs.items():
                    if isinstance(k, str) and k.lower() == key and isinstance(v, dict) and isinstance(v.get("message"), str):
                        return v["message"]
        return name

    # ---- Bookmarks (Chromium JSON) ----------------------------------------

    def _bookmarks(self, prof, name):
        roots = []
        for fname, prefix in (("Bookmarks", ""), ("AccountBookmarks", "Account ")):
            d = self._load_json(prof / fname)
            r = d.get("roots") if isinstance(d, dict) else None
            if not isinstance(r, dict):
                continue
            for key, label in (("bookmark_bar", "Bookmarks bar"), ("other", "Other bookmarks"),
                               ("synced", "Mobile bookmarks")):
                node = r.get(key)
                if isinstance(node, dict) and _bookmark_url_count(node):
                    roots.append((prefix + (node.get("name") if isinstance(node.get("name"), str) and node.get("name") else label),
                                  node, key == "bookmark_bar" and not prefix))
        if not roots:
            return
        slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")
        fname = "chromium-bookmarks.html" if name == "Default" else "chromium-bookmarks-%s.html" % slug
        urls, folders = write_netscape_bookmarks(self.out / fname, roots)
        self.counts["chromium_bookmarks"] += urls
        self.counts["chromium_bookmark_folders"] += folders
        self.files.append(fname)
        self.bookmark_files.append(fname)

    # ---- outputs written at the end ---------------------------------------

    def _write_searches(self):
        w = self._csv("searches.csv", ["search_term", "normalized_term", "engine", "engine_keyword",
                                        "result_url", "last_searched", "times_visited", "profile"])
        self.searches.sort(key=lambda r: -r[0])
        for _, r in self.searches:
            w.row(r)
        w.close()
        if w.n:
            self.files.append(w.path.name)
        self.searches = []

    def _write_cmdt(self):
        w = self._csv("cmd-t.csv", CMD_T_HEADER)
        self.cmdt.sort(key=lambda r: -r[0])
        for _, r in self.cmdt:
            w.row(r)
        w.close()
        if w.n:
            self.files.append(w.path.name)
        self.cmdt = []

    def _write_addresses(self):
        self.counts["addresses"] = len(self.addresses)
        if not self.addresses:
            return
        types = set()
        extra = []
        for a in self.addresses:
            types.update(a.get("_fields", {}).keys())
            for k in a.get("_extra", {}):
                if k not in extra:
                    extra.append(k)
        ordered = [t for t in FIELD_ORDER if t in types] + sorted(t for t in types if t not in FIELD_ORDER)
        fixed = ["use_count", "last_used", "modified", "label", "language_code", "record_type",
                 "table", "database", "profile"]
        header = [FIELD_TYPES.get(t, "field_%d" % t) for t in ordered] + extra + fixed
        w = self._csv("addresses.csv", header)
        for a in self.addresses:
            f = a.get("_fields", {})
            x = a.get("_extra", {})
            w.row([f.get(t, "") for t in ordered] + [x.get(k, "") for k in extra] + [a[k] for k in fixed])
        w.close()
        self.files.append(w.path.name)

    def _maybe_gzip_visits(self):
        plain = self.out / "visits.csv"
        if not plain.exists():
            return
        size = plain.stat().st_size
        if size <= VISITS_GZ_LIMIT:
            return
        gz = self.out / "visits.csv.gz"
        with open(plain, "rb") as src, _open_private(gz, binary=True) as raw_out:
            with gzip.GzipFile(filename="visits.csv", mode="wb", fileobj=raw_out, compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        plain.unlink()
        self.w_visits.path = gz
        self.notes.append("visits.csv would be %d bytes (over about %d), so it is written as visits.csv.gz "
                          "(gzip; open with Archive Utility or `gunzip -k`). Verified (this run)."
                          % (size, VISITS_GZ_LIMIT))

    def _final_notes(self, profiles):
        c = self.counts
        n = self.notes
        n.insert(0, "Profiles exported: %d (%s). Verified: folders under Arc/User Data and Local State "
                    "profile.info_cache. Every output row carries a profile column with the folder name."
                 % (len(profiles), ", ".join(p.name for p in profiles) or "none"))
        for fact in self.db_facts:
            n.append(fact + ".")
        n.append("SQLite procedure: each database and its -journal/-wal/-shm were copied into a private "
                 "0700 scratch folder, made writable and opened read-write (so SQLite rolls back a hot "
                 "journal on the copy), then deleted. Nothing under raw was opened for writing. Verified (code path).")
        n.append("Times: Chromium values are microseconds since 1601-01-01 UTC (History, Shortcuts, "
                 "Bookmarks, keywords via sql::Statement::BindTime in keyword_table.cc); Web Data autofill "
                 "uses Unix seconds (autocomplete_table.cc ToTimeT). Web Data values are also checked by "
                 "magnitude, so either unit converts. Written as ISO 8601 local time with offset; zero or "
                 "empty times are empty cells. Verified (Chromium source).")
        n.append("visits.csv: newest first within each profile; transition = core type and qualifiers "
                 "decoded from ui/base/page_transition_types.h (Verified); from_visit_url follows "
                 "visits.from_visit and opener_visit_url follows visits.opener_visit (the tab that opened it).")
        n.append("Typed text: Shortcuts has %d rows and Network Action Predictor %d rows, while History has "
                 "%d URLs with typed_count > 0 and %d visits whose core transition is TYPED. Verified (counts). "
                 "So Chromium's databases keep how often a URL was typed but not what was typed; Arc's command "
                 "bar does not appear to feed Chromium's omnibox tables (Assumed, basis: those two tables are "
                 "empty). What Arc counts as 'typed' (command bar entry, inline autocomplete) Needs the app. "
                 "Arc's own query -> pick learning is in StorableCommandBarAdditionalRanking.json (another module)."
                 % (c["shortcuts"], c["predictor_rows"], c["typed_urls"], c["visits_typed_core"]))
        n.append("cmd-t.csv: one table with a source column (Shortcuts, Network Action Predictor, History typed "
                 "URLs), sorted by hits or typed count, highest first.")
        n.append("Find records: %d history (hidden URLs skipped: %d; score = visits + 5 x typed), %d search "
                 "(title = search term, URL = result page), %d typed (Shortcuts and Predictor rows only: "
                 "typed URLs from History are not repeated as 'typed' records because no typed text exists "
                 "for them; their typed count is in the history record's score and where). URLs longer than "
                 "%d characters are left out of find records only: %d."
                 % (sum(1 for f in self.find if f["kind"] == "history"), c["hidden_urls"],
                    sum(1 for f in self.find if f["kind"] == "search"),
                    sum(1 for f in self.find if f["kind"] == "typed"), FIND_URL_MAX, c["find_skipped_long_url"]))
        if c["searches_engine_unknown"]:
            n.append("searches.csv: %d search terms point to a search engine id that is no longer in Web Data "
                     "keywords; their engine column is blank. Verified (join)." % c["searches_engine_unknown"])
        n.append("searches.csv: keyword_search_terms joined to History urls (result page, last searched = the "
                 "page's last visit, times visited = its visit count) and to Web Data keywords (engine); newest first.")
        n.append("search-engines.csv: %d engines, %d marked active (is_active = 1). active/created_by decoded "
                 "from components/search_engines/template_url_data.h (Verified); 'added by the user or by Arc' "
                 "means not prepopulated, not a starter pack, not policy and not auto-added (Assumed: Arc seeds "
                 "its own site searches this way). default_engine matches the guid in Preferences / Secure "
                 "Preferences default_search_provider(_data)." % (c["search_engines"], c["search_engines_active"]))
        n.append("Extensions: extensions.settings read from %s. Enabled = no disable_reasons (this Chromium "
                 "keeps a list and no 'state' key; Verified in the data's structure, meaning Assumed from "
                 "Chromium's ExtensionPrefs). disable_reasons named from extensions/browser/disable_reason.h "
                 "(Verified; this profile stores the enum values in a list). install_location from "
                 "extensions/common/mojom/manifest.mojom (Verified). kind: 'built-in' = component/external component location or installed by default "
                 "(%d), 'leftover' = settings entry with no manifest (%d), 'user' = the rest (%d, counted as "
                 "extensions). Store links only for user extensions from the Chrome Web Store (not for unpacked "
                 "or command-line ones, whose id comes from their folder)."
                 % ("; ".join(self.ext_sources) or "nowhere", c["extensions_builtin"],
                    c["extensions_leftover"], c["extensions"]))
        if self.bookmark_files:
            n.append("Chromium bookmarks: %d URLs in %d folders written as Netscape bookmark HTML (%s), the format "
                     "Chromium, Firefox and Safari import. Titles and URLs are HTML-escaped and the file carries a "
                     "Content-Security-Policy that blocks scripts. In Arc this tree is most likely Arc's mirror of "
                     "the sidebar for extensions (Assumed: Arc has no bookmarks UI); the sidebar export is the "
                     "authoritative source for Spaces, pins and folders."
                     % (c["chromium_bookmarks"], c["chromium_bookmark_folders"], ", ".join(self.bookmark_files)))
        else:
            n.append("Chromium bookmarks: no bookmark entries found; chromium-bookmarks.html not written.")
        n.append("for-safari/History.json: %d entries (every URL with a visit time, hidden URLs included; %d "
                 "skipped for lack of a URL or visit time). Shape from Apple's 'Importing data exported from "
                 "Safari' (developer.apple.com/documentation/safariservices/importing-data-exported-from-safari): "
                 "top level {metadata, history}; metadata {browser_name, browser_version, data_type='history', "
                 "export_time_usec, schema_version}; entries {url, title, time_usec (Unix microseconds of the "
                 "latest visit), count of visits >= 1}. Verified (field names on that page). Apple's page names "
                 "the count key 'visits_count', but Chromium's own importer for Safari exports "
                 "(components/user_data_importer/utility/parsing_ffi/models.rs) requires 'visit_count'; each "
                 "entry carries both. Verified (both sources); that Safari ignores the extra key is Assumed. "
                 "browser_name 'Safari', browser_version '%s' and schema_version %d are Assumed (Apple documents "
                 "the fields but shows no schema_version value; written as a Safari export so Safari's importer "
                 "accepts it). Import: Safari > File > Import Browsing Data from File or Folder, choose the "
                 "for-safari folder or the file (support.apple.com/guide/safari/ibrw9ffa6d10/mac). Verified. "
                 "Safari may later drop entries older than its 'Remove history items' setting (Assumed)."
                 % (c["safari_history_entries"], c["safari_history_skipped"], SAFARI_BROWSER_VERSION,
                    SAFARI_SCHEMA_VERSION))
        if len(profiles) > 1:
            n.append("Non-default profiles get their own Safari file, 'History - <profile folder>.json' "
                     "(Assumed naming; Safari's own per-profile suffix format is not documented).")
        n.append("autofill.csv / addresses.csv: %d autofill entries and %d addresses (Web Data and Account Web "
                 "Data: tables autofill, autocomplete, addresses + address_type_tokens, or older address tables "
                 "where present). They hold personal details; files are written only when non-empty and with "
                 "owner-only permissions. Address field names from components/autofill/core/browser/field_types.h "
                 "(Verified, subset; unknown types appear as field_<n>)." % (c["autofill_entries"], c["addresses"]))
        n.append("Counts only: %d saved logins (%d of them in Login Data For Account), %d never-save sites, %d "
                 "cookies on %d sites (distinct host_key), %d payment cards, %d IBANs. Verified (SELECT COUNT only)."
                 % (c["saved_logins"], c["saved_logins_account_store"], c["never_save_sites"], c["cookies"],
                    c["cookie_sites"], c["credit_cards"], c["ibans"]))
        n.append("CSV caution: titles and search terms are written unaltered, so a cell starting with '=' could be "
                 "read as a formula by a spreadsheet app. Open with import-as-text if in doubt (Assumed risk).")
        n.append("Files written: %s." % (", ".join(self.files) or "none"))
        seen = set()
        self.notes[:] = [x for x in n if not (x in seen or seen.add(x))]
        n = self.notes

        ne = self.not_exported
        ne.append("Saved passwords (Login Data, Login Data For Account): counted only (%d saved, %d never-save); "
                  "they are encrypted with the Keychain item 'Arc Safe Storage' and were not decrypted."
                  % (c["saved_logins"], c["never_save_sites"]))
        ne.append("Cookies: counted only (%d on %d sites); values are encrypted and were not decrypted."
                  % (c["cookies"], c["cookie_sites"]))
        ne.append("Payment cards and IBANs: counted only (%d cards, %d IBANs)." % (c["credit_cards"], c["ibans"]))
        if c["autofill_ai_entities"]:
            ne.append("Autofill AI entities: %d, values encrypted; counted only." % c["autofill_ai_entities"])
        ne.append("Favicons database (page icons): not exported.")
        ne.append("History's derived tables (clusters, content and context annotations, segments, visited_links, "
                  "journeys): not exported; they are Chromium's own analysis of the same visits.")
        ne.append("Safari History.json carries one row per URL (latest visit time and visit count), not every "
                  "visit and not redirect chains; the full visit log is in visits.csv.")
        ne.append("Extension code, settings and storage: not exported; reinstall from the store links in extensions.csv.")


def _bookmark_url_count(node):
    n = 0
    stack = [node]
    while stack:
        x = stack.pop()
        if not isinstance(x, dict):
            continue
        if x.get("type") == "url":
            n += 1
        ch = x.get("children")
        if isinstance(ch, list):
            stack.extend(ch)
    return n


NETSCAPE_HEADER = (
    "<!DOCTYPE NETSCAPE-Bookmark-file-1>\n"
    "<!-- This is an automatically generated file.\n"
    "     It will be read and overwritten.\n"
    "     DO NOT EDIT! -->\n"
    '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">\n'
    "<META HTTP-EQUIV=\"Content-Security-Policy\" CONTENT=\"default-src 'none'; style-src 'unsafe-inline'\">\n"
    "<TITLE>Bookmarks</TITLE>\n"
    "<H1>Bookmarks</H1>\n"
    "<DL><p>\n"
)


def _unix_s_from_chrome(v):
    us = chrome_us_to_unix_us(_i(v)) if isinstance(v, (str, int)) and str(v).isdigit() else None
    return us // 1_000_000 if us else None


def write_netscape_bookmarks(path, roots):
    """roots: [(folder label, root node, is_toolbar)]. Returns (url count, folder count)."""
    esc = lambda s: html.escape(_s(s), quote=True)
    urls = folders = 0
    with _open_private(path) as f:
        f.write(NETSCAPE_HEADER)
        for label, node, toolbar in roots:
            # stack items: (node, depth, closing, label override, toolbar flag)
            stack = [(node, 1, False, label, toolbar)]
            while stack:
                n, d, closing, lab, tb = stack.pop()
                ind = "    " * d
                if closing:
                    f.write("%s</DL><p>\n" % ind)
                    continue
                t = n.get("type")
                if t == "url":
                    url = _s(n.get("url"))
                    attrs = ' HREF="%s"' % esc(url)
                    add = _unix_s_from_chrome(n.get("date_added"))
                    if add:
                        attrs += ' ADD_DATE="%d"' % add
                    f.write("%s<DT><A%s>%s</A>\n" % (ind, attrs, esc(n.get("name") or url)))
                    urls += 1
                    continue
                children = n.get("children")
                if not isinstance(children, list):
                    continue
                folders += 1
                attrs = ""
                add = _unix_s_from_chrome(n.get("date_added"))
                mod = _unix_s_from_chrome(n.get("date_modified"))
                if add:
                    attrs += ' ADD_DATE="%d"' % add
                if mod:
                    attrs += ' LAST_MODIFIED="%d"' % mod
                if tb:
                    attrs += ' PERSONAL_TOOLBAR_FOLDER="true"'
                f.write("%s<DT><H3%s>%s</H3>\n%s<DL><p>\n" % (ind, attrs, esc(lab if lab is not None else n.get("name")), ind))
                stack.append((n, d, True, None, False))
                for ch in reversed(children):
                    if isinstance(ch, dict):
                        stack.append((ch, d + 1, False, None, False))
        f.write("</DL><p>\n")
    return urls, folders


# --------------------------------------------------------------------------
# Entry points

def run(raw, scratch, out):
    """Integrator entry point. See module docstring."""
    return Exporter(Path(raw), Path(scratch), Path(out)).run()


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    if len(argv) != 3:
        print("usage: arc_chromium <RUN/raw> <out-folder>", file=sys.stderr)
        return 2
    raw, out = Path(argv[1]), Path(argv[2])
    if not (raw / "Arc").is_dir():
        print("STOP: %s has no Arc folder." % raw, file=sys.stderr)
        return 2
    if not out.is_dir():
        print("STOP: output folder does not exist.", file=sys.stderr)
        return 2
    if _is_relative_to(out.resolve(), raw.resolve()):
        print("STOP: output folder is inside raw.", file=sys.stderr)
        return 2
    scratch = make_scratch(out.resolve().parent)
    try:
        res = run(raw, scratch, out)
    finally:
        shutil.rmtree(str(scratch), ignore_errors=True)
    kinds = {}
    for f in res["find"]:
        kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
    print(json.dumps({"counts": res["counts"], "find_kinds": kinds}, indent=1, sort_keys=True))
    print("\nNOT EXPORTED")
    for x in res["not_exported"]:
        print(" -", x)
    print("\nNOTES")
    for x in res["notes"]:
        print(" -", x)
    return 0


if __name__ == "__main__":
    sys.exit(main())
