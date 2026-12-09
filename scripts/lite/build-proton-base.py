#!/usr/bin/env python3
"""Package the unmodified Proton Experimental build that the private tool is based on.

Input is an extracted Proton directory and Steam's depot manifest for that build
(depotcache/1493711_<manifest>.manifest). Every file, directory and symlink must
match Valve's manifest (SHA-1 and size), with nothing extra, so local changes such
as the DXMT overlay can never be packaged. The archive is deterministic (sorted
members, fixed owner and mtime, modes from the depot flags), so rebuilding it from
the same depot gives the same SHA-256.

Usage: build-proton-base.py <proton-dir> <depot.manifest> <manifest-id> <out.tar.xz>
Prints the guest/camera/proton-base.json fields to record.
"""
import hashlib
import io
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import struct
import sys
import tarfile

MAGIC = 0x71F617D0
DIRECTORY, EXECUTABLE = 64, 32
TOP = "proton"  # archive root; the guest extracts it into its own directory
MTIME = 1767225600


def varint(data, index):
    result = shift = 0
    while True:
        byte = data[index]
        index += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return result, index


def fields(data):
    index = 0
    while index < len(data):
        key, index = varint(data, index)
        number, kind = key >> 3, key & 7
        if kind == 0:
            value, index = varint(data, index)
        elif kind == 2:
            length, index = varint(data, index)
            value, index = data[index:index + length], index + length
        elif kind == 1:
            value, index = data[index:index + 8], index + 8
        elif kind == 5:
            value, index = data[index:index + 4], index + 4
        else:
            raise ValueError("unsupported protobuf wire type")
        yield number, value


def depot_entries(manifest):
    data = Path(manifest).read_bytes()
    magic, length = struct.unpack_from("<II", data, 0)
    if magic != MAGIC:
        raise ValueError("not a Steam depot manifest payload")
    entries = {}
    for number, value in fields(data[8:8 + length]):
        if number != 1:
            continue
        mapping = {}
        for key, item in fields(value):
            mapping.setdefault(key, item)
        name = mapping[1].decode().replace("\\", "/").rstrip("\0")
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or not name:
            raise ValueError("unsafe depot path: " + name)
        entries[name] = {"size": mapping.get(2, 0), "flags": mapping.get(3, 0),
                         "sha1": mapping.get(5, b""),
                         "link": mapping.get(7, b"").decode().rstrip("\0")}
    if not entries:
        raise ValueError("empty depot manifest")
    return entries


def verify(root, entries):
    root = Path(root)
    for name, entry in entries.items():
        path = root / name
        if entry["link"]:
            if not path.is_symlink() or os.readlink(path) != entry["link"]:
                raise ValueError("symlink differs from depot: " + name)
        elif entry["flags"] & DIRECTORY:
            if path.is_symlink() or not path.is_dir():
                raise ValueError("directory missing: " + name)
        else:
            if path.is_symlink() or not path.is_file():
                raise ValueError("file missing: " + name)
            if (path.stat().st_size != entry["size"]
                    or hashlib.sha1(path.read_bytes()).digest() != entry["sha1"]):
                raise ValueError("file differs from depot: " + name)
    extra = sorted(str(p.relative_to(root)) for p in root.rglob("*")
                   if str(p.relative_to(root)) not in entries)
    if extra:
        raise ValueError("files not in the depot: " + ", ".join(extra[:10]))


def info(name, kind, mode, size=0, link=""):
    item = tarfile.TarInfo(TOP + ("/" + name if name else ""))
    item.type, item.mode, item.size, item.linkname = kind, mode, size, link
    item.uid = item.gid = 0
    item.uname = item.gname = ""
    item.mtime = MTIME
    return item


def package(root, entries, output):
    root = Path(root)
    names = set(entries)
    for name in list(entries):  # parents the depot leaves implicit
        parent = PurePosixPath(name).parent
        while str(parent) != ".":
            names.add(str(parent))
            parent = parent.parent
    with lzma.open(output, "wb", preset=6) as stream, \
            tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(info("", tarfile.DIRTYPE, 0o755))
        for name in sorted(names):
            entry = entries.get(name, {"flags": DIRECTORY, "link": ""})
            if entry["link"]:
                archive.addfile(info(name, tarfile.SYMTYPE, 0o777, link=entry["link"]))
            elif entry["flags"] & DIRECTORY:
                archive.addfile(info(name, tarfile.DIRTYPE, 0o755))
            else:
                mode = 0o755 if entry["flags"] & EXECUTABLE else 0o644
                data = (root / name).read_bytes()
                archive.addfile(info(name, tarfile.REGTYPE, mode, len(data)), io.BytesIO(data))


def main():
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    root, manifest, manifest_id, output = sys.argv[1:]
    entries = depot_entries(manifest)
    verify(root, entries)
    package(root, entries, output)
    data = Path(output).read_bytes()
    version = (Path(root) / "version").read_text().split()[-1]
    print(json.dumps({"version": version, "depot": 1493711, "depot_manifest": manifest_id,
                      "version_sha256": hashlib.sha256((Path(root) / "version").read_bytes()).hexdigest(),
                      "archive_sha256": hashlib.sha256(data).hexdigest(), "archive_size": len(data),
                      "files": sum(1 for e in entries.values() if not e["link"] and not e["flags"] & DIRECTORY)},
                     indent=2))


if __name__ == "__main__":
    main()
