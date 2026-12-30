#!/usr/bin/env bash
# Run on the isolated Linux CI worker, never against the installed NAS.
set -euo pipefail
: "${EXPECTED_VERSION:?missing version}"
image=automedia-v7-smoke:test
# Hot updates read the last two OCI layers. Reject a packaging change that
# would break application-layer downloads before publishing the version.
docker image save "$image" -o .tmp/v7-image.tar
python3 - <<'PY_IMAGE'
import json, re, tarfile
with tarfile.open(".tmp/v7-image.tar") as image:
    manifest, = json.load(image.extractfile("manifest.json"))
    cfg = json.load(image.extractfile(manifest["Config"]))["config"]
    assert cfg["Entrypoint"] == ["/usr/local/bin/automedia", "--supervise"]
    assert cfg["Labels"]["io.automedia.layers"] == "go-web-v1"
    # Hardcoded image defaults otherwise masquerade as operator-supplied
    # configuration during the one-time application settings bootstrap.
    business_env = {"AUTOMEDIA_CLOUD_MEDIA_ROOT", "AUTOMEDIA_CLOUD_TEMP_ROOT",
                    "AUTOMEDIA_CLOUD_RECYCLE_ROOT", "AUTOMEDIA_LOCAL_STRM_ROOT",
                    "AUTOMEDIA_PAN115_UA", "AUTOMEDIA_PAN115_COOKIE"}
    assert business_env.isdisjoint(e.partition("=")[0] for e in cfg.get("Env", []))
    for key in ("runtime", "backend"):
        assert re.fullmatch("[a-f0-9]{64}", cfg["Labels"]["io.automedia." + key])
    for name, target in zip(manifest["Layers"][-2:], ("usr/local/bin/automedia", "app/WebFrontend/dist/index.html")):
        with tarfile.open(fileobj=image.extractfile(name), mode="r|*") as layer:
            files = [item.name for item in layer if item.isfile()]
            assert target in files, (target, files[:4])
PY_IMAGE
assets=.tmp/release-assets
mkdir -p "$assets"
for arch in amd64 arm64; do
  for name in automedia automedia-migrate; do
    binary=".tmp/nas/linux_$arch/$name"
    test -x "$binary"
    case "$arch" in
      amd64) readelf -h "$binary" | grep -q 'Machine:.*X86-64' ;;
      arm64) readelf -h "$binary" | grep -q 'Machine:.*AArch64' ;;
    esac
    cp "$binary" "$assets/$name-linux-$arch"
  done
done
(cd "$assets" && sha256sum automedia-* > SHA256SUMS.txt && sha256sum -c SHA256SUMS.txt)

# Keep the disposable test database on the runner across restarts.
root=$(mktemp -d "$PWD/.tmp/smoke.XXXXXXXX")
mkdir -p "$root/data" "$root/media"
cid=$(docker run -d -v "$root/data:/data" -v "$root/media:/media" -p 127.0.0.1::1158 -p 127.0.0.1::11580 -e AUTOMEDIA_SHADOW_MODE=true "$image")
trap 'docker logs "$cid" || true; docker rm -f "$cid" >/dev/null' EXIT
for name in automedia automedia-migrate; do
  docker cp "$cid:/usr/local/bin/$name" ".tmp/$name"
  cmp ".tmp/$name" "$assets/$name-linux-amd64"
done

check_ready() {
  export AUTOMEDIA_URL AUTOMEDIA_REDIRECT_URL
  AUTOMEDIA_URL="http://$(docker port "$cid" 1158/tcp)"
  AUTOMEDIA_REDIRECT_URL="http://$(docker port "$cid" 11580/tcp)"
  for _ in {1..30}; do
    if bash tools/v7-verify.sh; then
      docker exec "$cid" sh -ec 'test -s /data/core.db && test -s /data/runtime.db'
      return
    fi
    sleep 1
  done
  echo "Runtime readiness or version check failed" >&2
  return 1
}
check_ready
if EXPECTED_VERSION=mismatched-test-version bash tools/v7-verify.sh; then
  echo "The probe accepted a mismatched version" >&2
  exit 1
fi
before=$(stat -c %i "$root/data/core.db" "$root/data/runtime.db")
docker restart -t 30 "$cid" >/dev/null
check_ready
test "$before" = "$(stat -c %i "$root/data/core.db" "$root/data/runtime.db")"
