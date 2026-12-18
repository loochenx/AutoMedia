#!/usr/bin/env bash
# Stage, verify, and only then push the immutable runtime pair. CI can run the
# identical stage+verification with no registry credentials and no writes.
set -euo pipefail
: "${IMAGE:?}" "${REVISION:?}" "${VERSION:?}"
normal=automedia:release-normal
hold=automedia:release-hold
normal_tag="$IMAGE:sha-$REVISION"
hold_tag="$IMAGE:hold-$REVISION"
mode="${1:?expected check-only or push}"
[[ $mode == check-only || $mode == push ]]
[[ $REVISION =~ ^[0-9a-f]{40}$ ]]
: "${NORMAL_EXISTS:=false}" "${HOLD_EXISTS:=false}"
if [[ $NORMAL_EXISTS == true ]]; then
    docker pull --platform linux/amd64 "$normal_tag"
    docker tag "$normal_tag" "$normal"
else
    base="${FFPROBE_PYTHON_BASE:-$(tools/ffprobe_python_base.sh)}"
    docker buildx build --platform linux/amd64 --pull --no-cache-filter ffprobe-builder \
      --build-arg "AUTOMEDIA_PYTHON_BASE=$base" --build-arg "AUTOMEDIA_REVISION=$REVISION" \
      --build-arg "AUTOMEDIA_VERSION=$VERSION" --target final --load -t "$normal" .
fi
if [[ $HOLD_EXISTS == true ]]; then
    docker pull --platform linux/amd64 "$hold_tag"
    docker tag "$hold_tag" "$hold"
else
    docker build --platform linux/amd64 --build-arg "AUTOMEDIA_RUNTIME_IMAGE=$normal" \
      -f deploy/automedia-hold.Dockerfile -t "$hold" .
fi
for role in normal hold; do
    actual=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.opencontainers.image.version"}} {{index .Config.Labels "io.automedia.role"}}' "automedia:release-$role")
    test "$actual" = "$REVISION $VERSION $role"
done
python3 tools/ffprobe_release_source.py "$normal" "$hold"
if [[ $mode == push ]]; then
    if [[ $NORMAL_EXISTS != true ]]; then
        docker tag "$normal" "$normal_tag"
        docker push "$normal_tag"
    fi
    if [[ $HOLD_EXISTS != true ]]; then
        docker tag "$hold" "$hold_tag"
        docker push "$hold_tag"
    fi
fi
