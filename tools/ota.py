#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""LineageOS 24 Updater feeds for the Xiaomi Pad 8 Pro (piano).

packages/apps/Updater (lineage-24.0) reads the URL from the
``lineage.updater.uri`` property and expects a JSON array of builds:

    [
      {
        "datetime": 1766000000,
        "type": "UNOFFICIAL",
        "version": "24.0",
        "files": [
          {
            "filename": "lineage-24.0-20261220-UNOFFICIAL-piano.zip",
            "sha256": "...",
            "size": 2147483648,
            "url": "https://downloads.sourceforge.net/project/piano-ota/vanilla/lineage/lineage-24.0-20261220-UNOFFICIAL-piano.zip",
            "os_sdk_level": 37,
            "os_patch_level": "2026-12-05",
            "ota_property_files": "payload_metadata.bin:0:1,payload.bin:2:3,payload_properties.txt:4:5"
          }
        ]
      }
    ]

Feeds live in ``<variant>/<rom>/builds`` (for example
``vanilla/lineage/builds`` or ``gapps/crdroid/builds``); the variant is
``gapps`` or ``vanilla`` and the ROM is whatever folder name is used in the
device tree's ``lineage.updater.uri``.  Adding a ROM is just a matter of
building with ``PIANO_OTA_ROM=<name>``.

The zips themselves live on SourceForge in
``/<project>/<variant>/<rom>/<filename>`` and are served from
``https://downloads.sourceforge.net/project/...``.

Commands
--------
entry   Print one feed entry for a local zip (used by the ROM build workflow).
add     Add one zip to a feed.
sync    Scan the SourceForge project folders and add every missing zip.
check   Validate one feed or all of them.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from email.utils import parsedate_to_datetime

FEED_NAME = "builds"
VARIANTS = ("gapps", "vanilla")
DEFAULT_VARIANT = "vanilla"
DEFAULT_ROM = "lineage"
DEFAULT_SF_PROJECT = "piano-ota"
SF_DOWNLOAD = "https://downloads.sourceforge.net/project"
DEFAULT_ASSET_PATTERN = r"^(?!.*(?:-img|target_files|_images)\.zip$).*\.zip$"
DEFAULT_SDK = 37
DEFAULT_VERSION = "24.0"
DEFAULT_TYPE = "UNOFFICIAL"

METADATA_TEXT = "META-INF/com/android/metadata"
PROPERTY_FILES = ("payload_metadata.bin", "payload.bin", "payload_properties.txt")
MEDIA_NS = "{http://video.search.yahoo.com/mrss/}"
USER_AGENT = "piano-ota/1.0 (+https://github.com/xiaomi-pad-8-pro-development)"


# --------------------------------------------------------------------------
# zip helpers
# --------------------------------------------------------------------------
def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _data_offset(fp, info):
    """Offset of the file payload inside the zip (past the local header)."""
    fp.seek(info.header_offset)
    header = fp.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise ValueError(f"bad local header for {info.filename}")
    name_len, extra_len = struct.unpack("<HH", header[26:30])
    return info.header_offset + 30 + name_len + extra_len


def property_ranges(path):
    """Byte ranges of the payload files, for the updater's streaming mode.

    The updater passes these to update_engine so it can fetch just
    payload.bin instead of downloading the whole zip again.
    """
    ranges = []
    with zipfile.ZipFile(path) as zf, open(path, "rb") as fp:
        for name in PROPERTY_FILES:
            try:
                info = zf.getinfo(name)
            except KeyError:
                continue
            if info.compress_type != zipfile.ZIP_STORED:
                # Ranges only make sense for uncompressed entries.
                continue
            ranges.append(f"{name}:{_data_offset(fp, info)}:{info.file_size}")
    return ",".join(ranges)


def text_metadata(path):
    try:
        with zipfile.ZipFile(path) as zf:
            raw = zf.read(METADATA_TEXT)
    except (KeyError, zipfile.BadZipFile, OSError):
        return {}
    metadata = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            metadata[key.strip()] = value.strip()
    return metadata


def entry_from_zip(path, url, build_type, version, sdk=None, patch=None,
                   timestamp=None):
    filename = os.path.basename(path)
    metadata = text_metadata(path)

    timestamp = timestamp or metadata.get("post-timestamp")
    if timestamp is None:
        raise SystemExit(f"{filename}: no post-timestamp in {METADATA_TEXT}, "
                         "pass --datetime")
    sdk = sdk or metadata.get("post-sdk-level") or DEFAULT_SDK
    patch = patch or metadata.get("post-security-patch-level")

    file_entry = {
        "filename": filename,
        "sha256": sha256_file(path),
        "size": os.path.getsize(path),
        "url": url,
        "os_sdk_level": int(sdk),
    }
    if patch:
        file_entry["os_patch_level"] = patch
    ranges = property_ranges(path)
    if ranges:
        file_entry["ota_property_files"] = ranges

    return {
        "datetime": int(timestamp),
        "type": build_type,
        "version": version,
        "files": [file_entry],
    }


# --------------------------------------------------------------------------
# feed helpers
# --------------------------------------------------------------------------
def feed_path(variant, rom):
    """Feed location inside the repository: <variant>/<rom>/builds."""
    if variant not in VARIANTS:
        raise SystemExit(f"unknown variant {variant!r}, expected one of {VARIANTS}")
    if not re.fullmatch(r"[a-z0-9_]+", rom):
        raise SystemExit(f"bad rom name {rom!r}")
    return f"{variant}/{rom}/{FEED_NAME}"


def resolve_feed(args):
    return args.json or feed_path(args.variant, args.rom)


def all_feeds():
    paths = []
    for variant in VARIANTS:
        if os.path.isdir(variant):
            for rom in sorted(os.listdir(variant)):
                path = os.path.join(variant, rom, FEED_NAME)
                if os.path.isfile(path):
                    paths.append(path)
    return paths


def load_feed(path):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            feed = json.load(fp)
    except FileNotFoundError:
        return []
    if not isinstance(feed, list):
        raise SystemExit(f"{path}: expected a JSON array")
    return feed


def save_feed(path, feed, keep):
    feed = sorted(feed, key=lambda item: item.get("datetime", 0), reverse=True)
    if keep and keep > 0:
        feed = feed[:keep]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
    with os.fdopen(fd, "w", encoding="utf-8") as fp:
        json.dump(feed, fp, indent=2, ensure_ascii=False)
        fp.write("\n")
    os.replace(tmp, path)
    return feed


def merge_entry(feed, entry):
    filename = entry["files"][0]["filename"]
    url = entry["files"][0]["url"]
    replaced = False
    for index, item in enumerate(feed):
        first = (item.get("files") or [{}])[0]
        if first.get("filename") == filename or first.get("url") == url:
            feed[index] = entry
            replaced = True
            break
    if not replaced:
        feed.append(entry)
    return replaced


def validate(feed):
    errors = []
    for index, item in enumerate(feed):
        where = f"[{index}]"
        for key in ("datetime", "type", "version", "files"):
            if key not in item:
                errors.append(f"{where}: missing {key}")
        files = item.get("files") or []
        if not files:
            errors.append(f"{where}: empty files")
            continue
        first = files[0]
        for key in ("filename", "sha256", "size", "url"):
            if key not in first:
                errors.append(f"{where}.files[0]: missing {key}")
        url = first.get("url", "")
        if not url.startswith("https://"):
            errors.append(f"{where}.files[0]: url is not https")
        sha = first.get("sha256", "")
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            errors.append(f"{where}.files[0]: sha256 is not 64 hex chars")
        if first.get("os_sdk_level") is not None and first["os_sdk_level"] < DEFAULT_SDK:
            errors.append(f"{where}.files[0]: os_sdk_level below {DEFAULT_SDK}")
        ranges = first.get("ota_property_files")
        if ranges:
            for token in ranges.split(","):
                parts = token.split(":")
                if len(parts) != 3 or not all(p.isdigit() for p in parts[1:]):
                    errors.append(f"{where}.files[0]: bad range {token!r}")
    return errors


# --------------------------------------------------------------------------
# network helpers
# --------------------------------------------------------------------------
def download(url, dest):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=300) as response, \
            open(dest, "wb") as fp:
        shutil.copyfileobj(response, fp)


def parse_sf_date(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return int(parsedate_to_datetime(value.replace(" UT", " UTC")).timestamp())
    except (TypeError, ValueError):
        return None


def sourceforge_url(project, variant, rom, filename):
    return (f"{SF_DOWNLOAD}/{project}/{variant}/{rom}/"
            f"{urllib.parse.quote(filename)}")


def sourceforge_files(project, variant, rom, timeout=60):
    """List the zips in /<variant>/<rom> on SourceForge via the project RSS."""
    url = (f"https://sourceforge.net/projects/{project}/rss"
           f"?path=/{variant}/{rom}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        root = ET.parse(response).getroot()

    prefix = f"/{variant}/{rom}/"
    files = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title.startswith(prefix):
            continue
        name = title[len(prefix):]
        if not name or "/" in name:
            continue
        content = item.find(MEDIA_NS + "content")
        size = int(content.get("filesize") or 0) if content is not None else 0
        files.append({
            "filename": name,
            "size": size,
            "datetime": parse_sf_date(item.findtext("pubDate")),
        })
    return files


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_entry(args):
    entry = entry_from_zip(
        args.zip, args.url, args.type, args.version,
        sdk=args.sdk, patch=args.patch, timestamp=args.datetime)
    json.dump(entry, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")


def cmd_add(args):
    path = resolve_feed(args)
    feed = load_feed(path)
    known = {
        (item.get("files") or [{}])[0].get("url") for item in feed
    }

    tmp = None
    try:
        if args.zip:
            zip_path = args.zip
        elif args.sha256 and args.size and args.datetime:
            zip_path = None
        elif args.url in known and not args.force:
            print(f"already in the feed: {args.url}")
            return
        else:
            fd, tmp = tempfile.mkstemp(suffix=".zip")
            os.close(fd)
            print(f"downloading {args.url}")
            download(args.url, tmp)
            zip_path = tmp

        if zip_path:
            entry = entry_from_zip(
                zip_path, args.url, args.type, args.version,
                sdk=args.sdk, patch=args.patch, timestamp=args.datetime)
        else:
            entry = {
                "datetime": int(args.datetime),
                "type": args.type,
                "version": args.version,
                "files": [{
                    "filename": args.filename or args.url.rsplit("/", 1)[-1],
                    "sha256": args.sha256,
                    "size": int(args.size),
                    "url": args.url,
                    "os_sdk_level": int(args.sdk or DEFAULT_SDK),
                }],
            }
            if args.patch:
                entry["files"][0]["os_patch_level"] = args.patch
            if args.ranges:
                entry["files"][0]["ota_property_files"] = args.ranges
    finally:
        if tmp:
            os.unlink(tmp)

    replaced = merge_entry(feed, entry)
    save_feed(path, feed, args.keep)
    print(("updated " if replaced else "added ")
          + entry["files"][0]["filename"] + f" -> {path}")


def cmd_sync(args):
    """Add zips uploaded to SourceForge by hand.

    Every feed in the repository (or the one selected with --variant/--rom) is
    compared against its SourceForge folder; missing zips are downloaded once
    to compute sha256 and the payload ranges.
    """
    project = args.sf_project
    pattern = re.compile(args.pattern)

    if args.variant and args.rom:
        targets = [(args.variant, args.rom)]
    else:
        targets = []
        for path in all_feeds():
            parts = path.split(os.sep)
            if len(parts) == 3 and parts[0] in VARIANTS:
                targets.append((parts[0], parts[1]))
        if not targets:
            targets = [(DEFAULT_VARIANT, DEFAULT_ROM)]

    feeds = {}
    added = 0
    for variant, rom in targets:
        path = feed_path(variant, rom)
        feed = load_feed(path)
        known_urls = {
            (item.get("files") or [{}])[0].get("url") for item in feed
        }
        known_names = {
            (item.get("files") or [{}])[0].get("filename") for item in feed
        }

        try:
            files = sourceforge_files(project, variant, rom)
        except (urllib.error.URLError, ET.ParseError, OSError) as exc:
            print(f"warning: {variant}/{rom}: {exc}", file=sys.stderr)
            feeds[path] = feed
            continue

        for item in sorted(files, key=lambda f: f["datetime"] or 0):
            name = item["filename"]
            url = sourceforge_url(project, variant, rom, name)
            if not pattern.match(name) or name in known_names or url in known_urls:
                continue

            with tempfile.TemporaryDirectory() as tmp:
                local = os.path.join(tmp, name)
                print(f"downloading {url}")
                download(url, local)
                try:
                    entry = entry_from_zip(local, url, args.type, args.version)
                except SystemExit:
                    entry = entry_from_zip(
                        local, url, args.type, args.version,
                        timestamp=item["datetime"])
                if item["size"] and entry["files"][0]["size"] != item["size"]:
                    print(f"warning: size mismatch for {name}: "
                          f"{entry['files'][0]['size']} != {item['size']}",
                          file=sys.stderr)

            merge_entry(feed, entry)
            known_urls.add(url)
            known_names.add(name)
            added += 1
            print(f"added {name} -> {path}")

        feeds[path] = feed

    for path, feed in feeds.items():
        save_feed(path, feed, args.keep)
    print(f"{added} new build(s)")

    failed = False
    for path in sorted(set(feeds) | set(all_feeds())):
        errors = validate(load_feed(path))
        for error in errors:
            print(f"error: {path}: {error}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


def cmd_check(args):
    paths = all_feeds() if args.all else [resolve_feed(args)]
    failed = False
    for path in paths:
        feed = load_feed(path)
        errors = validate(feed)
        for error in errors:
            print(f"error: {path}: {error}", file=sys.stderr)
            failed = True
        print(f"{path}: {len(feed)} build(s), {len(errors)} error(s)")
    return 1 if failed else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("--json", default=None,
                        help="feed file (default: <variant>/<rom>/builds)")
        sp.add_argument("--variant", choices=VARIANTS, default=DEFAULT_VARIANT,
                        help="gapps or vanilla")
        sp.add_argument("--rom", default=DEFAULT_ROM,
                        help="rom folder name, for example lineage or crdroid")
        sp.add_argument("--type", default=DEFAULT_TYPE,
                        help="ro.lineage.releasetype of the build")
        sp.add_argument("--version", default=DEFAULT_VERSION,
                        help="ro.lineage.build.version of the build")
        sp.add_argument("--keep", type=int, default=20,
                        help="number of newest builds to keep (0 = all)")

    entry = sub.add_parser("entry", help="print one entry for a local zip")
    entry.add_argument("--zip", required=True)
    entry.add_argument("--url", required=True)
    entry.add_argument("--type", default=DEFAULT_TYPE)
    entry.add_argument("--version", default=DEFAULT_VERSION)
    entry.add_argument("--sdk", type=int)
    entry.add_argument("--patch")
    entry.add_argument("--datetime", type=int)
    entry.set_defaults(func=cmd_entry)

    add = sub.add_parser("add", help="add one zip")
    common(add)
    add.add_argument("--url", required=True)
    add.add_argument("--zip", help="use this local copy instead of downloading")
    add.add_argument("--filename")
    add.add_argument("--sha256")
    add.add_argument("--size", type=int)
    add.add_argument("--sdk", type=int)
    add.add_argument("--patch")
    add.add_argument("--ranges", help="ota_property_files value")
    add.add_argument("--datetime", type=int,
                     help="build timestamp, read from the zip when omitted")
    add.add_argument("--force", action="store_true",
                     help="re-add a zip that is already in the feed")
    add.set_defaults(func=cmd_add)

    sync = sub.add_parser("sync", help="scan the SourceForge project folders")
    common(sync)
    sync.set_defaults(variant=None, rom=None)
    sync.add_argument("--sf-project",
                      default=os.environ.get("SF_PROJECT", DEFAULT_SF_PROJECT))
    sync.add_argument("--pattern", default=DEFAULT_ASSET_PATTERN)
    sync.set_defaults(func=cmd_sync)

    check = sub.add_parser("check", help="validate the feed")
    check.add_argument("--json", default=None,
                       help="feed file (default: <variant>/<rom>/builds)")
    check.add_argument("--variant", choices=VARIANTS, default=DEFAULT_VARIANT)
    check.add_argument("--rom", default=DEFAULT_ROM)
    check.add_argument("--all", action="store_true",
                       help="validate every <variant>/<rom>/builds")
    check.set_defaults(func=cmd_check)

    return parser


def main():
    args = build_parser().parse_args()
    result = args.func(args)
    return result or 0


if __name__ == "__main__":
    sys.exit(main())
