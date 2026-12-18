#!/usr/bin/env bash
# Resolve the official rolling tag to immutable trusted input for this build.
set -euo pipefail
tag=docker.io/library/python:3.12-slim
digest=$(docker buildx imagetools inspect "$tag" | awk '$1=="Digest:" && !seen++ {print $2}')
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
printf '%s@%s\n' "$tag" "$digest"
