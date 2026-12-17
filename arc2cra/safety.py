"""The shared safety rules. Every writing step goes through these; none writes Cra's files any other way.

1. Dry run by default. --go applies, and only when a dry run of the same step saw exactly the same
   input files (same SHA-256 hashes). Anything changed since: refuse, run the dry run again.
2. Refuse while Cra or Arc runs: a process with that name (pgrep -x), any process from the app
   bundle (pgrep -f), or Chromium's SingletonLock in Cra's folder (even a stale one: start Cra and
   quit it once to clear it). Checked again right before every swap.
3. Full backup first, into the run folder: a byte copy with mode and times kept (like cp -p),
   a SHA-256 of each, written to SHA256SUMS (the format `shasum -a 256 -c` reads), and each copy
   checked against the live file.
4. Build into a new file inside a private (0700) run folder. Never write in place. Refuse if an
   output exists.
5. Swap atomically: copy the result next to the target as <name>.arc2cra-new, check its hash,
   rename it over the target (one rename in one folder), read it back and hash it again.
6. Refuse leftover .corrupt files, symlinked targets, hot SQLite journals, non-empty WAL files and
   leftover staging files.
7. Write UNDO.txt (the exact undo command, every flag spelled out) before the first swap, and print
   the undo command on success and on any failure after the swap point.
8. Counts only in output and logs. Error messages carry an exception type and a file, table or key
   name, never a value from your data.

The run folder:

    <runs root>/<UTC date>/<step>/<UTC time>/      0700
        RUN.json        what this run is and did (counts, hashes, fixed file names; no data values)
        UNDO.txt        written before the first swap
        backup/         the backed-up live files and SHA256SUMS (all read-only)
        build/          what the step built
        stale/          live journal files moved out of the way during the swap
        rolled-back-*/  what an undo replaced (nothing is deleted)

The default runs root is ~/Downloads/arc2cra, outside this repository. Backups hold your data.
"""

import collections
import datetime
import errno
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import stat
import sys
import urllib.parse

from . import __version__, TOOL_NAME, versions
from .context import ARC_BUNDLE_PATTERN, ARC_PROCESS, CRA_BUNDLE_PATTERN, CRA_PROCESS, CraData
from .errors import (AfterSwapError, Arc2CraError, BrowserRunning, CheckFailed, ChoiceNeeded,  # noqa: F401
                     Refused, Unsupported)

STAGE_SUFFIX = ".arc2cra-new"
SUMS_NAME = "SHA256SUMS"
RUN_RECORD = "RUN.json"
UNDO_NAME = "UNDO.txt"
CREATED_LIST = "created-files.tsv"
SQLITE_READONLY_ROLLBACK = 776
GB = 1024 ** 3

STATUS_STARTED = "started"
STATUS_DRY_RUN = "dry-run"
STATUS_REFUSED = "refused"
STATUS_FAILED = "failed"
STATUS_SWAPPING = "swapping"
STATUS_APPLIED = "applied"
STATUS_FAILED_AFTER_SWAP = "failed-after-swap"
STATUS_UNDONE = "undone"
#: Run states whose files may differ from the backup, so `undo` applies to them.
UNDOABLE = (STATUS_SWAPPING, STATUS_APPLIED, STATUS_FAILED_AFTER_SWAP)


# --------------------------------------------------------------------------------------------- hashing

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def plist_canonical_sha(path):
    """SHA-256 of a plist's content, whatever its byte layout (XML or binary, key order)."""
    import plistlib
    try:
        with open(path, "rb") as f:
            data = plistlib.load(f)
    except Exception:
        raise ValueError("not a plist")
    return sha256_bytes(plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=True))


def sha_or_none(path):
    """SHA-256 of a regular file, or None when there is nothing there."""
    if not os.path.lexists(path):
        return None
    return sha256_file(path)


# --------------------------------------------------------------------------------------------- paths

def norm(path):
    return os.path.normpath(os.path.abspath(os.path.expanduser(path)))


def is_under(path, root):
    """True if path is root or inside it. Case-insensitive, as APFS is by default: refuse more, not less."""
    a = norm(path).lower().rstrip(os.sep)
    b = norm(root).lower().rstrip(os.sep)
    return a == b or a.startswith(b + os.sep)


def refuse_inside(path, roots, what):
    """Refuse if path (as given, or with links resolved) is inside any of roots: {label: folder}."""
    for candidate in (norm(path), os.path.realpath(norm(path))):
        for label, root in roots.items():
            if root and (is_under(candidate, root) or is_under(candidate, os.path.realpath(norm(root)))):
                raise Refused("%s is inside %s" % (what, label))


def require_regular_file(path, what):
    """The file must exist, be a plain file, and not be a symbolic link."""
    if os.path.islink(path):
        raise Refused("%s is a symbolic link; the tool does not follow links into Cra's folder" % what)
    if not os.path.isfile(path):
        raise Unsupported("%s is missing" % what)


def refuse_symlink(path, what):
    if os.path.islink(path):
        raise Refused("%s is a symbolic link; the tool does not follow links into Cra's folder" % what)


def leftovers(folder, names=()):
    """Leftover files in a folder: <name>.corrupt and <name>.new for the given names, and any
    *.corrupt or *.arc2cra-new at all. Returns sorted file names (fixed names, never data)."""
    found = set()
    if not os.path.isdir(folder):
        return []
    try:
        entries = os.listdir(folder)
    except OSError:
        return []
    for e in entries:
        if e.endswith(STAGE_SUFFIX) or e.endswith(".corrupt"):
            found.add(e)
    for n in names:
        for suffix in (".corrupt", ".new", STAGE_SUFFIX):
            if os.path.lexists(os.path.join(folder, n + suffix)):
                found.add(n + suffix)
    return sorted(found)


def refuse_leftovers(folder, names=(), what="Cra's folder"):
    found = leftovers(folder, names)
    if found:
        raise Refused("%d leftover file(s) in %s: %s" % (len(found), what, ", ".join(_safe_names(found))),
                      hint="A .corrupt file means Cra could not read a file and set it aside. A staging file "
                           "means an earlier run stopped half way. Look at them, move them out of the folder, "
                           "then run this again.")


_FIXED_JSON = frozenset(CraData.JSON_STORES + ("imported-browsers.json", "extension-profiles.json"))


def label(path):
    """A file's name for a message, but only when it is a fixed name (History, archive.json and the
    like). Other names, such as icon files named after a site, become "a file"."""
    n = os.path.basename(path)
    base = n[:-len(STAGE_SUFFIX)] if n.endswith(STAGE_SUFFIX) else n
    for suffix in (".corrupt", ".new", ".bak"):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
    if base in _FIXED_JSON or (base and "." not in base and len(base) <= 40
                               and all(c.isalnum() or c in " -_" for c in base)):
        return n
    return "a file"


def _safe_names(names):
    """File names for messages: our fixed names as they are, anything else as a count."""
    out, other = [], 0
    for n in names:
        if label(n) == n:
            out.append(n)
        else:
            other += 1
    if other:
        out.append("%d other" % other)
    return out


# --------------------------------------------------------------------------------------------- sqlite

def journal_state(db_path):
    """absent, empty, cold (header zeroed: nothing to play back) or hot (SQLite would roll it back)."""
    j = db_path + "-journal"
    if not os.path.lexists(j):
        return "absent"
    if os.path.getsize(j) == 0:
        return "empty"
    with open(j, "rb") as f:
        head = f.read(8)
    return "cold" if not any(head) else "hot"


def wal_state(db_path):
    """absent, empty or present (a non-empty -wal file holds changes not yet in the database)."""
    w = db_path + "-wal"
    if not os.path.lexists(w):
        return "absent"
    return "present" if os.path.getsize(w) > 0 else "empty"


def refuse_unsettled_db(db_path, what):
    """Refuse a hot journal or a non-empty WAL: the database is not settled."""
    if journal_state(db_path) == "hot":
        raise Refused("%s has a hot journal (unfinished changes)" % what,
                      hint="Start Cra, quit it with Cmd-Q, and run this again.")
    if wal_state(db_path) == "present":
        raise Refused("%s has a non-empty -wal file (unfinished changes)" % what,
                      hint="Start Cra, quit it with Cmd-Q, and run this again.")


class HotJournal(Refused):
    pass


def open_ro(path):
    """Open a SQLite file read-only, without letting it run anything. A hot journal makes it fail:
    reading such a file would need SQLite to roll the journal back, which is a write."""
    hot = HotJournal("a database has a hot journal; it cannot be read without changing it",
                     hint="Start the browser, quit it with Cmd-Q, and run this again.")
    if journal_state(path) == "hot":
        raise hot
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA cell_size_check=ON")
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as e:
        con.close()
        text = str(e).lower()
        if getattr(e, "sqlite_errorcode", None) == SQLITE_READONLY_ROLLBACK or "readonly" in text \
                or "read-only" in text or "rollback" in text:
            raise hot
        raise
    return con


# --------------------------------------------------------------------------------------------- disk

def free_bytes(path):
    """Free space on the volume that holds path (or its nearest existing parent)."""
    p = norm(path)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return shutil.disk_usage(p).free


def need_space(path, nbytes, what="the run folder"):
    free = free_bytes(path)
    if free < nbytes:
        raise Refused("not enough free disk space for %s: about %d MB needed, %d MB free"
                      % (what, nbytes // (1024 * 1024) + 1, free // (1024 * 1024)),
                      hint="Free some space and run this again.")
    return free


# --------------------------------------------------------------------------------------------- browsers

class BrowserState(object):
    """Is an app running, and why we think so. `reasons` are fixed labels."""

    def __init__(self, app):
        self.app = app
        self.reasons = []
        self.lock = "absent"     # absent, live, stale, unknown

    @property
    def running(self):
        return bool(self.reasons)

    def as_dict(self):
        return collections.OrderedDict([("running", self.running), ("reasons", list(self.reasons)),
                                        ("singleton_lock", self.lock)])


def _lock_state(ctx, lock_path):
    if not os.path.lexists(lock_path):
        return "absent"
    try:
        target = os.readlink(lock_path)
    except OSError:
        return "unknown"
    pid = target.rsplit("-", 1)[-1]
    if not pid.isdigit():
        return "unknown"
    return "live" if ctx.probe.pid_alive(int(pid)) else "stale"


def cra_state(ctx, cra_dir):
    """Cra counts as running on any of: a process named Cra, a process from Cra.app, or Chromium's
    SingletonLock in Cra's folder, live or stale. Cra can always be started and quit to clear a lock."""
    st = BrowserState("Cra")
    if ctx.probe.by_name(CRA_PROCESS):
        st.reasons.append("a process named Cra")
    if ctx.probe.by_pattern(CRA_BUNDLE_PATTERN):
        st.reasons.append("a process from Cra.app")
    if cra_dir:
        st.lock = _lock_state(ctx, CraData(cra_dir).singleton_lock)
        if st.lock != "absent":
            st.reasons.append("Chromium's SingletonLock in Cra's folder (%s)" % st.lock)
    return st


def arc_state(ctx, arc_dir):
    """Arc counts as running on a process named Arc, a process from Arc.app, or a SingletonLock whose
    process is alive. A stale Arc lock is only reported: once Arc is gone it can never be cleared."""
    st = BrowserState("Arc")
    if ctx.probe.by_name(ARC_PROCESS):
        st.reasons.append("a process named Arc")
    if ctx.probe.by_pattern(ARC_BUNDLE_PATTERN):
        st.reasons.append("a process from Arc.app")
    if arc_dir:
        st.lock = _lock_state(ctx, os.path.join(arc_dir, "User Data", "SingletonLock"))
        if st.lock == "live":
            st.reasons.append("Chromium's SingletonLock in Arc's folder (live)")
    return st


def refuse_if_running(ctx, cra_dir=None, arc_dir=None, check_cra=True, check_arc=True):
    """Raise BrowserRunning (exit 4) if Cra or Arc runs. arc_dir defaults to Arc's usual folder."""
    if check_cra:
        st = cra_state(ctx, cra_dir)
        if st.running:
            raise BrowserRunning("Cra is running (%s)" % "; ".join(st.reasons),
                                 hint="Quit Cra with Cmd-Q (also from the menu bar if it stays there). If Cra "
                                      "is not running, a stale lock is left: start Cra, quit it, and run this "
                                      "again.")
    if check_arc:
        st = arc_state(ctx, arc_dir if arc_dir is not None else ctx.default_arc_dir)
        if st.running:
            raise BrowserRunning("Arc is running (%s)" % "; ".join(st.reasons),
                                 hint="Quit Arc with Cmd-Q and run this again.")


# --------------------------------------------------------------------------------------------- files

def fsync_dir(folder):
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def make_private_dir(path):
    """Make a folder with mode 0700. Refuses if it exists already."""
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)
    return path


def ensure_private_dirs(path):
    """Make path and any missing parents; every folder made here gets 0700. Existing ones are left."""
    path = norm(path)
    missing = []
    p = path
    while not os.path.isdir(p):
        missing.append(p)
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    for d in reversed(missing):
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass
        os.chmod(d, 0o700)
    return path


def copy_exclusive(src, dst, keep_stat=True, mode=None):
    """Copy src to a NEW file dst (refuses an existing one), fsync it. keep_stat copies mode and times
    as `cp -p` does; mode sets the mode instead."""
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(src, "rb") as fin, os.fdopen(fd, "wb") as fout:
            fd = None
            shutil.copyfileobj(fin, fout, 1 << 20)
            fout.flush()
            os.fsync(fout.fileno())
    finally:
        if fd is not None:
            os.close(fd)
    if keep_stat:
        shutil.copystat(src, dst, follow_symlinks=False)
    if mode is not None:
        os.chmod(dst, mode)
    return dst


def write_new_file(path, data, mode=0o600):
    """Write bytes to a NEW file (O_EXCL) and fsync it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, mode)
    return path


def write_json_atomic(path, obj, mode=0o600):
    """Write JSON next to path, then rename over it (for the tool's own records, never Cra's files)."""
    tmp = path + ".tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    write_new_file(tmp, (json.dumps(obj, indent=2, sort_keys=False) + "\n").encode("utf-8"), mode)
    os.replace(tmp, path)
    fsync_dir(os.path.dirname(path))


def read_json(path):
    with open(path, "rb") as f:
        return json.loads(f.read().decode("utf-8"))


def file_mode(path, default=0o600):
    try:
        return stat.S_IMODE(os.lstat(path).st_mode)
    except OSError:
        return default


def atomic_install(src, target, expect_sha, mode=None, guard=None):
    """Put a copy of src in place of target with one rename in target's folder.

    1. target must be a plain file (not a link); <target>.arc2cra-new must not exist.
    2. Copy src to <target>.arc2cra-new, fsync, set the mode (target's own unless given).
    3. Check the copy's SHA-256 equals expect_sha, else remove it and refuse.
    4. Call guard() (re-checks that the browser is quit and nothing changed), then rename.
    5. Read target back: its SHA-256 must equal expect_sha, else raise CheckFailed.
    Returns the mode used.
    """
    folder = os.path.dirname(target)
    stage = target + STAGE_SUFFIX
    refuse_symlink(target, label(target))
    if os.path.lexists(target) and not os.path.isfile(target):
        raise Refused("%s is not a plain file" % label(target))
    if os.path.lexists(stage):
        raise Refused("a staging file %s is left over" % label(stage),
                      hint="An earlier run stopped half way. Move the file out of Cra's folder and run again.")
    if mode is None:
        mode = file_mode(target, 0o600) if os.path.lexists(target) else 0o600
    copy_exclusive(src, stage, keep_stat=False, mode=mode)
    try:
        got = sha256_file(stage)
        if got != expect_sha:
            raise Refused("the staged copy of %s has the wrong hash; nothing was replaced" % label(target))
        if guard is not None:
            guard()
    except BaseException:
        try:
            os.unlink(stage)
        except OSError:
            pass
        raise
    os.replace(stage, target)
    fsync_dir(folder)
    if sha256_file(target) != expect_sha:
        raise CheckFailed("%s does not read back as written" % label(target))
    return mode


def create_new_file(src, target, expect_sha, mode=0o644, guard=None):
    """Make target, which must not exist, a copy of src: a staging file hard-linked into place.
    The link fails rather than replace a file that appeared meanwhile."""
    stage = target + STAGE_SUFFIX
    if os.path.lexists(target):
        raise Refused("%s exists already; it was expected to be absent" % label(target))
    if os.path.lexists(stage):
        raise Refused("a staging file %s is left over" % label(stage))
    copy_exclusive(src, stage, keep_stat=False, mode=mode)
    try:
        if sha256_file(stage) != expect_sha:
            raise Refused("the staged copy of %s has the wrong hash; nothing was made" % label(target))
        if guard is not None:
            guard()
        os.link(stage, target)
    finally:
        try:
            os.unlink(stage)
        except OSError:
            pass
    fsync_dir(os.path.dirname(target))
    if sha256_file(target) != expect_sha:
        raise CheckFailed("%s does not read back as written" % label(target))


def move_aside(path, dest_dir):
    """Move a file into dest_dir (same name). Across volumes: copy, check the hash, then remove."""
    dest = os.path.join(dest_dir, os.path.basename(path))
    if os.path.lexists(dest):
        raise Refused("%s is already in the folder it would be moved to" % label(path))
    try:
        os.rename(path, dest)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        if os.path.islink(path):
            os.symlink(os.readlink(path), dest)
        else:
            copy_exclusive(path, dest)
            if sha256_file(dest) != sha256_file(path):
                raise CheckFailed("a moved file did not copy correctly; the original was kept")
        os.unlink(path)
    fsync_dir(os.path.dirname(path))
    return dest


# --------------------------------------------------------------------------------------------- SHA256SUMS

def _sums_escape(name):
    if "\\" in name or "\n" in name:
        return True, name.replace("\\", "\\\\").replace("\n", "\\n")
    return False, name


def _sums_unescape(name):
    out, i = [], 0
    while i < len(name):
        c = name[i]
        if c == "\\" and i + 1 < len(name):
            out.append("\n" if name[i + 1] == "n" else name[i + 1])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def format_sums(entries):
    """entries: [(sha, name)] -> SHA256SUMS text in shasum's format."""
    lines = []
    for sha, name in entries:
        esc, n = _sums_escape(name)
        lines.append("%s%s  %s\n" % ("\\" if esc else "", sha, n))
    return "".join(lines)


def parse_sums(text):
    out = collections.OrderedDict()
    for line in text.splitlines():
        if not line:
            continue
        esc = line.startswith("\\")
        if esc:
            line = line[1:]
        if len(line) < 67 or line[64:66] != "  ":
            raise CheckFailed("a SHA256SUMS line is malformed")
        sha, name = line[:64], line[66:]
        if esc:
            name = _sums_unescape(name)
        if not all(c in "0123456789abcdef" for c in sha):
            raise CheckFailed("a SHA256SUMS line is malformed")
        out[name] = sha
    return out


def verify_sums(folder, sums_name=SUMS_NAME):
    """Check every file listed in folder/SHA256SUMS. Returns {"files": n, "bad": [names]}."""
    path = os.path.join(folder, sums_name)
    if not os.path.isfile(path):
        raise CheckFailed("%s is missing from the backup" % sums_name)
    with open(path, "r", encoding="utf-8") as f:
        sums = parse_sums(f.read())
    bad = []
    for name, sha in sums.items():
        p = os.path.join(folder, name)
        if os.path.islink(p) or not os.path.isfile(p) or sha256_file(p) != sha:
            bad.append(name)
    return {"files": len(sums), "bad": bad, "sums": sums}


class Backup(object):
    """Backed-up live files of one run, in <run>/backup/, with SHA256SUMS.

    Names are the file names as they are in Cra's folder (fixed names such as History or
    archive.json), so the folder reads the same way by hand. A file that was absent is recorded as
    absent: an undo then knows to remove what the run made.
    """

    def __init__(self, folder, cra):
        self.folder = folder
        self.cra = cra
        self.entries = collections.OrderedDict()   # name -> {"rel", "sha256" (None if absent), "bytes"}
        self.live_checks = {}
        self.sealed = False

    def add(self, live_path, name=None, required=True):
        if self.sealed:
            raise Refused("internal: the backup is sealed already")
        name = name or os.path.basename(live_path)
        if "/" in name or name in ("", ".", "..", SUMS_NAME) or name in self.entries:
            raise Refused("internal: bad backup name")
        rel = self.cra.rel(live_path)
        if not os.path.lexists(live_path):
            if required:
                raise Unsupported("%s is missing from Cra's folder" % label(name),
                                  hint="Open Cra once and quit it, then run this again.")
            self.entries[name] = {"rel": rel, "sha256": None, "bytes": None}
            return None
        require_regular_file(live_path, label(name))
        dst = os.path.join(self.folder, name)
        mode = file_mode(live_path)
        copy_exclusive(live_path, dst, keep_stat=True)
        got = sha256_file(dst)
        if got != sha256_file(live_path):
            raise Refused("the backup of %s differs from the live file; did Cra start?" % label(name))
        os.chmod(dst, 0o400)
        self.entries[name] = {"rel": rel, "sha256": got, "bytes": os.path.getsize(dst), "mode": "%o" % mode}
        return dst

    def add_external(self, src, name, canonical_sha=None, live_check=None):
        """Keep a file that is not in Cra's folder (a `defaults export` of a preferences domain).
        canonical_sha: a hash of its content that does not depend on byte layout (for the fingerprint).
        live_check(): True while the live thing still equals this backup (checked before the swap)."""
        if self.sealed:
            raise Refused("internal: the backup is sealed already")
        if "/" in name or name in ("", ".", "..", SUMS_NAME) or name in self.entries:
            raise Refused("internal: bad backup name")
        dst = os.path.join(self.folder, name)
        copy_exclusive(src, dst, keep_stat=False, mode=0o400)
        self.entries[name] = {"rel": None, "sha256": sha256_file(dst), "bytes": os.path.getsize(dst),
                              "external": True, "canonical_sha256": canonical_sha}
        if live_check is not None:
            self.live_checks[name] = live_check
        return dst

    def path(self, name):
        e = self.entries.get(name)
        if not e or e["sha256"] is None:
            return None
        return os.path.join(self.folder, name)

    def seal(self):
        if self.sealed:
            return
        present = [(e["sha256"], n) for n, e in self.entries.items() if e["sha256"] is not None]
        tmp = os.path.join(self.folder, SUMS_NAME + ".tmp")
        write_new_file(tmp, format_sums(present).encode("utf-8"), 0o600)
        os.replace(tmp, os.path.join(self.folder, SUMS_NAME))
        os.chmod(os.path.join(self.folder, SUMS_NAME), 0o400)
        result = verify_sums(self.folder)
        if result["bad"]:
            raise CheckFailed("the backup does not match its SHA256SUMS")
        self.sealed = True

    def changed_since(self):
        """Names of backed-up files whose live file is no longer as backed up (or appeared)."""
        changed = []
        for name, e in self.entries.items():
            if e.get("external"):
                check = self.live_checks.get(name)
                if check is not None and not check():
                    changed.append(name)
                continue
            live = self.cra.abs(e["rel"])
            if e["sha256"] is None:
                if os.path.lexists(live):
                    changed.append(name)
            elif os.path.islink(live) or not os.path.isfile(live) or sha256_file(live) != e["sha256"]:
                changed.append(name)
        return changed

    def as_record(self):
        return {n: dict(e) for n, e in self.entries.items()}


# --------------------------------------------------------------------------------------------- run folders

def utc_stamp(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def utc_iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def protected_roots(ctx, cra_dir=None, export_root=None):
    """Folders a run folder must never be inside."""
    return collections.OrderedDict([
        ("Cra's data folder", cra_dir or ctx.default_cra_dir),
        ("Cra's usual data folder", ctx.default_cra_dir),
        ("Arc's data folder", ctx.default_arc_dir),
        ("the Arc export folder", export_root or ctx.default_export_root),
        ("this tool's own folder", ctx.repo_dir),
    ])


def runs_root_for(ctx, runs_root=None, cra_dir=None, export_root=None):
    root = norm(runs_root or ctx.default_runs_root)
    refuse_inside(root, protected_roots(ctx, cra_dir, export_root), "the runs folder")
    return root


def create_run_folder(ctx, runs_root, step):
    """<runs root>/<UTC date>/<step>/<UTC time>[-n]/ with every new folder 0700."""
    now = ctx.now()
    day = now.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d")
    parent = ensure_private_dirs(os.path.join(runs_root, day, step))
    base = os.path.join(parent, utc_stamp(now))
    for n in range(1, 1000):
        path = base if n == 1 else "%s-%d" % (base, n)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            continue
        os.chmod(path, 0o700)
        return path
    raise Refused("could not make a new run folder")


def iter_runs(runs_root, step=None):
    """(path, record) for every run folder with a readable RUN.json, oldest first."""
    found = []
    if not os.path.isdir(runs_root):
        return found
    for day in sorted(os.listdir(runs_root)):
        dpath = os.path.join(runs_root, day)
        if not os.path.isdir(dpath) or os.path.islink(dpath):
            continue
        for st in sorted(os.listdir(dpath)):
            if step and st != step:
                continue
            spath = os.path.join(dpath, st)
            if not os.path.isdir(spath) or os.path.islink(spath):
                continue
            for run in sorted(os.listdir(spath)):
                rpath = os.path.join(spath, run)
                rec_path = os.path.join(rpath, RUN_RECORD)
                if os.path.islink(rpath) or not os.path.isfile(rec_path):
                    continue
                try:
                    rec = read_json(rec_path)
                except (OSError, ValueError):
                    continue
                if isinstance(rec, dict) and rec.get("tool") == TOOL_NAME:
                    found.append((rpath, rec))
    found.sort(key=lambda pr: (pr[1].get("created_utc", ""), pr[0]))
    return found


def tree_size(path):
    total = 0
    for dirpath, dirnames, filenames in os.walk(path):
        for f in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


# --------------------------------------------------------------------------------------------- undo command

def tool_command(ctx, *args):
    """The argv to run this tool again, by its folder (works with python3 -I from anywhere)."""
    return ["python3", "-I", ctx.tool_dir] + [str(a) for a in args]


def _home_quote(a, home):
    """A path under the home folder as "$HOME/...", which the shell expands to the same path."""
    rest = a[len(home):]
    for ch in ("\\", '"', "$", "`"):
        rest = rest.replace(ch, "\\" + ch)
    return '"$HOME%s"' % rest


def shell_line(argv, home=None):
    """argv as one line to paste into Terminal. With home, paths under it are written "$HOME/...", so the
    line names no user folder."""
    out = []
    for a in argv:
        if home and (a == home or a.startswith(home.rstrip(os.sep) + os.sep)):
            out.append(_home_quote(a, home))
        else:
            out.append(shlex.quote(a))
    return " ".join(out)


def undo_argv(ctx, run_dir, cra_dir, go=True):
    argv = tool_command(ctx, "undo", "--run", run_dir, "--cra-dir", cra_dir)
    if go:
        argv.append("--go")
    return argv


def write_undo_txt(run_dir, argv, home=None):
    text = ("# Undo for this arc2cra run. Quit Cra first (Cmd-Q).\n"
            "# Without --go it is a dry run that only says what it would do.\n"
            "%s\n" % shell_line(argv, home))
    path = os.path.join(run_dir, UNDO_NAME)
    if os.path.lexists(path):
        os.unlink(path)
    write_new_file(path, text.encode("utf-8"), 0o600)
    return path


# --------------------------------------------------------------------------------------------- privacy helpers

def describe_exception(e):
    """A safe one-line description of an unexpected exception: its type, and for OS errors the error
    name. Never the message, which can hold a path or a value."""
    name = type(e).__module__ + "." + type(e).__name__ if type(e).__module__ not in ("builtins",) else type(e).__name__
    if isinstance(e, OSError) and e.errno:
        return "%s %s" % (name, errno.errorcode.get(e.errno, str(e.errno)))
    return name


def counts_only(obj):
    """Check that a counts dict holds only numbers, booleans, None, short safe strings, and dicts or
    lists of those. Raises Refused (an internal error) otherwise."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if o is None or isinstance(o, (bool, int, float)):
            continue
        if isinstance(o, str):
            if len(o) > 200 or "://" in o:
                raise Refused("internal: a count field held text")
            continue
        if isinstance(o, dict):
            for k, v in o.items():
                if not isinstance(k, str) or len(k) > 80 or "://" in k:
                    raise Refused("internal: a count field had an unexpected key")
                stack.append(v)
            continue
        if isinstance(o, (list, tuple)):
            stack.extend(o)
            continue
        raise Refused("internal: a count field held an unexpected type")
    return obj




def _plain_json(obj):
    """obj as JSON would read it back (tuples as lists, keys as strings), for comparisons with RUN.json."""
    return json.loads(json.dumps(obj, sort_keys=True))


# --------------------------------------------------------------------------------------------- the transaction

class Transaction(object):
    """One run of one writing step, from the backup to the swap. Steps never touch Cra's folder
    except through install(), create(), move_aside() and remove_derived(), which only work after
    before_swap() passed.

    The driver (steps.run_step) calls, in order:
        begin()            advisory Cra version gate, browser check, new run folder, RUN.json
        step.plan(tx)      the step backs up (back_up), checks (settle, gate), reads inputs
                           (add_input), builds into build_dir and verifies; it fills tx.counts
        finish_plan()      seals the backup (SHA256SUMS) and computes the plan's fingerprint
        dry run:   finish_dry_run()   prints the counts and the exact --go command
        --go:      confirm_go()       the newest dry run of this step saw the same fingerprint
                   before_swap()      browser check, live files still equal the backup, UNDO.txt
                   step.apply(tx)     install() / create() / move_aside() / remove_derived()
                   finish_applied()   prints the undo command
    """

    def __init__(self, ctx, step, cra, arc=None, go=False, options=None, runs_root=None, export_root=None,
                 allow_untested=False, report=None, cra_app=None):
        self.ctx = ctx
        self.step = step
        self.cra = cra
        self.arc = arc
        self.go = bool(go)
        self.options = collections.OrderedDict(sorted((options or {}).items()))
        counts_only(self.options)
        self.runs_root = runs_root_for(ctx, runs_root, cra.dir, export_root)
        self.report = report
        self.gate = versions.Gate(allow_untested)
        self.cra_app = cra_app
        #: Cra's app version, read in begin() (None when not found).
        self.cra_version = None
        self.run = None
        self.backup = None
        self.inputs = collections.OrderedDict()
        self.counts = collections.OrderedDict()
        self.actions = []
        self.created_count = 0
        self.swap_started = False
        self.dry_run_match = None
        self.record = None
        self.go_argv = None
        self.undo_argv = None

    # ------------------------------------------------------------------ setup
    def begin(self):
        if not self.cra.exists():
            raise Unsupported("Cra's data folder was not found",
                              hint="Open Cra once and quit it, or pass --cra-dir.")
        self.cra_version = versions.cra_app_version(self.ctx, self.cra_app)
        versions.check_cra_app(self.gate, self.ctx, self.cra_app)
        self.refuse_if_running()
        # Rule 6, for every step: a .corrupt file (Cra could not read a file and started it empty) or a
        # staging file from a run that stopped half way must be looked at first.
        refuse_leftovers(self.cra.dir, CraData.JSON_STORES)
        refuse_leftovers(self.cra.profile, ("History", "Favicons"), "Cra's Chromium/Default folder")
        self.run = create_run_folder(self.ctx, self.runs_root, self.step)
        for d in ("backup", "build", "stale"):
            make_private_dir(os.path.join(self.run, d))
        self.backup = Backup(self.backup_dir, self.cra)
        self.undo_argv = undo_argv(self.ctx, self.run, self.cra.dir)
        self.record = collections.OrderedDict([
            ("tool", TOOL_NAME), ("tool_version", __version__), ("step", self.step),
            ("mode", "go" if self.go else "dry-run"), ("status", STATUS_STARTED),
            ("created_utc", utc_iso(self.ctx.now())), ("cra_dir", self.cra.dir),
            ("arc_copy", (self.arc.run_dir or self.arc.raw) if self.arc else None),
            ("cra_app_version", self.cra_version),
            ("options", self.options)])
        self.save()
        return self.run

    def save(self):
        if self.run and self.record is not None:
            self.record["actions"] = list(self.actions)
            self.record["created_files"] = self.created_count
            write_json_atomic(os.path.join(self.run, RUN_RECORD), self.record)

    @property
    def backup_dir(self):
        return os.path.join(self.run, "backup")

    @property
    def build_dir(self):
        return os.path.join(self.run, "build")

    @property
    def stale_dir(self):
        return os.path.join(self.run, "stale")

    def build_path(self, *parts):
        """A new path inside build/. Parent folders are made (0700). Refuses an existing path."""
        p = norm(os.path.join(self.build_dir, *parts))
        if not is_under(p, self.build_dir) or p == norm(self.build_dir):
            raise Refused("internal: a build path left the build folder")
        if os.path.lexists(p):
            raise Refused("internal: an output exists already: %s" % label(p))
        ensure_private_dirs(os.path.dirname(p))
        return p

    def refuse_if_running(self):
        refuse_if_running(self.ctx, self.cra.dir)

    # ------------------------------------------------------------------ inputs and backup
    def add_input(self, label, path):
        """A file the plan reads and never writes (usually from the Arc copy). Its hash goes into the
        fingerprint, so --go refuses if it changed since the dry run."""
        require_regular_file(path, label)
        self.inputs[label] = {"sha256": sha256_file(path), "bytes": os.path.getsize(path)}
        return path

    def back_up(self, live_path, name=None, required=True):
        """Copy a live file of Cra's folder into backup/ (see Backup.add). Returns the copy's path, or
        None when an optional file is absent. Build from the copy, never from the live file."""
        return self.backup.add(live_path, name, required)

    def back_up_defaults(self, domain, name=None):
        """Back up a macOS preferences domain with `defaults export` (into backup/<domain>.plist).
        Before the swap it is exported again and compared by content. Returns the backup's path."""
        name = name or domain + ".plist"
        tmp = os.path.join(self.run, "." + name + ".export")
        if os.path.lexists(tmp):
            os.unlink(tmp)
        if not self.ctx.defaults.export(domain, tmp):
            raise Refused("defaults export of a preferences domain failed; nothing was changed")
        try:
            canon = plist_canonical_sha(tmp)
        except ValueError:
            os.unlink(tmp)
            raise Unsupported("an exported preferences domain could not be read as a plist")

        def unchanged():
            again = os.path.join(self.run, "." + name + ".recheck")
            if os.path.lexists(again):
                os.unlink(again)
            try:
                if not self.ctx.defaults.export(domain, again):
                    return False
                return plist_canonical_sha(again) == canon
            except ValueError:
                return False
            finally:
                if os.path.lexists(again):
                    os.unlink(again)
        try:
            return self.backup.add_external(tmp, name, canonical_sha=canon, live_check=unchanged)
        finally:
            os.unlink(tmp)

    def settle(self, db_path, what):
        """Refuse a hot journal or a non-empty WAL next to a live database."""
        refuse_unsettled_db(db_path, what)

    def need_space(self, nbytes, what="the run folder"):
        return need_space(self.run, nbytes, what)

    def need_space_beside(self, target, nbytes):
        return need_space(os.path.dirname(target), nbytes, "the staging copy in Cra's folder")

    # ------------------------------------------------------------------ plan
    def fingerprint(self):
        self.backup.seal()
        basis = {"step": self.step, "tool_version": __version__, "options": self.options,
                 "inputs": {k: v["sha256"] for k, v in self.inputs.items()},
                 "backup": {k: v.get("canonical_sha256") or v["sha256"] for k, v in self.backup.entries.items()}}
        return sha256_bytes(json.dumps(basis, sort_keys=True).encode("utf-8"))

    def finish_plan(self, counts=None):
        if counts:
            self.counts.update(counts)
        counts_only(self.counts)
        fp = self.fingerprint()
        self.record["fingerprint"] = fp
        self.record["inputs"] = dict(self.inputs)
        self.record["backup"] = self.backup.as_record()
        self.record["counts"] = self.counts
        self.record["versions"] = self.gate.as_list()
        self.save()
        return fp

    def finish_dry_run(self):
        self.record["status"] = STATUS_DRY_RUN
        self.save()
        if self.report is not None:
            self.report.say("DRY RUN: nothing in Cra's folder changed. Plan id %s." % self.record["fingerprint"][:12])
            self.report.say("Run folder: %s" % self.ctx.tilde(self.run))
            if self.go_argv:
                self.report.say("To apply, quit Cra and run:")
                self.report.say("  " + shell_line(self.go_argv, self.ctx.home))
                self.report.put("go_command", shell_line(self.go_argv, self.ctx.home))

    def confirm_go(self):
        """--go applies only what a dry run showed: the newest dry run of this step on this Cra folder
        must have the same fingerprint (same options, same input and backup hashes)."""
        dry = [(p, r) for p, r in iter_runs(self.runs_root, self.step)
               if r.get("status") == STATUS_DRY_RUN and r.get("cra_dir") == self.cra.dir and p != self.run]
        if not dry:
            raise Refused("no dry run of %s was found, so there is nothing to confirm; nothing was changed" % self.step,
                          hint="Run the same command without --go first, read the counts, then add --go.")
        path, rec = dry[-1]
        if rec.get("fingerprint") != self.record.get("fingerprint"):
            raise Refused("Cra's files, the Arc copy or the options changed since your last dry run of %s; "
                          "nothing was changed" % self.step,
                          hint="Run the dry run again, read the new counts, then add --go.")
        # The same inputs must give the same plan: --go applies exactly the counts the dry run showed.
        if _plain_json(rec.get("counts")) != _plain_json(self.record.get("counts")):
            raise Refused("this run's plan differs from what your last dry run of %s showed; nothing was changed"
                          % self.step, hint="Run the dry run again, read the new counts, then add --go.")
        self.dry_run_match = (path, rec)
        self.record["confirmed_by_dry_run"] = path
        self.save()

    # ------------------------------------------------------------------ swap
    def before_swap(self):
        """The last checks before Cra's folder changes, then UNDO.txt. From here on any failure
        prints the undo command."""
        self.refuse_if_running()
        changed = self.backup.changed_since()
        if changed:
            raise Refused("%s changed since the backup; nothing was changed" % ", ".join(_safe_names(changed)),
                          hint="Quit Cra and run the step again.")
        write_undo_txt(self.run, self.undo_argv, self.ctx.home)
        self.record["status"] = STATUS_SWAPPING
        self.record["undo_command"] = self.undo_line()
        self.swap_started = True
        self.save()

    def undo_line(self):
        return shell_line(self.undo_argv, self.ctx.home) if self.undo_argv else None

    def _require_swap(self):
        if not self.swap_started:
            raise Refused("internal: Cra's folder may only change after before_swap()")

    def _inside_cra(self, path):
        if not is_under(path, self.cra.dir) or norm(path) == norm(self.cra.dir):
            raise Refused("internal: a write target is outside Cra's data folder")
        return self.cra.rel(path)

    def install(self, src, target, mode=None, backup_name=None):
        """Replace a live file (backed up in plan) with src, atomically. Returns the new SHA-256."""
        self._require_swap()
        rel = self._inside_cra(target)
        name = backup_name or os.path.basename(target)
        entry = self.backup.entries.get(name)
        if not entry or entry["sha256"] is None or entry["rel"] != rel:
            raise Refused("internal: %s was not backed up before the swap" % label(name))
        expect = sha256_file(src)
        before = entry["sha256"]

        def guard():
            self.refuse_if_running()
            if os.path.islink(target) or not os.path.isfile(target) or sha256_file(target) != before:
                raise Refused("%s changed since the backup; it was not replaced" % label(name))
        used = atomic_install(src, target, expect, mode=mode, guard=guard)
        self.actions.append(collections.OrderedDict([
            ("kind", "installed"), ("target", rel), ("backup", name), ("before_sha256", before),
            ("after_sha256", expect), ("mode", "%o" % used)]))
        self.save()
        return expect

    def create(self, src, target, mode=0o644, listed=False):
        """Make a file that was not there. listed=False: one named file (it must be backed up as
        absent). listed=True: one of many new files (icons); recorded in created-files.tsv, which
        can hold names from your data and so is not a log."""
        self._require_swap()
        rel = self._inside_cra(target)
        if not listed:
            entry = self.backup.entries.get(os.path.basename(target))
            if not entry or entry["sha256"] is not None or entry["rel"] != rel:
                raise Refused("internal: %s was not recorded as absent before the swap" % label(target))
        expect = sha256_file(src)
        create_new_file(src, target, expect, mode=mode, guard=self.refuse_if_running)
        if listed:
            line = "%s\t%s\n" % (expect, rel)
            with open(os.path.join(self.run, CREATED_LIST), "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(os.path.join(self.run, CREATED_LIST), 0o600)
            self.created_count += 1
            if self.created_count == 1 or self.created_count % 500 == 0:
                self.save()
        else:
            self.actions.append(collections.OrderedDict([("kind", "created"), ("target", rel),
                                                         ("backup", os.path.basename(target)),
                                                         ("after_sha256", expect)]))
            self.save()
        return expect

    def make_dir(self, path):
        """Make a folder inside Cra's data folder if it is missing (for example Favicons/). Undo removes
        it again only if it is empty then."""
        self._require_swap()
        rel = self._inside_cra(path)
        if os.path.isdir(path) and not os.path.islink(path):
            return path
        if os.path.lexists(path):
            raise Refused("%s is in the way of a folder" % label(path))
        os.mkdir(path, 0o755)
        self.actions.append(collections.OrderedDict([("kind", "made_dir"), ("target", rel)]))
        self.save()
        return path

    def move_aside(self, live_path):
        """Move a live file (a stale journal) into stale/. Undo puts it back if it is empty or cold."""
        self._require_swap()
        rel = self._inside_cra(live_path)
        move_aside(live_path, self.stale_dir)
        self.actions.append(collections.OrderedDict([("kind", "moved_aside"), ("target", rel),
                                                     ("to", os.path.join("stale", os.path.basename(live_path)))]))
        self.save()

    def remove_derived(self, live_path, backup_name=None):
        """Delete a cache Chromium rebuilds by itself. It must be in the backup (undo restores it)."""
        self._require_swap()
        rel = self._inside_cra(live_path)
        name = backup_name or os.path.basename(live_path)
        entry = self.backup.entries.get(name)
        if not entry or entry["rel"] != rel:
            raise Refused("internal: %s was not backed up before removal" % label(name))
        if os.path.lexists(live_path):
            refuse_symlink(live_path, label(name))
            os.unlink(live_path)
            fsync_dir(os.path.dirname(live_path))
            self.actions.append(collections.OrderedDict([("kind", "removed"), ("target", rel), ("backup", name)]))
            self.save()

    def import_defaults(self, domain, src, backup_name=None):
        """Hand a built plist to cfprefsd with `defaults import` (replaces the whole domain). The domain
        must have been backed up with back_up_defaults(); undo imports that backup again."""
        self._require_swap()
        name = backup_name or domain + ".plist"
        entry = self.backup.entries.get(name)
        if not entry or not entry.get("external"):
            raise Refused("internal: the preferences domain was not backed up before the swap")
        self.refuse_if_running()
        check = self.backup.live_checks.get(name)
        if check is not None and not check():
            raise Refused("the preferences changed since the backup; they were not replaced")
        if not self.ctx.defaults.import_(domain, src):
            raise CheckFailed("defaults import failed; the preferences were not replaced")
        self.actions.append(collections.OrderedDict([("kind", "defaults_imported"), ("domain", domain),
                                                     ("backup", name), ("after_sha256", sha256_file(src))]))
        self.save()

    def read_back(self, target, name=None):
        """A copy of a live file just installed, in readback/, for the step's own checks after the swap."""
        folder = os.path.join(self.run, "readback")
        if not os.path.isdir(folder):
            make_private_dir(folder)
        dst = os.path.join(folder, name or os.path.basename(target))
        copy_exclusive(target, dst, keep_stat=False, mode=0o600)
        return dst

    def finish_applied(self, counts=None):
        if counts:
            self.counts.update(counts)
            counts_only(self.counts)
            self.record["counts"] = self.counts
        self.record["status"] = STATUS_APPLIED
        self.record["applied_utc"] = utc_iso(self.ctx.now())
        self.save()
        if self.report is not None:
            self.report.say("Done. Run folder: %s" % self.ctx.tilde(self.run))
            self.report.say("To undo (quit Cra first; without --go it only shows what it would do):")
            self.report.say("  " + self.undo_line())
            self.report.put("undo_command", self.undo_line())

    def fail(self, exc):
        """Record a failure in RUN.json. Never raises."""
        if self.record is None:
            return
        try:
            if self.swap_started:
                self.record["status"] = STATUS_FAILED_AFTER_SWAP
            elif isinstance(exc, (Refused, Unsupported, BrowserRunning, ChoiceNeeded)):
                self.record["status"] = STATUS_REFUSED
            else:
                self.record["status"] = STATUS_FAILED
            if isinstance(exc, Arc2CraError):
                self.record["error"] = {"type": type(exc).__name__, "message": exc.message}
            else:
                self.record["error"] = {"type": describe_exception(exc)}
            self.save()
        except Exception:
            pass


__all__ = [n for n in dir(sys.modules[__name__]) if not n.startswith("_")]
