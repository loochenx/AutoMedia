#!/bin/sh
# Executed only in a disposable Docker build stage; not a runtime downloader.
set -eu
export LC_ALL=C DEBIAN_FRONTEND=noninteractive
. /etc/os-release
test "$ID:$VERSION_CODENAME" = "debian:trixie"
sources=/etc/apt/sources.list.d/debian.sources
# Debian 13 transitioned from .gpg to .pgp; both are distribution keyrings.
awk '$1 == "Signed-By:" {n++; if ($2 !~ /^\/usr\/share\/keyrings\/debian-archive-keyring\.(pgp|gpg)$/ || NF != 2) bad=1}
     END {if (!n || bad) exit 1}' "$sources" || { echo "Unexpected Debian archive keyring" >&2; exit 1; }
sed -i 's/^Types: deb$/Types: deb deb-src/' "$sources"
apt-get update
apt-get install -y --no-install-recommends build-essential dpkg-dev xz-utils nasm pkg-config zlib1g-dev patch
binary_version=$(apt-cache policy ffmpeg | awk '/Candidate:/ {print $2}')
test -n "$binary_version" && test "$binary_version" != "(none)"
version=$(apt-cache show "ffmpeg=$binary_version" | sed -n 's/^Source: ffmpeg (\([^)]*\)).*$/\1/p' | head -n 1)
version=${version:-$binary_version}
mkdir -p /source-artifact /build /runtime/usr/local/bin /runtime/usr/local/lib
cd /source-artifact
if [ -n "${FFPROBE_REPLAY_SOURCE:-}" ]; then
  (cd "$FFPROBE_REPLAY_SOURCE" && sha256sum -c SOURCE.SHA256)
  cp "$FFPROBE_REPLAY_SOURCE"/ffmpeg_* .
else
  apt-get source --only-source --download-only "ffmpeg=$version"
fi
sha256sum ffmpeg_* > SOURCE.SHA256
dpkg-source -x ./ffmpeg_*.dsc /build/ffmpeg
cd /build/ffmpeg
if [ -n "${FFPROBE_REPLAY_SOURCE:-}" ]; then
  version=$(dpkg-parsechangelog -S Version)
else
  test "$(dpkg-parsechangelog -S Version)" = "$version"
fi
SOURCE_DATE_EPOCH=$(date -ud "$(dpkg-parsechangelog -S Date)" +%s)
export SOURCE_DATE_EPOCH
export DEB_BUILD_MAINT_OPTIONS=hardening=+all
./configure --prefix=/usr/local --enable-shared --disable-static --disable-gpl --disable-nonfree \
  --extra-cflags="$(dpkg-buildflags --get CFLAGS) $(dpkg-buildflags --get CPPFLAGS)" \
  --extra-ldflags="$(dpkg-buildflags --get LDFLAGS)" \
  --disable-version3 --disable-autodetect --disable-network --disable-doc --disable-debug \
  --disable-everything --disable-programs --enable-ffprobe --enable-small --disable-hwaccels \
  --disable-avdevice --disable-avfilter --disable-postproc --disable-swscale --enable-swresample \
  --enable-protocol=pipe --enable-demuxer=mov,matroska --enable-zlib \
  --enable-decoder=h264,hevc,av1,vp9,mpeg4,mpeg2video,mjpeg,png,aac,ac3,eac3,dca,truehd,flac,opus,mp3,vorbis,alac,pcm_s16le,pcm_s24le,pcm_s32le \
  --enable-parser=h264,hevc,av1,vp9,mpeg4video,mpegvideo,mpegaudio,aac,ac3,dca,mlp,flac,opus,vorbis
grep -qx '#define CONFIG_FFPROBE 1' config.h
grep -qx '#define CONFIG_GPL 0' config.h
grep -qx '#define CONFIG_NONFREE 0' config.h
# configure can silently disable a requested component when a dependency is
# missing. Do not ship such a partially functional probe.
for decoder in H264 HEVC AV1 VP9 MPEG4 MPEG2VIDEO MJPEG PNG AAC AC3 EAC3 DCA TRUEHD FLAC OPUS MP3 VORBIS ALAC PCM_S16LE PCM_S24LE PCM_S32LE; do
  grep -qx "#define CONFIG_${decoder}_DECODER 1" config_components.h
done
for parser in H264 HEVC AV1 VP9 MPEG4VIDEO MPEGVIDEO MPEGAUDIO AAC AC3 DCA MLP FLAC OPUS VORBIS; do
  grep -qx "#define CONFIG_${parser}_PARSER 1" config_components.h
done
make -j"$(nproc)"
make DESTDIR=/stage install
cp /stage/usr/local/bin/ffprobe /runtime/usr/local/bin/
cp -a /stage/usr/local/lib/*.so.[0-9]* /runtime/usr/local/lib/
doc=/runtime/usr/share/doc/automedia-ffprobe
mkdir -p "$doc"
cp COPYING.LGPLv2.1 LICENSE.md "$doc/"
cp debian/copyright "$doc/debian-copyright"
cp /recipe/build.sh /recipe/REBUILD.md /source-artifact/
cp /source-artifact/SOURCE.SHA256 "$doc/"
LD_LIBRARY_PATH=/runtime/usr/local/lib /runtime/usr/local/bin/ffprobe -version > "$doc/configuration.txt"
{
  printf 'source=Debian ffmpeg %s\nsuite=%s\n' "$version" "$VERSION_CODENAME"
  cat "$doc/SOURCE.SHA256"
  cd /runtime
  find usr/local -type f -print0 | sort -z | xargs -0 sha256sum
} > "$doc/BUILD-ID"
cp "$doc/BUILD-ID" "$doc/configuration.txt" /source-artifact/
# A source-identity record for custom shared objects not owned by dpkg.
python - "$version" "$doc" <<'PY'
import hashlib, json, pathlib, sys
version, doc = sys.argv[1], pathlib.Path(sys.argv[2])
hashes = {line.split()[1]:line.split()[0] for line in (doc/'SOURCE.SHA256').read_text().splitlines()}
dsc, = [(name, digest) for name,digest in hashes.items() if name.endswith('.dsc')]
p = {'type':'library','name':'ffmpeg','version':version,'scope':'required',
     'licenses':[{'license':{'id':'LGPL-2.1-or-later'}}],
     'externalReferences':[{'type':'distribution','url':f'https://snapshot.debian.org/package/ffmpeg/{version.replace(":", "%3A")}/',
                            'hashes':[{'alg':'SHA-256','content':dsc[1]}],'comment':dsc[0]}]}
doc.joinpath('component.cdx.json').write_text(json.dumps({'bomFormat':'CycloneDX','specVersion':'1.5','version':1,'components':[p]},indent=2)+'\n')
PY
cp "$doc/component.cdx.json" /source-artifact/

dpkg-query -W -f='${binary:Package}\t${Version}\n' | sort > /source-artifact/TOOLCHAIN.tsv
printf 'base=%s\narchitecture=%s\nsource_version=%s\ndebian_binary_candidate=%s\nsource_date_epoch=%s\n' \
  "${AUTOMEDIA_PYTHON_BASE:-unknown}" "$(dpkg --print-architecture)" "$version" "$binary_version" "$SOURCE_DATE_EPOCH" \
  > /source-artifact/BUILD-ENV
cp "$sources" /source-artifact/debian.sources
cp "$doc/COPYING.LGPLv2.1" "$doc/LICENSE.md" "$doc/debian-copyright" /source-artifact/
if [ -z "${FFPROBE_REPLAY_SOURCE:-}" ]; then
  for index in /var/lib/apt/lists/*_InRelease; do
    test -f "$index"
    cp "$index" "/source-artifact/$(basename "$index")"
  done
fi
mkdir -p /source-layer
tar --sort=name --mtime="@$SOURCE_DATE_EPOCH" --owner=0 --group=0 --numeric-owner \
  --mode='u=rwX,go=rX' -C /source-artifact -cf /source-layer/source.tar .
gzip -n -9 -c /source-layer/source.tar > /source-layer/corresponding-source.tar.gz
rm /source-layer/source.tar
(cd /source-layer && sha256sum corresponding-source.tar.gz > SOURCE-ARCHIVE.SHA256)
