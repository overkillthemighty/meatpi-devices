"""Tests of addonpub's list schema, pointers, pruning, promote and yank, and
the publisher's pure helpers. Run `python -m unittest` from tools/addonpub."""

import copy
import hashlib
import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from addonpub import manifest as m  # noqa: E402
from addonpub import notes as notes_mod  # noqa: E402
from addonpub import publish as pub  # noqa: E402

REPO = "overkillthemighty/wican-addons"
ON = datetime.date(2026, 12, 30)


def rel(version, channel="alfa", yanked=False, sha=None, **kw):
    r = {"version": version, "channel": channel, "date": "2026-12-29",
         "summary": "Release %s." % version,
         "notes": m.notes_rel("wican_pro", "meshtastic", version),
         "min_fw": "6.0.0-beta.1927", "permissions": ["serial", "values.read"],
         "resources": {"psram_kb": 320, "internal_kb": 0, "cpu": "normal"},
         "package": {"url": m.package_url(REPO, "meshtastic", version), "size": 92160,
                     "sha256": sha or hashlib.sha256(version.encode()).hexdigest()},
         "yanked": yanked}
    if yanked:
        r["yank_reason"] = "it crashed"
    r.update(kw)
    return r


def doc_with(*releases):
    d = m.new_doc("wican_pro", REPO)
    m.ensure_addon(d, "meshtastic", "Meshtastic link", "Status and commands over a radio.",
                   "https://github.com/%s/tree/main/addons/meshtastic" % REPO)
    for r in releases:
        m.insert(d, "meshtastic", r)
    return d


def errors(d, **kw):
    return m.validate(d, "wican_pro", root=None, on=ON, **kw)[0]


class Schema(unittest.TestCase):
    def test_valid(self):
        d = doc_with(rel("0.1.4"), rel("0.1.5"))
        self.assertEqual(errors(d), [])
        self.assertEqual([r["version"] for r in d["addons"][0]["releases"]], ["0.1.5", "0.1.4"])

    def test_top_level(self):
        for key, value in (("schema", 2), ("kind", "firmware"), ("device_type", "espnetlink"),
                           ("source_repo", "nope"), ("updated", "2026-12-30")):
            d = doc_with(rel("0.1.5"))
            d[key] = value
            self.assertTrue(errors(d), key)
        d = doc_with(rel("0.1.5"))
        d["extra"] = 1
        self.assertTrue(any("unknown field 'extra'" in e for e in errors(d)))

    def test_release_fields(self):
        cases = [
            ("http url", lambda r: r["package"].update(url=r["package"]["url"].replace("https", "http"))),
            ("size 0", lambda r: r["package"].update(size=0)),
            ("size over cap", lambda r: r["package"].update(size=m.PACKAGE_MAX + 1)),
            ("bad sha", lambda r: r["package"].update(sha256="AB" * 32)),
            ("reserved sig", lambda r: r["package"].update(sig="x")),
            ("bad min_fw", lambda r: r.update(min_fw=">=6.0.0")),
            ("bad channel", lambda r: r.update(channel="nightly")),
            ("unknown permission", lambda r: r.update(permissions=["serial", "network"])),
            ("13 permissions", lambda r: r.update(permissions=["store"] * 13)),
            ("5 serial ids", lambda r: r.update(permissions=["serial:1:%x" % i for i in range(5)])),
            ("bad resources", lambda r: r.update(resources={"psram_kb": -1})),
            ("unknown resource", lambda r: r.update(resources={"gpu": 1})),
            ("future date", lambda r: r.update(date="2027-01-05")),
            ("notes path", lambda r: r.update(notes="wican_pro/addons/notes/x.md")),
            ("long summary", lambda r: r.update(summary="x" * 141)),
            ("summary tag", lambda r: r.update(summary="Fixes <b>.")),
            ("summary dash", lambda r: r.update(summary="Fixes a \u2014 thing.")),
            ("yank reason without yank", lambda r: r.update(yank_reason="x")),
            ("unknown key", lambda r: r.update(extra=1)),
        ]
        for name, fn in cases:
            d = doc_with(rel("0.1.5"))
            fn(d["addons"][0]["releases"][0])
            self.assertTrue(errors(d), name)

    def test_permissions_known(self):
        ok = ["serial", "serial:303a:1001", "values.read", "events.read", "store", "secrets",
              "logger", "sd", "ble.state", "ble.scan", "ble.connect", "publish"]
        self.assertEqual(m.perm_problems(ok), [])
        self.assertEqual(m.perm_problems(["usb.info"]), [])
        self.assertEqual(m.perm_problems(["ble.connect:picked"]), [])
        self.assertTrue(m.perm_problems(["serial:12345:1"]))
        self.assertTrue(m.perm_problems(["serial:zz:1"]))
        self.assertTrue(m.perm_problems(["x" * 32]))

    def test_addon_bounds(self):
        d = doc_with(rel("0.1.5"))
        d["addons"][0]["id"] = "Mesh-tastic"
        self.assertTrue(errors(d))
        d = doc_with(rel("0.1.5"))
        d["addons"].append(copy.deepcopy(d["addons"][0]))
        self.assertTrue(any("duplicate id" in e for e in errors(d)))
        d = doc_with(rel("0.1.5"))
        a = d["addons"][0]
        d["addons"] = []
        for i in range(33):
            b = copy.deepcopy(a)
            b["id"] = "a%02d" % i
            for r in b["releases"]:
                r["notes"] = m.notes_rel("wican_pro", b["id"], r["version"])
                r["package"]["url"] = m.package_url(REPO, b["id"], r["version"])
            d["addons"].append(b)
        errs = errors(d)
        self.assertTrue(any("a device keeps 32" in e for e in errs), errs[:3])

    def test_too_many_releases_and_size(self):
        d = doc_with(*[rel("0.1.%d" % i) for i in range(9)])
        self.assertTrue(any("prune" in e for e in errors(d)))
        d = doc_with(rel("0.1.5"))
        self.assertTrue(any("bytes" in e for e in errors(d, path_bytes=m.MAX_LIST_BYTES + 1)))

    def test_order_and_duplicates(self):
        d = doc_with(rel("0.1.4"), rel("0.1.5"))
        rels = d["addons"][0]["releases"]
        rels.reverse()
        self.assertTrue(any("descending" in e for e in errors(d)))
        d = doc_with(rel("0.1.4", sha="a" * 64), rel("0.1.5", sha="a" * 64))
        self.assertTrue(any("duplicates" in e for e in errors(d)))
        with self.assertRaises(m.ManifestError):
            m.insert(d, "meshtastic", rel("0.1.5"))
        with self.assertRaises(m.ManifestError):
            m.insert(d, "meshtastic", rel("0.1"))


class Channels(unittest.TestCase):
    def test_pointers(self):
        d = doc_with(rel("0.1.3", "stable"), rel("0.1.4", "beta"), rel("0.1.5", "alfa"))
        ch = d["addons"][0]["channels"]
        self.assertEqual(ch, {"stable": {"latest": "0.1.3"}, "beta": {"latest": "0.1.4"},
                              "alfa": {"latest": "0.1.5"}})

    def test_empty_is_blank_and_yanked_skipped(self):
        d = doc_with(rel("0.1.4"), rel("0.1.5", yanked=True))
        ch = d["addons"][0]["channels"]
        self.assertEqual(ch["stable"]["latest"], "")
        self.assertEqual(ch["alfa"]["latest"], "0.1.4")
        self.assertEqual(errors(d), [])

    def test_hand_edited_pointer_fails(self):
        d = doc_with(rel("0.1.5"))
        d["addons"][0]["channels"]["alfa"]["latest"] = "0.1.4"
        self.assertTrue(any("recomputed" in e for e in errors(d)))
        d["addons"][0]["channels"] = {"alfa": {"latest": "0.1.5"}}
        self.assertTrue(errors(d))


class Prune(unittest.TestCase):
    def test_keeps_newest_eight(self):
        d = doc_with(*[rel("0.1.%d" % i) for i in range(10)])
        a = d["addons"][0]
        dropped = m.prune(a, keep=8)
        self.assertEqual([r["version"] for r in dropped], ["0.1.1", "0.1.0"])
        self.assertEqual(len(a["releases"]), 8)
        self.assertEqual(errors(d), [])

    def test_never_drops_a_pointed_release(self):
        rs = [rel("0.1.0", "stable"), rel("0.1.1", "beta")] + [rel("0.2.%d" % i) for i in range(9)]
        d = doc_with(*rs)
        a = d["addons"][0]
        m.prune(a, keep=8)
        vs = [r["version"] for r in a["releases"]]
        self.assertEqual(len(vs), 8)
        self.assertIn("0.1.0", vs)
        self.assertIn("0.1.1", vs)
        self.assertEqual(vs[:6], ["0.2.8", "0.2.7", "0.2.6", "0.2.5", "0.2.4", "0.2.3"])
        self.assertEqual(a["channels"]["stable"]["latest"], "0.1.0")

    def test_nothing_to_prune(self):
        d = doc_with(rel("0.1.5"))
        self.assertEqual(m.prune(d["addons"][0]), [])


class YankPromote(unittest.TestCase):
    def test_yank_moves_pointer_back(self):
        d = doc_with(rel("0.1.4"), rel("0.1.5"))
        m.yank(d, "meshtastic", "0.1.5", "crashes on start")
        a = d["addons"][0]
        self.assertEqual(a["channels"]["alfa"]["latest"], "0.1.4")
        r = m.find_release(d, "meshtastic", "0.1.5")
        self.assertTrue(r["yanked"])
        self.assertEqual(r["yank_reason"], "crashes on start")
        self.assertEqual(list(r)[-2:], ["yanked", "yank_reason"])
        self.assertEqual(errors(d), [])

    def test_yank_refusals(self):
        d = doc_with(rel("0.1.5"))
        for reason in ("", "x" * 201, "a \u2013 b", "see <here>"):
            with self.assertRaises(m.ManifestError):
                m.yank(d, "meshtastic", "0.1.5", reason)
        with self.assertRaises(m.ManifestError):
            m.yank(d, "meshtastic", "9.9.9", "x")
        m.yank(d, "meshtastic", "0.1.5", "x")
        with self.assertRaises(m.ManifestError):
            m.yank(d, "meshtastic", "0.1.5", "again")
        self.assertEqual([w for w in m.validate(d, "wican_pro", on=ON)[1] if "every release" in w].__len__(), 1)

    def test_promote(self):
        d = doc_with(rel("0.1.4"), rel("0.1.5"))
        m.promote(d, "meshtastic", "0.1.4", "beta", on=ON)
        a = d["addons"][0]
        self.assertEqual(a["channels"]["beta"]["latest"], "0.1.4")
        self.assertEqual(m.find_release(d, "meshtastic", "0.1.4")["promoted"], {"beta": "2026-12-30"})
        self.assertEqual(errors(d), [])
        with self.assertRaises(m.ManifestError):
            m.promote(d, "meshtastic", "0.1.4", "beta")
        m.yank(d, "meshtastic", "0.1.5", "x")
        with self.assertRaises(m.ManifestError):
            m.promote(d, "meshtastic", "0.1.5", "stable")


class PublisherHelpers(unittest.TestCase):
    def test_min_fw(self):
        f = pub.resolve_min_fw
        self.assertEqual(f(None, {"firmware": ">=6.0.0-beta.1928"}, {})[:2],
                         ("6.0.0-beta.1928", "the manifest's firmware"))
        self.assertEqual(f(None, {}, {"min_fw": "6.0.0-beta.1927"})[0], "6.0.0-beta.1927")
        self.assertEqual(f("6.0.0-beta.1930", {"firmware": ">=6.0.0-beta.1928"}, {})[0], "6.0.0-beta.1930")
        self.assertTrue(f("6.0.0-beta.1900", {"firmware": ">=6.0.0-beta.1928"}, {})[2])
        self.assertTrue(f(None, {"firmware": "6.0.0"}, {})[2])
        self.assertTrue(f(None, {}, {})[2])
        self.assertTrue(f("6.0", {}, {})[2])

    def test_harness_verdict(self):
        log = "\n".join([
            "PASS /w/repo/b/packed/addons/meshtastic addons/meshtastic/test/gate.be",
            "PASS /w/repo/b/packed/addons/meshtastic addons/meshtastic/test/rx.be",
            "FAIL /w/repo/b/packed/tests/device/crashtest tests/device/crashtest/test/crash.be",
            "addon_check: 24 folder(s), 0 with errors",
            "addon_check: 24 folder(s), no errors",
            "addon_run: 3 test file(s): 2 passed, 1 failed"])
        ok, problems, info = pub.harness_verdict(log, "meshtastic", "addons/meshtastic",
                                                 ["tests/device/crashtest"])
        self.assertTrue(ok, problems)
        self.assertIn("2 test file(s) passed", info)
        ok, problems, _ = pub.harness_verdict(log, "meshtastic", "addons/meshtastic", [])
        self.assertFalse(ok)
        bad = log + "\nFAIL addons/meshtastic/test/pki.be (addon_run ended with code 134)"
        self.assertFalse(pub.harness_verdict(bad, "meshtastic", "addons/meshtastic",
                                             ["tests/device/crashtest"])[0])
        errs = log.replace("no errors", "errors (above)")
        self.assertFalse(pub.harness_verdict(errs, "meshtastic", "addons/meshtastic",
                                             ["tests/device/crashtest"])[0])
        self.assertFalse(pub.harness_verdict("", "meshtastic", "addons/meshtastic")[0])

    def test_notes(self):
        self.assertEqual(notes_mod.self_test(), 1)


if __name__ == "__main__":
    unittest.main()
