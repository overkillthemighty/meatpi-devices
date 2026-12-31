"""The add-on publisher behind the add-on repository's `tools/release.py`:

    release.py check <id>                       the local checks and the tests; prints the entry
    release.py publish <id> --channel alfa      check, pack twice, release + upload on the assets
                                                repo, list entry + notes, validate, commit, push
    release.py adopt <id> <version>             list a package released before the list existed:
                                                download it, check it, write the entry (no upload)
    release.py promote <id> <version> --to beta|stable
    release.py yank <id> <version> --reason "..." [--keep-assets]
    release.py notes <id> <version> [--file PATH]   amend the notes after the release
    flags: --dry-run --no-push --resume --skip-tests --summary "..." --min-fw X
           --date YYYY-MM-DD --token-file PATH --devices PATH --dry-run-out DIR

The add-on repository holds `addons/<id>/` (manifest.json, the .be files,
ui.json), `tools/pack.py`, `release-notes/<id>/<version>.md` and
`tools/release.json` (device_types, devices_repo, assets_repo, ...). The
devices checkout (meatpi-devices) receives `<device_type>/addons/manifest.json`
and `<device_type>/addons/notes/<id>/<version>.md` in one commit. A
fine-grained token with Contents read and write on the assets repository
comes from MEATPI_RELEASE_TOKEN or --token-file; it is never printed.
Nothing here runs in CI. Stdlib only.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

from fwpub import github, gitops, versions
from fwpub.publish import Fatal, ensure_release, find_devices_root, read_token, say

from . import manifest as manifest_mod
from . import notes as notes_mod

HARNESS_DEFAULT = {
    # RUNBOOK 2b: the whole repository goes to the build box, which runs
    # tools/check.sh (harness/run.sh) in the ESP-IDF container
    "command": "tar cf - --exclude=.git --exclude='harness/build*' . | "
               "ssh wican-build '~/wican/addontest.sh --recv {components}'",
    "log_command": "ssh wican-build cat wican/addons/harness/last.log",
    "expected_failures": [],
    "shell": "",
}


# ---- configuration -------------------------------------------------------------------

def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for k in ("device_types", "devices_repo", "assets_repo"):
        if not cfg.get(k):
            raise Fatal("%s: missing %r" % (path, k))
    if not isinstance(cfg["device_types"], list) or \
            not all(isinstance(d, str) and manifest_mod.SLUG_RE.match(d) for d in cfg["device_types"]):
        raise Fatal("%s: device_types must be a list of device type slugs" % path)
    cfg.setdefault("source_repo", cfg["assets_repo"])
    cfg.setdefault("keep_in_manifest", manifest_mod.KEEP_DEFAULT)
    cfg.setdefault("notes_dir", "release-notes/{id}/{version}.md")
    cfg.setdefault("addons_dir", "addons/{id}")
    cfg.setdefault("pack", "tools/pack.py")
    cfg.setdefault("homepage", "https://github.com/{assets_repo}/tree/main/addons/{id}")
    cfg.setdefault("release_name", "{title} add-on {version}")
    cfg.setdefault("release_footer", "")
    cfg.setdefault("allow_stable", False)
    cfg.setdefault("addons", {})
    h = dict(HARNESS_DEFAULT)
    h.update(cfg.get("harness") or {})
    cfg["harness"] = h
    if int(cfg["keep_in_manifest"]) > manifest_mod.KEEP_DEFAULT:
        raise Fatal("%s: keep_in_manifest above %d: a device keeps %d releases"
                    % (path, manifest_mod.KEEP_DEFAULT, manifest_mod.KEEP_DEFAULT))
    return cfg


def addon_cfg(cfg, addon_id):
    return (cfg.get("addons") or {}).get(addon_id) or {}


# ---- the add-on and its package ---------------------------------------------------------

def _read(path):
    with open(path, "rb") as f:
        return f.read()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def addon_folder(repo_root, cfg, addon_id):
    rel = cfg["addons_dir"].format(id=addon_id)
    return rel, os.path.join(repo_root, *rel.split("/"))


def read_manifest(folder):
    path = os.path.join(folder, "manifest.json")
    if not os.path.isfile(path):
        raise Fatal("%s has no manifest.json" % folder)
    try:
        return json.loads(_read(path).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise Fatal("%s: %s" % (path, exc))


def pack(repo_root, cfg, src, out_dir):
    """tools/pack.py <src> <out>/packed --wca <out>/wca; the package's bytes."""
    script = os.path.join(repo_root, *cfg["pack"].split("/"))
    wca_dir = os.path.join(out_dir, "wca")
    p = subprocess.run([sys.executable, script, src, os.path.join(out_dir, "packed"), "--wca", wca_dir],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise Fatal("pack.py failed: %s" % (p.stderr or p.stdout).strip()[:600])
    names = [n for n in os.listdir(wca_dir) if n.endswith(".wca")] if os.path.isdir(wca_dir) else []
    if len(names) != 1:
        raise Fatal("pack.py wrote %d .wca files, expected 1" % len(names))
    return _read(os.path.join(wca_dir, names[0])), names[0]


def pack_twice(repo_root, cfg, src):
    """Pack twice into fresh folders and require the same bytes: the
    package must be reproducible from its source."""
    with tempfile.TemporaryDirectory(prefix="addonpub_") as tmp:
        a, name = pack(repo_root, cfg, src, os.path.join(tmp, "a"))
        b, _ = pack(repo_root, cfg, src, os.path.join(tmp, "b"))
    if a != b:
        raise Fatal("two packs of %s differ (%s vs %s): pack.py is not reproducible"
                    % (src, sha256(a)[:16], sha256(b)[:16]))
    return a, name


def wca_manifest(data):
    """The manifest.json inside a package (the first member, as the
    firmware requires). Reads from memory; nothing is extracted."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as t:
            first = t.next()
            if first is None or first.name != "manifest.json" or not first.isfile():
                raise Fatal("the package does not start with manifest.json")
            if first.size > 4096:
                raise Fatal("the package's manifest.json is over 4096 bytes")
            return json.loads(t.extractfile(first).read().decode("utf-8"))
    except (tarfile.TarError, UnicodeDecodeError, ValueError) as exc:
        raise Fatal("the package does not read: %s" % exc)


def git_export(repo_root, rev, rel_folder, dest):
    """`git archive <rev> <rel_folder>` unpacked under dest; the folder's path."""
    p = subprocess.run(["git", "-C", repo_root, "archive", "--format=tar", rev, rel_folder],
                       capture_output=True)
    if p.returncode != 0:
        raise Fatal("git archive %s %s: %s" % (rev, rel_folder, p.stderr.decode(errors="replace")[:300]))
    with tarfile.open(fileobj=io.BytesIO(p.stdout), mode="r:") as t:
        for m in t.getmembers():
            if m.name.startswith("/") or ".." in m.name.split("/") or not (m.isfile() or m.isdir()):
                raise Fatal("git archive gave an unexpected member %r" % m.name)
        if sys.version_info >= (3, 12):
            t.extractall(dest, filter="data")
        else:
            t.extractall(dest)
    return os.path.join(dest, *rel_folder.split("/"))


def source_revs(repo_root, rel_folder, version, limit=200):
    """The commits whose add-on folder says `version` in its manifest, newest
    first: the newest is the source as it last stood at that version."""
    out = gitops.run(repo_root, "log", "--format=%H", "-n", str(limit), "--", rel_folder, check=False)
    revs = []
    for c in [x for x in out.split("\n") if x.strip()]:
        text = gitops.run(repo_root, "show", "%s:%s/manifest.json" % (c, rel_folder), check=False)
        try:
            if json.loads(text).get("version") == version:
                revs.append(c)
        except ValueError:
            continue
    return revs


# ---- the min_fw, the summary, the notes -----------------------------------------------------

def resolve_min_fw(explicit, man, acfg):
    """(min_fw, where it came from, problem or ""). --min-fw, else the
    manifest's `firmware` (">=X.Y.Z[...]"), else release.json's per add-on
    min_fw. --min-fw may raise the manifest's floor, never lower it."""
    fw = (man.get("firmware") or "").strip()
    floor = None
    if fw:
        if not fw.startswith(">="):
            return None, "", "the manifest's firmware %r is not >=X.Y.Z" % fw
        floor = fw[2:].strip()
        if versions.parse_strict(floor) is None:
            return None, "", "the manifest's firmware %r is not >=X.Y.Z[-alfa.N|-beta.N]" % fw
    if explicit:
        v = versions.parse_strict(explicit)
        if v is None:
            return None, "", "--min-fw %r is not X.Y.Z[-alfa.N|-beta.N]" % explicit
        if floor and v < versions.parse_strict(floor):
            return None, "", "--min-fw %s is below the manifest's firmware %s" % (explicit, fw)
        return explicit, "--min-fw", ""
    if floor:
        return floor, "the manifest's firmware", ""
    d = acfg.get("min_fw")
    if d:
        if versions.parse_strict(d) is None:
            return None, "", "release.json min_fw %r is not X.Y.Z[-alfa.N|-beta.N]" % d
        return d, "release.json", ""
    return None, "", ("no min_fw: give the manifest a \"firmware\": \">=X.Y.Z\", set the add-on's "
                      "min_fw in release.json, or pass --min-fw")


def manifest_problems(man, addon_id):
    out = []
    if man.get("id") != addon_id:
        out.append("the manifest's id is %r, not %r" % (man.get("id"), addon_id))
    if not manifest_mod.ID_RE.match(str(man.get("id"))):
        out.append("the id must be 1 to 15 of a-z, 0-9 and _")
    if versions.parse_strict(man.get("version")) is None:
        out.append("the manifest's version %r is not X.Y.Z[-alfa.N|-beta.N]" % man.get("version"))
    name = man.get("name")
    if not (isinstance(name, str) and 1 <= len(name) <= 31):
        out.append("the manifest's name must be 1 to 31 characters")
    out += manifest_mod.perm_problems(man.get("permissions") or [])
    out += manifest_mod.resource_problems(man.get("resources") or {})
    return out


# ---- the tests: the PC harness (RUNBOOK 2b) --------------------------------------------------

def find_shell(h):
    if h.get("shell"):
        return h["shell"]
    for c in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
        if os.path.isfile(c):
            return c
    return shutil.which("bash") or "bash"


def harness_verdict(log, addon_id, rel_folder, expected=()):
    """(ok, problems, info) of a harness log (harness/run.sh's output) for
    one add-on: its tests all pass and at least one ran, addon_check had no
    errors, the add-on was not skipped, and every other failure is one
    release.json expects."""
    problems = []
    passed = failed = 0
    others = []
    prefix = rel_folder.rstrip("/") + "/"
    for line in log.split("\n"):
        parts = line.split()
        if len(parts) < 2 or parts[0] not in ("PASS", "FAIL"):
            continue
        test = next((p for p in parts[1:] if "/test/" in p and p.endswith(".be")
                     and not p.startswith("/")), parts[-1])
        if test.startswith(prefix):
            if parts[0] == "PASS":
                passed += 1
            else:
                failed += 1
                problems.append("%s failed" % test)
        elif parts[0] == "FAIL":
            folder = test.split("/test/")[0]
            if folder not in expected:
                others.append(test)
    # run.sh's totals line (the last one: addon_check prints its own count first)
    totals = [x for x in log.split("\n") if re.match(r"^addon_check: \d+ folder\(s\), ", x)]
    if not totals:
        problems.append("the log has no addon_check totals (the harness did not finish)")
    elif not totals[-1].rstrip().endswith(", no errors"):
        problems.append("addon_check reported errors")
    for x in log.split("\n"):
        if x.startswith("skipped") and prefix.rstrip("/") in x.split():
            problems.append("the harness skipped %s (the engine lacks a module it needs)" % rel_folder)
    for t in others:
        problems.append("%s failed (not in release.json harness.expected_failures)" % t)
    info = "%s: %d test file(s) passed, %d failed" % (addon_id, passed, failed)
    if passed == 0 and failed == 0:
        info += " (the add-on has no test files)"
    return not problems, problems, info


def run_harness(repo_root, cfg, addon_id, rel_folder, components):
    h = cfg["harness"]
    shell = find_shell(h)
    cmd = h["command"].format(components=components or "")
    say("tests: %s" % cmd)
    p = subprocess.run([shell, "-c", cmd], cwd=repo_root, capture_output=True, text=True)
    tail = "\n".join((p.stdout or "").strip().split("\n")[-4:])
    log = p.stdout or ""
    if h.get("log_command"):
        q = subprocess.run([shell, "-c", h["log_command"]], cwd=repo_root, capture_output=True, text=True)
        if q.returncode == 0 and q.stdout.strip():
            log = q.stdout
    ok, problems, info = harness_verdict(log, addon_id, rel_folder, h.get("expected_failures") or [])
    say("  %s" % info)
    for line in tail.split("\n"):
        if line.strip():
            say("  | " + line)
    if not ok:
        raise Fatal("the tests failed: " + "; ".join(problems[:6]))
    return info


# ---- the checkouts ---------------------------------------------------------------------------

def addon_tree_dirt(repo_root, paths):
    out = gitops.run(repo_root, "status", "--porcelain", "--", *paths, strip=False)
    return [x.rstrip("\r") for x in out.split("\n") if x.strip()]


def check_devices(devices_root, cfg, p, dry_run):
    """The devices checkout: a git checkout on main, nothing uncommitted
    under the add-on lists, not behind origin."""
    if not gitops.is_repo(devices_root):
        raise Fatal(devices_root + " is not a git checkout of the devices repository")
    if gitops.branch(devices_root) != "main":
        raise Fatal("the devices checkout is not on main")
    dirty = addon_tree_dirt(devices_root, ["%s/addons" % dt for dt in cfg["device_types"]])
    if dirty:
        msg = "the devices checkout has uncommitted changes under the add-on lists: " + \
              ", ".join(d[3:] for d in dirty[:4])
        if dry_run:
            p.warnings.append(msg)
        else:
            raise Fatal(msg)
    if gitops.fetch(devices_root):
        behind = gitops.behind_upstream(devices_root)
        if behind:
            raise Fatal("the devices checkout is %d commit(s) behind origin/main: pull first" % behind)
    else:
        p.warnings.append("could not fetch the devices repository (offline?)")


def load_lists(devices_root, cfg):
    """{device_type: (doc, path, created)}."""
    out = {}
    for dt in cfg["device_types"]:
        path = manifest_mod.list_path(devices_root, dt)
        if os.path.isfile(path):
            out[dt] = (manifest_mod.load(path), path, False)
        else:
            out[dt] = (manifest_mod.new_doc(dt, cfg["source_repo"]), path, True)
    return out


# ---- the plan shared by check, publish and adopt --------------------------------------------

class Plan:
    def __init__(self):
        self.warnings = []
        self.actions = []
        self.lists = {}
        self.dropped = {}


def soft(p, dry_run, msg):
    """A refusal that a dry run reports and a publish stops on."""
    if dry_run:
        p.warnings.append(msg + " (publish will refuse)")
    else:
        raise Fatal(msg)


def stable_guard(cfg, channel):
    if channel == "stable" and not cfg.get("allow_stable"):
        raise Fatal("no stable add-on channel before packages are signed (addon_update_spec 13); "
                    "release.json allow_stable overrides")


def build_entry(cfg, addon_id, version, channel, date, summary, min_fw, man, size, sha):
    return manifest_mod.ordered_release({
        "version": version, "channel": channel, "date": date, "summary": summary,
        "notes": None, "min_fw": min_fw,
        "permissions": list(man.get("permissions") or []),
        "resources": dict(man.get("resources") or {}),
        "package": {"url": manifest_mod.package_url(cfg["assets_repo"], addon_id, version),
                    "size": size, "sha256": sha},
        "yanked": False})


def trial_lists(p, cfg, addon_id, title_name, addon_summary, entry, notes_text, adopt=False, dry_run=False):
    """Insert the entry into every device type's list, prune, validate. A
    dry run reports what would not validate; a publish stops on it."""
    keep = int(cfg["keep_in_manifest"])
    homepage = cfg["homepage"].format(assets_repo=cfg["assets_repo"], id=addon_id)
    for dt, (doc, path, created) in p.lists.items():
        doc = json.loads(json.dumps(doc))
        if created:
            p.warnings.append("no add-on list for %s yet: this creates %s/addons/manifest.json" % (dt, dt))
        rels = (manifest_mod.find_addon(doc, addon_id) or {}).get("releases") or []
        if manifest_mod.find_release(doc, addon_id, entry["version"]) is not None:
            raise Fatal("the %s list already carries %s %s (a change is a new version)"
                        % (dt, addon_id, entry["version"]))
        newest = max((versions.parse_strict(r.get("version")) for r in rels
                      if versions.parse_strict(r.get("version")) is not None), default=None)
        if newest is not None and versions.parse_strict(entry["version"]) < newest and not adopt:
            raise Fatal("%s %s is older than the listed %s" % (addon_id, entry["version"], newest))
        a = manifest_mod.ensure_addon(doc, addon_id, title_name, addon_summary, homepage)
        e = dict(entry, notes=manifest_mod.notes_rel(dt, addon_id, entry["version"]))
        manifest_mod.insert(doc, addon_id, e)
        dropped = manifest_mod.prune(a, keep=keep)
        if any(r.get("version") == entry["version"] for r in dropped):
            p.warnings.append("%s: %s %s is older than the %d kept releases and is not listed"
                              % (dt, addon_id, entry["version"], keep))
        errors, warnings = manifest_mod.validate(doc, dt, root=None, keep=keep)
        if errors:
            soft(p, dry_run, "the %s list would not validate: %s" % (dt, "; ".join(errors[:4])))
        p.warnings.extend(warnings)
        p.lists[dt] = (doc, path, created)
        p.dropped[dt] = dropped
        p.actions.append("write %s %s into %s/addons/manifest.json (pointers %s)%s and %s" % (
            addon_id, entry["version"], dt, json.dumps(a["channels"]),
            (", drop %s" % ", ".join(r["version"] for r in dropped)) if dropped else "",
            manifest_mod.notes_rel(dt, addon_id, entry["version"])))
    problems = [x for x in notes_mod.check(notes_text, None, entry["version"]) if not x.startswith("warning:")]
    if problems:
        soft(p, dry_run, "the notes: " + "; ".join(problems))


def prepare(a, repo_root, cfg, devices_root, dry_run):
    """Everything publish needs, computed up front so check and a dry run show it."""
    p = Plan()
    addon_id = a.id
    acfg = addon_cfg(cfg, addon_id)
    rel_folder, folder = addon_folder(repo_root, cfg, addon_id)
    if not os.path.isdir(folder):
        raise Fatal("no add-on folder %s" % folder)
    stable_guard(cfg, a.channel)
    man = read_manifest(folder)
    bad = manifest_problems(man, addon_id)
    if bad:
        raise Fatal("%s/manifest.json: %s" % (rel_folder, "; ".join(bad)))
    version = man["version"]
    p.addon_id, p.version, p.man, p.rel_folder = addon_id, version, man, rel_folder
    p.title = acfg.get("title") or man["name"]

    # the add-on tree: its folder and its notes committed
    notes_src = notes_mod.source_path(repo_root, cfg["notes_dir"], addon_id, version)
    notes_rel_src = os.path.relpath(notes_src, repo_root).replace("\\", "/")
    if not gitops.is_repo(repo_root):
        raise Fatal(repo_root + " is not a git checkout")
    dirty = addon_tree_dirt(repo_root, [rel_folder, os.path.dirname(notes_rel_src)])
    if dirty:
        soft(p, dry_run, "the add-on tree has %d uncommitted path(s): %s"
             % (len(dirty), ", ".join(d[3:] for d in dirty[:4])))
    p.addon_head = gitops.head_sha(repo_root)

    # the summary and the notes
    meta, body = notes_mod.read_source(notes_src)
    summary = a.summary or (meta or {}).get("summary") or ""
    if meta is None and not a.summary:
        soft(p, dry_run, "no %s and no --summary" % notes_rel_src)
    elif summary:
        bad = [x for x in notes_mod.check_summary(summary) if not x.startswith("warning:")]
        if bad:
            raise Fatal("summary (the front matter or --summary): " + "; ".join(bad))
    if body and "TODO" in body:
        raise Fatal("%s still contains TODO" % notes_rel_src)
    p.summary = summary
    p.notes_text = notes_mod.render(p.title, version, body or "", summary)
    p.notes_from = notes_rel_src if meta is not None else ("--summary" if a.summary else "nothing")

    # min_fw
    min_fw, where, problem = resolve_min_fw(a.min_fw, man, acfg)
    if problem:
        soft(p, dry_run, problem)
        min_fw = "0.0.0"
    p.min_fw, p.min_fw_from = min_fw, where

    # the devices checkout and the lists
    check_devices(devices_root, cfg, p, dry_run)
    p.lists = load_lists(devices_root, cfg)
    for dt, (doc, _path, _c) in p.lists.items():
        r = manifest_mod.find_release(doc, addon_id, version)
        if r is not None:
            raise Fatal("the %s list already carries %s %s (a change is a new version)" % (dt, addon_id, version))

    # the package: packed twice, the same bytes, within the firmware's cap
    p.data, p.asset = pack_twice(repo_root, cfg, folder)
    p.sha = sha256(p.data)
    if p.asset != manifest_mod.asset_name(addon_id, version):
        raise Fatal("pack.py named the package %s, expected %s" % (p.asset, manifest_mod.asset_name(addon_id, version)))
    if len(p.data) > manifest_mod.PACKAGE_MAX:
        raise Fatal("the package is %d bytes, the firmware takes %d" % (len(p.data), manifest_mod.PACKAGE_MAX))
    inner = wca_manifest(p.data)
    if inner.get("id") != addon_id or inner.get("version") != version:
        raise Fatal("the package's manifest says %s %s" % (inner.get("id"), inner.get("version")))

    # the tests
    if a.skip_tests:
        p.tests = "skipped (--skip-tests)"
        if not dry_run:
            p.warnings.append("--skip-tests: published without the harness run")
        else:
            p.warnings.append("--skip-tests: the harness did not run")
    else:
        p.tests = run_harness(repo_root, cfg, addon_id, rel_folder, a.components)

    # the entry and the lists after the insert
    date = a.date or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    p.entry = build_entry(cfg, addon_id, version, a.channel, date, summary, min_fw, man, len(p.data), p.sha)
    addon_summary = acfg.get("summary") or summary
    trial_lists(p, cfg, addon_id, man["name"], addon_summary, p.entry, p.notes_text, dry_run=dry_run)
    p.tag = manifest_mod.tag_name(addon_id, version)
    p.release_name = cfg["release_name"].format(title=p.title, version=version, id=addon_id)
    p.actions.insert(0, "create the %s %s (%s) on %s, upload %s (%d B), check GitHub's digest" % (
        "release" if a.channel == "stable" else "pre-release", p.tag, p.release_name,
        cfg["assets_repo"], p.asset, len(p.data)))
    p.actions.append("commit and push the devices checkout: 'addons: publish %s %s (%s)'"
                     % (addon_id, version, a.channel))
    return p


def print_plan(p, a, kind="publish"):
    say("%s %s %s on channel %s (%s)" % (kind, p.addon_id, p.version, a.channel, p.title))
    say("  package %s %d B sha256 %s" % (p.asset, len(p.data), p.sha))
    say("  min_fw %s (%s); permissions %s" % (p.min_fw, p.min_fw_from or "none", ", ".join(p.entry["permissions"])))
    say("  tests: %s" % p.tests)
    say("  notes from %s, %d B; summary: %s" % (p.notes_from, len(p.notes_text.encode("utf-8")), p.summary))
    say(json.dumps(p.entry, indent=2))
    for w in p.warnings:
        say("warning: " + w)
    say("actions:")
    for x in p.actions:
        say("  - " + x)


def write_files(p, root, strict=True):
    """The lists and the notes under `root` (the devices checkout, or a dry
    run's output folder); validated there with the files (a dry run's
    output is written even when it does not validate, and says so)."""
    for dt, (doc, _path, _c) in p.lists.items():
        notes_path = os.path.join(root, *manifest_mod.notes_rel(dt, p.addon_id, p.version).split("/"))
        os.makedirs(os.path.dirname(notes_path), exist_ok=True)
        with open(notes_path, "wb") as f:
            f.write(p.notes_text.encode("utf-8"))
        errors, _w = manifest_mod.validate(doc, dt, root=root)
        if errors and strict:
            raise Fatal("the %s list does not validate; nothing committed: %s" % (dt, "; ".join(errors[:4])))
        for e in errors:
            say("  does not validate: " + e)
        manifest_mod.save(manifest_mod.list_path(root, dt), doc)
        say("  wrote %s/addons/manifest.json and %s" % (dt, manifest_mod.notes_rel(dt, p.addon_id, p.version)))


def commit(devices_root, cfg, msg, no_push):
    sha = gitops.commit_paths(devices_root, ["%s/addons" % dt for dt in cfg["device_types"]], msg)
    say("  committed %s: %s" % (sha[:7], msg))
    if no_push:
        say("  --no-push: push the devices checkout yourself")
    else:
        gitops.push(devices_root, "main")
        say("  pushed")


# ---- GitHub ---------------------------------------------------------------------------------

def upload_checked(gh, repo, rel, name, data, sha):
    """Upload `data` unless the same bytes are there; then GitHub's digest
    must equal the local sha256 (a missing digest: download and hash)."""
    existing = github.find_asset(rel, name) or next(
        (x for x in gh.assets(repo, rel["id"]) if x.get("name") == name), None)
    if existing is not None:
        d = github.asset_digest(existing)
        if existing.get("size") != len(data) or (d is not None and d != sha):
            raise Fatal("the asset %s on %s differs from the local package (size %s, digest %s)"
                        % (name, rel.get("tag_name"), existing.get("size"), d))
        say("  %s is already uploaded (%d B)" % (name, len(data)))
        up = existing
    else:
        say("  uploading %s (%d B)" % (name, len(data)))
        up = gh.upload_asset(rel["upload_url"], name, data)
    d = github.asset_digest(up)
    if d is None:
        up = next((x for x in gh.assets(repo, rel["id"]) if x.get("name") == name), up)
        d = github.asset_digest(up)
    if d is None:
        with tempfile.TemporaryDirectory(prefix="addonpub_") as tmp:
            path = os.path.join(tmp, name)
            gh.download(up["browser_download_url"], path, expect_size=len(data))
            d = sha256(_read(path))
        say("  GitHub reports no digest; the downloaded asset hashes to %s" % d[:16])
    if up.get("size") != len(data) or d != sha:
        raise Fatal("GitHub has %s as %s B sha256 %s; the local package is %d B %s"
                    % (name, up.get("size"), d, len(data), sha))
    say("  GitHub's digest equals the local sha256 %s" % sha[:16])


# ---- commands -------------------------------------------------------------------------------

def cmd_check(a, repo_root, cfg, devices_root, token):
    p = prepare(a, repo_root, cfg, devices_root, dry_run=True)
    print_plan(p, a)
    say("check: OK (nothing written)")
    return 0


def dry_out(p, a, devices_root):
    """--dry-run-out: the checkout's add-on trees copied to a folder and the
    release written there, so the result validates with every notes file."""
    if getattr(a, "dry_run_out", None):
        out = os.path.abspath(a.dry_run_out)
        for dt in p.lists:
            src = os.path.join(devices_root, dt, "addons")
            dst = os.path.join(out, dt, "addons")
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            if os.path.isdir(src):
                shutil.copytree(src, dst)
        write_files(p, out, strict=False)
        say("dry run: the lists and notes it would write are under %s" % out)


def cmd_publish(a, repo_root, cfg, devices_root, token):
    p = prepare(a, repo_root, cfg, devices_root, dry_run=a.dry_run)
    print_plan(p, a)
    if a.dry_run:
        dry_out(p, a, devices_root)
        say("dry run: nothing written, nothing uploaded")
        return 0
    if not token:
        raise Fatal("no token: set MEATPI_RELEASE_TOKEN or pass --token-file")
    gh = github.GitHub(token=token)
    body = notes_mod.release_body(p.notes_text, p.sha, cfg.get("release_footer") or "")
    rel = ensure_release(gh, cfg["assets_repo"], p.tag, p.release_name, body,
                         a.channel != "stable", a.resume, False)
    upload_checked(gh, cfg["assets_repo"], rel, p.asset, p.data, p.sha)
    write_files(p, devices_root)
    commit(devices_root, cfg, "addons: publish %s %s (%s)" % (p.addon_id, p.version, a.channel), a.no_push)
    say("published %s %s (%s)" % (p.addon_id, p.version, a.channel))
    return 0


def cmd_adopt(a, repo_root, cfg, devices_root, token):
    """List a package that is already a release on the assets repo: download
    it, check its size, GitHub's digest and its manifest, compare it with a
    fresh pack of its source when the add-on repository still has it, and
    write the entry. Nothing is uploaded or changed on GitHub."""
    p = Plan()
    addon_id, version = a.id, a.version
    acfg = addon_cfg(cfg, addon_id)
    stable_guard(cfg, a.channel)
    if versions.parse_strict(version) is None:
        raise Fatal("%r is not X.Y.Z[-alfa.N|-beta.N]" % version)
    rel_folder, folder = addon_folder(repo_root, cfg, addon_id)
    p.addon_id, p.version, p.rel_folder = addon_id, version, rel_folder
    p.tag, p.asset = manifest_mod.tag_name(addon_id, version), manifest_mod.asset_name(addon_id, version)
    check_devices(devices_root, cfg, p, a.dry_run)
    p.lists = load_lists(devices_root, cfg)

    gh = github.GitHub(token=token)
    try:
        rel = gh.release_by_tag(cfg["assets_repo"], p.tag)
    except github.GitHubError as exc:
        raise Fatal("no release %s on %s (%s)" % (p.tag, cfg["assets_repo"], exc.status))
    asset = github.find_asset(rel, p.asset)
    if asset is None:
        raise Fatal("the release %s has no asset %s" % (p.tag, p.asset))
    if not 1 <= int(asset.get("size") or 0) <= manifest_mod.PACKAGE_MAX:
        raise Fatal("the asset is %s bytes, the firmware takes 1 to %d" % (asset.get("size"), manifest_mod.PACKAGE_MAX))
    with tempfile.TemporaryDirectory(prefix="addonpub_") as tmp:
        path = os.path.join(tmp, p.asset)
        gh.download(asset["browser_download_url"], path, expect_size=asset["size"])
        p.data = _read(path)
    p.sha = sha256(p.data)
    d = github.asset_digest(asset)
    if d is not None and d != p.sha:
        raise Fatal("GitHub's digest %s differs from the download's sha256 %s" % (d, p.sha))
    say("adopt %s %s: %s on %s, %d B sha256 %s%s" % (addon_id, version, p.asset, cfg["assets_repo"], len(p.data),
                                                     p.sha, " (GitHub's digest agrees)" if d else " (GitHub gives no digest)"))
    man = wca_manifest(p.data)
    bad = manifest_problems(man, addon_id)
    if man.get("version") != version:
        bad.append("the package's manifest says version %r" % man.get("version"))
    if bad:
        raise Fatal("the package's manifest.json: " + "; ".join(bad))
    p.man = man
    p.title = acfg.get("title") or man["name"]

    # a fresh pack of the source, when the add-on repository still has it
    revs = [a.rev] if a.rev else (source_revs(repo_root, rel_folder, version) if gitops.is_repo(repo_root) else [])
    matched = ""
    for rev in revs[:1] + revs[-1:] if len(revs) > 1 else revs:
        with tempfile.TemporaryDirectory(prefix="addonpub_") as tmp:
            src = git_export(repo_root, rev, rel_folder, os.path.join(tmp, "src"))
            data, _n = pack(repo_root, cfg, src, os.path.join(tmp, "out"))
        if data == p.data:
            matched = rev
            break
    if matched:
        p.tests = "the package equals a fresh pack of %s at %s" % (rel_folder, matched[:7])
    elif revs:
        p.tests = "no fresh pack of %s matches (tried %s): recorded as published" % (
            rel_folder, ", ".join(r[:7] for r in revs[:1] + revs[-1:]))
        p.warnings.append(p.tests)
    else:
        p.tests = "the add-on repository has no source for %s: recorded as published" % version
        p.warnings.append(p.tests)

    # the summary, the notes, min_fw
    notes_src = notes_mod.source_path(repo_root, cfg["notes_dir"], addon_id, version)
    meta, body = notes_mod.read_source(notes_src)
    summary = a.summary or (meta or {}).get("summary") or ""
    if not summary:
        soft(p, a.dry_run, "no summary: pass --summary or write %s"
             % os.path.relpath(notes_src, repo_root).replace("\\", "/"))
    else:
        bad = [x for x in notes_mod.check_summary(summary) if not x.startswith("warning:")]
        if bad:
            raise Fatal("summary: " + "; ".join(bad))
    p.summary = summary
    if meta is not None:
        p.notes_text, p.notes_from = notes_mod.render(p.title, version, body or "", summary), "release-notes"
    else:
        p.notes_text, p.notes_from = notes_mod.from_release_body(p.title, version, rel.get("body")), \
            "the GitHub release body"
        p.notes_text = notes_mod.normalize(p.notes_text)
    min_fw, where, problem = resolve_min_fw(a.min_fw, man, acfg)
    if problem:
        soft(p, a.dry_run, problem)
        min_fw = "0.0.0"
    p.min_fw, p.min_fw_from = min_fw, where
    if bool(rel.get("prerelease")) != (a.channel != "stable"):
        p.warnings.append("the GitHub release is %s, the list puts it on %s (the release is left as it is)"
                          % ("a pre-release" if rel.get("prerelease") else "a full release", a.channel))
    date = a.date or (rel.get("published_at") or rel.get("created_at") or "")[:10]
    p.entry = build_entry(cfg, addon_id, version, a.channel, date, summary, min_fw, man, len(p.data), p.sha)
    trial_lists(p, cfg, addon_id, man["name"], acfg.get("summary") or summary, p.entry, p.notes_text,
                adopt=True, dry_run=a.dry_run)
    p.actions.append("commit and push the devices checkout: 'addons: adopt %s %s (%s)'" % (addon_id, version, a.channel))
    print_plan(p, a, "adopt")
    if a.dry_run:
        dry_out(p, a, devices_root)
        say("dry run: nothing written")
        return 0
    write_files(p, devices_root)
    commit(devices_root, cfg, "addons: adopt %s %s (%s)" % (addon_id, version, a.channel), a.no_push)
    return 0


def _edit_lists(a, cfg, devices_root, fn):
    """Apply fn(doc) to every list that carries the release; returns the
    lists changed."""
    if gitops.branch(devices_root) != "main":
        raise Fatal("the devices checkout is not on main")
    if addon_tree_dirt(devices_root, ["%s/addons" % dt for dt in cfg["device_types"]]) and not a.dry_run:
        raise Fatal("the devices checkout has uncommitted changes under the add-on lists")
    changed = {}
    for dt in cfg["device_types"]:
        path = manifest_mod.list_path(devices_root, dt)
        if not os.path.isfile(path):
            continue
        doc = manifest_mod.load(path)
        if manifest_mod.find_release(doc, a.id, a.version) is None:
            continue
        try:
            fn(doc)
        except manifest_mod.ManifestError as exc:
            raise Fatal("%s: %s" % (dt, exc))
        errors, _w = manifest_mod.validate(doc, dt, root=devices_root, keep=int(cfg["keep_in_manifest"]))
        if errors:
            raise Fatal("the %s list would not validate: %s" % (dt, "; ".join(errors[:4])))
        say("  %s: pointers %s" % (dt, json.dumps(manifest_mod.find_addon(doc, a.id)["channels"])))
        changed[dt] = (doc, path)
    if not changed:
        raise Fatal("no add-on list carries %s %s" % (a.id, a.version))
    return changed


def _save_commit(a, cfg, devices_root, changed, msg):
    if a.dry_run:
        say("dry run: nothing written (would commit '%s')" % msg)
        return
    for _dt, (doc, path) in changed.items():
        manifest_mod.save(path, doc)
    commit(devices_root, cfg, msg, a.no_push)


def cmd_promote(a, repo_root, cfg, devices_root, token):
    stable_guard(cfg, a.to)
    say("promote %s %s to %s" % (a.id, a.version, a.to))
    changed = _edit_lists(a, cfg, devices_root, lambda doc: manifest_mod.promote(doc, a.id, a.version, a.to))
    _save_commit(a, cfg, devices_root, changed, "addons: promote %s %s to %s" % (a.id, a.version, a.to))
    if a.dry_run:
        return 0
    if not token:
        say("  no token: set the GitHub release's pre-release flag yourself")
        return 0
    gh = github.GitHub(token=token)
    rel = gh.release_by_tag(cfg["assets_repo"], manifest_mod.tag_name(a.id, a.version))
    gh.patch_release(cfg["assets_repo"], rel["id"], {"prerelease": a.to != "stable"})
    say("  %s marked %s" % (rel.get("tag_name"), "a release" if a.to == "stable" else "a pre-release"))
    return 0


def cmd_yank(a, repo_root, cfg, devices_root, token):
    say("yank %s %s: %s" % (a.id, a.version, a.reason))
    changed = _edit_lists(a, cfg, devices_root, lambda doc: manifest_mod.yank(doc, a.id, a.version, a.reason))
    _save_commit(a, cfg, devices_root, changed, "addons: yank %s %s" % (a.id, a.version))
    if a.dry_run:
        say("dry run: the release %s would be marked withdrawn%s" % (
            manifest_mod.tag_name(a.id, a.version), "" if a.keep_assets else " and its package deleted"))
        return 0
    if not token:
        say("  no token: mark the GitHub release withdrawn (and delete its package) yourself")
        return 0
    gh = github.GitHub(token=token)
    rel = gh.release_by_tag(cfg["assets_repo"], manifest_mod.tag_name(a.id, a.version))
    gh.patch_release(cfg["assets_repo"], rel["id"],
                     {"prerelease": True, "body": "Withdrawn: %s\n\n%s" % (a.reason, rel.get("body") or "")})
    if not a.keep_assets:
        for asset in gh.assets(cfg["assets_repo"], rel["id"]):
            if asset.get("name") == manifest_mod.asset_name(a.id, a.version):
                gh.delete_asset(cfg["assets_repo"], asset["id"])
                say("  deleted %s" % asset["name"])
    say("  %s marked withdrawn" % rel.get("tag_name"))
    return 0


def cmd_notes(a, repo_root, cfg, devices_root, token):
    """Amend a published release's notes (and summary) from
    release-notes/<id>/<version>.md or --file."""
    src = a.file or notes_mod.source_path(repo_root, cfg["notes_dir"], a.id, a.version)
    meta, body = notes_mod.read_source(src)
    if meta is None:
        raise Fatal("no notes file %s (pass --file)" % src)
    if "TODO" in (body or ""):
        raise Fatal("the notes still contain TODO")
    state = {}

    def fn(doc):
        r = manifest_mod.find_release(doc, a.id, a.version)
        addon = manifest_mod.find_addon(doc, a.id)
        title = addon_cfg(cfg, a.id).get("title") or addon.get("name")
        summary = a.summary or meta.get("summary") or r.get("summary")
        bad = [x for x in notes_mod.check_summary(summary) if not x.startswith("warning:")]
        if bad:
            raise manifest_mod.ManifestError("summary: " + "; ".join(bad))
        text = notes_mod.render(title, a.version, body, summary)
        bad = [x for x in notes_mod.check(text, title, a.version) if not x.startswith("warning:")]
        if bad:
            raise manifest_mod.ManifestError("notes: " + "; ".join(bad))
        state["text"], state["summary"] = text, summary
        if summary != r.get("summary"):
            r["summary"] = summary
            manifest_mod._replace(doc, a.id, r)

    say("notes %s %s from %s" % (a.id, a.version, src))
    changed = _edit_lists(a, cfg, devices_root, fn)
    if a.dry_run:
        say("dry run: would write the notes (%d B) and commit 'addons: notes %s %s'"
            % (len(state["text"].encode("utf-8")), a.id, a.version))
        return 0
    for dt in changed:
        path = os.path.join(devices_root, *manifest_mod.notes_rel(dt, a.id, a.version).split("/"))
        with open(path, "wb") as f:
            f.write(state["text"].encode("utf-8"))
    _save_commit(a, cfg, devices_root, changed, "addons: notes %s %s" % (a.id, a.version))
    if token:
        gh = github.GitHub(token=token)
        rel = gh.release_by_tag(cfg["assets_repo"], manifest_mod.tag_name(a.id, a.version))
        sha = manifest_mod.find_release(next(iter(changed.values()))[0], a.id, a.version)["package"]["sha256"]
        gh.patch_release(cfg["assets_repo"], rel["id"],
                         {"body": notes_mod.release_body(state["text"], sha, cfg.get("release_footer") or "")})
        say("  the GitHub release body is updated")
    else:
        say("  no token: update the GitHub release body yourself")
    return 0


# ---- entry ----------------------------------------------------------------------------------

def build_parser():
    ap = argparse.ArgumentParser(prog="release.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--devices", help="the meatpi-devices checkout (default: MEATPI_DEVICES_PATH or a parent folder)")
    ap.add_argument("--token-file")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--dry-run", action="store_true")
        sp.add_argument("--no-push", action="store_true")
        sp.add_argument("--token-file", default=argparse.SUPPRESS)
        sp.add_argument("--devices", default=argparse.SUPPRESS)

    def release_flags(sp):
        sp.add_argument("--summary", help="overrides the release notes' front matter")
        sp.add_argument("--min-fw", help="the lowest firmware (default: the manifest's firmware field)")
        sp.add_argument("--date", help="YYYY-MM-DD, default today (UTC)")
        sp.add_argument("--dry-run-out", help="with --dry-run: write the lists and notes here")

    for name, helptext in (("check", "the local checks and the tests; writes nothing"),
                           ("publish", "check, pack, upload, list, commit, push")):
        sp = sub.add_parser(name, help=helptext)
        sp.add_argument("id")
        sp.add_argument("--channel", default="alfa", choices=versions.CHANNELS)
        sp.add_argument("--resume", action="store_true", help="finish a publish whose release exists")
        sp.add_argument("--skip-tests", action="store_true", help="do not run the harness (dry runs)")
        sp.add_argument("--harness", action="store_true", help="run the harness (the default)")
        sp.add_argument("--components", default="", help="the build box's meatpi-components tree")
        release_flags(sp)
        common(sp)
    ad = sub.add_parser("adopt", help="list a package released before the list existed")
    ad.add_argument("id")
    ad.add_argument("version")
    ad.add_argument("--channel", default="alfa", choices=versions.CHANNELS)
    ad.add_argument("--rev", help="the add-on repository's commit to compare a fresh pack with")
    ad.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)
    release_flags(ad)
    common(ad)
    pr = sub.add_parser("promote", help="move a release up a channel")
    pr.add_argument("id")
    pr.add_argument("version")
    pr.add_argument("--to", required=True, choices=("beta", "stable"))
    common(pr)
    yk = sub.add_parser("yank", help="withdraw a release")
    yk.add_argument("id")
    yk.add_argument("version")
    yk.add_argument("--reason", required=True)
    yk.add_argument("--keep-assets", action="store_true")
    common(yk)
    nt = sub.add_parser("notes", help="amend a release's notes from release-notes/<id>/<version>.md")
    nt.add_argument("id")
    nt.add_argument("version")
    nt.add_argument("--file")
    nt.add_argument("--summary")
    common(nt)
    return ap


COMMANDS = {"check": cmd_check, "publish": cmd_publish, "adopt": cmd_adopt,
            "promote": cmd_promote, "yank": cmd_yank, "notes": cmd_notes}


def main(argv, repo_root, config_path, devices_root=None):
    a = build_parser().parse_args(argv)
    repo_root = os.path.abspath(repo_root)
    cfg = load_config(config_path)
    devices_root = find_devices_root(repo_root, a.devices or devices_root)
    if getattr(a, "dry_run_out", None) and not a.dry_run:
        raise Fatal("--dry-run-out needs --dry-run")
    token = read_token(a)
    try:
        return COMMANDS[a.cmd](a, repo_root, cfg, devices_root, token)
    except (github.GitHubError, gitops.GitError, manifest_mod.ManifestError) as exc:
        raise Fatal(str(exc))
