"""Validate every `<device_type>/addons/manifest.json` of a meatpi-devices
checkout (or the files named), with their notes files.

    python tools/addonpub [manifest.json ...] [--root DIR]
    python -m addonpub ...   (from tools/)

Exit code 0 = valid (`OK: N lists`); 1 = problems. Warnings do not fail.
"""

from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(HERE)
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from addonpub import manifest as manifest_mod  # noqa: E402
from addonpub import notes as notes_mod  # noqa: E402


def discover(root):
    out = []
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name, "addons", "manifest.json")
        if os.path.isfile(p):
            out.append(p)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--root", default=os.path.dirname(TOOLS))
    a = ap.parse_args(argv)
    notes_mod.self_test()
    root = os.path.abspath(a.root)
    paths = a.paths or discover(root)
    errors = 0
    for path in paths:
        rel = os.path.relpath(os.path.abspath(path), root).replace("\\", "/").split("/")
        if len(rel) != 3 or rel[1:] != ["addons", "manifest.json"]:
            print("FAIL %s: not <device_type>/addons/manifest.json under %s" % (path, root))
            errors += 1
            continue
        doc = manifest_mod.load(path)
        errs, warns = manifest_mod.validate(doc, rel[0], root=root, path_bytes=os.path.getsize(path))
        for w in warns:
            print("warning: " + w)
        for e in errs:
            print("error: " + e)
        errors += len(errs)
    if errors:
        print("FAIL: %d problem(s)" % errors)
        return 1
    print("OK: %d list(s)" % len(paths))
    return 0


if __name__ == "__main__":
    sys.exit(main())
