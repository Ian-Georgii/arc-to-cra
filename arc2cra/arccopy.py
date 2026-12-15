"""`copy`: a dated, read-only copy of Arc's data, so everything else reads the copy, never Arc itself.

    arc2cra copy [--export-root DIR] [--readable] [--arc-dir DIR] [--firestore-dir DIR]

Run it with Arc quit. It writes only into a new folder:

    <export root>/<today>/raw/Arc/                     ~/Library/Application Support/Arc, minus caches
    <export root>/<today>/raw/firestore-Arc/           ~/Library/Application Support/firestore/Arc (Boosts)
    <export root>/<today>/raw/company.thebrowser.Browser.plist   Arc's settings (defaults export)
    <export root>/<today>/raw/COPY-LOG.txt, MANIFEST.sha256

The export root defaults to ~/Downloads/arc-export. "Today" is your local date when you run it; a
second copy the same day gets the time added (2027-01-02-153000).

- Refuses while Arc runs (a process named Arc, a process from Arc.app, or a live SingletonLock).
- Leaves out caches and downloaded components Arc rebuilds, and the process lock files.
- Files unchanged since the previous copy (same size and modification time) are hard links to it,
  so a last copy before Arc goes away costs little disk.
- Checks disk space first (what will really be copied, plus 5 GB to spare).
- Writes MANIFEST.sha256 (the format `shasum -a 256 -c` reads) and then makes the copy read-only.
- Never reads the Keychain, never decrypts anything, never goes online, never prints a file's content.

--readable also writes <export root>/<today>/readable/: CSV and HTML files you can open without
any browser, and the decoded Cmd-T memory the cmdt step reads. That folder holds your data in plain
form; keep it private.

Arc's passwords and cookies are encrypted with a key in your Keychain ("Arc Safe Storage"). Cra's own
import decrypts them while that key exists. This copy keeps the encrypted files; it does not keep the key.
"""

import collections
import os
import pathlib
import shutil
import stat

from .context import ARC_PREFS_DOMAIN, COPY_NAME_RE, list_copies
from .errors import BrowserRunning, CheckFailed, EXIT_OK, Refused, Unsupported
from .safety import (GB, arc_state, copy_exclusive, ensure_private_dirs, free_bytes, make_private_dir, norm,
                     parse_sums, refuse_inside, sha256_file, write_new_file)
from .versions import read_app_version

MARGIN = 5 * GB
MANIFEST = "MANIFEST.sha256"
COPY_LOG = "COPY-LOG.txt"

# What is left out, in rsync's exclude syntax (as the shell version had it). A name matches at any
# depth; a trailing / matches folders only; a leading / anchors at Arc's folder.
EXCLUDES = (
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
    "Cache/",
    "Code Cache/",
    "GPUCache/",
    "GrShaderCache/",
    "ShaderCache/",
    "GraphiteDawnCache/",
    "DawnCache/",
    "DawnGraphiteCache/",
    "DawnWebGPUCache/",
    "/User Data/Default/Service Worker/CacheStorage/",
    "/User Data/Default/Service Worker/ScriptCache/",
    "/User Data/component_crx_cache/",
    "/User Data/extensions_crx_cache/",
    "/User Data/WasmTtsEngine/",
    "/User Data/WidevineCdm/",
    "/User Data/Safe Browsing/",
    "/User Data/CertificateRevocation/",
    "/User Data/OnDeviceHeadSuggestModel/",
    "/User Data/OptimizationHints/",
    "/User Data/Subresource Filter/",
    "/User Data/ClientSidePhishing/",
    "/User Data/ActorSafetyLists/",
    "/User Data/ZxcvbnData/",
    "/User Data/PKIMetadata/",
    "/User Data/Crowd Deny/",
)


def add_arguments(parser):
    parser.add_argument("--export-root", metavar="DIR",
                        help="where dated copies go (default: ~/Downloads/arc-export)")
    parser.add_argument("--readable", action="store_true",
                        help="also write readable files (CSV, HTML, the decoded Cmd-T memory) next to raw/")
    parser.add_argument("--arc-dir", metavar="DIR", help="Arc's data folder (default: the usual place)")
    parser.add_argument("--firestore-dir", metavar="DIR", help="Arc's Boosts cache (default: the usual place)")


# ------------------------------------------------------------------------------------------ exclusions

class Excludes(object):
    def __init__(self, patterns=EXCLUDES):
        self.names = set()        # any type, by final name
        self.dir_names = set()    # folders, by final name
        self.anchored = set()     # folders, by path from the top (no leading /)
        for p in patterns:
            dir_only = p.endswith("/")
            core = p.strip("/")
            if p.startswith("/"):
                self.anchored.add(core)
            elif dir_only:
                self.dir_names.add(core)
            else:
                self.names.add(core)

    def excluded(self, rel, is_dir):
        name = rel.rsplit("/", 1)[-1]
        if name in self.names:
            return True
        if is_dir and (name in self.dir_names or rel in self.anchored):
            return True
        return False


# ------------------------------------------------------------------------------------------ plan and copy

class TreePlan(object):
    def __init__(self):
        self.dirs = []            # rel paths
        self.files = []           # (rel, size, mtime_s, linkable)
        self.links = []           # rel paths of symbolic links
        self.excluded = 0
        self.special = 0          # sockets, pipes: skipped
        self.unreadable = 0

    @property
    def bytes_to_copy(self):
        return sum(f[1] for f in self.files if not f[3])

    @property
    def bytes_total(self):
        return sum(f[1] for f in self.files)


def _rel(top, path):
    r = os.path.relpath(path, top)
    return "" if r == "." else r.replace(os.sep, "/")


def plan_tree(src, prev=None, excludes=None):
    """What a copy of src would hold, and which files can be hard links to prev (an older copy)."""
    excludes = excludes or Excludes(())
    plan = TreePlan()

    def onerror(e):
        plan.unreadable += 1

    for dirpath, dirnames, filenames in os.walk(src, onerror=onerror, followlinks=False):
        rdir = _rel(src, dirpath)
        keep = []
        for d in sorted(dirnames):
            full = os.path.join(dirpath, d)
            rel = (rdir + "/" + d) if rdir else d
            if os.path.islink(full):
                if excludes.excluded(rel, False):
                    plan.excluded += 1
                else:
                    plan.links.append(rel)
                continue
            if excludes.excluded(rel, True):
                plan.excluded += 1
                continue
            keep.append(d)
            plan.dirs.append(rel)
        dirnames[:] = keep
        for f in sorted(filenames):
            full = os.path.join(dirpath, f)
            rel = (rdir + "/" + f) if rdir else f
            if excludes.excluded(rel, False):
                plan.excluded += 1
                continue
            try:
                st = os.lstat(full)
            except OSError:
                plan.unreadable += 1
                continue
            if stat.S_ISLNK(st.st_mode):
                plan.links.append(rel)
            elif stat.S_ISREG(st.st_mode):
                linkable = False
                if prev:
                    try:
                        pst = os.lstat(os.path.join(prev, rel))
                        linkable = (stat.S_ISREG(pst.st_mode) and pst.st_size == st.st_size
                                    and int(pst.st_mtime) == int(st.st_mtime))
                    except OSError:
                        linkable = False
                plan.files.append((rel, st.st_size, int(st.st_mtime), linkable))
            else:
                plan.special += 1
    return plan


def copy_tree(src, dst, plan, prev=None):
    """Copy what plan lists. Returns (copied, linked, unreadable)."""
    os.makedirs(dst, 0o700, exist_ok=False)
    for rel in plan.dirs:
        os.makedirs(os.path.join(dst, rel), 0o700, exist_ok=True)
    copied = linked = unreadable = 0
    for rel, size, mtime, linkable in plan.files:
        s = os.path.join(src, rel)
        d = os.path.join(dst, rel)
        if linkable and prev:
            try:
                os.link(os.path.join(prev, rel), d)
                linked += 1
                continue
            except OSError:
                pass
        try:
            copy_exclusive(s, d, keep_stat=True)
            copied += 1
        except OSError:
            if os.path.lexists(d):
                os.unlink(d)
            unreadable += 1
    for rel in plan.links:
        try:
            os.symlink(os.readlink(os.path.join(src, rel)), os.path.join(dst, rel))
        except OSError:
            unreadable += 1
    # Folder modes and times last, deepest first, so writing files did not change them.
    for rel in sorted(plan.dirs, key=lambda r: -r.count("/")):
        try:
            shutil.copystat(os.path.join(src, rel), os.path.join(dst, rel), follow_symlinks=False)
        except OSError:
            pass
    return copied, linked, unreadable


# ------------------------------------------------------------------------------------------ manifest

def _manifest_line(sha, rel):
    name = "./" + rel
    if "\\" in name or "\n" in name:
        return "\\%s  %s\n" % (sha, name.replace("\\", "\\\\").replace("\n", "\\n"))
    return "%s  %s\n" % (sha, name)


def read_manifest(path):
    """{"Arc/...": sha} from a MANIFEST.sha256 (paths without the leading ./)."""
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        sums = parse_sums(f.read())
    return collections.OrderedDict((k[2:] if k.startswith("./") else k, v) for k, v in sums.items())


def write_manifest(raw, prev_raw=None):
    """Hash every regular file under raw. A file that is a hard link to the same file in the previous
    copy reuses that copy's hash (same inode, same bytes)."""
    prev_sums = {}
    if prev_raw and os.path.isfile(os.path.join(prev_raw, MANIFEST)):
        try:
            prev_sums = read_manifest(os.path.join(prev_raw, MANIFEST))
        except (OSError, ValueError, CheckFailed):
            prev_sums = {}
    rels = []
    for dirpath, dirnames, filenames in os.walk(raw, followlinks=False):
        dirnames.sort()
        for f in filenames:
            full = os.path.join(dirpath, f)
            if f == MANIFEST or os.path.islink(full) or not os.path.isfile(full):
                continue
            rels.append(_rel(raw, full))
    rels.sort(key=lambda r: r.encode("utf-8", "surrogateescape"))
    lines, reused = [], 0
    for rel in rels:
        full = os.path.join(raw, rel)
        sha = None
        if rel in prev_sums and prev_raw:
            try:
                a, b = os.stat(full), os.stat(os.path.join(prev_raw, rel))
                if a.st_ino == b.st_ino and a.st_dev == b.st_dev:
                    sha = prev_sums[rel]
                    reused += 1
            except OSError:
                sha = None
        if sha is None:
            sha = sha256_file(full)
        lines.append(_manifest_line(sha, rel))
    write_new_file(os.path.join(raw, MANIFEST), "".join(lines).encode("utf-8", "surrogateescape"), 0o600)
    return len(rels), reused


def verify_manifest(raw, full=False):
    """Check a copy against its manifest. Quick: every listed file is there. Full: every hash matches."""
    path = os.path.join(raw, MANIFEST)
    out = collections.OrderedDict([("present", os.path.isfile(path)), ("files_listed", 0), ("missing", 0),
                                   ("hashed", 0), ("mismatched", 0), ("full", bool(full))])
    if not out["present"]:
        return out
    try:
        sums = read_manifest(path)
    except (OSError, ValueError, CheckFailed):
        out["unreadable"] = True
        return out
    out["files_listed"] = len(sums)
    for rel, sha in sums.items():
        p = os.path.join(raw, rel)
        if os.path.islink(p) or not os.path.isfile(p):
            out["missing"] += 1
            continue
        if full:
            out["hashed"] += 1
            if sha256_file(p) != sha:
                out["mismatched"] += 1
    return out


def make_read_only(top):
    for dirpath, dirnames, filenames in os.walk(top, topdown=False, followlinks=False):
        for f in filenames:
            p = os.path.join(dirpath, f)
            if not os.path.islink(p):
                os.chmod(p, stat.S_IMODE(os.lstat(p).st_mode) & ~0o222)
        for d in dirnames:
            p = os.path.join(dirpath, d)
            if not os.path.islink(p):
                os.chmod(p, stat.S_IMODE(os.lstat(p).st_mode) & ~0o222)
    os.chmod(top, stat.S_IMODE(os.lstat(top).st_mode) & ~0o222)


# ------------------------------------------------------------------------------------------ the command

def _previous_raw(root):
    names = list_copies(root)
    return os.path.join(root, names[-1], "raw") if names else None


def run(ctx, args, report):
    arc_dir = norm(args.arc_dir or ctx.default_arc_dir)
    firestore = norm(args.firestore_dir or ctx.default_firestore_dir)
    root = norm(args.export_root or ctx.default_export_root)
    refuse_inside(root, {"Arc's data folder": arc_dir, "Arc's usual data folder": ctx.default_arc_dir,
                         "Cra's data folder": ctx.default_cra_dir, "this tool's own folder": ctx.repo_dir},
                  "the export folder")
    for src, label in ((arc_dir, "Arc's data folder"), (firestore, "Arc's Boosts cache")):
        if os.path.exists(src) and (root.lower().startswith(norm(src).lower() + os.sep)
                                    or norm(src).lower().startswith(root.lower() + os.sep)):
            raise Refused("%s and the export folder overlap" % label)

    st = arc_state(ctx, arc_dir)
    report.put("arc_running", st.running)
    if st.running:
        raise BrowserRunning("Arc is running (%s)" % "; ".join(st.reasons),
                             hint="Quit Arc with Cmd-Q and run copy again.")
    if st.lock == "stale":
        report.note("Arc's SingletonLock is stale (its process is gone); it is left out of the copy.")
    if not os.path.isdir(arc_dir):
        raise Unsupported("Arc's data folder was not found",
                          hint="If Arc keeps its data somewhere else, pass --arc-dir.")

    today = ctx.today_local()
    dest = os.path.join(root, today)
    if os.path.lexists(dest):
        dest = os.path.join(root, today + "-" + ctx.now().astimezone().strftime("%H%M%S"))
    if os.path.lexists(dest):
        raise Refused("a copy folder with this time exists already", hint="Wait a second and run copy again.")
    prev_raw = _previous_raw(root)
    prev_arc = os.path.join(prev_raw, "Arc") if prev_raw else None
    prev_fs = os.path.join(prev_raw, "firestore-Arc") if prev_raw else None

    excludes = Excludes()
    arc_plan = plan_tree(arc_dir, prev_arc, excludes)
    fs_plan = plan_tree(firestore, prev_fs, Excludes(("SingletonLock", "LOCK"))) if os.path.isdir(firestore) else None
    need = arc_plan.bytes_to_copy + (fs_plan.bytes_to_copy if fs_plan else 0)
    free = free_bytes(root)
    report.put("bytes_to_copy", need)
    report.put("free_bytes", free)
    if free < need + MARGIN:
        raise Refused("not enough disk space: about %d MB to copy plus 5 GB to spare, %d MB free"
                      % (need // (1024 * 1024) + 1, free // (1024 * 1024)),
                      hint="Free some space, or pass --export-root on a disk with more room.")

    ensure_private_dirs(root)
    make_private_dir(dest)
    raw = make_private_dir(os.path.join(dest, "raw"))
    report.say("Copying into: %s" % ctx.tilde(dest))
    copied, linked, unreadable = copy_tree(arc_dir, os.path.join(raw, "Arc"), arc_plan, prev_arc)
    fs_files = 0
    if fs_plan is not None:
        c2, l2, u2 = copy_tree(firestore, os.path.join(raw, "firestore-Arc"), fs_plan, prev_fs)
        copied, linked, unreadable = copied + c2, linked + l2, unreadable + u2
        fs_files = len(fs_plan.files)
    unreadable += arc_plan.unreadable + (fs_plan.unreadable if fs_plan else 0)

    plist = os.path.join(raw, ARC_PREFS_DOMAIN + ".plist")
    if ctx.defaults.export(ARC_PREFS_DOMAIN, plist):
        settings = "exported"
    else:
        if os.path.lexists(plist):
            os.unlink(plist)
        src = os.path.join(ctx.prefs_dir, ARC_PREFS_DOMAIN + ".plist")
        if os.path.isfile(src) and not os.path.islink(src):
            copy_exclusive(src, plist, keep_stat=True)
            settings = "copied"
        else:
            settings = "not found"

    arc_version = read_app_version(ctx.find_app("Arc")) or "unknown"
    local = ctx.now().astimezone()
    log = ["Arc copy made: %s" % local.strftime("%Y-%m-%d %H:%M:%S %Z"),
           "Arc version: %s" % arc_version,
           "Source: %s" % ctx.tilde(arc_dir),
           "Also: %s ; Arc settings (defaults export)" % ctx.tilde(firestore),
           "Made by: arc2cra copy",
           "Hard-linked unchanged files from: %s" % (os.path.basename(os.path.dirname(prev_raw))
                                                    if prev_raw else "none (first copy)"),
           "Excluded (caches and components Arc rebuilds, process locks):"]
    log += ["  " + p for p in EXCLUDES]
    if unreadable:
        log.append("INCOMPLETE: %d file(s) could not be read" % unreadable)
    write_new_file(os.path.join(raw, COPY_LOG), ("\n".join(log) + "\n").encode("utf-8"), 0o600)

    files, reused = write_manifest(raw, prev_raw)
    make_read_only(raw)

    counts = collections.OrderedDict([
        ("files", files), ("copied", copied), ("hard_linked", linked), ("hashes_reused", reused),
        ("boosts_cache_files", fs_files), ("excluded", arc_plan.excluded + (fs_plan.excluded if fs_plan else 0)),
        ("skipped_special", arc_plan.special + (fs_plan.special if fs_plan else 0)), ("unreadable", unreadable),
        ("bytes", arc_plan.bytes_total + (fs_plan.bytes_total if fs_plan else 0)), ("settings", settings)])
    report.put("counts", counts)
    report.put("copy_folder", dest)
    report.put("copy_name", os.path.basename(dest))

    if unreadable:
        bad = dest + "-incomplete"
        os.rename(dest, bad)
        report.put("copy_folder", bad)
        raise CheckFailed("%d file(s) could not be read, so the copy is incomplete; it was renamed to end in "
                          "-incomplete and other commands ignore it" % unreadable,
                          hint="Check that Arc is quit and that Terminal may read Arc's folder (Full Disk "
                               "Access), then run copy again.")

    report.say("Done. %d files (%d copied, %d hard links to the previous copy), %d MB. Arc's settings: %s."
               % (files, copied, linked, counts["bytes"] // (1024 * 1024), settings))
    report.say("The copy is read-only. To delete it later: chmod -R u+w on the folder, then remove it.")
    if args.readable:
        from .arcexport import arc_readable
        report.say("Writing readable files into: %s" % ctx.tilde(os.path.join(dest, "readable")))
        try:
            summary = arc_readable.export(pathlib.Path(dest))
        except SystemExit:
            raise CheckFailed("the readable files could not be made; the raw copy is complete",
                              hint="Run copy --readable again later; raw/ is not touched by it.")
        report.put("readable", arc_readable.summary_counts(summary))
        if summary.get("problems"):
            report.warn("%d part(s) of the readable files hit a problem; the top of readable/README.md lists "
                        "them. The raw copy is complete." % len(summary["problems"]))
    report.say("You can reopen Arc now.")
    return EXIT_OK


def is_copy_name(name):
    return bool(COPY_NAME_RE.match(name))
