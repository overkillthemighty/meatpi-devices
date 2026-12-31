# Add-on releases

A device that can update its add-ons reads one release list per device
type from this repository, under `<device_type>/addons/`:

```
<device_type>/addons/
  manifest.json                the add-on list (schema 1, kind "addons")
  notes/<id>/<version>.md      the release notes a device's page shows
```

A device composes the list URL from the firmware updater's `base_url`, its
`device_type` and the fixed path, so a WiCAN PRO reads
`<base_url>wican_pro/addons/manifest.json`. The list is https only. When
the file does not exist the device reports `no_list`, not an error. The
notes URL is `base_url` plus the release's `notes` path. Package URLs are
absolute and used as given.

The packages (`.wca`) are not committed here. They are assets of GitHub
releases on the add-on repository (`source_repo`, today
overkillthemighty/wican-addons): tag `<id>-<version>`, asset
`<id>-<version>.wca`, a pre-release unless the channel is stable.

## What is in the list

Top level:

| Field | Rule |
|---|---|
| `schema` | exactly `1` |
| `kind` | exactly `"addons"` |
| `device_type` | equals the folder name |
| `source_repo` | `owner/repo` of the add-on source and its releases |
| `updated` | `YYYY-MM-DDTHH:MM:SSZ`, written by the tools |
| `addons` | at most 32 add-ons, sorted by id; the file is at most 48 KB |

An add-on:

| Field | Rule |
|---|---|
| `id` | 1 to 15 of `a-z`, `0-9`, `_` (addon_manager's rule); unique |
| `name` | the manifest's `name`, 1 to 31 characters |
| `summary` | one plain sentence, at most 140 characters |
| `homepage` | https, or empty |
| `channels` | `stable`, `beta`, `alfa`, each `{"latest": "<version>" or ""}`; derived, never hand-edited |
| `releases` | 1 to 8, sorted newest first, `version` and `package.sha256` unique |

A release:

| Field | Required | Rule |
|---|---|---|
| `version` | yes | `MAJOR.MINOR.PATCH[-alfa.N or -beta.N]`, the add-on manifest's `version` |
| `channel` | yes | `alfa`, `beta` or `stable`: the most stable channel the release has reached |
| `promoted` | no | `{"beta": "YYYY-MM-DD", "stable": "YYYY-MM-DD"}` as applicable |
| `date` | yes | first publication, `YYYY-MM-DD`, not in the future |
| `summary` | yes | one plain sentence, at most 140 characters, no long dash, no `<` or `>` |
| `notes` | yes | `<device_type>/addons/notes/<id>/<version>.md` |
| `min_fw` | yes | the lowest firmware, same grammar as `version`: the manifest's `firmware` without `>=` |
| `permissions` | yes | the manifest's permissions: at most 12 names of at most 31 characters, each known to the firmware |
| `resources` | yes | the manifest's resources (`psram_kb`, `internal_kb`, `sd_kb`, `cpu`) |
| `package` | yes | `url` (https, ending in `/<id>-<version>.wca`), `size` (1 to 204800, the firmware's cap), `sha256` (64 lowercase hex) |
| `yanked` | yes | a yanked release is never offered |
| `yank_reason` | when yanked | 1 to 200 characters |

Permission names (addon_manager `addon_perm.c`): `serial`,
`serial:VID:PID` (1 to 4 hex digits each, at most 4 such names),
`values.read`, `events.read`, `store`, `secrets`, `logger`, `sd`,
`ble.state`, `ble.scan`, `ble.connect`, `publish`. A device drops a release
that names a permission it does not know (it shows as `needs_firmware`),
so the validator refuses one.

Unknown fields fail validation (a device would ignore them silently).
`package.sig` is reserved for signed packages and refused today.

## Versions and channels

The version grammar and order are the firmware's (see
[FIRMWARE.md](FIRMWARE.md)): `0.1.4 < 0.1.5-alfa.1 < 0.1.5-beta.1 < 0.1.5`.
A device on `stable` sees stable releases, on `beta` stable and beta, on
`alfa` all three. It offers the newest visible release that is not yanked
and whose `min_fw` is at most its running firmware. It never offers a
downgrade. `channels` is for people; the device decides from `releases`.

There is no stable add-on channel until packages are signed (the
publisher refuses `stable` unless the add-on repository's `release.json`
sets `allow_stable`).

## The notes file

The first line is `# <title> <version>`. After that the same Markdown
subset as firmware notes: `#` and `##` headings, lists with `-`, links,
`**bold**`, `` `code` ``. No HTML, images, tables or long dashes; at most
64 KiB.

## Publishing

The add-on repository runs the publisher
(`tools/addonpub` here, through the add-on repository's `tools/release.py`
and `tools/release.json`):

```
python tools/release.py check meshtastic
python tools/release.py publish meshtastic --channel alfa [--dry-run] [--no-push] [--resume]
python tools/release.py adopt meshtastic 0.1.4          # list a package released before the list existed
python tools/release.py promote meshtastic 0.1.5 --to beta
python tools/release.py yank meshtastic 0.1.5 --reason "crashes when the radio is unplugged"
python tools/release.py notes meshtastic 0.1.5
```

`publish` refuses an add-on folder with uncommitted changes and a version
the list already carries, packs the add-on twice and requires the same
bytes, checks the size and permissions, runs the add-on's tests (the PC
harness; `--skip-tests` skips them), creates the release and uploads the
package, compares GitHub's digest with the local sha256, writes the entry
and the notes for every device type in `release.json`, keeps at most 8
releases per add-on (never the one a channel points at), validates, and
commits `addons: publish <id> <version> (<channel>)` here. The summary and
the notes come from `release-notes/<id>/<version>.md` in the add-on
repository (front matter `summary:`), or `--summary`.

The token (Contents read and write on the add-on repository) comes from
`MEATPI_RELEASE_TOKEN` or `--token-file`. Nothing runs in CI.

To check every list: `python tools/addonpub` (exit 0 = valid). The tests:
`python -m unittest` in `tools/addonpub`.
