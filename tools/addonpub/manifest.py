"""The add-on release list of one device type (`<device_type>/addons/manifest.json`,
schema 1, kind "addons"): load, save, insert a release, the channel pointers,
promote, yank, prune to the newest releases, and the validation the publisher
runs before every commit. What a device does with the list is in meatpi-components
`components/addon_update` (adu_list_parse, adu_select); where a device would
drop a release or ignore a field, this validator FAILS, so a mistake is caught
before it ships as a silent no-op. Stdlib only.
"""

from __future__ import annotations

import datetime
import json
import os
import re

from fwpub import manifest as fw_manifest
from fwpub import notes as fw_notes
from fwpub import versions

SCHEMA = 1
KIND = "addons"
MAX_LIST_BYTES = 49152          # the device's body cap (adu: too_large)
MAX_ADDONS = 32                 # the device keeps 32 add-ons
KEEP_DEFAULT = 8                # and 8 releases of each
PACKAGE_MAX = 204800            # addon_manager_package_max() (ADDON_WCA_MAX)
PERMS_MAX = 12                  # names in a release's permissions
PERM_NAME_MAX = 31              # the firmware's name buffer is 32 with the NUL
SERIAL_IDS_MAX = 4              # ADDON_SERIAL_IDS_MAX
YANK_REASON_MAX = 200

# addon_perm.c WORDS[] plus `serial` and `serial:VID:PID` (addon_perm_add)
PERMISSION_WORDS = ("values.read", "events.read", "store", "secrets", "logger", "sd",
                    "ble.state", "ble.scan", "ble.connect", "ble.connect:picked", "publish",
                    "usb.info")
RESOURCE_KEYS = ("psram_kb", "internal_kb", "sd_kb", "cpu")
CPU_CLASSES = ("low", "normal")

TOP_KEYS = ("schema", "kind", "device_type", "source_repo", "updated", "addons")
ADDON_KEYS = ("id", "name", "summary", "homepage", "channels", "releases")
RELEASE_KEYS = ("version", "channel", "promoted", "date", "summary", "notes", "min_fw",
                "permissions", "resources", "package", "yanked", "yank_reason")
REQUIRED_RELEASE_KEYS = ("version", "channel", "date", "summary", "notes", "min_fw",
                         "permissions", "resources", "package", "yanked")
PACKAGE_KEYS = ("url", "size", "sha256")
RESERVED_PACKAGE_KEYS = ("sig",)
PROMOTED_KEYS = ("beta", "stable")

ID_RE = re.compile(r"^[a-z0-9_]{1,15}$")
SERIAL_RE = re.compile(r"^serial:([0-9A-Fa-f]{1,4}):([0-9A-Fa-f]{1,4})$")
HEX64_RE = fw_manifest.HEX64_RE
DATE_RE = fw_manifest.DATE_RE
UPDATED_RE = fw_manifest.UPDATED_RE
REPO_RE = fw_manifest.REPO_RE
URL_RE = fw_manifest.URL_RE
SLUG_RE = fw_manifest.SLUG_RE


class ManifestError(ValueError):
    pass


# ---- files -------------------------------------------------------------------------

load = fw_manifest.load
dumps = fw_manifest.dumps
save = fw_manifest.save
now_text = fw_manifest.now_text


def list_path(root, device_type):
    return os.path.join(root, device_type, "addons", "manifest.json")


def notes_rel(device_type, addon_id, version):
    return "%s/addons/notes/%s/%s.md" % (device_type, addon_id, version)


def tag_name(addon_id, version):
    return "%s-%s" % (addon_id, version)


def asset_name(addon_id, version):
    return "%s-%s.wca" % (addon_id, version)


def package_url(repo, addon_id, version):
    return "https://github.com/%s/releases/download/%s/%s" % (
        repo, tag_name(addon_id, version), asset_name(addon_id, version))


def new_doc(device_type, source_repo):
    return {"schema": SCHEMA, "kind": KIND, "device_type": device_type,
            "source_repo": source_repo, "updated": now_text(), "addons": []}


def empty_channels():
    return {c: {"latest": ""} for c in versions.CHANNELS}


# ---- editing ------------------------------------------------------------------------

def find_addon(doc, addon_id):
    for a in doc.get("addons") or []:
        if a.get("id") == addon_id:
            return a
    return None


def find_release(doc, addon_id, version):
    a = find_addon(doc, addon_id)
    for r in (a or {}).get("releases") or []:
        if r.get("version") == version:
            return r
    return None


def ensure_addon(doc, addon_id, name, summary, homepage):
    """The add-on's entry, created when new; name, summary and homepage
    refreshed. The add-ons stay sorted by id."""
    a = find_addon(doc, addon_id)
    if a is None:
        a = {"id": addon_id, "name": name, "summary": summary, "homepage": homepage,
             "channels": empty_channels(), "releases": []}
        doc.setdefault("addons", []).append(a)
        doc["addons"].sort(key=lambda x: x.get("id") or "")
    else:
        a["name"] = name
        a["summary"] = summary
        a["homepage"] = homepage
    out = ordered(a, ADDON_KEYS)
    a.clear()
    a.update(out)
    return a


def ordered(fields, keys):
    """A copy with the keys in the documented order (None values dropped)."""
    return {k: fields[k] for k in keys if k in fields and fields[k] is not None}


def ordered_release(fields):
    out = ordered(fields, RELEASE_KEYS)
    if isinstance(out.get("package"), dict):
        out["package"] = ordered(out["package"], PACKAGE_KEYS + RESERVED_PACKAGE_KEYS)
    return out


def _vkey(r):
    v = versions.parse_strict(r.get("version"))
    if v is None:
        raise ManifestError("release version %r does not parse" % r.get("version"))
    return v.key()


def sort_releases(addon):
    addon["releases"] = sorted(addon.get("releases") or [], key=_vkey, reverse=True)


def computed_channels(releases):
    """Each channel's newest visible, non-yanked version, "" for none."""
    out = {}
    for c in versions.CHANNELS:
        best = None
        for r in releases:
            if r.get("yanked", False) or not versions.channel_visible(c, r.get("channel")):
                continue
            v = versions.parse_strict(r.get("version"))
            if v is not None and (best is None or v > best):
                best = v
        out[c] = {"latest": versions.to_str(best) if best is not None else ""}
    return out


def recompute_channels(addon):
    addon["channels"] = computed_channels(addon.get("releases") or [])


def pointed(addon):
    return {c["latest"] for c in computed_channels(addon.get("releases") or []).values() if c["latest"]}


def insert(doc, addon_id, release):
    """Add a release to an add-on that ensure_addon made; the version must
    be new. Keeps the order, recomputes the pointers, stamps `updated`."""
    a = find_addon(doc, addon_id)
    if a is None:
        raise ManifestError("the list has no add-on %r" % addon_id)
    if versions.parse_strict(release.get("version")) is None:
        raise ManifestError("version %r is not in the strict grammar" % release.get("version"))
    if find_release(doc, addon_id, release["version"]) is not None:
        raise ManifestError("the list already carries %s %s" % (addon_id, release["version"]))
    a.setdefault("releases", []).append(ordered_release(release))
    sort_releases(a)
    recompute_channels(a)
    doc["updated"] = now_text()


def prune(addon, keep=KEEP_DEFAULT):
    """Keep at most `keep` releases: the newest, but never one a channel
    points at. Returns the dropped releases (newest first). A pointed release
    is never dropped even when that leaves more than `keep` (three channels
    can point at three releases older than the rest)."""
    sort_releases(addon)
    rels = addon["releases"]
    if len(rels) <= keep:
        return []
    kept = set(pointed(addon))
    for r in rels:
        if len(kept) >= keep:
            break
        kept.add(r.get("version"))
    dropped = [r for r in rels if r.get("version") not in kept]
    addon["releases"] = [r for r in rels if r.get("version") in kept]
    recompute_channels(addon)
    return dropped


def promote(doc, addon_id, version, to, on=None):
    """Move a release up to `to` (beta or stable). Raises ManifestError."""
    r = find_release(doc, addon_id, version)
    if r is None:
        raise ManifestError("the list does not carry %s %s" % (addon_id, version))
    frm = versions.channel_rank(r.get("channel"))
    dest = versions.channel_rank(to)
    if dest is None or frm is None or dest >= frm:
        raise ManifestError("%s %s is on %s; a promotion only moves up" % (addon_id, version, r.get("channel")))
    if r.get("yanked"):
        raise ManifestError("%s %s is yanked" % (addon_id, version))
    r["channel"] = to
    r.setdefault("promoted", {})[to] = (on or fw_manifest.today()).isoformat()
    _replace(doc, addon_id, r)


def yank(doc, addon_id, version, reason):
    r = find_release(doc, addon_id, version)
    if r is None:
        raise ManifestError("the list does not carry %s %s" % (addon_id, version))
    if r.get("yanked"):
        raise ManifestError("%s %s is already yanked" % (addon_id, version))
    problems = check_reason(reason)
    if problems:
        raise ManifestError("; ".join(problems))
    r["yanked"] = True
    r["yank_reason"] = reason
    _replace(doc, addon_id, r)


def _replace(doc, addon_id, r):
    a = find_addon(doc, addon_id)
    a["releases"] = [ordered_release(r) if x is r else x for x in a["releases"]]
    recompute_channels(a)
    doc["updated"] = now_text()


def check_reason(reason):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > YANK_REASON_MAX:
        return ["the yank reason must be 1 to %d characters" % YANK_REASON_MAX]
    if fw_notes.has_long_dash(reason) or "<" in reason or ">" in reason:
        return ["the yank reason must have no long dash and no < or >"]
    return []


# ---- permissions ----------------------------------------------------------------------

def perm_problems(names):
    """What the firmware's addon_manager_perms_parse() would refuse in a
    release's permissions, plus the list's own bounds."""
    if not isinstance(names, list):
        return ["permissions must be a list"]
    out = []
    if len(names) > PERMS_MAX:
        out.append("permissions: %d names, at most %d" % (len(names), PERMS_MAX))
    serial_ids = set()
    for n in names:
        if not isinstance(n, str) or not n:
            out.append("permissions must be a list of names")
            continue
        if len(n) > PERM_NAME_MAX:
            out.append("permission %r is longer than %d characters" % (n, PERM_NAME_MAX))
            continue
        if n == "serial" or n in PERMISSION_WORDS:
            continue
        m = SERIAL_RE.match(n)
        if m:
            serial_ids.add((int(m.group(1), 16), int(m.group(2), 16)))
            continue
        out.append("permission %r is not known to the firmware" % n)
    if len(serial_ids) > SERIAL_IDS_MAX:
        out.append("permissions: %d serial:VID:PID names at most" % SERIAL_IDS_MAX)
    return out


def resource_problems(res):
    if not isinstance(res, dict):
        return ["resources must be an object"]
    out = []
    for k, v in res.items():
        if k not in RESOURCE_KEYS:
            out.append("resources: unknown key %r" % k)
        elif k == "cpu":
            if v not in CPU_CLASSES:
                out.append("resources.cpu must be one of %s" % ", ".join(CPU_CLASSES))
        elif not isinstance(v, int) or isinstance(v, bool) or v < 0:
            out.append("resources.%s must be a whole number" % k)
    return out


def summary_problems(summary):
    """The summary rules: fwpub's (one line, 140 characters, no long dash)
    and no <...>. Warnings start with `warning:`."""
    out = fw_notes.check_summary(summary)
    if isinstance(summary, str) and ("<" in summary or ">" in summary):
        out.append("summary: must not contain < or >")
    return out


# ---- validation -----------------------------------------------------------------------

class Report(fw_manifest.Report):
    pass


def _unknown(rep, obj, known, where, reserved=()):
    for k in obj:
        if k in reserved:
            rep.err("%s: %r is reserved for a later schema and must not be used yet" % (where, k))
        elif k not in known:
            rep.err("%s: unknown field %r" % (where, k))


def _valid_date(v, on):
    if not (isinstance(v, str) and DATE_RE.match(v)):
        return False
    try:
        return datetime.date.fromisoformat(v) <= on
    except ValueError:
        return False


def validate_release(rep, r, where, device_type, addon_id, root, on):
    """The checks of one release; its parsed version or None."""
    if not isinstance(r, dict):
        rep.err("%s: must be an object" % where)
        return None
    _unknown(rep, r, RELEASE_KEYS, where)
    for k in REQUIRED_RELEASE_KEYS:
        if k not in r:
            rep.err("%s: missing %r" % (where, k))
    v = versions.parse_strict(r.get("version"))
    if v is None:
        rep.err("%s: version %r is not X.Y.Z[-alfa.N|-beta.N]" % (where, r.get("version")))
    ver = r.get("version")
    if r.get("channel") not in versions.CHANNELS:
        rep.err("%s: channel must be one of %s" % (where, ", ".join(versions.CHANNELS)))
    if not _valid_date(r.get("date"), on):
        rep.err("%s: date must be YYYY-MM-DD and not in the future" % where)
    prom = r.get("promoted")
    if prom is not None:
        if not isinstance(prom, dict) or any(k not in PROMOTED_KEYS for k in prom) or \
                any(not _valid_date(d, on) for d in prom.values()):
            rep.err("%s: promoted must be {beta, stable: YYYY-MM-DD}" % where)
    for p in summary_problems(r.get("summary")):
        (rep.warn if p.startswith("warning:") else rep.err)("%s: %s" % (where, p))
    want_notes = notes_rel(device_type, addon_id, ver)
    if r.get("notes") != want_notes:
        rep.err("%s: notes must be %r" % (where, want_notes))
    elif root is not None:
        path = os.path.join(root, *want_notes.split("/"))
        if not os.path.isfile(path):
            rep.err("%s: the notes file %s is missing" % (where, want_notes))
        else:
            with open(path, "rb") as f:
                text = f.read().decode("utf-8", errors="replace")
            for p in notes_problems(text, None, ver):
                (rep.warn if p.startswith("warning:") else rep.err)("%s: %s" % (want_notes, p))
    if versions.parse_strict(r.get("min_fw")) is None:
        rep.err("%s: min_fw %r is not X.Y.Z[-alfa.N|-beta.N]" % (where, r.get("min_fw")))
    for p in perm_problems(r.get("permissions")):
        rep.err("%s: %s" % (where, p))
    for p in resource_problems(r.get("resources")):
        rep.err("%s: %s" % (where, p))
    pkg = r.get("package")
    if not isinstance(pkg, dict):
        rep.err("%s: package must be an object" % where)
    else:
        _unknown(rep, pkg, PACKAGE_KEYS, where + ".package", RESERVED_PACKAGE_KEYS)
        url = pkg.get("url")
        if not (isinstance(url, str) and URL_RE.match(url)):
            rep.err("%s.package: url must be https" % where)
        elif not url.endswith("/" + asset_name(addon_id, ver)):
            rep.err("%s.package: url must end in /%s" % (where, asset_name(addon_id, ver)))
        size = pkg.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= PACKAGE_MAX:
            rep.err("%s.package: size must be 1 to %d" % (where, PACKAGE_MAX))
        if not (isinstance(pkg.get("sha256"), str) and HEX64_RE.match(pkg["sha256"])):
            rep.err("%s.package: sha256 must be 64 lowercase hex" % where)
    if not isinstance(r.get("yanked"), bool):
        rep.err("%s: yanked must be true or false" % where)
    elif r["yanked"]:
        for p in check_reason(r.get("yank_reason")):
            rep.err("%s: %s" % (where, p))
    elif r.get("yank_reason") not in (None, ""):
        rep.err("%s: yank_reason without yanked" % where)
    return v


def notes_problems(text, title, version):
    """A published notes file: fwpub's rules (no HTML, images, tables, ###,
    long dashes; 64 KiB). The first line is `# <title> <version>`; with
    title None only `# ... <version>` is checked."""
    problems = fw_notes.check_notes(text, title or "", version)
    if title is None:
        first = fw_notes.normalize(text).split("\n", 1)[0].rstrip()
        problems = [p for p in problems if not p.startswith("the first line")]
        if not (first.startswith("# ") and first.endswith(" " + version)):
            problems.append("the first line must be '# <name> %s', found %r" % (version, first[:80]))
    return problems


def validate(doc, device_type, root=None, on=None, path_bytes=None, keep=KEEP_DEFAULT):
    """(errors, warnings) for the list of folder `device_type`. `root` is the
    repository root for the notes files (None skips them)."""
    on = on or fw_manifest.today()
    rep = Report("%s/addons/manifest.json" % device_type)
    size = path_bytes if path_bytes is not None else len(dumps(doc).encode("utf-8"))
    if size > MAX_LIST_BYTES:
        rep.err("%d bytes, a device reads %d at most" % (size, MAX_LIST_BYTES))
    if not isinstance(doc, dict):
        rep.err("the document must be a JSON object")
        return rep.errors, rep.warnings
    _unknown(rep, doc, TOP_KEYS, "document")
    for k in TOP_KEYS:
        if k not in doc:
            rep.err("document: missing %r" % k)
    if doc.get("schema") != SCHEMA:
        rep.err("schema: must be %d" % SCHEMA)
    if doc.get("kind") != KIND:
        rep.err("kind: must be %r" % KIND)
    dt = doc.get("device_type")
    if not (isinstance(dt, str) and SLUG_RE.match(dt)):
        rep.err("device_type: must match %s" % SLUG_RE.pattern)
    elif dt != device_type:
        rep.err("device_type: %r does not equal the folder name %r" % (dt, device_type))
    if not (isinstance(doc.get("source_repo"), str) and REPO_RE.match(doc["source_repo"])):
        rep.err("source_repo: must look like owner/repo")
    if not (isinstance(doc.get("updated"), str) and UPDATED_RE.match(doc["updated"])):
        rep.err("updated: must be YYYY-MM-DDTHH:MM:SSZ")
    addons = doc.get("addons")
    if not isinstance(addons, list):
        rep.err("addons: must be an array")
        return rep.errors, rep.warnings
    if len(addons) > MAX_ADDONS:
        rep.err("addons: %d add-ons, a device keeps %d" % (len(addons), MAX_ADDONS))
    seen_ids = set()
    for i, a in enumerate(addons):
        where = "addons[%d]" % i
        if not isinstance(a, dict):
            rep.err("%s: must be an object" % where)
            continue
        aid = a.get("id")
        if isinstance(aid, str):
            where = "addons[%d] (%s)" % (i, aid)
        _unknown(rep, a, ADDON_KEYS, where)
        for k in ADDON_KEYS:
            if k not in a:
                rep.err("%s: missing %r" % (where, k))
        if not (isinstance(aid, str) and ID_RE.match(aid)):
            rep.err("%s: id must be 1 to 15 of a-z, 0-9 and _" % where)
            aid = str(aid)
        if aid in seen_ids:
            rep.err("%s: duplicate id (a device keeps the first)" % where)
        seen_ids.add(aid)
        name = a.get("name")
        if not (isinstance(name, str) and 1 <= len(name) <= 31 and name == name.strip()):
            rep.err("%s: name must be 1 to 31 characters" % where)
        for p in summary_problems(a.get("summary")):
            (rep.warn if p.startswith("warning:") else rep.err)("%s: %s" % (where, p))
        hp = a.get("homepage")
        if hp not in (None, "") and not (isinstance(hp, str) and URL_RE.match(hp)):
            rep.err("%s: homepage must be https or empty" % where)
        rels = a.get("releases")
        if not isinstance(rels, list) or not rels:
            rep.err("%s: releases must be a non-empty array" % where)
            continue
        if len(rels) > keep:
            rep.err("%s: %d releases, a device keeps %d (prune)" % (where, len(rels), keep))
        parsed = [validate_release(rep, r, "%s.releases[%d]" % (where, j), device_type, aid, root, on)
                  for j, r in enumerate(rels)]
        for j in range(1, len(parsed)):
            if parsed[j - 1] is not None and parsed[j] is not None and not parsed[j - 1] > parsed[j]:
                rep.err("%s.releases: not sorted strictly descending at index %d" % (where, j))
        shas = {}
        for j, r in enumerate(rels):
            s = ((r or {}).get("package") or {}).get("sha256") if isinstance(r, dict) else None
            if isinstance(s, str):
                if s in shas:
                    rep.err("%s.releases[%d]: package.sha256 duplicates releases[%d]" % (where, j, shas[s]))
                shas.setdefault(s, j)
        good = [r for r in rels if isinstance(r, dict)]
        want = computed_channels(good)
        chans = a.get("channels")
        if not isinstance(chans, dict) or set(chans) != set(versions.CHANNELS) or \
                any(not isinstance(chans[c], dict) or set(chans[c]) != {"latest"} for c in chans):
            rep.err("%s: channels must be exactly {stable, beta, alfa}, each {\"latest\": version or \"\"}" % where)
        elif chans != want:
            rep.err("%s: channels must be the recomputed pointers %s" % (where, json.dumps(want)))
        if all(r.get("yanked") for r in good):
            rep.warn("%s: every release is yanked; no channel offers this add-on" % where)
    ids = [a.get("id") for a in addons if isinstance(a, dict)]
    if ids != sorted(ids, key=lambda x: str(x)):
        rep.warn("addons: not sorted by id")
    return rep.errors, rep.warnings
