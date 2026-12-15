"""Where things are, and how the tool asks the system about them.

`Context` holds the home folder, the folders apps live in, a process probe (pgrep), the `defaults`
tool and a clock. The command line builds one from the real system. Tests build one with temporary
folders and fakes, so no test ever looks at a real browser folder or a real process.

`CraData` names the files inside Cra's data folder. `ArcCopy` names the files inside a copy of
Arc's folder made by `arc2cra copy`. Neither opens anything.
"""

import datetime
import os
import re
import shutil
import subprocess

from .errors import Refused, Unsupported

PGREP_PATHS = ("/usr/bin/pgrep", "/bin/pgrep")
DEFAULTS_PATH = "/usr/bin/defaults"

CRA_PROCESS = "Cra"
ARC_PROCESS = "Arc"
# Patterns for `pgrep -f`: any process whose command line runs from inside the app bundle.
CRA_BUNDLE_PATTERN = "/Cra\\.app/Contents/"
ARC_BUNDLE_PATTERN = "/Arc\\.app/"

ARC_PREFS_DOMAIN = "company.thebrowser.Browser"
CRA_PREFS_DOMAIN = "dk.kildahl.cra"

# A dated copy folder made by `copy`: 2027-01-02, or 2027-01-02-153000 for a second copy that day.
COPY_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(-\d{6})?$")


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


class ProcessProbe(object):
    """Answers "is this app running?" with pgrep. Fails closed: if it cannot tell, it refuses."""

    def __init__(self, pgrep=None):
        if pgrep is None:
            pgrep = next((p for p in PGREP_PATHS if os.path.isfile(p)), None) or shutil.which("pgrep")
        self.pgrep = pgrep

    def _match(self, args):
        if not self.pgrep:
            raise Refused("pgrep was not found, so the tool cannot check that the browser is quit")
        try:
            r = subprocess.run([self.pgrep] + list(args), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=30)
        except (OSError, subprocess.SubprocessError):
            raise Refused("pgrep could not run, so the tool cannot check that the browser is quit")
        if r.returncode == 0:
            return True
        if r.returncode == 1:
            return False
        raise Refused("pgrep failed (exit %d), so the tool cannot check that the browser is quit" % r.returncode)

    def by_name(self, name):
        """A process with exactly this name (pgrep -x)."""
        return self._match(["-x", name])

    def by_pattern(self, pattern):
        """A process whose full command line matches (pgrep -f)."""
        return self._match(["-f", pattern])

    def pid_alive(self, pid):
        """True if a process with this id exists (or exists but belongs to someone else)."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return True
        return True


class DefaultsTool(object):
    """macOS `defaults export` and `defaults import` for one preferences domain."""

    def __init__(self, path=DEFAULTS_PATH):
        self.path = path

    def available(self):
        return bool(self.path) and os.path.isfile(self.path)

    def _run(self, args):
        if not self.available():
            return False
        try:
            r = subprocess.run([self.path] + list(args), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60)
        except (OSError, subprocess.SubprocessError):
            return False
        return r.returncode == 0

    def export(self, domain, dest):
        return self._run(["export", domain, dest]) and os.path.isfile(dest)

    def import_(self, domain, src):
        return self._run(["import", domain, src])


class Context(object):
    """Everything a command needs to know about the machine it runs on."""

    def __init__(self, home=None, apps_dirs=None, probe=None, defaults=None, clock=None, tool_dir=None):
        self.home = os.path.abspath(home or os.path.expanduser("~"))
        if apps_dirs is None:
            apps_dirs = ["/Applications", os.path.join(self.home, "Applications")]
        self.apps_dirs = list(apps_dirs)
        self.probe = probe or ProcessProbe()
        self.defaults = defaults or DefaultsTool()
        self.clock = clock or _utc_now
        self.tool_dir = os.path.abspath(tool_dir or os.path.dirname(os.path.abspath(__file__)))

    # ---- time
    def now(self):
        """Now, as an aware UTC datetime."""
        return self.clock()

    def today_local(self):
        """Today's date where you are, as YYYY-MM-DD (for the copy folder's name)."""
        return self.now().astimezone().strftime("%Y-%m-%d")

    # ---- default places
    def app_support(self, *parts):
        return os.path.join(self.home, "Library", "Application Support", *parts)

    @property
    def default_cra_dir(self):
        return self.app_support("Cra")

    @property
    def default_arc_dir(self):
        return self.app_support("Arc")

    @property
    def default_firestore_dir(self):
        return self.app_support("firestore", "Arc")

    @property
    def default_export_root(self):
        return os.path.join(self.home, "Downloads", "arc-export")

    @property
    def default_runs_root(self):
        return os.path.join(self.home, "Downloads", "arc2cra")

    @property
    def prefs_dir(self):
        return os.path.join(self.home, "Library", "Preferences")

    @property
    def repo_dir(self):
        """The folder that holds the arc2cra package (the downloaded checkout)."""
        return os.path.dirname(self.tool_dir)

    def find_app(self, name, explicit=None):
        """Path of <name>.app, or None. `explicit` is a path given on the command line."""
        if explicit:
            return os.path.abspath(explicit) if os.path.isdir(explicit) else None
        for d in self.apps_dirs:
            p = os.path.join(d, name + ".app")
            if os.path.isdir(p):
                return p
        return None

    def tilde(self, path):
        """A path under the home folder written with ~, for messages. Other paths are not shown."""
        p = os.path.abspath(path)
        if p == self.home:
            return "~"
        if p.startswith(self.home + os.sep):
            return "~" + p[len(self.home):]
        return "(a folder outside your home folder)"


class CraData(object):
    """The files of Cra's data folder (~/Library/Application Support/Cra). Names only."""

    JSON_STORES = ("sidebar.json", "archive.json", "windows.json", "settings.json", "history.json",
                   "commandbar.json", "keybindings.json")

    def __init__(self, path):
        self.dir = os.path.abspath(path)
        self.chromium = os.path.join(self.dir, "Chromium")
        self.profile = os.path.join(self.chromium, "Default")
        self.singleton_lock = os.path.join(self.chromium, "SingletonLock")
        self.history_db = os.path.join(self.profile, "History")
        self.favicons_db = os.path.join(self.profile, "Favicons")
        self.preferences = os.path.join(self.profile, "Preferences")
        self.secure_preferences = os.path.join(self.profile, "Secure Preferences")
        self.login_data = os.path.join(self.profile, "Login Data")
        self.archive_json = os.path.join(self.dir, "archive.json")
        self.commandbar_json = os.path.join(self.dir, "commandbar.json")
        self.history_json = os.path.join(self.dir, "history.json")
        self.settings_json = os.path.join(self.dir, "settings.json")
        self.keybindings_json = os.path.join(self.dir, "keybindings.json")
        self.sidebar_json = os.path.join(self.dir, "sidebar.json")
        self.imported_browsers_json = os.path.join(self.dir, "imported-browsers.json")
        self.extensions_dir = os.path.join(self.dir, "Extensions")
        self.extension_profiles_json = os.path.join(self.dir, "extension-profiles.json")
        self.favicons_dir = os.path.join(self.dir, "Favicons")

    def exists(self):
        return os.path.isdir(self.dir)

    def rel(self, path):
        """A path inside the data folder, relative to it (for RUN.json)."""
        return os.path.relpath(os.path.abspath(path), self.dir)

    def abs(self, rel):
        p = os.path.normpath(os.path.join(self.dir, rel))
        if p != self.dir and not p.startswith(self.dir + os.sep):
            raise Refused("a recorded path points outside Cra's data folder")
        return p


class ArcCopy(object):
    """A copy of Arc's data made by `arc2cra copy`:

        <export root>/<date>/raw/Arc/                    Arc's folder
        <export root>/<date>/raw/firestore-Arc/          the Boosts cache
        <export root>/<date>/raw/company.thebrowser.Browser.plist
        <export root>/<date>/raw/COPY-LOG.txt, MANIFEST.sha256
        <export root>/<date>/readable/                   only after `copy --readable`
    """

    def __init__(self, arc, raw=None, run_dir=None):
        self.arc = os.path.abspath(arc)
        self.raw = os.path.abspath(raw) if raw else os.path.dirname(self.arc)
        self.run_dir = os.path.abspath(run_dir) if run_dir else None
        self.name = os.path.basename(self.run_dir) if self.run_dir else None
        self.firestore = os.path.join(self.raw, "firestore-Arc")
        self.prefs_plist = os.path.join(self.raw, ARC_PREFS_DOMAIN + ".plist")
        self.copy_log = os.path.join(self.raw, "COPY-LOG.txt")
        self.manifest = os.path.join(self.raw, "MANIFEST.sha256")
        self.readable = os.path.join(self.run_dir, "readable") if self.run_dir else None
        self.user_data = os.path.join(self.arc, "User Data")
        self.profile = os.path.join(self.user_data, "Default")
        self.last_version = os.path.join(self.user_data, "Last Version")
        self.history_db = os.path.join(self.profile, "History")
        self.favicons_db = os.path.join(self.profile, "Favicons")
        self.bookmarks = os.path.join(self.profile, "Bookmarks")
        self.preferences = os.path.join(self.profile, "Preferences")
        self.web_data = os.path.join(self.profile, "Web Data")
        self.archive_items = os.path.join(self.arc, "StorableArchiveItems.json")
        self.sidebar = os.path.join(self.arc, "StorableSidebar.json")
        self.ranking = os.path.join(self.arc, "StorableCommandBarAdditionalRanking.json")
        self.keybindings = os.path.join(self.arc, "StorableKeyBindings.json")
        self.archive_icons = os.path.join(self.arc, "ArchiveItemsFaviconCache")

    @property
    def cookies_db(self):
        """Chromium keeps Cookies in Default/Network/ since 96, in Default/ before."""
        newer = os.path.join(self.profile, "Network", "Cookies")
        return newer if os.path.isfile(newer) else os.path.join(self.profile, "Cookies")


def list_copies(export_root):
    """Names of the dated copy folders under the export root that hold raw/Arc, oldest first."""
    if not os.path.isdir(export_root):
        return []
    names = []
    for name in os.listdir(export_root):
        if COPY_NAME_RE.match(name) and os.path.isdir(os.path.join(export_root, name, "raw", "Arc")):
            names.append(name)
    return sorted(names)


def _is_under(path, root):
    a = os.path.normpath(path).lower().rstrip(os.sep)
    b = os.path.normpath(root).lower().rstrip(os.sep)
    return a == b or a.startswith(b + os.sep)


def same_folder(a, b):
    """True if a and b are the same folder: the same path, or the same folder on disk reached another way
    (a link, or other letter case on a disk that ignores case). When unsure, False."""
    if os.path.normpath(os.path.abspath(a)) == os.path.normpath(os.path.abspath(b)):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def is_usual_cra_dir(ctx, cra_dir):
    """True if cra_dir is Cra's usual data folder. Cra's preferences in macOS (the update channel) belong to
    the Cra on this Mac, so they go with that folder only, never with another one given by --cra-dir."""
    return same_folder(cra_dir, ctx.default_cra_dir)


def locate_arc_copy(ctx, export_root=None, arc_copy=None):
    """The Arc copy to read: --arc-copy if given, else the newest dated copy under the export root.

    --arc-copy may name a dated copy folder, its raw/ folder, or the Arc folder inside it. The live
    Arc folder is refused: this tool reads copies only.
    """
    live = os.path.realpath(ctx.default_arc_dir)
    if arc_copy:
        p = os.path.abspath(os.path.expanduser(arc_copy))
        if os.path.isdir(os.path.join(p, "raw", "Arc")):
            copy = ArcCopy(os.path.join(p, "raw", "Arc"), os.path.join(p, "raw"), p)
        elif os.path.isdir(os.path.join(p, "Arc")):
            parent = os.path.dirname(p)
            copy = ArcCopy(os.path.join(p, "Arc"), p, parent if os.path.basename(p) == "raw" else None)
        elif os.path.isdir(os.path.join(p, "User Data")) or os.path.isfile(os.path.join(p, "StorableSidebar.json")):
            copy = ArcCopy(p)
        else:
            raise Unsupported("--arc-copy does not look like a copy made by arc2cra copy",
                              hint="Give the dated folder (it holds raw/Arc), or run copy first.")
        for path in (copy.arc, os.path.realpath(copy.arc)):
            if _is_under(path, ctx.default_arc_dir) or _is_under(path, live):
                raise Refused("--arc-copy points at Arc's live folder; this tool reads copies only",
                              hint="Run copy first, then point --arc-copy at the copy.")
        return copy
    root = os.path.abspath(os.path.expanduser(export_root or ctx.default_export_root))
    names = list_copies(root)
    if not names:
        raise Unsupported("no Arc copy was found in the export folder",
                          hint="Quit Arc and run copy first, or pass --arc-copy.")
    run = os.path.join(root, names[-1])
    return ArcCopy(os.path.join(run, "raw", "Arc"), os.path.join(run, "raw"), run)
