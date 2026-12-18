#!/usr/bin/env bash
# No registry push, release, NAS, media source, or account credentials.
set -euo pipefail
: "${GITHUB_SHA:?}" "${RUNNER_TEMP:?}" "${IMAGE_VERSION:?}" "${FFPROBE_PYTHON_BASE:?}"
fixture_dir=$(mktemp -d "$RUNNER_TEMP/ffprobe-fixtures.XXXXXX")
out="$RUNNER_TEMP/ffprobe-trial"
mkdir -p "$out"
common=(--platform linux/amd64 --provenance=false --sbom=false --target final
        --build-arg "AUTOMEDIA_PYTHON_BASE=$FFPROBE_PYTHON_BASE" --build-arg "AUTOMEDIA_REVISION=$GITHUB_SHA" --build-arg "AUTOMEDIA_VERSION=$IMAGE_VERSION")
full=(--build-arg PROBE_RUNTIME_STAGE=ffprobe-reference)
docker buildx build "${common[@]}" "${full[@]}" --load -t automedia:ffprobe-reference .
for mode in reference candidate; do
    args=()
    if [[ $mode == reference ]]; then args=("${full[@]}"); fi
    docker buildx build "${common[@]}" "${args[@]}" \
       --output "type=oci,dest=$RUNNER_TEMP/ffprobe-$mode.tar,compression=gzip,force-compression=true" .
done
ref_size=$(docker image inspect --format '{{.Size}}' automedia:ffprobe-reference)
slim_size=$(docker image inspect --format '{{.Size}}' automedia:ci)
python3 tools/ffprobe_image_sizes.py "$RUNNER_TEMP/ffprobe-reference.tar" \
   "$RUNNER_TEMP/ffprobe-candidate.tar" "$ref_size" "$slim_size" | tee "$out/sizes.json"
for role in automedia:ci automedia-hold:ci; do
    docker image inspect --format '{{json .RootFS.Layers}}' "$role" >> "$out/normal-hold-layers.txt"
    docker run --rm --network none --entrypoint /bin/sh "$role" -ec \
       'command -v ffprobe >/dev/null; if command -v ffmpeg; then exit 1; fi; ffprobe -version'
done
test "$(sort -u "$out/normal-hold-layers.txt" | wc -l)" -eq 1
docker buildx build --target ffprobe-source --platform linux/amd64 --build-arg "AUTOMEDIA_PYTHON_BASE=$FFPROBE_PYTHON_BASE" --output "type=local,dest=$out/corresponding-source" .
test -n "$(find "$out/corresponding-source" -type f -name '*.dsc' -print -quit)"
docker run --rm --network none --entrypoint cat automedia:ci \
    /usr/share/doc/automedia-ffprobe/BUILD-ID > "$out/BUILD-ID"
cmp "$out/BUILD-ID" "$out/corresponding-source/BUILD-ID"
python3 tools/ffprobe_release_source.py automedia:ci automedia-hold:ci | tee "$out/source-receipt.json"
(cd "$out/corresponding-source" && sha256sum -c SOURCE.SHA256)

{ echo '### ffprobe image trial (linux/amd64; gzip, bytes)'; echo '```json'; cat "$out/sizes.json"; echo '```'; } >> "$GITHUB_STEP_SUMMARY"

for mode in reference candidate; do
    image=automedia:ffprobe-reference
    access=rw
    if [[ $mode == candidate ]]; then image=automedia:ci; access=ro; fi
    docker run --rm --network none --read-only --tmpfs /tmp --group-add 1001 --user "$(id -u):$(id -g)" \
       -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 \
       -v "$PWD/tools/probe_compat.py:/harness/probe_compat.py:ro" \
       -v "$fixture_dir:/fixtures:$access" --entrypoint python "$image" \
       /harness/probe_compat.py "$mode" /fixtures 2>&1 | tee "$out/$mode.log"
done
cp "$fixture_dir/compat.json" "$out/compat.json"
