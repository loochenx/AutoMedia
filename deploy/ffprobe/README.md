# AutoMedia media header probe

The container builds an LGPL-2.1-or-later ffprobe from the exact Debian trixie
source candidate, authenticated by Debian's APT archive keyring. No third-party
prebuilt media tool is downloaded. It exposes only pipe input and MP4/MKV
demuxers. Python retains authorized network access, byte/time caps and existing
feature gates. Metadata inspection does not imply playback or validation of
the entire underlying video.

See [RELEASE.md](RELEASE.md) for source access, evidence, and the release gate,
and [REBUILD.md](REBUILD.md) for build and dynamic library replacement.
The `ffprobe-source` BuildKit target exports the unpacked build envelope for
offline comparison. The `ffprobe-reference` target is only a CI baseline, not
a publishable runtime. Release normal and hold include the matching source as
a permanent layer of each image.
