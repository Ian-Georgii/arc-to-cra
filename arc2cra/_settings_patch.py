"""Line-scoped edits of Cra's settings.json and exact edits of its preferences plist. Internal to arc2cra:
the `habits` step (arc2cra/habits.py) decides what to change; this module changes only that, and checks
that nothing else changed. New copies only: callers write the results into their own run folder.

Where each value lives (Cra's MIT source at v0.1.71, v1.0.0 and v1.0.1, https://github.com/VictorKildahl/cra):

  settings.json, the data folder's AppSettings (Sources/Cra/Services/SidebarStore.swift: JSONStore<AppSettings>).
  Decoded key by key with decodeIfPresent(...) ?? default (Packages/CraCore/Sources/CraCore/SidebarModel.swift,
  "Tolerant decoding"), but a key that is there with the wrong type throws, and JSONStore then sets the whole
  file aside as .corrupt and starts from defaults. So every value written here is a JSON bool, as Cra writes it,
  and only keys Cra decodes as Bool are ever targets.
    adAwayEnabled, anudeepEnabled   Settings > Privacy > "Block ads and trackers": the switch's setter
                                    (AppSettings.blocksAdsAndTrackers) sets both built-in lists, and Standard
                                    removes Strict's 5 lists from customBlocklists (refused below if any is on).

  dk.kildahl.cra preferences (UserDefaults.standard; SoftwareUpdater.Keys.channel), not settings.json:
    updateChannel                   "new" or "stable" (UpdateChannel raw values; missing or anything else reads
                                    as "new")

settings.json is edited as text, one line per key, so every other byte stays as Cra wrote it (its JSONEncoder:
prettyPrinted, sortedKeys, " : "). A target key must be exactly one top-level line in that layout, else the
edit is refused. The plist is read and written with plistlib; its dates keep their exact 8-byte values
(plistlib alone rounds them to microseconds).

Reports hold key names, the target keys' bool or channel values, counts and hashes; never another value.
"""

import collections
import datetime
import hashlib
import json
import plistlib
import re
import struct

UPDATE_CHANNELS = ("new", "stable")  # UpdateChannel raw values
CHANNEL_KEY = "updateChannel"
BLOCKER_KEYS = ("adAwayEnabled", "anudeepEnabled")

# DesktopFilterList.strictAddresses + strictPageAddresses (DesktopFilterLists.swift). Settings' switch, turned
# off, also removes these from customBlocklists; this tool only covers the state where none of them is on.
STRICT_LIST_ADDRESSES = (
    "https://easylist.to/easylist/easylist.txt",
    "https://easylist.to/easylist/easyprivacy.txt",
    "https://ublockorigin.github.io/uAssetsCDN/filters/filters.min.txt",
    "https://ublockorigin.github.io/uAssets/filters/quick-fixes.txt",
    "https://filters.adtidy.org/extension/ublock/filters/2_without_easylist.txt",
)

_EPOCH = datetime.datetime(2001, 1, 1)
_KEY_LINE = re.compile(rb'^  "((?:[^"\\]|\\.)*)" : ', re.M)


class Refused(Exception):
    """The input is not a state this change covers. The message is fixed text and key names."""


# ---------------------------------------------------------------------------------------------------------------
# settings.json


def _reject_constant(name):
    raise ValueError("non-JSON number " + name)


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def _load_object(data, name):
    """One JSON object as Cra's JSONDecoder would accept it: UTF-8, no NaN, no duplicate keys, LF line ends."""
    if b"\r" in data:
        raise Refused("%s has CR line ends, not Cra's format" % name)
    try:
        text = data.decode("utf-8")
        obj = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as e:
        raise Refused("%s is not valid JSON (%s)" % (name, type(e).__name__))
    if not isinstance(obj, dict):
        raise Refused("%s is not one JSON object" % name)
    return obj


def load_settings(data):
    """settings.json as Cra's JSONDecoder would accept it: UTF-8, one top-level object, no NaN, no duplicates."""
    return _load_object(data, "settings.json")


def _key_line(key):
    return re.compile(rb'^  "' + re.escape(key.encode("ascii")) + rb'" : (true|false)(,?)$', re.M)


def _json_bool(value):
    return b"true" if value else b"false"


def set_bool(data, key, value):
    """`data` with top-level `key` set to `value` (a bool), or removed when `value` is None. One line changes
    (plus a trailing comma when the last entry is added or removed). Returns (bytes, changed)."""
    parsed = load_settings(data)
    lines = list(_key_line(key).finditer(data))
    if key in parsed:
        if not isinstance(parsed[key], bool):
            raise Refused("%s is not a bool in settings.json" % key)
        if len(lines) != 1:
            raise Refused("%s: expected one top-level line in Cra's layout, found %d" % (key, len(lines)))
        m = lines[0]
        if value is None:
            start, end = m.start(), m.end()
            if data[end:end + 1] != b"\n":
                raise Refused("%s: unexpected layout around the line to remove" % key)
            out = data[:start] + data[end + 1:]
            if not m.group(2):
                # It was the last entry: the entry before it loses its comma.
                prev_end = start - 1
                if prev_end < 1 or data[prev_end - 1:prev_end] != b",":
                    raise Refused("%s: unexpected layout before the last entry" % key)
                out = out[:prev_end - 1] + out[prev_end:]
            new = out
        else:
            if (m.group(1) == b"true") == value:
                return data, False
            new = data[:m.start(1)] + _json_bool(value) + data[m.end(1):]
    else:
        if lines:
            raise Refused("%s: a top-level line but no parsed key" % key)
        if value is None:
            return data, False
        new = _insert_line(data, key, value)
    check = load_settings(new)
    if value is None:
        if key in check:
            raise Refused("%s: still present after removal" % key)
    elif check.get(key) is not value:
        raise Refused("%s: edit did not read back" % key)
    return new, True


def _insert_line(data, key, value):
    """A new top-level line for `key`, where Cra's sortedKeys would put it (before the first key after it)."""
    entries = [(json.loads(b'"' + m.group(1) + b'"'), m.start()) for m in _KEY_LINE.finditer(data)]
    if not entries or not data.startswith(b"{\n") or not data.rstrip(b"\n").endswith(b"\n}"):
        raise Refused("settings.json is not in Cra's pretty-printed layout")
    line = b'  "' + key.encode("ascii") + b'" : ' + _json_bool(value)
    for name, pos in entries:
        if name > key:
            return data[:pos] + line + b",\n" + data[pos:]
    # After every key: the line before the closing brace takes a comma.
    close = data.rstrip(b"\n").rfind(b"\n}")
    head, tail = data[:close], data[close:]
    if head.endswith(b","):
        raise Refused("settings.json has a trailing comma")
    return head + b",\n" + line + tail


def _non_target_lines(data, keys):
    """Every line but the target keys' own, trailing commas dropped: what must stay byte-for-byte the same."""
    if not keys:
        return [ln.rstrip(b",") for ln in data.split(b"\n")]
    pat = [re.escape(k.encode("ascii")) for k in keys]
    target = re.compile(rb'^  "(?:' + b"|".join(pat) + rb')" : ')
    return [ln.rstrip(b",") for ln in data.split(b"\n") if not target.match(ln)]


def blocker_state(settings):
    """Cra's own request blocker, from settings.json (AppSettings.hasActiveBlockFilters)."""
    custom = settings.get("customBlocklists") or []
    if not isinstance(custom, list):
        raise Refused("customBlocklists is not a list")
    personal = settings.get("personalBlockFilters")
    personal_on = settings.get("personalFiltersEnabled", True) is not False
    personal_active = bool(personal_on and isinstance(personal, str) and personal != "")
    built_in = settings.get("adAwayEnabled", True) is not False or settings.get("anudeepEnabled", True) is not False
    strict = [a for a in STRICT_LIST_ADDRESSES if a in custom]
    return collections.OrderedDict([
        ("built_in_lists_on", built_in),
        ("strict_lists_on", len(strict)),
        ("custom_lists_on", len(custom)),
        ("personal_filters_active", personal_active),
        # AppSettings.hasActiveBlockFilters: what turns Cra's own request blocker on (AppDelegate.observeContentBlocking).
        ("cra_blocker_on", bool(built_in or custom or personal_active)),
    ])


def _check_targets(targets):
    for k, v in targets.items():
        if not isinstance(k, str) or not k.isascii() or not k or not isinstance(v, bool):
            raise Refused("a settings target is not a key with a bool value")


def patch_settings(data, targets):
    """settings.json with each target key set to its bool, one line each; every other byte as it is."""
    _check_targets(targets)
    parsed = load_settings(data)
    if any(targets.get(k) is False for k in BLOCKER_KEYS) and blocker_state(parsed)["strict_lists_on"]:
        raise Refused("Strict blocking is on (%d of its lists in customBlocklists): turn 'Block ads and trackers' "
                      "off in Settings > Privacy instead" % blocker_state(parsed)["strict_lists_on"])
    out = data
    for key, value in targets.items():
        out, _ = set_bool(out, key, value)
    return out


def revert_settings(current, original, keys):
    """`current` with each of `keys` back as `original` has it (absent stays absent); every other line as
    `current` has it (changes made since are kept)."""
    orig = load_settings(original)
    out = current
    for key in keys:
        if key in orig and not isinstance(orig[key], bool):
            raise Refused("%s is not a bool in the original" % key)
        out, _ = set_bool(out, key, orig.get(key))
    return out


def _shown(key, value, targets):
    """A value fit for the report: the target keys' bools and channel names; anything else by its type alone."""
    if key in targets and (isinstance(value, bool) or value is None or value in UPDATE_CHANNELS):
        return value
    return "<%s>" % type(value).__name__


def check_settings(before, after, targets, expect="targets"):
    """What changed between two settings.json files. Problems: a key other than the targets changed, a line
    outside the targets' lines differs, a target is not a bool, or (expect="targets") a target does not hold
    its value."""
    keys = list(targets)
    rep = collections.OrderedDict([("sha256_before", sha256(before)), ("sha256_after", sha256(after)),
                                   ("problems", [])])
    try:
        a, b = load_settings(before), load_settings(after)
    except Refused as e:
        rep["problems"].append(str(e))
        return rep
    rep["keys_before"], rep["keys_after"] = len(a), len(b)
    changed, unexpected = [], []
    for key in sorted(set(a) | set(b)):
        if key in a and key in b and type(a[key]) is type(b[key]) and a[key] == b[key]:
            continue
        if key in targets:
            changed.append(collections.OrderedDict([("key", key), ("before", _shown(key, a.get(key), targets)),
                                                    ("after", _shown(key, b.get(key), targets))]))
        else:
            unexpected.append(key)
    rep["changed"], rep["unexpected_changed"] = changed, unexpected
    rep["unchanged_keys"] = len(set(a) & set(b)) - len([c for c in changed if c["key"] in a and c["key"] in b])
    if unexpected:
        rep["problems"].append("keys other than the targets changed: %d" % len(unexpected))
    same_lines = _non_target_lines(before, keys) == _non_target_lines(after, keys)
    rep["other_lines_identical"] = same_lines
    if not same_lines:
        rep["problems"].append("a line outside the target keys differs")
    rep["lines_before"], rep["lines_after"] = len(before.split(b"\n")), len(after.split(b"\n"))
    for key in keys:
        if key in b and not isinstance(b[key], bool):
            rep["problems"].append("%s is not a bool" % key)
    try:
        rep["blocking_before"], rep["blocking_after"] = blocker_state(a), blocker_state(b)
    except Refused as e:
        rep["problems"].append(str(e))
    if expect == "targets":
        for key, value in targets.items():
            if b.get(key) is not value:
                rep["problems"].append("%s is not %s" % (key, json.dumps(value)))
    return rep


# ---------------------------------------------------------------------------------------------------------------
# dk.kildahl.cra plist


class _RawDelta(datetime.timedelta):
    def total_seconds(self):
        return self._raw


class RawDate(datetime.datetime):
    """A plist date that plistlib writes back with its exact 8-byte value (plistlib reads to microseconds)."""

    def __new__(cls, raw):
        base = _EPOCH + datetime.timedelta(seconds=raw)
        self = super().__new__(cls, base.year, base.month, base.day, base.hour, base.minute, base.second,
                               base.microsecond)
        self.raw = raw
        return self

    def __sub__(self, other):
        if type(other) is datetime.datetime and other == _EPOCH:
            d = _RawDelta(seconds=self.raw)
            d._raw = self.raw
            return d
        return super().__sub__(other)

    def __eq__(self, other):
        if isinstance(other, RawDate):
            return self.raw == other.raw
        return super().__eq__(other)

    def __hash__(self):
        return hash(("RawDate", self.raw))


def _bplist_table(data):
    if not data.startswith(b"bplist00") or len(data) < 40:
        raise Refused("not a binary plist")
    # Trailer: 5 unused bytes, sort version, offset size, reference size, object count, top object, table offset.
    _, off_size, ref_size, count, top, table = struct.unpack(">5xBBBQQQ", data[-32:])
    if not (off_size and ref_size and count and top < count and table + count * off_size <= len(data) - 32):
        raise Refused("binary plist trailer out of range")
    offsets = []
    for i in range(count):
        p = table + i * off_size
        offsets.append(int.from_bytes(data[p:p + off_size], "big"))
    return offsets, ref_size, top


def _bplist_len(data, pos):
    """Length and start of the payload of the object at `pos` (marker with a 4-bit or following int length)."""
    n = data[pos] & 0x0F
    if n != 0x0F:
        return n, pos + 1
    marker = data[pos + 1]
    if marker >> 4 != 0x1:
        raise Refused("unexpected plist length marker")
    size = 1 << (marker & 0x0F)
    return int.from_bytes(data[pos + 2:pos + 2 + size], "big"), pos + 2 + size


def bplist_dates(data):
    """Every date object's exact 8-byte value, sorted."""
    offsets, _, _ = _bplist_table(data)
    out = []
    for off in offsets:
        if data[off] == 0x33:
            out.append(struct.unpack(">d", data[off + 1:off + 9])[0])
    return sorted(out)


def bplist_top_dates(data):
    """Top-level key -> exact date value, for the top dictionary's date values."""
    offsets, ref_size, top = _bplist_table(data)
    pos = offsets[top]
    if data[pos] >> 4 != 0xD:
        raise Refused("plist top object is not a dictionary")
    n, p = _bplist_len(data, pos)
    refs = [int.from_bytes(data[p + i * ref_size:p + (i + 1) * ref_size], "big") for i in range(2 * n)]
    out = {}
    for kref, vref in zip(refs[:n], refs[n:]):
        voff = offsets[vref]
        if data[voff] != 0x33:
            continue
        koff = offsets[kref]
        length, start = _bplist_len(data, koff)
        kind = data[koff] >> 4
        if kind == 0x5:
            key = data[start:start + length].decode("ascii")
        elif kind == 0x6:
            key = data[start:start + 2 * length].decode("utf-16-be")
        else:
            raise Refused("plist key is not a string")
        out[key] = struct.unpack(">d", data[voff + 1:voff + 9])[0]
    return out


def load_plist(data):
    """(dict, format): the plist with its top-level dates exact."""
    fmt = plistlib.FMT_BINARY if data.startswith(b"bplist00") else plistlib.FMT_XML
    try:
        obj = plistlib.loads(data)
    except Exception as e:  # plistlib raises several types for bad input
        raise Refused("plist does not parse (%s)" % type(e).__name__)
    if not isinstance(obj, dict):
        raise Refused("plist top object is not a dictionary")
    if fmt == plistlib.FMT_BINARY:
        for key, raw in bplist_top_dates(data).items():
            obj[key] = RawDate(raw)
    return obj, fmt


def _dump_plist(obj, fmt, before):
    out = plistlib.dumps(obj, fmt=fmt, sort_keys=True)
    if fmt == plistlib.FMT_BINARY and bplist_dates(before) != bplist_dates(out):
        raise Refused("a date would not keep its exact value")
    again, _ = load_plist(out)
    if again != obj:
        raise Refused("plist does not read back as written")
    return out


def patch_plist(data, targets):
    """The plist with each target key set (bytes unchanged when every target already holds its value)."""
    obj, fmt = load_plist(data)
    if all(obj.get(k) == v and type(obj.get(k)) is type(v) for k, v in targets.items()):
        return data
    for key, value in targets.items():
        obj[key] = value
    return _dump_plist(obj, fmt, data)


def revert_plist(current, original, keys):
    obj, fmt = load_plist(current)
    orig, _ = load_plist(original)
    changed = False
    for key in keys:
        if key in orig:
            if obj.get(key) != orig[key] or type(obj.get(key)) is not type(orig[key]):
                obj[key] = orig[key]
                changed = True
        elif key in obj:
            del obj[key]
            changed = True
    return _dump_plist(obj, fmt, current) if changed else current


def check_plist(before, after, targets, expect="targets"):
    rep = collections.OrderedDict([("sha256_before", sha256(before)), ("sha256_after", sha256(after)),
                                   ("problems", [])])
    try:
        a, fa = load_plist(before)
        b, fb = load_plist(after)
    except Refused as e:
        rep["problems"].append(str(e))
        return rep
    rep["format_before"] = "binary" if fa == plistlib.FMT_BINARY else "xml"
    rep["format_after"] = "binary" if fb == plistlib.FMT_BINARY else "xml"
    rep["keys_before"], rep["keys_after"] = len(a), len(b)
    changed, unexpected = [], []
    for key in sorted(set(a) | set(b)):
        if key in a and key in b and type(a[key]) is type(b[key]) and a[key] == b[key]:
            continue
        if key in targets:
            changed.append(collections.OrderedDict([("key", key), ("before", _shown(key, a.get(key), targets)),
                                                    ("after", _shown(key, b.get(key), targets))]))
        else:
            unexpected.append(key)
    rep["changed"], rep["unexpected_changed"] = changed, unexpected
    rep["unchanged_keys"] = len(set(a) & set(b)) - len([c for c in changed if c["key"] in a and c["key"] in b])
    if unexpected:
        rep["problems"].append("keys other than the targets changed: %d" % len(unexpected))
    if fa == fb == plistlib.FMT_BINARY:
        rep["dates_exact"] = bplist_dates(before) == bplist_dates(after)
        if not rep["dates_exact"]:
            rep["problems"].append("a date's exact value differs")
    if expect == "targets":
        for key, value in targets.items():
            if b.get(key) != value:
                rep["problems"].append("%s is not %s" % (key, json.dumps(value)))
    return rep


# ---------------------------------------------------------------------------------------------------------------
# files


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    with open(path, "rb") as f:
        return f.read()
