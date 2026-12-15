"""What a command prints: plain lines for people, or one JSON object with --json.

Every command fills a `Report`. Lines are fixed text with counts. JSON fields are counts, booleans,
hashes, versions, key names and paths of the tool's own run folders.

The privacy guard is a last line of defence: before anything is printed, every string is checked
for things that look like web addresses or e-mail addresses. If one is found, nothing is printed
except a short error. The real protection is that no command puts a value from your data into a
report in the first place; the tests check that with planted markers.
"""

import collections
import json
import re
import sys

from . import __version__, TOOL_NAME
from .errors import EXIT_NAMES, EXIT_OK

_URLISH = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://|\bwww\.[A-Za-z0-9\-]|[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+\.[A-Za-z]")


class PrivacyGuardTripped(Exception):
    """A report held something that looks like a web address. Nothing was printed."""


def guard(obj, where="report"):
    """Raise PrivacyGuardTripped if any string in obj (keys included) looks like a URL or address."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, str):
            if _URLISH.search(o):
                raise PrivacyGuardTripped(where)
        elif isinstance(o, dict):
            for k, v in o.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(o, (list, tuple, set, frozenset)):
            stack.extend(o)
    return obj


class Report(object):
    """Collects lines and fields for one command, then prints them once."""

    def __init__(self, command):
        self.command = command
        self.data = collections.OrderedDict()
        self.data["tool"] = TOOL_NAME
        self.data["version"] = __version__
        self.data["command"] = command
        self.lines = []
        self.notes = []
        self.warnings = []
        self.error = None

    # ---- filling
    def say(self, text=""):
        self.lines.append(text)

    def note(self, text):
        self.notes.append(text)

    def warn(self, text):
        self.warnings.append(text)

    def put(self, key, value):
        self.data[key] = value
        return value

    def section(self, key):
        if key not in self.data or not isinstance(self.data[key], dict):
            self.data[key] = collections.OrderedDict()
        return self.data[key]

    def set_error(self, exc_type, message, hint=None, undo_command=None):
        self.error = collections.OrderedDict([("type", exc_type), ("message", message)])
        if hint:
            self.error["hint"] = hint
        if undo_command:
            self.error["undo_command"] = undo_command

    # ---- printing
    def as_dict(self, exit_code):
        d = collections.OrderedDict(self.data)
        d["ok"] = exit_code == EXIT_OK
        d["exit_code"] = exit_code
        d["exit"] = EXIT_NAMES.get(exit_code, "unknown")
        d["lines"] = list(self.lines)
        d["warnings"] = list(self.warnings)
        d["notes"] = list(self.notes)
        if self.error:
            d["error"] = self.error
        return d

    def render(self, exit_code, json_mode=False, out=None, err=None):
        out = out or sys.stdout
        err = err or sys.stderr
        d = self.as_dict(exit_code)
        try:
            guard(d)
        except PrivacyGuardTripped:
            msg = ("%s %s: internal error: the output held something that looked like a web address, "
                   "so nothing was printed. Please report this (no data is needed, only the command)."
                   % (TOOL_NAME, self.command))
            if json_mode:
                out.write(json.dumps({"tool": TOOL_NAME, "command": self.command, "ok": False, "exit_code": 1,
                                      "exit": EXIT_NAMES[1], "error": {"type": "PrivacyGuard", "message": msg}},
                                     indent=2) + "\n")
            else:
                err.write(msg + "\n")
            return 1
        if json_mode:
            out.write(json.dumps(d, indent=2, sort_keys=False) + "\n")
            return exit_code
        for line in self.lines:
            out.write(line + "\n")
        for w in self.warnings:
            out.write("WARNING: " + w + "\n")
        for n in self.notes:
            out.write("Note: " + n + "\n")
        if self.error:
            e = self.error
            err.write("%s %s: %s: %s\n" % (TOOL_NAME, self.command, EXIT_NAMES.get(exit_code, "error"),
                                          e["message"]))
            if e.get("hint"):
                err.write("  What to do: %s\n" % e["hint"])
            if e.get("undo_command"):
                err.write("  To put the backup back, quit Cra and run:\n    %s\n" % e["undo_command"])
        return exit_code
