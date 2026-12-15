"""Synthetic fixtures for the arc2cra tests. Nothing here reads a real browser folder.

Every test builds a fresh temporary "home" with:
  home/Library/Application Support/Cra   a small Cra data folder (made by make_cra)
  home/Library/Application Support/Arc   a small live Arc folder (made by make_arc_live)
  home/Downloads/arc-export/<date>/raw   an Arc copy (made by make_arc_copy)
  apps/Cra.app, apps/Arc.app             Info.plist files only

Every value from the "user's data" carries the word MARKER or an .example domain, so tests can
assert that no command ever prints one.
"""

import contextlib
import datetime
import io
import json
import os
import plistlib
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from arc2cra import cli  # noqa: E402
from arc2cra.context import Context  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
NOW = datetime.datetime(2030, 3, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
COCOA = datetime.datetime(2001, 1, 1, tzinfo=datetime.timezone.utc)
CHROME = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc)
COPY_NAME = "2030-02-20"
# Strings that must never show up in any output, log or report of the tool.
FORBIDDEN = ("MARKER", ".example", "http", "://")
UBO_ID = "cjpalhdlnbpafiamejdnhcphjbkeiagm"
ICLOUD_ID = "pejdijmoenmkgeppbflobdenhhabjlaj"


def cocoa(dt):
    return (dt - COCOA).total_seconds()


def chrome_us(dt):
    return int((dt - CHROME).total_seconds() * 1000000)


def iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write(path, data, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    with open(path, "wb") as f:
        f.write(data)
    if mode is not None:
        os.chmod(path, mode)
    return path


def write_json(path, obj, mode=None):
    return write(path, json.dumps(obj, indent=2), mode)


def create_db(path, schema_file, meta):
    """A SQLite file with Chromium's real schema (from a fixture) and the given meta rows."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    with open(os.path.join(FIXTURES, schema_file), encoding="utf-8") as f:
        text = "\n".join(line for line in f.read().splitlines() if not line.startswith("--"))
    con.executescript(text)
    for k, v in meta.items():
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (k, str(v)))
    con.commit()
    return con


def add_history(con, rows):
    """rows: [(url, [visit datetimes])]."""
    for url, times in rows:
        last = max(times) if times else NOW
        cur = con.execute("INSERT INTO urls (url, title, visit_count, typed_count, last_visit_time, hidden) "
                          "VALUES (?, ?, ?, 0, ?, 0)", (url, "MARKER title", len(times), chrome_us(last)))
        uid = cur.lastrowid
        for t in times:
            con.execute("INSERT INTO visits (url, visit_time, from_visit, transition, segment_id, visit_duration, "
                        "incremented_omnibox_typed_score, opener_visit, originator_cache_guid, originator_visit_id, "
                        "originator_from_visit, originator_opener_visit, is_known_to_sync, "
                        "consider_for_ntp_most_visited, visited_link_id, app_id, external_referrer_url) "
                        "VALUES (?, ?, 0, 1, 0, 0, 0, 0, '', 0, 0, 0, 0, 0, 0, '', '')", (uid, chrome_us(t)))
    con.commit()


def make_app(apps_dir, name, version):
    path = os.path.join(apps_dir, name + ".app", "Contents", "Info.plist")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        plistlib.dump({"CFBundleShortVersionString": version, "CFBundleName": name}, f)
    return os.path.dirname(os.path.dirname(path))


class FakeProbe(object):
    """pgrep stand-in. `names` and `patterns` are what "runs"; `alive` are live process ids."""

    def __init__(self):
        self.names = set()
        self.patterns = set()
        self.alive = set()
        self.calls = 0

    def by_name(self, name):
        self.calls += 1
        return name in self.names

    def by_pattern(self, pattern):
        self.calls += 1
        return pattern in self.patterns

    def pid_alive(self, pid):
        return pid in self.alive


class FakeDefaults(object):
    """`defaults export/import` stand-in backed by plist files in the fake home."""

    def __init__(self, home):
        self.home = home
        self.log = []
        self.fail_export = False

    def _file(self, domain):
        return os.path.join(self.home, "Library", "Preferences", domain + ".plist")

    def available(self):
        return True

    def export(self, domain, dest):
        self.log.append(("export", domain))
        src = self._file(domain)
        if self.fail_export or not os.path.isfile(src):
            return False
        shutil.copyfile(src, dest)
        return True

    def import_(self, domain, src):
        self.log.append(("import", domain))
        shutil.copyfile(src, self._file(domain))
        return True


class Clock(object):
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now

    def tick(self, seconds=1):
        self.now = self.now + datetime.timedelta(seconds=seconds)


def make_ctx(root, cra_version="0.1.71", arc_version="1.2.3"):
    home = os.path.join(root, "home")
    apps = os.path.join(root, "apps")
    os.makedirs(os.path.join(home, "Downloads"), exist_ok=True)
    os.makedirs(os.path.join(home, "Library", "Preferences"), exist_ok=True)
    os.makedirs(apps, exist_ok=True)
    if cra_version:
        make_app(apps, "Cra", cra_version)
    if arc_version:
        make_app(apps, "Arc", arc_version)
    ctx = Context(home=home, apps_dirs=[apps], probe=FakeProbe(), defaults=FakeDefaults(home), clock=Clock())
    assert "arc2cra-test-" in ctx.home, "tests must run in a temporary folder"
    return ctx


# ----------------------------------------------------------------------------------------------- Cra

CRA_URLS = ["https://shared.example/%d" % i for i in range(3)]


def make_cra(ctx, today_tabs=12, import_ran=True, wave_age_days=10):
    """A small Cra data folder. History holds 3 URLs, one visit each; Arc's copy shares them."""
    d = os.path.join(ctx.home, "Library", "Application Support", "Cra")
    prof = os.path.join(d, "Chromium", "Default")
    os.makedirs(prof, exist_ok=True)
    con = create_db(os.path.join(prof, "History"), "cra_history_schema.sql",
                    {"version": 70, "last_compatible_version": 16, "mmap_status": -1})
    add_history(con, [(u, [NOW - datetime.timedelta(days=5)]) for u in CRA_URLS])
    con.close()
    con = create_db(os.path.join(prof, "Favicons"), "cra_favicons_schema.sql",
                    {"version": 9, "last_compatible_version": 9})
    con.execute("INSERT INTO favicons (id, url, icon_type) VALUES (1, 'https://shared.example/favicon.ico', 1)")
    con.execute("INSERT INTO icon_mapping (page_url, icon_id) VALUES ('https://shared.example/0', 1)")
    con.commit()
    con.close()
    write(os.path.join(prof, "History-journal"), b"")
    write(os.path.join(prof, "Visited Links"), b"MARKER visited links bytes")
    # Cra's JSON stores
    archive = [{"archivedAt": iso(NOW - datetime.timedelta(days=1)), "reason": "manual", "wasPinned": False,
                "item": {"id": "A0000000-0000-4000-8000-%012d" % 1, "children": [], "isUnread": False,
                         "createdAt": iso(NOW), "data": {"tab": {"_0": {"url": "https://old.example/1502",
                                                                        "savedTitle": "MARKER"}}}}}]
    write_json(os.path.join(d, "archive.json"), archive, 0o644)
    write_json(os.path.join(d, "commandbar.json"), {"commandUsage": {"newTab": 1},
                                                    "queriesToSelected": {"mk": "https://page.example/1"},
                                                    "recentlySwitchedToTabs": []}, 0o644)
    hist = [{"url": "https://typed.example/%d" % i, "title": "MARKER", "lastVisit": iso(NOW), "visitCount": 1,
             "typedCount": 2 if import_ran else None} for i in range(4)]
    write_json(os.path.join(d, "history.json"), hist, 0o644)
    write_json(os.path.join(d, "settings.json"), {"autoArchive": "thirtyDays", "peekLinksToOtherSites": True,
                                                  "adAwayEnabled": True}, 0o644)
    if import_ran:
        write_json(os.path.join(d, "imported-browsers.json"), ["arc"], 0o644)
    # sidebar.json: one space whose Today tabs were all touched by the import at the same second
    space, today, pinned = ("5" * 8 + "-5555-4555-8555-" + "5" * 12, "7" * 8 + "-7777-4777-8777-" + "7" * 12,
                            "6" * 8 + "-6666-4666-8666-" + "6" * 12)
    tabs = ["T%07d-0000-4000-8000-000000000000" % i for i in range(today_tabs)]
    imported_at = iso(NOW - datetime.timedelta(days=wave_age_days))
    items = [{"id": today, "children": tabs, "isUnread": False, "createdAt": iso(NOW),
              "data": {"container": {"_0": "today"}}},
             {"id": pinned, "children": [], "isUnread": False, "createdAt": iso(NOW),
              "data": {"container": {"_0": "pinned"}}}]
    for t in tabs:
        items.append({"id": t, "parentID": today, "children": [], "isUnread": False, "createdAt": iso(NOW),
                      "data": {"tab": {"_0": {"url": "https://today.example/MARKER", "timeLastActiveAt": imported_at}}}})
    write_json(os.path.join(d, "sidebar.json"), {"version": 1, "spaceOrder": [space], "items": items,
                                                 "spaces": [{"id": space, "title": "MARKER space", "emoji": "",
                                                             "todayContainerID": today, "pinnedContainerID": pinned,
                                                             "favoritesContainerID": pinned, "createdAt": iso(NOW)}]})
    # extensions: uBlock Origin and iCloud Passwords, both on
    write_json(os.path.join(d, "Extensions", UBO_ID, "manifest.json"), {"name": "uBlock Origin", "version": "1"})
    write_json(os.path.join(d, "Extensions", ICLOUD_ID, "manifest.json"), {"name": "iCloud Passwords"})
    write_json(os.path.join(prof, "Preferences"), {
        "extensions": {"settings": {UBO_ID: {"state": 1}, ICLOUD_ID: {"state": 1}}},
        "profile": {"content_settings": {"exceptions": {"geolocation": {"https://perm.example:443,*": {"setting": 1}}}}}})
    con = sqlite3.connect(os.path.join(prof, "Login Data"))
    con.execute("CREATE TABLE logins (origin_url TEXT, username_value TEXT, password_value BLOB, "
                "blacklisted_by_user INTEGER)")
    con.executemany("INSERT INTO logins VALUES (?, 'MARKER-user', X'00', ?)",
                    [("https://login.example/%d" % i, 0) for i in range(5)] + [("https://never.example/", 1)])
    con.commit()
    con.close()
    return d


# ----------------------------------------------------------------------------------------------- Arc

ARC_EXTRA_URLS = ["https://arc-only.example/%d" % i for i in range(4)]


def ranking_entry(url, kind="chromiumHistory", when=None):
    when = cocoa(when or NOW - datetime.timedelta(days=3))
    if kind == "tab":
        av = {"associatedValue0": {"tabID": "MARKER-tab", "url": url, "title": "MARKER"}}
        t = "tab"
    elif kind == "searchWhatYouTyped":
        return {"selectedAt": when, "archetype": {"type": "searchWhatYouTyped",
                                                 "associatedValues": {"search": "MARKER"}}}
    else:
        av = {"associatedValue0": {"type": kind, "url": url, "title": "MARKER"}}
        t = "chromiumArchetype"
    return {"selectedAt": when, "archetype": {"type": t, "associatedValues": av}}


def fill_arc_folder(arc, archive_entries=1503, with_user_data=True):
    """Arc's own files inside `arc` (a live folder or raw/Arc of a copy)."""
    os.makedirs(arc, exist_ok=True)
    items = []
    base = NOW - datetime.timedelta(days=30)
    for i in range(archive_entries):
        items.append("ID-%d" % i)
        items.append({"archivedAt": cocoa(base - datetime.timedelta(minutes=i)), "reason": "manual",
                      "sidebarItem": {"id": "ID-%d" % i, "data": {"tab": {"savedURL": "https://old.example/%d" % i,
                                                                          "savedTitle": "MARKER"}}},
                      "source": {"space": {"_0": "SPACE-1"}}})
    items += ["ID-blank", {"archivedAt": cocoa(base), "sidebarItem": {"id": "ID-blank", "data": {"tab": {"savedURL": "about:blank"}}}}]
    write_json(os.path.join(arc, "StorableArchiveItems.json"), {"version": 1, "items": items})
    write_json(os.path.join(arc, "StorableSidebar.json"), {"sidebar": {"containers": [
        {"global": {}}, {"spaces": ["SPACE-1", {"id": "SPACE-1", "title": "MARKER"}],
                         "items": ["TAB-1", {"id": "TAB-1", "data": {"tab": {"savedURL": "https://book.example/0"}}}]}]}})
    q = {"mk": ranking_entry("https://page.example/1"),            # Cra has this key already
         "pa": ranking_entry("https://page.example/2"),
         "PB ": ranking_entry("https://page.example/3", "chromiumNavigateWhatYouTyped"),
         "tb": ranking_entry("https://tab.example/1", "tab"),
         "se": ranking_entry("https://search.example/?q=MARKER", "chromiumSearchWhatYouTyped"),
         "st": ranking_entry(None, "searchWhatYouTyped"),
         "fi": ranking_entry("file:///MARKER")}
    write_json(os.path.join(arc, "StorableCommandBarAdditionalRanking.json"),
               {"version": 1, "dataByProfile": {"Default": {"queriesToSelectedArchetype": q}}})
    write_json(os.path.join(arc, "StorableKeyBindings.json"), {"version": 1})
    if not with_user_data:
        return arc
    ud = os.path.join(arc, "User Data")
    prof = os.path.join(ud, "Default")
    write(os.path.join(ud, "Last Version"), "158.0.1.2")
    con = create_db(os.path.join(prof, "History"), "arc_history_schema.sql",
                    {"version": 70, "last_compatible_version": 69})
    old = NOW - datetime.timedelta(days=400)
    # CRA_URLS: the same visits as Cra, plus one old visit on the first; ARC_EXTRA_URLS: two old visits each.
    add_history(con, [(CRA_URLS[0], [NOW - datetime.timedelta(days=5), old])]
                + [(u, [NOW - datetime.timedelta(days=5)]) for u in CRA_URLS[1:]]
                + [(u, [old, old + datetime.timedelta(days=1)]) for u in ARC_EXTRA_URLS])
    con.close()
    con = create_db(os.path.join(prof, "Favicons"), "arc_favicons_schema.sql",
                    {"version": 9, "last_compatible_version": 9})
    con.execute("INSERT INTO favicons (id, url, icon_type) VALUES (1, 'https://arc-only.example/favicon.ico', 1)")
    for u in [CRA_URLS[0], CRA_URLS[1]] + ARC_EXTRA_URLS + ["https://nowhere.example/"]:
        con.execute("INSERT INTO icon_mapping (page_url, icon_id) VALUES (?, 1)", (u,))
    con.commit()
    con.close()
    day = chrome_us(datetime.datetime(2030, 1, 5, tzinfo=datetime.timezone.utc))
    write_json(os.path.join(prof, "Bookmarks"), {"roots": {"bookmark_bar": {"type": "folder", "name": "Bar", "children": [
        {"type": "folder", "name": "Imported From Safari", "children": [
            {"type": "url", "name": "MARKER", "url": "https://book.example/%d" % i, "date_added": str(day + i)}
            for i in range(30)]}]}, "other": {"type": "folder", "children": []}}})
    write_json(os.path.join(prof, "Preferences"), {
        "profile": {"content_settings": {"exceptions": {
            "geolocation": {"https://a.example:443,*": {"setting": 1}, "https://b.example:443,*": {"setting": 2}},
            "notifications": {"https://c.example:443,*": {"setting": 2}},
            "site_engagement": {"https://d.example:443,*": {"setting": {"rawScore": 1}}}}}},
        "partition": {"per_host_zoom_levels": {"x": {"zoom.example": {"zoom_level": 1.0}}}},
        "protocol_handler": {"allowed_origin_protocol_pairs": {"https://app.example": {"zoommtg": True}}}})
    os.makedirs(os.path.join(prof, "Network"), exist_ok=True)
    con = sqlite3.connect(os.path.join(prof, "Network", "Cookies"))
    con.execute("CREATE TABLE cookies (host_key TEXT, top_frame_site_key TEXT, name TEXT, encrypted_value BLOB, "
                "has_expires INTEGER, expires_utc INTEGER)")
    future, past = chrome_us(NOW + datetime.timedelta(days=30)), chrome_us(NOW - datetime.timedelta(days=30))
    con.executemany("INSERT INTO cookies VALUES ('.cookie.example', ?, 'MARKER', X'00', 1, ?)",
                    [("", future)] * 5 + [("https://top.example", future)] * 2 + [("", past)] * 3)
    con.commit()
    con.close()
    # caches that copy leaves out
    write(os.path.join(prof, "Cache", "data_0"), b"MARKER cache")
    write(os.path.join(ud, "Safe Browsing", "list"), b"MARKER list")
    write(os.path.join(ud, "SingletonCookie"), b"x")
    return arc


def arc_prefs_plist(path, **values):
    prefs = {"modalEnabled": False, "globalLittleBrowserHotkeyEnabled": False}
    prefs.update(values)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        plistlib.dump(prefs, f)


def make_arc_live(ctx, **kw):
    arc = fill_arc_folder(ctx.default_arc_dir, **kw)
    write(os.path.join(ctx.default_firestore_dir, "bcny-arc-server", "main", "000001.log"), b"MARKER fs")
    arc_prefs_plist(os.path.join(ctx.prefs_dir, "company.thebrowser.Browser.plist"))
    return arc


def make_arc_copy(ctx, name=COPY_NAME, **kw):
    """An Arc copy as `copy` makes it, built directly (no copy run needed)."""
    from arc2cra.arccopy import write_manifest
    run = os.path.join(ctx.default_export_root, name)
    raw = os.path.join(run, "raw")
    fill_arc_folder(os.path.join(raw, "Arc"), **kw)
    arc_prefs_plist(os.path.join(raw, "company.thebrowser.Browser.plist"))
    write(os.path.join(raw, "COPY-LOG.txt"), "Arc copy made: 2030-02-20 10:00:00 UTC\nArc version: 1.2.3\n")
    write_manifest(raw)
    return run


# ----------------------------------------------------------------------------------------------- running

def run_cli(ctx, argv):
    out, err = io.StringIO(), io.StringIO()
    # argparse writes usage errors to sys.stderr itself: catch those too.
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        code = cli.main(argv, ctx=ctx, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def run_json(ctx, argv):
    code, out, err = run_cli(ctx, list(argv) + ["--json"])
    return code, json.loads(out), err


def snapshot(folder):
    """{relative path: sha256} of every file under folder (links as their target)."""
    import hashlib
    out = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        for f in filenames:
            p = os.path.join(dirpath, f)
            if os.path.islink(p):
                out[os.path.relpath(p, folder)] = "link:" + os.readlink(p)
            else:
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, folder)] = hashlib.sha256(fh.read()).hexdigest()
    return out


def sha(path):
    import hashlib
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def rows(path, sql, params=()):
    """Read rows from a SQLite file without writing to it."""
    import urllib.parse
    con = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def tree_text(folder, skip_dirs=("backup", "build", "stale")):
    """All text of the tool's own records in a run folder tree (backups and builds hold data by design)."""
    chunks = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith("rolled-back")]
        for f in filenames:
            if f.endswith((".json", ".txt")) and f != "created-files.tsv":
                with open(os.path.join(dirpath, f), "rb") as fh:
                    chunks.append(fh.read().decode("utf-8", "replace"))
    return "\n".join(chunks)


class TempCase(unittest.TestCase):
    """A test case with a fresh temporary home and context."""

    maxDiff = None

    def cli(self, *argv):
        """Run the tool; assert nothing it printed carries a value from the synthetic data."""
        code, out, err = run_cli(self.ctx, [str(a) for a in argv])
        self.assertClean(out, err)
        return code, out, err

    def cli_json(self, *argv):
        code, out, err = run_cli(self.ctx, [str(a) for a in argv] + ["--json"])
        self.assertClean(out, err)
        return code, json.loads(out), err

    def runs_of(self, step, status=None):
        from arc2cra import safety
        return [(p, r) for p, r in safety.iter_runs(self.ctx.default_runs_root, step)
                if status is None or r["status"] == status]

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="arc2cra-test-")
        self.root = os.path.realpath(self._td.name)
        self.ctx = make_ctx(self.root)

    def tearDown(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            for n in dirnames + filenames:
                p = os.path.join(dirpath, n)
                if not os.path.islink(p):
                    try:
                        os.chmod(p, 0o700)
                    except OSError:
                        pass
        self._td.cleanup()

    def assertClean(self, *texts):
        for t in texts:
            for bad in FORBIDDEN:
                self.assertNotIn(bad, t, "output leaked %r" % bad)


@contextlib.contextmanager
def registered_step(step_cls):
    """Register a test-only step for the duration of a block."""
    from arc2cra import steps
    steps.register(step_cls)
    name = step_cls.name
    try:
        yield steps._REGISTRY[name]
    finally:
        steps._REGISTRY.pop(name, None)
