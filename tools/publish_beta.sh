#!/usr/bin/env bash
# Run on the dedicated, disposable linux/amd64 beta publishing VM.
set -euo pipefail
if [[ $# != 1 ]]; then
    echo 'Usage: tools/publish_beta.sh /absolute/path/to/read-only-registry-config.json' >&2
    exit 2
fi
reader_config=$(realpath -e "$1")
cd "$(git rev-parse --show-toplevel)"
if systemd-detect-virt --container --quiet; then echo "Use a disposable VM, not a container." >&2; exit 1; fi
systemd-detect-virt --vm --quiet || { echo 'Use a disposable virtual machine.' >&2; exit 1; }
[[ -z ${DOCKER_HOST:-} && ${DOCKER_CONTEXT:-default} == default && $(uname -m) == x86_64 ]]
export DOCKER_CONTEXT=default
[[ $(docker context inspect default --format '{{.Endpoints.docker.Host}}') == unix:///var/run/docker.sock ]]
exec 9>"$(git rev-parse --git-path publish-beta.lock)"
flock -n 9 || { echo 'Beta publication already running.' >&2; exit 1; }
[[ -z $(docker ps -aq) && -z $(git status --porcelain) ]] || { echo 'Require an empty Docker daemon and clean checkout.' >&2; exit 1; }
revision=$(git rev-parse HEAD)
image=$(python3 -c 'from tools.release_catalog import REPOSITORY; print(REPOSITORY)')
base_version="v$(python3 -c 'from app.version import VERSION; print(VERSION)')"
version="${base_version}-beta.${revision:0:12}"
stable_exists=$(tools/registry_tag_exists.sh "$image:$base_version")
if [[ $stable_exists != false ]]; then
    echo "Stable release $base_version is already published; bump VERSION before publishing a beta." >&2
    exit 1
fi
sha_exists=$(tools/registry_tag_exists.sh "$image:beta-sha-$revision")
hold_exists=$(tools/registry_tag_exists.sh "$image:beta-hold-$revision")
relay_exists=$(tools/registry_tag_exists.sh "$image:beta-relay-$revision")
updater_exists=$(tools/registry_tag_exists.sh "$image:beta-updater-$revision")
catalog_ref="$image:release-beta-$revision"
catalog_exists=$(tools/registry_tag_exists.sh "$catalog_ref")
if [[ $sha_exists == false && ($hold_exists == true || $relay_exists == true || $updater_exists == true || $catalog_exists == true) ]]; then
    echo "Derived beta tags or catalog already exist without beta-sha-$revision; refusing to mix immutable tags." >&2
    exit 1
fi
mkdir -p .tmp
stage=$(mktemp -d -p .tmp beta-release-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage/source" "$stage/catalog"
git archive "$revision" | tar -x -C "$stage/source"
make check
make e2e

# Use separate commit tags so publishing stable and beta from one commit is safe.
for role in sha hold relay updater; do
    reference="$image:beta-$role-$revision"
    case $role in
        sha) exists=$sha_exists ;;
        hold) exists=$hold_exists ;;
        relay) exists=$relay_exists ;;
        updater) exists=$updater_exists ;;
    esac
    if [[ $exists == false ]]; then
        case $role in
            sha) args=(-f "$stage/source/Dockerfile" --build-arg "AUTOMEDIA_REVISION=$revision" --build-arg "AUTOMEDIA_VERSION=$version") ;;
            hold) args=(-f "$stage/source/deploy/automedia-hold.Dockerfile") ;;
            relay) args=(-f "$stage/source/deploy/drivemby-size-relay.Dockerfile") ;;
            updater) args=(-f "$stage/source/deploy/update-controller.Dockerfile") ;;
        esac
        if [[ $role != sha ]]; then args+=(--build-arg "AUTOMEDIA_RUNTIME_IMAGE=$normal_digest"); fi
        docker buildx build --builder default --platform linux/amd64 --push "${args[@]}" -t "$reference" "$stage/source"
    fi
    docker pull "$reference"
    actual=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$reference")
    [[ $actual == "$version $revision" ]] || { echo "Unexpected labels on $reference" >&2; exit 1; }
    if [[ $role == sha ]]; then
        normal_digest=$(PYTHONPATH=tools python3 -c 'from publish_release_set import resolve; import sys; print(resolve(sys.argv[1]))' "$reference")
    fi
done

python3 tools/publish_release_set.py --beta --revision "$revision" --output "$stage/catalog/release-set.json"
if [[ $catalog_exists == false ]]; then
    docker buildx build --builder default --platform linux/amd64 --push -f "$stage/source/deploy/release-catalog.Dockerfile" \
        --build-arg "AUTOMEDIA_RUNTIME_IMAGE=$normal_digest" --build-arg "AUTOMEDIA_REVISION=$revision" -t "$catalog_ref" "$stage/catalog"
fi
catalog_digest=$(PYTHONPATH=tools python3 -c 'from publish_release_set import resolve; import sys; print(resolve(sys.argv[1]))' "$catalog_ref")
docker pull "$catalog_digest"
catalog_labels=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "io.automedia.role"}}' "$catalog_digest")
[[ $catalog_labels == "$revision catalog" ]] || { echo "Unexpected catalog labels" >&2; exit 1; }
container=$(docker create --network none --entrypoint /not-executed "$catalog_digest")
trap 'docker rm -f "$container" >/dev/null 2>&1 || true; rm -rf -- "$stage"' EXIT
docker cp "$container:/release-set.json" "$stage/published.json"
cmp "$stage/catalog/release-set.json" "$stage/published.json"
docker rm "$container" >/dev/null
trap 'rm -rf -- "$stage"' EXIT
mkdir -p "output/beta-$revision"
sudo python3 tools/suite_integration.py --disposable-beta-vm --catalog "$stage/published.json" \
    --browser "$(command -v node)" "$(cd WebFrontend && node -p "require('playwright').chromium.executablePath()")" \
    --registry-config "$reader_config" --output "output/beta-$revision/acceptance.json"
docker buildx imagetools create --prefer-index=false -t "$image:release-beta" "$catalog_digest"
