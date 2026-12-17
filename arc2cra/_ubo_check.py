"""Is uBlock Origin installed and switched on in every Cra profile it loads in? Internal to arc2cra.

Reads, never writes, a Cra data folder:
  Extensions/<folder>/manifest.json   the extension Cra loads with --load-extension (ExtensionStore.directory)
  extension-profiles.json             which profiles each folder loads in; a folder not listed loads in all
  Chromium/<profile>/Preferences, Secure Preferences
                                      extensions.settings.<id>: Cra's ExtensionImporter.isDisabled reads it off
                                      when disable_reasons holds anything but 1<<23 (Chrome's Manifest V2 switch-off,
                                      which Cra overrides), else when state is 0.
Profiles are "Default" and "Profile *" folders (ExtensionStore.chromiumProfiles), and from Cra 1.0.0 the
"Container *" folders of tab containers too (ChromiumProfileFolder.holdsSiteData). Cra's own extension list skips
those, but the engine installs a --load-extension folder in every profile its list does not leave out
(ExtensionProfiles), so a container tab has uBlock Origin only if it is on there too. From Cra 1.0.1 a container
folder on disk also loads every Extensions folder whose list names any profile (ExtensionProfiles.commandLineValue's
`containers`, ExtensionStore.containerFoldersForLoadList; an empty list still loads nowhere): containers_join_lists.
The extension's own storage is never opened. check() returns profile folder names, counts, and the extension's
public id, name and version.
The extension id is derived from a manifest key as Chromium documents it.
"""

import base64
import hashlib
import json
import os
import re

UBO_ID = "cjpalhdlnbpafiamejdnhcphjbkeiagm"  # uBlock Origin's Chrome Web Store id, also its manifest key's id
UBO_NAME = "uBlock Origin"
UNSUPPORTED_MANIFEST_VERSION = 1 << 23
#: Chromium profile folders Cra loads pages in, besides Default: a space profile's, and (Cra 1.0.0) a tab container's.
PROFILE_PREFIXES = ("Profile ", "Container ")
#: ChromiumProfileFolder.isContainer: "Container " and a UUID.
CONTAINER_RX = re.compile(r"^Container [0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")


def is_profile_folder(name):
    return name == "Default" or name.startswith(PROFILE_PREFIXES)


def extension_id_from_key(key):
    """Chromium's id for a manifest `key`: SHA-256 of the public key, first 16 bytes, hex digits as a-p.
    None when the key is not base64."""
    try:
        raw = base64.b64decode(key)
    except (ValueError, TypeError):
        return None
    digest = hashlib.sha256(raw).hexdigest()[:32]
    return "".join(chr(ord("a") + int(c, 16)) for c in digest)


def is_disabled(entry):
    reasons = entry.get("disable_reasons")
    if isinstance(reasons, list) and reasons:
        return any(r != UNSUPPORTED_MANIFEST_VERSION for r in reasons)
    return entry.get("state") == 0


def _json(path):
    try:
        with open(path, "rb") as f:
            return json.loads(f.read())
    except (OSError, ValueError):
        return None


def profile_settings(profile_dir):
    """extensions.settings merged from Preferences, then Secure Preferences (ExtensionImporter.settings)."""
    merged, read = {}, 0
    for name in ("Preferences", "Secure Preferences"):
        root = _json(os.path.join(profile_dir, name))
        if not isinstance(root, dict):
            continue
        read += 1
        s = (root.get("extensions") or {}).get("settings")
        if isinstance(s, dict):
            merged.update(s)
    return merged, read


def check(data_dir, containers_join_lists=False):
    """containers_join_lists: Cra 1.0.1 and later, where a tab container's folder loads what any profile list names."""
    rep = {"found": False}
    ext_dir = os.path.join(data_dir, "Extensions")
    folder, manifest = None, None
    for name in sorted(os.listdir(ext_dir)) if os.path.isdir(ext_dir) else []:
        m = _json(os.path.join(ext_dir, name, "manifest.json"))
        if not isinstance(m, dict):
            continue
        ext_id = extension_id_from_key(m["key"]) if isinstance(m.get("key"), str) else None
        if ext_id == UBO_ID or name == UBO_ID or m.get("name") == UBO_NAME:
            folder, manifest = name, m
            rep.update(found=True, id_from_key=ext_id, id_matches=ext_id == UBO_ID, name=m.get("name"),
                       version=m.get("version"), manifest_version=m.get("manifest_version"))
            break
    rep["extension_folders"] = len(os.listdir(ext_dir)) if os.path.isdir(ext_dir) else 0
    chromium = os.path.join(data_dir, "Chromium")
    profiles = sorted(p for p in (os.listdir(chromium) if os.path.isdir(chromium) else []) if is_profile_folder(p))
    scopes = _json(os.path.join(data_dir, "extension-profiles.json"))
    scoped = scopes.get(folder) if isinstance(scopes, dict) and folder else None
    if containers_join_lists and isinstance(scoped, list) and scoped:
        scoped = list(scoped) + [p for p in profiles if CONTAINER_RX.match(p) and p not in scoped]
    rep["extension_profiles_file"] = scopes is not None
    rep["loads_in"] = "every profile" if scoped is None else sorted(scoped)
    rep["profiles"] = profiles
    on, off, missing, unread = [], [], [], []
    for p in profiles:
        if scoped is not None and p not in scoped:
            continue
        settings, read = profile_settings(os.path.join(chromium, p))
        if not read:
            unread.append(p)
            continue
        entry = settings.get(UBO_ID)
        if not isinstance(entry, dict):
            missing.append(p)
        elif is_disabled(entry):
            off.append(p)
        else:
            on.append(p)
            rep.setdefault("location", entry.get("location"))
    rep.update(enabled_in=on, disabled_in=off, no_entry_in=missing, unreadable_in=unread)
    # No entry yet: Chromium installs a --load-extension folder at the next launch, switched on.
    rep["enabled_everywhere"] = bool(rep["found"] and (on or missing) and not off and not unread)
    return rep
