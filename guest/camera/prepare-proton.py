#!/usr/bin/python3
"""Prepare an independent camera Proton snapshot before Steam starts.

Installed Proton is read-only input. A published tool is never updated in place:
its receipt validates the private snapshot even after Steam updates the source.
All entry points accept paths/callbacks so tests need neither Steam nor Btrfs.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
NAME = "steamac_camera"
DIRECTORY = "steamac-camera"
RECEIPT = ".steamac-camera.json"
BACKUP = ".steamac-camera-backup"
CLEANUP = ".steamac-camera-cleanup.json"
BASE_PIN = "proton-base.json"
BASE_RECEIPT = "base.json"
BASE_LOCK = ".lock"
BASE_STATUS = "status.json"
MAPPING = ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping", "438100")
PE = "files/lib/wine/x86_64-windows/qcap.dll"
UNIX = "files/lib/wine/x86_64-unix/qcap.so"
PINS = {"version": "stock_version_sha256", PE: "stock_pe_sha256", UNIX: "stock_unix_sha256"}
CORE = ("version", PE, UNIX, "proton", "toolmanifest.vdf", "compatibilitytool.vdf")
VIDEO = tuple("files/lib/x86_64-linux-gnu/" + name for name in (
    "libavcodec.so.58", "libavformat.so.58", "libavfilter.so.7", "libavutil.so.56"))
MEDIA = tuple("files/lib/wine/x86_64-windows/" + name for name in (
    "mfmediaengine.dll", "winegstreamer.dll"))
VIDEO_ANCHOR = (
    b'            # add Steam ffmpeg libraries to path\n'
    b'            prepend_to_env_str(g_session.env, ld_path_var, steam_linux_path + "/ubuntu12_64/video/:" + steam_linux_path + "/ubuntu12_32/video/:" + steam_linux_path + "/steamrtarm64/video/", ":")\n')
VIDEO_PRIORITY = (
    b'            # steamac private codec priority (policy 1)\n'
    b'            prepend_to_env_str(g_session.env, ld_path_var, g_proton.lib_dir + "x86_64-linux-gnu", ":")\n')
RUNTIME_LIMIT = 4 * 1024**3
DESCRIPTOR = '''"compatibilitytools"
{
    "compat_tools"
    {
        "steamac_camera"
        {
            "install_path" "."
            "display_name" "Proton Experimental (steamac Camera)"
            "from_oslist" "windows"
            "to_oslist" "linux"
        }
    }
}
'''


def log(message):
    print("camera-proton: " + message, file=sys.stderr)


def digest(path):
    with path.open("rb") as stream:
        # Also works on the guest's Python versions without hashlib.file_digest.
        result = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
        return result.hexdigest()


def helpers():
    return runpy.run_path("/usr/lib/steamac/steam-title-defaults")


def processes_busy():
    try:
        result = subprocess.run(
            ["pgrep", "-i", "-x", "steam|steamwebhelper|FEX.*|wine.*|proton.*"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return result.returncode != 1  # Failure to inspect is not permission to write.
    except OSError:
        return True


def clone_budget(source, destination, extra=0):
    if source.stat().st_dev != destination.stat().st_dev:
        raise ValueError("stock Proton and private staging are on different filesystems")
    total = sum(path.stat().st_size for path in source.rglob("*")
                if not path.is_symlink() and path.is_file())
    if total + extra > RUNTIME_LIMIT or shutil.disk_usage(destination).free < total + extra + 512 * 1024**2:
        raise ValueError("not enough space for the camera runtime")


def clone_reflink(source, destination):
    """Prefer shared extents; ext4 gets a bounded, independent ordinary copy."""
    clone_budget(source, destination)
    try:
        subprocess.run(["cp", "-a", "--reflink=auto", str(source) + "/.", str(destination)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError as error:
        raise ValueError("independent camera runtime copy failed") from error


def contained(root, relative):
    path = root / relative
    path.resolve(strict=True).relative_to(root.resolve(strict=True))
    return path


def check_links(root, source=None):
    """Reject escaping symlinks, special files, and accidental source hardlinks.

    cp -a retains symlinks; an absolute link into stock must not turn the private
    tool back into an alias of Steam's installation. Internal relative links work.
    """
    def walk_error(error):
        raise error
    source_inodes = {(path.stat().st_dev, path.stat().st_ino)
                     for path in source.rglob("*") if path.is_file()} if source is not None else set()
    for directory, dirs, files in os.walk(root, onerror=walk_error):
        for name in dirs + files:
            path = Path(directory) / name
            relative = path.relative_to(root)
            resolved = contained(root, relative)
            if not (resolved.is_dir() or resolved.is_file()):
                raise ValueError("unsupported Proton file: " + str(relative))
            if source is not None and not path.is_symlink() and path.is_file():
                if (path.stat().st_dev, path.stat().st_ino) in source_inodes:
                    raise ValueError("clone shares a source inode: " + str(relative))


def validate_pins(pins):
    if not isinstance(pins, dict):
        raise ValueError("bundled pins are not an object")
    for key in (*PINS.values(), "patched_pe_sha256"):
        if not isinstance(pins.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", pins[key]):
            raise ValueError("invalid bundled pin: " + key)
    if pins["stock_pe_sha256"] == pins["patched_pe_sha256"]:
        raise ValueError("camera payload is unchanged stock")


def read_pins(bundle):
    pins = json.loads((bundle / "proton-camera.json").read_text())
    validate_pins(pins)
    if digest(contained(bundle, "proton/qcap.dll")) != pins["patched_pe_sha256"]:
        raise ValueError("bundled qcap.dll checksum mismatch")
    return {key: pins[key] for key in (*PINS.values(), "patched_pe_sha256")}


def validate_video(manifest):
    """The receipt embeds this same manifest; no dependency on today's bundle."""
    if (not isinstance(manifest, dict) or set(manifest) != {"schema", "files"}
            or type(manifest["schema"]) is not int or manifest["schema"] != 1):
        raise ValueError("invalid video manifest schema")
    files = manifest["files"]
    if not isinstance(files, dict) or set(files) != set(VIDEO):
        raise ValueError("video manifest must contain exactly the four supported codecs")
    for checksum in files.values():
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
            raise ValueError("invalid video checksum")


def read_video(bundle):
    path = bundle / "proton-video.json"
    if not path.exists() and not path.is_symlink():
        return None
    manifest = json.loads(contained(bundle, "proton-video.json").read_text())
    validate_video(manifest)
    payloads = [contained(bundle, "proton-video/" + Path(key).name) for key in VIDEO]
    if any(not path.is_file() or path.is_symlink() for path in payloads):
        raise ValueError("video payload must be regular files")
    if sum(path.stat().st_size for path in payloads) > RUNTIME_LIMIT:
        raise ValueError("video payload exceeds runtime size limit")
    for relative, path in zip(VIDEO, payloads):
        if digest(path) != manifest["files"][relative]:
            raise ValueError("bundled video checksum mismatch: " + relative)
    return manifest


def validate_media(manifest):
    """Only the two bounded PE replacements belong to the media upgrade."""
    if (not isinstance(manifest, dict)
            or set(manifest) != {"schema", "source_version_sha256", "files"}
            or type(manifest["schema"]) is not int or manifest["schema"] != 1
            or not isinstance(manifest["source_version_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", manifest["source_version_sha256"])):
        raise ValueError("invalid media manifest schema or source version")
    files = manifest["files"]
    if not isinstance(files, dict) or set(files) != set(MEDIA):
        raise ValueError("media manifest must contain exactly the two supported PE modules")
    for hashes in files.values():
        if (not isinstance(hashes, dict) or set(hashes) != {"stock_sha256", "patched_sha256"}
                or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in hashes.values())
                or hashes["stock_sha256"] == hashes["patched_sha256"]):
            raise ValueError("invalid media stock/patched checksums")


def read_media(bundle):
    path = bundle / "proton-media.json"
    if not present(path):
        return None
    path = contained(bundle, "proton-media.json")
    if path.is_symlink() or not path.is_file():
        raise ValueError("media manifest must be a regular file")
    manifest = json.loads(path.read_text())
    validate_media(manifest)
    payloads = [contained(bundle, "proton-media/" + Path(key).name) for key in MEDIA]
    if any(not path.is_file() or path.is_symlink() for path in payloads):
        raise ValueError("media payload must be regular files")
    if sum(path.stat().st_size for path in payloads) > RUNTIME_LIMIT:
        raise ValueError("media payload exceeds runtime size limit")
    for relative, path in zip(MEDIA, payloads):
        if digest(path) != manifest["files"][relative]["patched_sha256"]:
            raise ValueError("bundled media checksum mismatch: " + relative)
    return manifest


def verify_media_source(source, manifest, pins, owned):
    """Legacy receipts own neither PE: require stock before taking ownership.

    Schema 4 instead validates against its own receipt, never the new payload's
    hashes. A replacement bundle must still target that same stock revision.
    """
    if manifest["source_version_sha256"] != pins["stock_version_sha256"]:
        raise ValueError("media source version does not match private Proton")
    for relative, hashes in manifest["files"].items():
        if owned and owned["schema"] >= 4:
            expected_stock = owned["media"]["files"][relative]["stock_sha256"]
            if hashes["stock_sha256"] != expected_stock:
                raise ValueError("media bundle targets different stock: " + relative)
            expected = owned["files"][relative]
        else:
            expected = hashes["stock_sha256"]
        if digest(contained(source, relative)) != expected:
            raise ValueError("unknown media source checksum: " + relative)


def validate_launcher_policy(policy):
    if (not isinstance(policy, dict) or set(policy) != {"schema", "policy_version", "source_sha256"}
            or type(policy["schema"]) is not int or policy["schema"] != 1
            or type(policy["policy_version"]) is not int or policy["policy_version"] != 1
            or not isinstance(policy["source_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", policy["source_sha256"])):
        raise ValueError("invalid video launcher policy")


def read_launcher_policy(bundle):
    path = contained(bundle, "video-launcher.json")
    if path.is_symlink() or not path.is_file():
        raise ValueError("video launcher policy must be a regular file")
    policy = json.loads(path.read_text())
    validate_launcher_policy(policy)
    return policy


def patch_video_launcher(source, policy):
    """Only this exact, pinned launcher may receive the version-1 insertion."""
    validate_launcher_policy(policy)
    if hashlib.sha256(source).hexdigest() != policy["source_sha256"]:
        raise ValueError("unknown video launcher source checksum")
    if source.count(VIDEO_ANCHOR) != 1 or b"# steamac private codec priority" in source:
        raise ValueError("missing or ambiguous Steam video library anchor")
    return source.replace(VIDEO_ANCHOR, VIDEO_ANCHOR + VIDEO_PRIORITY, 1)


def original_video_launcher(patched, launcher):
    """Validate a schema-3+ receipt independently of the currently bundled policy."""
    if not isinstance(launcher, dict) or set(launcher) != {"policy", "patched_sha256"}:
        raise ValueError("invalid private launcher receipt")
    validate_launcher_policy(launcher["policy"])
    checksum = launcher["patched_sha256"]
    if (not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum)
            or hashlib.sha256(patched).hexdigest() != checksum
            or patched.count(VIDEO_ANCHOR + VIDEO_PRIORITY) != 1):
        raise ValueError("private launcher checksum or policy mismatch")
    source = patched.replace(VIDEO_ANCHOR + VIDEO_PRIORITY, VIDEO_ANCHOR, 1)
    if patch_video_launcher(source, launcher["policy"]) != patched:
        raise ValueError("private launcher does not match its policy")
    return source


def verify_stock(stock, pins):
    if "x86_64" not in contained(stock, "version").read_text():
        raise ValueError("stock Proton is not x86_64")
    for relative, key in PINS.items():
        if digest(contained(stock, relative)) != pins[key]:
            raise ValueError("unknown stock Proton checksum: " + relative)
    for relative in ("proton", "toolmanifest.vdf"):
        if not contained(stock, relative).is_file():
            raise ValueError("incomplete stock Proton: " + relative)


def snapshot_receipt(target):
    """Validate ownership using the snapshot's own receipt, never today's stock.

    Schema 1 owns CORE only (legacy camera). Schema 2 adds the four codecs.
    Schema 3 also binds the private launcher insertion to its pinned source.
    Schema 4 additionally owns both media PE modules and their source revision.
    These hashes detect damage; receipts are local ownership markers, not signed
    attestations of authenticity.
    """
    if target.is_symlink() or not target.is_dir():
        raise ValueError("private tool is not an owned directory")
    receipt = json.loads(contained(target, RECEIPT).read_text())
    if (not isinstance(receipt, dict) or type(receipt.get("schema")) is not int
            or receipt["schema"] not in (1, 2, 3, 4) or receipt.get("tool") != NAME):
        raise ValueError("invalid private receipt identity")
    pins, files = receipt["pins"], receipt["files"]
    validate_pins(pins)
    expected = {"version": pins["stock_version_sha256"], PE: pins["patched_pe_sha256"],
                UNIX: pins["stock_unix_sha256"]}
    keys = set(CORE)
    if receipt["schema"] >= 2:
        validate_video(receipt["video"])
        keys.update(VIDEO)
        expected.update(receipt["video"]["files"])
    if receipt["schema"] >= 4:
        validate_media(receipt["media"])
        if receipt["media"]["source_version_sha256"] != pins["stock_version_sha256"]:
            raise ValueError("private media receipt disagrees with source version")
        keys.update(MEDIA)
        expected.update({key: hashes["patched_sha256"]
                         for key, hashes in receipt["media"]["files"].items()})
    if not isinstance(files, dict) or set(files) != keys:
        raise ValueError("invalid private receipt file set")
    if any(files[key] != checksum for key, checksum in expected.items()):
        raise ValueError("private receipt disagrees with its manifests")
    for key, checksum in files.items():
        if (not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum)
                or digest(contained(target, key)) != checksum):
            raise ValueError("private snapshot checksum mismatch: " + key)
    if (target / "compatibilitytool.vdf").read_text() != DESCRIPTOR:
        raise ValueError("private descriptor changed")
    if receipt["schema"] >= 3:
        original_video_launcher(contained(target, "proton").read_bytes(), receipt["launcher"])
        if files["proton"] != receipt["launcher"]["patched_sha256"]:
            raise ValueError("private launcher receipt disagrees with file manifest")
    check_links(target)
    return receipt


def valid_snapshot(target):
    try:
        snapshot_receipt(target)
        return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def verify_owned(target, receipt):
    if snapshot_receipt(target) != receipt:
        raise ValueError("owned snapshot changed during preparation")


def present(path):
    return path.exists() or path.is_symlink()


def directory_identity(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError("cleanup backup is not an owned directory")
    info = path.stat()
    return [info.st_dev, info.st_ino]


def cleanup_record(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("cleanup marker must be a regular file")
    record = json.loads(path.read_text())
    if (not isinstance(record, dict) or set(record) != {
            "schema", "tool", "backup_id", "backup_receipt", "target_receipt"}
            or type(record["schema"]) is not int or record["schema"] != 1
            or record["tool"] != NAME
            or not isinstance(record["backup_id"], list) or len(record["backup_id"]) != 2
            or any(type(value) is not int or value < 0 for value in record["backup_id"])
            or not isinstance(record["backup_receipt"], dict)
            or not isinstance(record["target_receipt"], dict)):
        raise ValueError("invalid cleanup marker")
    return record


def cleanup_backup(target, backup, vdf, guard, *, previous=None, published=None):
    """Delete only a tracked backup, retaining ownership across partial cleanup.

    The inner marker survives recursive deletion of every other entry. If a stop
    occurs after removing that marker, only an empty directory may be removed.
    The outer record binds retries to the original directory and valid successor.
    """
    journal, sentinel = backup.parent / CLEANUP, backup / CLEANUP
    if present(journal):
        record = cleanup_record(journal)
    else:
        previous = snapshot_receipt(backup) if previous is None else previous
        published = snapshot_receipt(target) if published is None else published
        backup_id = directory_identity(backup)
        verify_owned(backup, previous)
        guard()
        verify_owned(target, published)  # Validate the published path, not just staging.
        if directory_identity(backup) != backup_id:
            raise ValueError("cleanup backup directory changed")
        if present(sentinel):
            raise ValueError("untracked backup cleanup marker")
        record = {"schema": 1, "tool": NAME, "backup_id": backup_id,
                  "backup_receipt": previous, "target_receipt": published}
        vdf["atomic_write"](journal, json.dumps(record, sort_keys=True) + "\n")
        if cleanup_record(journal) != record:
            raise ValueError("cleanup journal was not written correctly")

    guard()
    verify_owned(target, record["target_receipt"])
    if not present(backup):
        journal.unlink()  # Interrupted after rmdir, before removing the journal.
        return
    if directory_identity(backup) != record["backup_id"]:
        raise ValueError("cleanup backup directory changed")
    if present(sentinel):
        if cleanup_record(sentinel) != record:
            raise ValueError("backup cleanup marker changed")
    elif any(backup.iterdir()):
        # Journal creation may have succeeded before the inner marker was written.
        # A nonempty tree without that marker still needs its complete old receipt.
        verify_owned(backup, record["backup_receipt"])
        vdf["atomic_write"](sentinel, json.dumps(record, sort_keys=True) + "\n")
        if cleanup_record(sentinel) != record:
            raise ValueError("backup cleanup marker was not written correctly")

    guard()
    verify_owned(target, record["target_receipt"])
    if directory_identity(backup) != record["backup_id"]:
        raise ValueError("cleanup backup directory changed")
    for entry in backup.iterdir():
        if entry.name == CLEANUP:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    guard()
    verify_owned(target, record["target_receipt"])
    if directory_identity(backup) != record["backup_id"]:
        raise ValueError("cleanup backup directory changed")
    if present(sentinel) and cleanup_record(sentinel) != record:
        raise ValueError("backup cleanup marker changed")
    sentinel.unlink(missing_ok=True)
    backup.rmdir()
    journal.unlink()


def replace_payload(stage, relative, source, checksum):
    """Replace a private directory entry, including symlinks, never its referent."""
    path = stage / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    contained(stage, str(path.parent.relative_to(stage)))
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, temporary = tempfile.mkstemp(prefix=".steamac-payload-", dir=path.parent)
    os.close(fd)
    replacement = Path(temporary)
    try:
        shutil.copyfile(source, replacement)
        if digest(replacement) != checksum:
            raise ValueError("staged payload checksum mismatch: " + relative)
        replacement.chmod(mode)
        os.replace(replacement, path)
    finally:
        replacement.unlink(missing_ok=True)


def ready_tool(steam):
    """Camera presence/ownership predicate; prepare also checks desired codecs."""
    return valid_snapshot(Path(steam) / "compatibilitytools.d" / DIRECTORY)


def prepare(steam, stock, *, bundle=HERE, vdf=None, clone=clone_reflink,
            is_busy=processes_busy, report=log):
    """Return the managed tool name when ready; failure always leaves stock usable."""
    steam, bundle = Path(steam), Path(bundle)
    tools = steam / "compatibilitytools.d"
    target = tools / DIRECTORY
    backup = tools / BACKUP
    try:
        if is_busy():
            report("Steam/FEX/Wine is running; leaving tools unchanged")
            return None
        if stock is not None:
            stock = Path(stock).resolve()
            if tools.resolve().is_relative_to(stock) or stock.is_relative_to(tools.resolve()):
                raise ValueError("stock Proton overlaps private tools")
        if tools.is_symlink():
            raise ValueError("private tools directory is a symlink")
        tools.mkdir(parents=True, exist_ok=True)
        # The lock is outside the tree that will be atomically published.
        with (tools / ".steamac-camera.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                report("another preparation is active; retaining stock")
                return None
            # Recovery and replacement may touch only owned paths, with the same
            # selected mapping and stopped processes checked again at each rename.
            upgrading = present(target) or present(backup)
            vdf = helpers() if vdf is None else vdf
            config = steam / "config/config.vdf"
            original_config = config.read_text() if upgrading and config.exists() else None

            def upgrade_guard():
                if is_busy():
                    raise ValueError("Steam/FEX/Wine started during preparation")
                current = config.read_text() if config.exists() else None
                if (current != original_config or (current is not None and
                        mapping_name(current, vdf) not in (None, "", "proton_experimental", NAME))):
                    raise ValueError("Steam mapping changed or selects a custom tool")

            if present(tools / CLEANUP):
                cleanup_backup(target, backup, vdf, upgrade_guard)
            if present(backup):
                old_backup = snapshot_receipt(backup)  # Never remove an unowned backup.
                upgrade_guard()
                if present(target):
                    published = snapshot_receipt(target)  # A conflicting/unowned target wins.
                    cleanup_backup(target, backup, vdf, upgrade_guard,
                                   previous=old_backup, published=published)
                else:
                    os.rename(backup, target)
                    report("recovered owned camera Proton backup")
            owned = snapshot_receipt(target) if valid_snapshot(target) else None
            if present(target) and owned is None:
                raise ValueError("existing private tool has no valid owned receipt; leaving it unchanged")
            video = read_video(bundle)
            policy = read_launcher_policy(bundle) if video else None
            media = read_media(bundle)
            try:
                bundle_pins = read_pins(bundle)
            except (OSError, ValueError, KeyError, TypeError):
                bundle_pins = None  # owned upgrades need no camera payload
            # A snapshot of an earlier Proton base keeps its own Wine; this
            # bundle's PE modules only fit the base they were built for.
            rebase = bool(owned and bundle_pins and owned["pins"] != bundle_pins)
            if rebase and (owned["schema"] >= 4 or stock is None):
                # Complete earlier snapshots keep working. Incomplete ones are
                # rebuilt once a verified base for this bundle is available.
                report("keeping the private Proton built for an earlier base")
                return NAME
            base = None if rebase else owned
            # Omitted options retain the snapshot's existing features. Match the
            # complete desired schema, including newly requested media ownership.
            expected_schema = max(base["schema"] if base else 1,
                                  4 if media else 3 if video else 1)
            if (base and base["schema"] == expected_schema
                    and (video is None or (base["video"] == video
                                           and base["launcher"]["policy"] == policy))
                    and (media is None or base["media"] == media)):
                return NAME
            if base:
                upgrade_guard()
                source, pins = target, base["pins"]
            elif stock is None:
                raise ValueError("fully installed stock Proton not found")
            else:
                if rebase:
                    upgrade_guard()
                source, pins = stock, bundle_pins or read_pins(bundle)
                verify_stock(source, pins)
            check_links(source)
            if media:
                if not video and not (base and base["schema"] >= 3):
                    raise ValueError("media upgrade requires codecs and a private launcher policy")
                verify_media_source(source, media, pins, base)
            patched_launcher = None
            if video:
                launcher_input = contained(source, "proton").read_bytes()
                original_launcher = launcher_input
                if base and base["schema"] >= 3:
                    original_launcher = original_video_launcher(original_launcher, base["launcher"])
                patched_launcher = patch_video_launcher(original_launcher, policy)
            with tempfile.TemporaryDirectory(prefix=".steamac-camera-stage-", dir=tools) as temporary:
                stage = Path(temporary) / "tool"
                stage.mkdir()
                extra = sum((bundle / "proton-video" / Path(key).name).stat().st_size
                            for key in VIDEO) if video else 0
                if media:
                    extra += sum((bundle / "proton-media" / Path(key).name).stat().st_size
                                 for key in MEDIA)
                clone_budget(source, stage, extra)
                clone(source, stage)
                check_links(stage, source)
                if base:
                    verify_owned(stage, base)
                    verify_owned(source, base)
                else:
                    verify_stock(stage, pins)
                    # Check source again after cloning; don't publish a concurrent update.
                    verify_stock(source, pins)
                    for relative in ("proton", "toolmanifest.vdf"):
                        if digest(contained(stage, relative)) != digest(contained(source, relative)):
                            raise ValueError("stock changed during clone: " + relative)
                    replace_payload(stage, PE, contained(bundle, "proton/qcap.dll"), pins["patched_pe_sha256"])
                    vdf["atomic_write"](stage / "compatibilitytool.vdf", DESCRIPTOR)
                if media:
                    verify_media_source(stage, media, pins, base)
                    verify_media_source(source, media, pins, base)
                    for relative, hashes in media["files"].items():
                        replace_payload(stage, relative,
                                        contained(bundle, "proton-media/" + Path(relative).name),
                                        hashes["patched_sha256"])
                if video:
                    for relative, checksum in video["files"].items():
                        replace_payload(stage, relative,
                                        contained(bundle, "proton-video/" + Path(relative).name), checksum)
                files = {relative: digest(contained(stage, relative)) for relative in CORE}
                if base and any(files[key] != base["files"][key] for key in CORE):
                    raise ValueError("camera core changed during upgrade")
                if video:
                    # Replace only the staged entry; preserve mode and never write
                    # through a source hardlink/symlink or an installed Proton path.
                    if contained(stage, "proton").read_bytes() != launcher_input:
                        raise ValueError("video launcher source changed during clone")
                    launcher_payload = Path(temporary) / "proton"
                    launcher_payload.write_bytes(patched_launcher)
                    files["proton"] = hashlib.sha256(patched_launcher).hexdigest()
                    replace_payload(stage, "proton", launcher_payload, files["proton"])
                if files[PE] != pins["patched_pe_sha256"]:
                    raise ValueError("staged camera payload checksum mismatch")
                receipt = {"schema": expected_schema, "tool": NAME, "pins": pins, "files": files}
                if video:
                    receipt.update(video=video,
                                   launcher={"policy": policy, "patched_sha256": files["proton"]})
                elif base and base["schema"] >= 3:
                    receipt.update(video=base["video"], launcher=base["launcher"])
                if expected_schema >= 2:
                    files.update(receipt["video"]["files"])
                if expected_schema >= 4:
                    receipt["media"] = media if media else base["media"]
                    files.update({key: hashes["patched_sha256"]
                                  for key, hashes in receipt["media"]["files"].items()})
                vdf["atomic_write"](stage / RECEIPT, json.dumps(receipt, sort_keys=True) + "\n")
                verify_owned(stage, receipt)
                check_links(stage, source)
                if owned:
                    if base:
                        verify_owned(source, base)
                    else:
                        verify_stock(source, pins)  # rebuilding an earlier base's snapshot
                    if media:
                        verify_media_source(source, media, pins, base)
                    upgrade_guard()
                    if present(backup):
                        raise ValueError("private backup appeared during preparation")
                    os.rename(target, backup)
                    try:
                        upgrade_guard()
                        if present(target):
                            raise ValueError("private tool appeared during replacement")
                        os.rename(stage, target)
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
                        # A failed rollback leaves the validated backup for startup
                        # recovery. Never overwrite a path that appeared meanwhile.
                        if not present(target):
                            verify_owned(backup, owned)
                            os.rename(backup, target)
                        raise
                    cleanup_backup(target, backup, vdf, upgrade_guard,
                                   previous=owned, published=receipt)
                else:
                    if media:
                        verify_media_source(source, media, pins, base)
                    if is_busy():
                        raise ValueError("Steam/FEX/Wine started during preparation")
                    if present(target) or present(backup):
                        raise ValueError("private tool or backup appeared during preparation")
                    os.rename(stage, target)
                    verify_owned(target, receipt)
            report("private camera Proton ready")
            return NAME
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        report("retaining stock Proton: " + str(error))
        return None


def libraries(steam, vdf):
    result = [Path(steam)]
    path = Path(steam) / "steamapps/libraryfolders.vdf"
    if path.exists():
        for key, (value, *_) in vdf["vdf_entries"](path.read_text())[0].items():
            if len(key) == 3 and key[0] == "libraryfolders" and key[1].isdigit() and key[2] == "path":
                library = Path(value)
                if library.is_absolute() and library not in result:
                    result.append(library)
    return result


def installed_stock(steam, vdf):
    for library in libraries(steam, vdf):
        manifest = library / "steamapps/appmanifest_1493710.acf"
        if not manifest.is_file():
            continue
        values, _ = vdf["vdf_entries"](manifest.read_text())
        def get(field):
            return values.get(("appstate", field), (None,))[0]
        directory = get("installdir")
        if (get("stateflags") == "4" and directory and directory not in (".", "..")
                and Path(directory).name == directory):
            stock = library / "steamapps/common" / directory
            if stock.is_dir():
                return stock
    return None


def base_root():
    """Downloaded bases live in the home filesystem, next to Steam, never in Steam's tree."""
    default = Path.home() / ".local/share/steamac/proton-base"
    return Path(os.environ.get("STEAMAC_PROTON_BASE", str(default)))


def read_base_pin(bundle=HERE, pins=None):
    """The unmodified Proton build this bundle's payloads were made for."""
    path = contained(Path(bundle), BASE_PIN)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Proton base pin must be a regular file")
    pin = json.loads(path.read_text())
    if (not isinstance(pin, dict) or set(pin) != {
            "schema", "version", "version_sha256", "depot", "depot_manifest",
            "archive_sha256", "archive_size", "extracted_size", "urls"}
            or type(pin["schema"]) is not int or pin["schema"] != 1
            or not isinstance(pin["version"], str) or not re.fullmatch(r"[0-9A-Za-z._-]{1,80}", pin["version"])
            or any(not isinstance(pin[key], str) or not re.fullmatch(r"[0-9a-f]{64}", pin[key])
                   for key in ("version_sha256", "archive_sha256"))
            or any(type(pin[key]) is not int or not 0 < pin[key] <= RUNTIME_LIMIT
                   for key in ("archive_size", "extracted_size"))
            or not isinstance(pin["urls"], list) or not pin["urls"]
            or any(not isinstance(url, str) or not url.startswith("https://") for url in pin["urls"])):
        raise ValueError("invalid Proton base pin")
    pins = read_pins(bundle) if pins is None else pins
    if pin["version_sha256"] != pins["stock_version_sha256"]:
        raise ValueError("Proton base pin does not match the camera pins")
    return pin


def base_path(pin, root=None):
    return (base_root() if root is None else Path(root)) / pin["archive_sha256"][:16] / "proton"


def ready_base(bundle=HERE, root=None):
    """A fully extracted, verified base for this bundle, or None."""
    try:
        pins = read_pins(bundle)
        pin = read_base_pin(bundle, pins)
        path = base_path(pin, root)
        receipt = path.parent / BASE_RECEIPT
        if (path.is_symlink() or not path.is_dir() or receipt.is_symlink()
                or json.loads(receipt.read_text()) != {"archive_sha256": pin["archive_sha256"]}):
            return None
        verify_stock(path, pins)
        return path
    except (OSError, ValueError, KeyError, TypeError):
        return None


def installed_matches(steam, vdf, pins):
    stock = installed_stock(steam, vdf)
    if stock is None:
        return None
    try:
        verify_stock(stock, pins)
        return stock
    except (OSError, ValueError, KeyError):
        return None


def select_stock(steam, vdf=None, bundle=HERE, root=None):
    """Steam's Proton when it is exactly the supported build, else the verified download."""
    vdf = helpers() if vdf is None else vdf
    try:
        pins = read_pins(bundle)
    except (OSError, ValueError, KeyError, TypeError):
        return None  # without the camera payload only owned snapshots can be upgraded
    return installed_matches(steam, vdf, pins) or ready_base(bundle, root)


def current_tool(steam, bundle=HERE):
    """True when the published private tool needs nothing from a new base."""
    try:
        receipt = snapshot_receipt(Path(steam) / "compatibilitytools.d" / DIRECTORY)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False
    try:
        pins = read_pins(bundle)
    except (OSError, ValueError, KeyError, TypeError):
        return True  # without a camera payload no base can improve the snapshot
    # Complete snapshots of an earlier base are kept (see prepare).
    return receipt["pins"] == pins or receipt["schema"] >= 4


def base_needed(steam, vdf=None, bundle=HERE):
    vdf = helpers() if vdf is None else vdf
    return not current_tool(steam, bundle) and installed_matches(steam, vdf, read_pins(bundle)) is None


def remove_bases(root=None, keep=()):
    """Delete downloaded bases and partial downloads except the names in `keep`; never follow links."""
    root = base_root() if root is None else Path(root)
    if root.is_symlink() or not root.is_dir():
        return
    for entry in root.iterdir():
        if entry.name in (BASE_LOCK, BASE_STATUS, *keep):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def write_status(root, **status):
    try:
        root.mkdir(parents=True, exist_ok=True)
        temporary = root / (BASE_STATUS + ".tmp")
        temporary.write_text(json.dumps(status, sort_keys=True) + "\n")
        os.replace(temporary, root / BASE_STATUS)
    except OSError:
        pass


def base_status(steam, vdf=None, bundle=HERE, root=None):
    """For the setup window: ready, not-needed, downloading, error or waiting."""
    root = base_root() if root is None else Path(root)
    try:
        read_base_pin(bundle)
    except (OSError, ValueError, KeyError, TypeError):
        return {"state": "unavailable"}  # nothing to download for this bundle
    try:
        if not base_needed(steam, vdf, bundle):
            return {"state": "not-needed"}
        if ready_base(bundle, root):
            return {"state": "ready"}
        status = json.loads((root / BASE_STATUS).read_text())
        return status if isinstance(status, dict) and status.get("state") in ("downloading", "error") \
            else {"state": "waiting"}
    except (OSError, ValueError, KeyError, TypeError):
        return {"state": "waiting"}


def extract_base(archive, destination, limit):
    """Extract only regular files, directories and relative symlinks under proton/."""
    import tarfile
    total = 0
    with tarfile.open(archive, "r:xz") as source:
        for member in source:
            parts = Path(member.name).parts
            if (not parts or parts[0] != "proton" or member.name.startswith("/")
                    or any(part in ("..", "") for part in parts)):
                raise ValueError("unsafe Proton base member: " + member.name)
            path = destination.joinpath(*parts)
            if member.isdir():
                path.mkdir(mode=0o755, parents=True, exist_ok=True)
            elif member.isfile():
                total += member.size
                if total > limit:
                    raise ValueError("Proton base is larger than pinned")
                path.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as stream, path.open("xb") as output:
                    shutil.copyfileobj(stream, output, 1024 * 1024)
                path.chmod(0o755 if member.mode & 0o111 else 0o644)
            elif member.issym():
                if Path(member.linkname).is_absolute():
                    raise ValueError("absolute symlink in Proton base: " + member.name)
                path.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(member.linkname, path)
            else:
                raise ValueError("unsupported Proton base member: " + member.name)
    return destination / "proton"


def download(url, path, pin, root, opener):
    """Resume into `path`; the caller verifies the complete file's checksum."""
    import urllib.request
    done = path.stat().st_size if path.exists() else 0
    if done > pin["archive_size"]:
        path.unlink()
        done = 0
    if done == pin["archive_size"]:
        return
    request = urllib.request.Request(url, headers={"User-Agent": "steamac-lite"})
    if done:
        request.add_header("Range", "bytes=%d-" % done)
    with opener(request, timeout=60) as response:
        if done and getattr(response, "status", 200) != 206:
            done = 0  # the server ignored the range; start over
        with path.open("ab" if done else "wb") as output:
            last = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                done += len(chunk)
                if done > pin["archive_size"]:
                    raise ValueError("Proton base download is larger than pinned")
                output.write(chunk)
                if done - last >= 8 * 1024 * 1024:
                    last = done
                    write_status(root, state="downloading", done=done, total=pin["archive_size"])


def fetch_base(steam, *, bundle=HERE, vdf=None, root=None, opener=None, report=log):
    """Download, verify and extract the pinned base when the private tool needs one.

    Returns the base path, or None when no base is needed. Raises on failure; the
    status file tells the setup window what is happening.
    """
    import urllib.request
    opener = urllib.request.urlopen if opener is None else opener
    root = base_root() if root is None else Path(root)
    pin = read_base_pin(bundle)
    if not base_needed(steam, vdf, bundle):
        remove_bases(root)
        return None
    if root.is_symlink():
        raise ValueError("Proton base directory is a symlink")
    root.mkdir(parents=True, exist_ok=True)
    with (root / BASE_LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ready = ready_base(bundle, root)
        if ready:
            return ready
        part = root / (pin["archive_sha256"][:16] + ".tar.xz.part")
        # Stale bases of other bundles and broken extractions; resume this download.
        remove_bases(root, keep=(part.name,))
        done = part.stat().st_size if part.is_file() and not part.is_symlink() else 0
        needed = pin["archive_size"] - done + pin["extracted_size"] + 512 * 1024**2
        if shutil.disk_usage(root).free < needed:
            raise ValueError("not enough space for the Proton base")
        errors = []
        for url in pin["urls"]:
            try:
                write_status(root, state="downloading", done=0, total=pin["archive_size"])
                download(url, part, pin, root, opener)
                if part.stat().st_size == pin["archive_size"] and digest(part) == pin["archive_sha256"]:
                    break
                part.unlink()
                errors.append("checksum mismatch")
            except (OSError, ValueError) as error:
                errors.append(type(error).__name__)
        else:
            raise ValueError("Proton base download failed: " + ", ".join(errors))
        report("verified Proton base " + pin["version"] + "; extracting")
        with tempfile.TemporaryDirectory(prefix=".extract-", dir=root) as temporary:
            extracted = extract_base(part, Path(temporary), pin["extracted_size"])
            check_links(extracted)
            verify_stock(extracted, read_pins(bundle))
            final = base_path(pin, root)
            final.parent.mkdir()
            os.rename(extracted, final)
            (final.parent / BASE_RECEIPT).write_text(
                json.dumps({"archive_sha256": pin["archive_sha256"]}) + "\n")
        part.unlink()
        write_status(root, state="ready")
        report("Proton base " + pin["version"] + " ready")
        return ready_base(bundle, root)


def fetch_main(steam):
    root = base_root()
    try:
        fetch_base(steam)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        write_status(root, state="error", error=type(error).__name__)
        log("Proton base not ready: " + str(error))
        return 1


def mapping_name(text, vdf):
    return vdf["vdf_entries"](text)[0].get(tuple(x.lower() for x in (*MAPPING, "name")), (None,))[0]


def auto(steam, *, bundle=HERE, vdf=None, clone=clone_reflink,
         is_busy=processes_busy, report=log, root=None):
    """Pre-Steam entry point: preserve custom choices and every localconfig byte."""
    steam = Path(steam)
    try:
        if is_busy():
            report("Steam/FEX/Wine is running; leaving settings unchanged")
            return None
        vdf = helpers() if vdf is None else vdf
        config = steam / "config/config.vdf"
        original = config.read_text()
        name = mapping_name(original, vdf)
        if name not in (None, "", "proton_experimental", NAME):
            report("keeping user-selected VRChat compatibility tool")
            return None
        target = steam / "compatibilitytools.d" / DIRECTORY
        backup = target.parent / BACKUP
        owned = ready_tool(steam) or (not present(target) and valid_snapshot(backup))
        if name == NAME and not owned:
            report("unowned camera mapping; leaving settings unchanged")
            return None
        # Steam's Proton Experimental changes with every update; the verified
        # download of the supported build stands in for it (fetch_base).
        stock = select_stock(steam, vdf, bundle, root)
        if stock is None and not owned:
            report("supported Proton base is not ready yet; leaving settings unchanged")
            return None
        managed = prepare(steam, stock, bundle=bundle, vdf=vdf, clone=clone,
                          is_busy=is_busy, report=report)
        if not managed or is_busy():
            return None
        if current_tool(steam, bundle):
            remove_bases(root)  # the private tool is a full independent copy
        # Never overwrite a change made since the initial read.
        if config.read_text() != original:
            report("Steam config changed during preparation; leaving mapping unchanged")
            return None
        text = original
        for field, value in (("name", managed), ("config", ""), ("priority", "250")):
            text = vdf["vdf_set"](text, (*MAPPING, field), value)
        if text != original:
            backup = steam / "config/steamac-camera-config-before.vdf"
            if not backup.exists():
                vdf["atomic_write"](backup, original)
            if is_busy() or config.read_text() != original:
                return None
            vdf["atomic_write"](config, text)
        return managed
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        report("leaving Steam settings unchanged: " + str(error))
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--auto", action="store_true",
                      help="prepare and safely select the private tool before Steam starts")
    mode.add_argument("--fetch-base", action="store_true",
                      help="download the verified Proton base when the private tool needs one")
    args = parser.parse_args()
    steam = Path(os.environ.get("STEAMAC_STEAM_ROOT", str(Path.home() / ".local/share/Steam")))
    if args.fetch_base:
        sys.exit(fetch_main(steam))
    auto(steam)
    # Optional preparation must never prevent Steam from starting.


if __name__ == "__main__":
    main()
