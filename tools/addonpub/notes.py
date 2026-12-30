"""Add-on release notes: the source file in the add-on repository
(`release-notes/<id>/<version>.md`, front matter `summary:`), the published
`<device_type>/addons/notes/<id>/<version>.md` (first line `# <title>
<version>`, then fwpub's Markdown subset: a device's page renders it), and
the body of the GitHub release that carries the package. Stdlib only.
"""

from __future__ import annotations

import os

from fwpub import notes as fw_notes

from . import manifest as manifest_mod

normalize = fw_notes.normalize
split_front_matter = fw_notes.split_front_matter


def source_path(repo_root, notes_dir, addon_id, version):
    """release.json's notes_dir ("release-notes/{id}/{version}.md") made a path."""
    rel = notes_dir.format(id=addon_id, version=version)
    return os.path.join(repo_root, *rel.split("/"))


def read_source(path):
    """(meta, body) of a release-notes file, or (None, None) when it does not exist."""
    if not os.path.isfile(path):
        return None, None
    with open(path, "rb") as f:
        return split_front_matter(f.read().decode("utf-8"))


def heading(title, version):
    return "# %s %s" % (title, version)


def render(title, version, body, summary):
    """The published notes: the heading, then `body` (its own heading, if it
    has one, replaced), or the summary alone when there is no body."""
    text = normalize(body or "") if (body or "").strip() else ""
    lines = text.split("\n") if text else []
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    rest = "\n".join(lines).strip("\n")
    if not rest:
        rest = summary or ""
    return normalize(heading(title, version) + "\n\n" + rest)


def from_release_body(title, version, body):
    """Notes for a release published before the list existed: its GitHub
    release body under the heading (adopt)."""
    return render(title, version, (body or "").replace("\r\n", "\n"), "")


def release_body(notes_text, sha256, footer=""):
    """The GitHub release's body: the notes without their heading, the
    package's sha256 and the footer."""
    lines = normalize(notes_text).split("\n")
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    body = "\n".join(lines).strip("\n")
    body += "\n\nPackage sha256: `%s`." % sha256
    if footer:
        body += "\n\n" + footer.strip()
    return body + "\n"


def check(text, title, version):
    """The problems of a published notes file (strings; `warning:` ones do not stop)."""
    return manifest_mod.notes_problems(text, title, version)


def check_summary(summary):
    return manifest_mod.summary_problems(summary)


def self_test():
    t = render("Meshtastic", "0.1.5", "", "A command in both lists asks for a code.")
    assert t == "# Meshtastic 0.1.5\n\nA command in both lists asks for a code.\n", t
    t = render("Meshtastic", "0.1.5", "# Old title\n\n- one\n", "x")
    assert t == "# Meshtastic 0.1.5\n\n- one\n", t
    assert not [p for p in check(t, "Meshtastic", "0.1.5") if not p.startswith("warning:")]
    assert check(t, "Other", "0.1.5")
    b = release_body(t, "ab" * 32, "Footer.")
    assert b.startswith("- one\n\nPackage sha256: `abab") and b.endswith("Footer.\n"), b
    assert check_summary("x <b>") and not check_summary("Plain sentence.")
    return 1
