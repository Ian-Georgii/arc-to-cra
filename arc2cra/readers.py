"""Small read-only readers for Cra's JSON files, shared by doctor, check and recheck.

Each returns counts, booleans, dates or key names. None of them returns a URL, a title or any other
value from your data, and none of them writes anything.

Facts used here (Cra's MIT source, the same at v0.1.71, v1.0.0 and v1.0.1; file:line, at v1.0.0, is the evidence
trail):
- history.json is a list of HistoryEntry {url, title, lastVisit, visitCount, profiles?, typedCount?}
  (Packages/CraCore/Sources/CraCore/SidebarModel.swift:1380-1399). Cra's Arc import fills typedCount.
- imported-browsers.json lists the browsers you imported from, "arc" for Arc
  (Sources/Cra/Services/NativeMessagingHosts.swift:139-168).
- The import restarts the clock on every Today tab: timeLastActiveAt = the import time
  (Sources/Cra/Services/Import/Importers.swift, insertTab). Auto-archive takes a Today tab once it was
  idle longer than its space's profile's timer (Packages/CraCore/Sources/CraCore/ProfileAutoArchive.swift,
  AutoArchive.due; Sources/Cra/Services/SidebarStore.swift, runAutoArchive). So every imported Today tab
  you never open archives at the same moment, one timer after the import.
- Timer names and lengths: AutoArchiveThreshold (SidebarModel.swift:557-600); autoArchiveDays holds 90
  or 180 when longer than 30 days; profileAutoArchive maps a profile UUID string to a timer name or "never".
"""

import calendar
import collections
import datetime
import json
import os
import re

MAX_JSON_BYTES = 512 * 1024 * 1024

THRESHOLDS = collections.OrderedDict([
    ("twelveHours", 12 * 3600), ("twentyFourHours", 24 * 3600), ("sevenDays", 7 * 86400),
    ("thirtyDays", 30 * 86400), ("ninetyDays", 90 * 86400), ("oneHundredEightyDays", 180 * 86400)])
#: How close (seconds) the clocks of Today tabs must be to count as one import batch.
WAVE_WINDOW = 120
#: Smallest batch worth a warning.
WAVE_MIN = 10

_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})$")


class Unreadable(Exception):
    """A file could not be read or parsed. The message is a fixed reason, never content."""


def load_json(path, what=None):
    """Parse a JSON file, or raise Unreadable with a fixed reason."""
    what = what or os.path.basename(path)
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            raise Unreadable("%s is missing" % what)
        if os.path.getsize(path) > MAX_JSON_BYTES:
            raise Unreadable("%s is too large to read" % what)
        with open(path, "rb") as f:
            data = f.read()
        return json.loads(data.decode("utf-8-sig"))
    except Unreadable:
        raise
    except (OSError, ValueError, UnicodeDecodeError):
        raise Unreadable("%s cannot be read" % what)


def load_json_or_none(path):
    try:
        return load_json(path)
    except Unreadable:
        return None


def iso_to_epoch(s):
    """Seconds since 1970 for an ISO 8601 date as Cra writes it, or None."""
    if not isinstance(s, str):
        return None
    m = _ISO.match(s)
    if not m:
        return None
    y, mo, d, h, mi, se = (int(m.group(i)) for i in range(1, 7))
    try:
        t = calendar.timegm((y, mo, d, h, mi, se, 0, 0, 0))
    except (ValueError, OverflowError):
        return None
    frac = float(m.group(7)) if m.group(7) else 0.0
    zone = m.group(8)
    if zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        t -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return t + frac


def epoch_to_date(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


# ------------------------------------------------------------------------------------------- import ran?

def typed_addresses(cra):
    """(entries in history.json, entries with a typedCount above 0) or (None, None) if unreadable."""
    data = load_json_or_none(cra.history_json)
    if not isinstance(data, list):
        return None, None
    typed = 0
    for e in data:
        if isinstance(e, dict):
            tc = e.get("typedCount")
            if isinstance(tc, int) and not isinstance(tc, bool) and tc > 0:
                typed += 1
    return len(data), typed


def arc_import_recorded(cra):
    """True if imported-browsers.json lists Arc, False if it does not, None if there is no such file."""
    data = load_json_or_none(cra.imported_browsers_json)
    if data is None:
        return None
    values = []
    if isinstance(data, list):
        values = data
    elif isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                values += v
    return any(isinstance(v, str) and v.lower() == "arc" for v in values)


# ------------------------------------------------------------------------------------------- settings

def cra_settings(cra):
    """settings.json as a dict ({} when missing or unreadable)."""
    data = load_json_or_none(cra.settings_json)
    return data if isinstance(data, dict) else {}


def _threshold_for_days(days):
    for name, secs in THRESHOLDS.items():
        if secs >= days * 86400:
            return name
    return list(THRESHOLDS)[-1]


def default_timer(settings):
    """(timer name, seconds) of the Default profile, or (None, None) when auto-archive is off."""
    if settings.get("autoArchiveEnabled") is False:
        return None, None
    days = settings.get("autoArchiveDays")
    if isinstance(days, int) and not isinstance(days, bool):
        name = _threshold_for_days(days)
    else:
        raw = settings.get("autoArchive")
        name = raw if raw in THRESHOLDS else ("twelveHours" if raw is None else list(THRESHOLDS)[-1])
    return name, THRESHOLDS[name]


def timer_for_profile(settings, profile_id):
    if profile_id:
        per = settings.get("profileAutoArchive")
        if isinstance(per, dict):
            for k, v in per.items():
                if isinstance(k, str) and k.lower() == str(profile_id).lower() and isinstance(v, str):
                    if v == "never":
                        return None, None
                    name = v if v in THRESHOLDS else list(THRESHOLDS)[-1]
                    return name, THRESHOLDS[name]
    return default_timer(settings)


# ------------------------------------------------------------------------------------------- the wave

def _today_tab_times(items, container_id, depth=0):
    out = []
    if depth > 64:
        return out
    node = items.get(container_id)
    if not isinstance(node, dict):
        return out
    for cid in node.get("children") or []:
        child = items.get(cid)
        if not isinstance(child, dict):
            continue
        data = child.get("data")
        if not isinstance(data, dict):
            continue
        if "tab" in data:
            tab = data["tab"].get("_0") if isinstance(data["tab"], dict) else None
            t = iso_to_epoch(tab.get("timeLastActiveAt")) if isinstance(tab, dict) else None
            if t is None:
                t = iso_to_epoch(child.get("createdAt"))
            if t is not None:
                out.append(t)
        elif "folder" in data or "split" in data:
            out += _today_tab_times(items, cid, depth + 1)
    return out


def auto_archive_wave(cra, now_epoch):
    """The biggest group of Today tabs that auto-archive at the same moment, still ahead.

    Returns {"today_tabs", "largest_group", "due_date" (UTC, YYYY-MM-DD) or None, "days_ahead",
    "timer", "warn"}; or None when sidebar.json cannot be read."""
    sidebar = load_json_or_none(cra.sidebar_json)
    if not isinstance(sidebar, dict) or not isinstance(sidebar.get("items"), list):
        return None
    settings = cra_settings(cra)
    items = {}
    for it in sidebar["items"]:
        if isinstance(it, dict) and isinstance(it.get("id"), str):
            items[it["id"]] = it
    batches = []   # (last active, due, timer name)
    total = 0
    for space in sidebar.get("spaces") or []:
        if not isinstance(space, dict):
            continue
        name, secs = timer_for_profile(settings, space.get("profileID"))
        times = _today_tab_times(items, space.get("todayContainerID"))
        total += len(times)
        if secs is None:
            continue
        for t in times:
            batches.append((t, t + secs, name))
    best, best_due, best_timer = 0, None, None
    ahead = sorted(b for b in batches if b[1] > now_epoch)
    j = 0
    for i in range(len(ahead)):
        while ahead[i][0] - ahead[j][0] > WAVE_WINDOW:
            j += 1
        size = i - j + 1
        if size > best:
            best, best_due, best_timer = size, ahead[j][1], ahead[j][2]
    out = collections.OrderedDict([("today_tabs", total), ("largest_group", best),
                                   ("due_date", epoch_to_date(best_due) if best_due else None),
                                   ("days_ahead", int((best_due - now_epoch) // 86400) if best_due else None),
                                   ("timer", best_timer), ("warn", best >= WAVE_MIN)])
    return out


def wave_line(w):
    if not w or not w.get("warn"):
        return None
    return ("%d Today tabs will auto-archive together around %s (in about %d days): Cra's import restarted "
            "their clock. Open or pin the ones you want to keep before then."
            % (w["largest_group"], w["due_date"], w["days_ahead"]))
