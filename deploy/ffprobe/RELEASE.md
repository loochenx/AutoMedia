# Publishing the ffprobe runtime

The AutoMedia normal and hold images each contain the matching FFmpeg
corresponding source in their shared, content-addressed image layers. This is
the same publicly visible Docker Hub repository as the binaries, not a
transient Actions artifact or a GitHub sign-in requirement. No new image tag,
service, or Compose setting is needed. Keep the repository public and retain
the immutable runtime revisions and their blobs for as long as binaries are
offered. If moving or mirroring a binary, retain the source layer and notices.

## Get source by exact image digest

Replace the sample reference below with the **normal or hold digest** from the
publication log/catalog. A version tag can first be resolved using
`docker buildx imagetools inspect`; don't use an unpinned `latest` when
reconstructing old media inspection evidence.

```sh
image='docker.io/loochenx/automedia@sha256:<release digest>'
docker pull "$image"
dir=/usr/share/doc/automedia-ffprobe
cid=$(docker create --entrypoint /not-executed "$image")
docker cp "$cid:$dir/corresponding-source.tar.gz" .
docker cp "$cid:$dir/SOURCE-ARCHIVE.SHA256" .
docker cp "$cid:$dir/BUILD-ID" ./image-BUILD-ID
docker rm -v "$cid"
sha256sum -c SOURCE-ARCHIVE.SHA256  # on macOS: shasum -a 256 -c SOURCE-ARCHIVE.SHA256
mkdir ffprobe-corresponding-source
tar -xzf corresponding-source.tar.gz -C ffprobe-corresponding-source
cmp image-BUILD-ID ffprobe-corresponding-source/BUILD-ID
```

No command above runs the image. See [REBUILD.md](REBUILD.md) for build/install and
ABI-compatible library replacement. The notices and complete LGPL-2.1 text
are inside the image and archive. AutoMedia does not prohibit modification of
this LGPL component or reverse engineering for debugging such modifications.

## Promotion and security

1. Linux amd64 CI normal and hold must pass the release-source gate and the full
   vs slim media-header matrix. Public runtime promotion is handled separately
   by the existing explicit-release workflow.
2. At release, rebuild the probe stage fresh even if other BuildKit layers are
   reused. Use the digest of the official Debian-based Python base image and the
   signed Debian trixie main/security indexes. Record the chosen source package,
   signed release metadata, installed toolchain and source/binary checksums.
   On retry, don't overwrite an immutable tag: verify the actual previously
   pushed digest and its archive, or fail closed. Never fall back to a binary
   with a different archive.
3. Before pushing the immutable runtime pair, verify the archive hash, safe
   tar paths, Debian descriptor and whole upstream + Debian packaging
   manifests, exact installed binary hashes, matching revision and version,
   and identical normal/hold source/runtime layers. After push, anonymously
   pull both pinned references and recheck the source before catalog and
   update-pointer promotion. The JSON receipt records exact image digests and
   archive checksum, but is not needed to retrieve the embedded source.
4. Maintainers own Debian source updates. Watch [Debian Security Tracker:
   ffmpeg](https://security-tracker.debian.org/tracker/source-package/ffmpeg)
   and [Debian advisories](https://www.debian.org/security/). The release builder
   refreshes the signed package candidate instead of relying on stale cache.
   On a security update affecting this configuration, rebuild and run the
   matrix under a new patch version; don't mutate an already-published tag.
   A fresh signed build picks up packaged fixes, not undiscovered CVEs or
   vulnerabilities without a Debian fix. There is no unattended release timer.

Source-distribution and replaceable LGPL shared-library design follow our
reading of [LGPL 2.1 §§4, 6](https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html)
and the [FFmpeg compliance guidance](https://ffmpeg.org/legal.html). This is
engineering documentation, not a legal opinion or a guarantee about all
jurisdictions. Review redistribution if the configuration, combination of
libraries, availability of the source layer, or recipient terms change.
