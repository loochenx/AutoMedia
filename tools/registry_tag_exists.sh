#!/usr/bin/env bash
# Only a missing manifest permits creation of an immutable release tag.
set -eu
reference=$1
if diagnostic=$(docker buildx imagetools inspect "$reference" 2>&1 >/dev/null); then
    echo true
elif [[ "$diagnostic" == "ERROR: $reference: not found" ||
        "$diagnostic" == "ERROR: failed to resolve source metadata for $reference: $reference: not found" ||
        "$diagnostic" == "ERROR: manifest unknown" ]]; then
    echo false
else
    echo "$diagnostic" >&2
    exit 1
fi
