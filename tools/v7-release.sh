#!/usr/bin/env bash
# Read-only release preflight. No registry credentials, pushes or tag creation.
set -euo pipefail

tag=${1:?expected a version tag}
number='(0|[1-9][0-9]*)'
if [[ ! $tag =~ ^v7\.$number\.$number(-(alpha|beta|rc)\.$number)?$ || ${#tag} -gt 128 ]]; then
  echo "Expected v7.x.y or v7.x.y-{alpha,beta,rc}.N" >&2
  exit 1
fi

revision=$(git rev-parse HEAD)
if [[ $(git rev-parse --verify "refs/tags/$tag^{commit}") != "$revision" ]] ||
   ! git merge-base --is-ancestor "$revision" refs/remotes/origin/main; then
  echo "The tag must point to this commit on origin/main" >&2
  exit 1
fi
if [[ $tag == *-* ]]; then
  prerelease=true
else
  prerelease=false
  # Never move stable aliases back to an older release on a rerun.
  newest=$(git tag --sort=-version:refname -l 'v7.*' | grep -E '^v7\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$' | sed -n '1p')
  if [[ $newest != "$tag" ]]; then
    echo "A newer stable tag exists: $newest" >&2
    exit 1
  fi
fi
printf 'tag=%s\nversion=%s\nprerelease=%s\n' "$tag" "${tag#v}" "$prerelease"
