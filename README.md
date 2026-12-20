# piano OTA feeds

Static [LineageOS 24 Updater][updater] feeds for the Xiaomi Pad 8 Pro (piano),
published with GitHub Pages.  Feeds are laid out as
`<variant>/<rom>/builds`:

```
https://xiaomi-pad-8-pro-development.github.io/ota/vanilla/lineage/builds
https://xiaomi-pad-8-pro-development.github.io/ota/gapps/lineage/builds
https://xiaomi-pad-8-pro-development.github.io/ota/vanilla/crdroid/builds
...
```

`variant` is `gapps` or `vanilla`; `rom` is the folder name the device tree
puts into `lineage.updater.uri` (`lineage`, `pixelos`, `evox`, `crdroid`,
`mistos`, `infinityx`, ...).  Adding a ROM does not need any changes here:
build with `PIANO_OTA_ROM=<name>` and the workflow creates
`<variant>/<name>/builds`.

The zips themselves are hosted on SourceForge in the `piano-ota` project:

```
https://sourceforge.net/projects/piano-ota/files/<variant>/<rom>/<zip>
https://downloads.sourceforge.net/project/piano-ota/<variant>/<rom>/<zip>   # URL in the feed
```

[updater]: https://github.com/LineageOS/android_packages_apps_Updater

## Layout

| Path | Purpose |
| --- | --- |
| `<variant>/<rom>/builds` | The feed: a JSON array of `NetworkUpdate` objects |
| `tools/ota.py` | Builds and validates feeds |
| `.github/workflows/ota.yml` | Rebuilds feeds on dispatch/schedule and deploys Pages |
| `.github/workflows/pages.yml` | Deploys Pages on pushes to `main` |

## How it gets updated

1. The device tree build workflow uploads the zip to SourceForge as
   `/<project>/<variant>/<rom>/<zip name>` and sends a `piano-release`
   repository dispatch carrying the feed coordinates, the zip URL and its
   metadata.
2. `ota.yml` appends the entry to `<variant>/<rom>/builds`, validates every
   feed, commits and deploys Pages.
3. A scheduled run every six hours scans the SourceForge RSS listing of every
   `<variant>/<rom>` folder and adds zips uploaded by hand (it downloads each
   new zip once to compute `sha256` and the payload ranges).

`workflow_dispatch` accepts a zip URL plus `variant` and `rom` for a one-off
manual update.

## Manual use

```bash
# Add a zip, computing sha256/size/ranges locally
python3 tools/ota.py add --variant vanilla --rom lineage \
    --url https://downloads.sourceforge.net/project/piano-ota/vanilla/lineage/lineage-24.0-...-piano.zip

# Add a zip from a local copy (no download)
python3 tools/ota.py add --variant gapps --rom crdroid \
    --zip out/.../lineage-24.0-...-piano.zip \
    --url https://downloads.sourceforge.net/project/piano-ota/gapps/crdroid/...

# Add a zip from metadata (no download)
python3 tools/ota.py add --variant vanilla --rom mistos \
    --url https://downloads.sourceforge.net/project/piano-ota/vanilla/mistos/... \
    --filename lineage-...-piano.zip --sha256 <64 hex> --size <bytes> \
    --datetime <epoch> --sdk 37 --patch 2026-12-05 \
    --type UNOFFICIAL --version 24.0

# Scan the SourceForge folders for every variant/rom
python3 tools/ota.py sync --sf-project piano-ota

# Validate one feed or all of them
python3 tools/ota.py check --variant vanilla --rom lineage
python3 tools/ota.py check --all
```

`tools/ota.py entry --zip <zip> --url <url> ...` prints a single feed entry;
the ROM build workflow uses it to build the dispatch payload.

## Setup

1. Create the SourceForge project (UNIX name `piano-ota` or set the
   `SF_PROJECT` variable) and add your SSH key to the SourceForge account.
2. Create this repository as `ota` and enable Pages with **Source: GitHub
   Actions**.
3. In the device tree repository set the `SF_USER` variable, the `SF_SSH_KEY`
   and `OTA_TOKEN` secrets (and `SF_PROJECT` / `OTA_REPO` if the names differ).
4. Run the device tree **Build** workflow once, or trigger this workflow
   manually with a zip URL.

## Notes

- The Updater requires HTTPS and does not follow redirects for the feed URL.
  GitHub Pages serves the feeds directly, so this is fine.
- `datetime` must be newer than the installed build's `ro.build.date.utc`;
  `type` must match `ro.lineage.releasetype` (case-insensitive); `os_sdk_level`
  must be at least the running SDK (37 for Android 17).
- `ota_property_files` enables the updater's streaming install mode. It is
  optional; without it the whole zip is downloaded first.
- SourceForge's `downloads.sourceforge.net` redirects to a mirror that supports
  `Range` requests, and the Updater's downloader follows the redirect.
