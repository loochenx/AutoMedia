#!/usr/bin/env bash
# Use two historical checkouts and a locally installed AutoMedia runtime image.
set -euo pipefail
: "${1:?usage: run.sh stable-checkout preview-checkout local-image}"
: "${2:?missing preview checkout}"
: "${3:?missing local application image}"
stable_checkout=$(realpath "$1")
preview_checkout=$(realpath "$2")
base_image=$3
project_root=$PWD
scripts="$project_root/tools/episode_cutover_acceptance"
mkdir -p .tmp/episode-cutover
expdir=$(mktemp -d "$PWD/.tmp/episode-cutover/accept.XXXXXX")
echo "Acceptance copies: $expdir"
image_prefix="automedia-cutover-$(basename "$expdir" | tr '[:upper:]' '[:lower:]')"
images=()
cleanup() {
  for tag in "${images[@]}"; do docker image rm "$tag" >/dev/null; done
}
trap cleanup EXIT

build_application() {
  local checkout=$1 variant=$2 context="$expdir/build-$2" tag="$image_prefix:$2"
  mkdir -p "$context"
  tar -C "$checkout" --exclude=__pycache__ -cf - app tools | tar -C "$context" -xf -
  cat >"$context/Dockerfile" <<'DOCKER'
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
RUN rm -rf /app/app /app/tools
COPY --chown=1000:1001 app /app/app
COPY --chown=1000:1001 tools /app/tools
USER 1000:1001
DOCKER
  if ! docker build --pull=false --network none --build-arg "BASE_IMAGE=$base_image" -t "$tag" "$context" >"$context/build.log" 2>&1; then
    cat "$context/build.log" >&2
    return 1
  fi
  images+=("$tag")
}

run_step() {
  docker run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,src=$scripts/check_copy.py,dst=/app/accept.py,readonly" \
    --mount "type=bind,src=$fixture,dst=$fixture,readonly" \
    --mount "type=bind,src=$box,dst=/data" "$image_prefix:$1" python /app/accept.py /data "$2"
}

build_application "$project_root" candidate
for variant in stable preview; do
  box="$expdir/$variant"
  fixture="$box/historical"
  mkdir -p "$fixture"
  checkout=$stable_checkout
  if [[ $variant == preview ]]; then checkout=$preview_checkout; fi
  build_application "$checkout" "$variant"
  if ! (cd "$checkout" && AUTOMEDIA_DATA_DIR="$fixture" MEDIAAUTO_DATA_DIR="$fixture" PYTHONPATH=.:tests \
    "$project_root/.venv/bin/python" "$scripts/seed_history.py" "$fixture" "$variant") >"$box/seed.log" 2>&1; then
    cat "$box/seed.log" >&2
    exit 1
  fi
  cp "$fixture/copy.sqlite" "$box/automedia.sqlite"
  echo "Upgrade from $variant"
  run_step "$variant" boot
  run_step "$variant" before
  if run_step candidate crash; then
    echo 'Expected the migration to stop mid-transaction' >&2
    exit 1
  else
    test "$?" = 73
  fi
  if run_step candidate interrupt-committed; then
    echo 'Expected the migration to stop after the database commit' >&2
    exit 1
  else
    test "$?" = 74
  fi
  run_step candidate after
  run_step candidate boot
done
