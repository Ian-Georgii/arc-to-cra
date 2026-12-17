"""Version gates: app versions are advisory, file structure is mandatory.

Cra ships updates often, sometimes twice a day. A pin on its app version alone would break every
week, and would not catch a real format change either. So there are two kinds of gate:

  advisory    The Cra app version, and the schema version numbers inside Cra's databases. When one
              is not a version this tool was tested with, the tool refuses, says what it found and
              what it knows, and points at the Issues page. --allow-untested-versions lets you go on.
  structural  The shape of what the tool reads and writes: required tables and columns, no new
              NOT NULL column without a default, integrity checks, the exact JSON shape Cra's
              decoder accepts, no .corrupt files. These refuse with no way around them.

`--allow-untested-versions` never bypasses a structural gate.

Info items (the Arc app version, the Chromium version inside a copy) are recorded, never gated:
Arc no longer changes, and its files are checked by shape anyway.
"""

import collections
import os
import plistlib

from .errors import Unsupported

#: Cra app versions this tool was tested with. Bump after re-running the suite and a rehearsal.
#: 1.0.0: Cra's source at tag v1.0.0 keeps every format the steps read and write as at v0.1.71 (the same
#: engine, Chromium 159; the same ArchivedItem, RankingData, habit keys and JSONStore coder; TabData only
#: gains an optional containerID). tests/test_cra_1_0.py pins those facts and runs every step on a synthetic
#: folder in Cra 1.0.0's shape.
#: 1.0.1: the same engine branch (Chromium 159.0.8154), JSONStore coder, ArchivedItem, TabData and RankingData. Cra's
#: own Arc import now also brings Arc's Cmd-T memory (same key and 500 cap), up to 10,000 archived tabs (same de-dup
#: by address) and, with Settings ticked, 10 of the 12 habits; littleWindowOnOptionCommandClick is on by default,
#: behind a one-time mark; a tab container loads every Extensions folder a profile list names.
#: tests/test_cra_1_0_1.py pins those.
TESTED_CRA_VERSIONS = ("0.1.71", "1.0.0", "1.0.1")

#: From this Cra version on, Cra's own Arc import brings what the archive, cmdt and habits steps add (see above).
CRA_IMPORT_BRINGS_MORE = (1, 0, 1)

#: Chromium's History database at Chrome 159: meta.version and the highest last_compatible_version.
HISTORY_SCHEMA_VERSION = 70
HISTORY_MAX_COMPATIBLE = 70
#: Chromium's Favicons database at Chrome 159.
FAVICONS_SCHEMA_VERSION = 9
FAVICONS_COMPATIBLE_VERSION = 9

ISSUES_HINT = ("If you think this version should work, open an issue on the arc-to-cra repository's "
               "Issues page with the output of `doctor` (it holds counts and versions only).")
OVERRIDE_FLAG = "--allow-untested-versions"

ADVISORY = "advisory"
STRUCTURAL = "structural"
INFO = "info"


def read_app_version(app_path):
    """CFBundleShortVersionString of an .app bundle, or None."""
    if not app_path:
        return None
    plist = os.path.join(app_path, "Contents", "Info.plist")
    try:
        with open(plist, "rb") as f:
            info = plistlib.load(f)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    v = info.get("CFBundleShortVersionString") if isinstance(info, dict) else None
    return v if isinstance(v, str) and 0 < len(v) <= 40 else None


def cra_app_version(ctx, cra_app=None):
    return read_app_version(ctx.find_app("Cra", cra_app))


def version_tuple(version):
    """"1.0.1" -> (1, 0, 1); None for anything that is not dot-separated numbers."""
    parts = version.split(".") if isinstance(version, str) else []
    if not parts or not all(p.isdigit() and len(p) <= 6 for p in parts):
        return None
    return tuple(int(p) for p in parts)


def cra_import_brings_more(version):
    """Whether this Cra's own Arc import brings Cmd-T memory, up to 10,000 archived tabs and most habits itself
    (1.0.1 and later). False for an unknown version: the steps then keep their behaviour for older Cra."""
    t = version_tuple(version)
    return t is not None and t >= CRA_IMPORT_BRINGS_MORE


def arc_app_version(ctx, arc_copy=None):
    """(version, source): the installed Arc.app, else the copy's COPY-LOG.txt line, else None."""
    v = read_app_version(ctx.find_app("Arc"))
    if v:
        return v, "app"
    if arc_copy is not None:
        try:
            with open(arc_copy.copy_log, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("Arc version:"):
                        found = line.split(":", 1)[1].strip()
                        if found and found != "unknown" and len(found) <= 40:
                            return found, "copy log"
        except OSError:
            pass
    return None, None


def chromium_version_of_copy(arc_copy):
    """The Chromium version Arc last ran (User Data/Last Version in the copy), or None."""
    try:
        with open(arc_copy.last_version, "r", encoding="ascii", errors="replace") as f:
            v = f.read(64).strip()
    except OSError:
        return None
    return v if v and all(c.isdigit() or c == "." for c in v) else None


def sqlite_meta(con):
    """(version, last_compatible_version) from a Chromium database's meta table, as ints or None."""
    try:
        rows = dict(con.execute("SELECT key, value FROM meta WHERE key IN ('version', 'last_compatible_version')"))
    except Exception:
        return None, None

    def as_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    return as_int(rows.get("version")), as_int(rows.get("last_compatible_version"))


class Gate(object):
    """Collects version findings and refuses as soon as one fails.

    advisory(): refuses with exit 3 unless allow_untested; the finding records the override.
    structural(): refuses with exit 3, always.
    info(): only recorded.
    """

    def __init__(self, allow_untested=False):
        self.allow_untested = bool(allow_untested)
        self.findings = []

    def info(self, name, value):
        self.findings.append(collections.OrderedDict([("name", name), ("kind", INFO), ("found", value)]))
        return value

    def advisory(self, name, found, known, label=None, known_text=None):
        known = list(known)
        ok = found in known
        known_text = known_text or ", ".join(str(k) for k in known)
        f = collections.OrderedDict([("name", name), ("kind", ADVISORY), ("found", found), ("known", known_text),
                                     ("ok", ok), ("overridden", bool(not ok and self.allow_untested))])
        self.findings.append(f)
        if not ok and not self.allow_untested:
            what = label or name
            raise Unsupported("%s is %s, which this tool was not tested with (tested: %s). Nothing was changed."
                              % (what, "not found" if found is None else found, known_text),
                              hint="Structural checks still guard every write. To go on anyway, add %s. %s"
                                   % (OVERRIDE_FLAG, ISSUES_HINT))
        return ok

    def structural(self, name, ok, detail=None):
        f = collections.OrderedDict([("name", name), ("kind", STRUCTURAL), ("ok", bool(ok))])
        if detail:
            f["detail"] = detail
        self.findings.append(f)
        if not ok:
            raise Unsupported("%s failed a structural check%s. Nothing was changed."
                              % (name, (": " + detail) if detail else ""),
                              hint="This check has no override. " + ISSUES_HINT)
        return True

    def as_list(self):
        return [dict(f) for f in self.findings]


def check_cra_app(gate, ctx, cra_app=None):
    """Advisory: the installed Cra's version is a tested one."""
    return gate.advisory("cra_app_version", cra_app_version(ctx, cra_app), TESTED_CRA_VERSIONS, "Cra's version")


def check_history_meta(gate, con, label):
    """History: meta version 70 and last_compatible_version <= 70 are advisory; a missing or
    unreadable meta table is structural."""
    version, compat = sqlite_meta(con)
    gate.structural("%s meta table" % label, version is not None and compat is not None,
                    "meta version unreadable")
    gate.advisory("%s schema version" % label, version, (HISTORY_SCHEMA_VERSION,))
    gate.advisory("%s last compatible version" % label, compat, range(0, HISTORY_MAX_COMPATIBLE + 1),
                  known_text="%d or lower" % HISTORY_MAX_COMPATIBLE)
    return version, compat


def check_favicons_meta(gate, con, label):
    version, compat = sqlite_meta(con)
    gate.structural("%s meta table" % label, version is not None and compat is not None,
                    "meta version unreadable")
    gate.advisory("%s schema version" % label, version, (FAVICONS_SCHEMA_VERSION,))
    gate.advisory("%s last compatible version" % label, compat, (FAVICONS_COMPATIBLE_VERSION,))
    return version, compat


def table_columns(con, table):
    """[(name, type, notnull, default, pk)] for a table."""
    return [(r[1], r[2], r[3], r[4], r[5])
            for r in con.execute('PRAGMA table_info("%s")' % table.replace('"', '""'))]


def check_required_columns(gate, con, label, table, required, refuse_new_not_null=True):
    """Structural: the table exists with every required column; with refuse_new_not_null, no extra
    NOT NULL column without a default (a write that names its columns would fail on it)."""
    cols = table_columns(con, table)
    gate.structural("%s table %s" % (label, table), bool(cols), "table missing")
    have = {c[0] for c in cols}
    missing = [c for c in required if c not in have]
    gate.structural("%s table %s columns" % (label, table), not missing,
                    "missing columns: " + ",".join(missing) if missing else None)
    if refuse_new_not_null:
        drift = [c[0] for c in cols if c[0] not in required and c[2] and c[3] is None and not c[4]]
        gate.structural("%s table %s new columns" % (label, table), not drift,
                        "new NOT NULL column without a default: " + ",".join(drift) if drift else None)
    return cols


def check_integrity(gate, con, label, quick=True):
    """Structural: PRAGMA quick_check (or integrity_check) says exactly ok."""
    pragma = "quick_check" if quick else "integrity_check"
    rows = [r[0] for r in con.execute("PRAGMA %s" % pragma)]
    gate.structural("%s %s" % (label, pragma), rows == ["ok"], "%d problem(s) reported" % len(rows))
    return True
