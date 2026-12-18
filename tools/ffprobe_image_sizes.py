"""Compare same-revision, same-platform gzip OCI images, without loading any layer into RAM."""

import argparse
import json
import tarfile
from pathlib import Path


def layer_map(oci_file):
    with tarfile.open(oci_file, "r:") as archive:

        def read(entry):
            file = archive.extractfile(entry)
            if file is None:
                raise ValueError(f"missing {entry}")
            return json.load(file)

        def get_descriptor(d):
            scheme, digest = d["digest"].split(":", 1)
            return read(f"blobs/{scheme}/{digest}")

        def manifests(document):
            if "manifests" in document:
                for desc in document["manifests"]:
                    yield from manifests(get_descriptor(desc))
            elif "layers" in document:
                config = get_descriptor(document["config"])
                if config.get("os") == "linux" and config.get("architecture") == "amd64":
                    yield document

        candidates = list(manifests(read("index.json")))
        if len(candidates) != 1:
            raise ValueError("expected exactly one linux/amd64 image")
        layers = candidates[0]["layers"]
        if not layers or not all(x["mediaType"].endswith(("+gzip", ".gzip")) for x in layers):
            raise ValueError("both images must be exported with gzip layer compression")
        return {x["digest"]: x["size"] for x in layers}


def compare(baseline, candidate):
    before = layer_map(baseline)
    after = layer_map(candidate)
    return {
        "reference_gzip_layer_bytes": sum(before.values()),
        "candidate_gzip_layer_bytes": sum(after.values()),
        "gzip_bytes_saved": sum(before.values()) - sum(after.values()),
        "fresh_pull_new_gzip_layer_bytes_vs_reference": sum(
            n for d, n in after.items() if d not in before
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("reference", "candidate"):
        parser.add_argument(arg, type=Path)
    for arg in ("reference_local_bytes", "candidate_local_bytes"):
        parser.add_argument(arg, type=int)
    a = parser.parse_args()
    report = compare(a.reference, a.candidate)
    report.update(
        reference_local_bytes=a.reference_local_bytes,
        candidate_local_bytes=a.candidate_local_bytes,
        local_bytes_saved=a.reference_local_bytes - a.candidate_local_bytes,
    )
    print(json.dumps(report, indent=2))
    if min(report["gzip_bytes_saved"], report["local_bytes_saved"]) <= 0:
        raise SystemExit("candidate must actually shrink on both measures")
