# Build and replace the LGPL ffprobe component

The archive contains Debian's unmodified FFmpeg source archives and packaging (including patches), AutoMedia's build script, the exact package versions in the build environment, source checksums and the compiled file hashes. Verify the archive with `sha256sum -c SOURCE-ARCHIVE.SHA256`, and extracted sources with `sha256sum -c SOURCE.SHA256`. Use a disposable Debian container of the recorded architecture, not a running NAS.

From an extracted copy of this archive on a machine with Docker:

```sh
base=$(sed -n 's/^base=//p' BUILD-ENV)
arch=$(sed -n 's/^architecture=//p' BUILD-ENV)
docker run --rm --platform "linux/$arch" \
  -e AUTOMEDIA_PYTHON_BASE="$base" -e FFPROBE_REPLAY_SOURCE=/recipe \
  -v "$PWD:/recipe:ro" -v "$PWD/rebuilt:/out" "$base" \
  sh -ec 'sh /recipe/build.sh; cp -a /runtime/. /out; cp /source-artifact/TOOLCHAIN.tsv /out/'
```

Create `rebuilt/` before running. The replay never fetches FFmpeg source from rolling apt indexes. For byte comparison, use the same Debian toolchain package versions recorded in TOOLCHAIN.tsv (obtain older versions through Debian Snapshot if the mirrors have advanced); then compare `sha256sum` entries from BUILD-ID against the rebuilt files. Rebuilding with a different toolchain is supported but can produce different binary hashes.

To modify the library, extract the source with `dpkg-source -x ffmpeg_*.dsc /build/ffmpeg` in the container, make your changes, then run the configure/make/install commands in build.sh. Preserve the shared-object ABI and symlink names. Use an image derived from the matching distributed image, replacing the matching FFmpeg shared libraries and symlinks in `/usr/local/lib` and running `ldconfig` as root, then restore `USER 1000:1001`. Test `ffprobe -version` and pipe-only inputs on the derivative image; do not replace files on a production NAS in place. For a source change that breaks the ABI, build and replace both ffprobe and all its FFmpeg shared libraries together.
