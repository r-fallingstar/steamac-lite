# Private video compatibility build

The app combines the existing FFmpeg 4.4.8 runtime with two Wine PE modules:
`mfmediaengine.dll` and `winegstreamer.dll`. It does not replace Steam's Proton
installation, the WineGStreamer Unix module, or game files.

## Inputs and build

`guest/media/wine-source.json` pins the Valve Wine archive, supported Proton
revision, two local patches, expected patched source files and approved build
image ID. `guest/media/NOTICE` records the Wine license and patch origins.
The corresponding source archive and executed recipe are retained in
`work/media-release/runtime` for the release source package.

Keep the SteamOS VM stopped while Docker is running. With the approved
`steamac-media-builder:trixie` image available:

```sh
bash guest/video/build-codecs.sh
bash guest/media/build-runtime.sh
python3 scripts/lite/record-media-build.py verify
```

The media build uses a fresh source/build directory and runs without container
network access. Vulkan XML inputs come from the pinned Wine archive. It builds
only the two x86_64 PE modules, strips debugging information, and rejects a
payload containing the experimental diagnostic instrumentation. Source, recipe,
compiler/package evidence and output checksums are checked before staging.

The approved compiler image is defined by `guest/media/Dockerfile`, based on a
pinned Debian image. A different image ID requires reviewing and updating
the SDK pin, then rebuilding and validating the runtime. A local receipt is a
stale-input and integrity check; it is not a signed build attestation.

Stop Docker before starting a SteamOS VM. Assemble the app with
`scripts/lite/build-app.sh` and its usual pinned donor/audio/runtime inputs.
`stage-media.py` copies the modules and notices into the packaged guest layer.

## Existing installations

The startup preparation accepts the existing managed Proton receipts and
upgrades them atomically to schema 4. This receipt additionally owns both media
PE modules. It verifies their stock revision before the first replacement and
uses the previous receipt for later upgrades. Unknown changes are left alone.
The existing camera module, private codecs and launcher policy are retained.

No user must select a separate camera/video app or manually replace DLLs.
No runtime diagnostic services or test launch options belong in the package.

## Verification

```sh
python3 scripts/camera/test-prepare-proton.py
python3 scripts/lite/test-media-stage.py
python3 scripts/lite/test-video-build.py
```

These cover ownership, migration, rollback and packaging. They do not establish
VRChat playback. Before release, test the packaged app on a clone of an existing
installation, with normal launch options and diagnostic logging disabled. Check
AVPro and Unity video/audio, normal audio speed, Stop, and playlist switching.
Keep the original SteamOS disk unchanged during that test.

## Supported Proton base

The camera, codec, launcher and media payloads all fit one exact Proton
Experimental build: currently `experimental-11.0-20261123b` (Wine
`4c5e47d4`). Steam updates its Proton Experimental independently, and the
WineGStreamer PE/Unix interface changes between builds, so the payloads cannot
be applied to whatever Steam has installed.

`guest/camera/proton-base.json` pins that build's unmodified files as a
release archive. `steamac-proton-base.service` (a user service) downloads it
only when no current private tool exists and Steam's Proton Experimental is a
different build. The download resumes, must match the pinned size and SHA-256,
and is extracted without absolute or escaping links. At the next Steam start,
`prepare-proton.py --auto` builds the private tool from it, selects it for
VRChat, and deletes the download. VRChat setup waits for this instead of
finishing with plain Proton Experimental.

A complete (schema 4) private tool from an earlier base is kept: its Wine and
payloads were verified together. An incomplete snapshot from an earlier base is
rebuilt on the new base once it is available.

To move to a newer Proton build:

1. Read the new build from a stopped disk: `version`, `qcap.dll`, `qcap.so`,
   `proton`, both media modules, and the depot manifest
   (`depotcache/1493711_<manifest>.manifest`). The DXMT setting replaces three
   DXVK files in place; take Proton's originals from
   `~/.local/share/steamac/gfx-path/orig/`.
2. Find the Wine revision with
   `gh api repos/ValveSoftware/Proton/contents/wine?ref=<tag> -q .sha`, check
   that the three patches still apply with `-F0`, and update
   `guest/media/wine-source.json`, `guest/camera/proton-camera.json` and
   `guest/camera/video-launcher.json`.
3. Rebuild with `bash guest/video/build-codecs.sh` (only if the codecs change),
   `bash guest/media/build-runtime.sh` and `bash guest/camera/build-qcap.sh`.
4. `python3 scripts/lite/build-proton-base.py <proton-dir> <depot.manifest>
   <manifest-id> <out.tar.xz>` refuses any file that differs from Valve's depot,
   then writes a deterministic archive. Record its output in
   `guest/camera/proton-base.json` and upload the archive to the release named
   in `urls`.
5. Run `python3 scripts/camera/test-prepare-proton.py`, then test camera, AVPro
   and Unity playback on a disk clone whose private tool was removed.
