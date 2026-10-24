"""Narrow validation for one recoverable organizer decision."""

from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Any


class OrganizerEvidenceError(ValueError):
    pass


def encode(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def file_evidence(
    file: Any, *, path: str | None = None, name: str | None = None,
    size: int | None = None,
) -> dict[str, Any]:
    return {
        "id": file.id,
        "name": name or file.name,
        "path": path or file.path,
        "size": file.size if size is None else size,
        "pickcode": file.pickcode,
    }


def _file(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"id", "name", "path", "size", "pickcode"}:
        raise OrganizerEvidenceError("organizer_intent_invalid")
    if (
        any(not isinstance(value[key], str) or not value[key] for key in (
            "id", "name", "path", "pickcode",
        ))
        or type(value["size"]) is not int or value["size"] <= 0
        or not value["path"].startswith("/")
        or PurePosixPath(value["path"]).name != value["name"]
        or str(PurePosixPath(value["path"])) != value["path"]
    ):
        raise OrganizerEvidenceError("organizer_intent_invalid")
    return value


def validate_intent(
    value: Any, *, transfer_job_id: str, source_id: str, source_path: str,
    source_pickcode: str, rule: str,
) -> dict[str, Any]:
    """Return a strictly shaped journal bound to the current task source."""
    if not isinstance(value, dict) or set(value) != {
        "schema", "transferJobId", "source", "target", "targetFolder", "rule",
        "keptExisting", "decision", "deletions", "removed",
    }:
        raise OrganizerEvidenceError("organizer_intent_invalid")
    source = _file(value["source"])
    target = _file(value["target"])
    deletions = value["deletions"]
    removed = value["removed"]
    if not isinstance(deletions, list) or not isinstance(removed, list):
        raise OrganizerEvidenceError("organizer_intent_invalid")
    deleted_files = [_file(item) for item in deletions]
    if (
        value["schema"] != 1
        or value["transferJobId"] != transfer_job_id
        or value["rule"] != rule
        or type(value["keptExisting"]) is not bool
        or (source["id"], source["path"], source["pickcode"]) != (
            source_id, source_path, source_pickcode,
        )
        or not isinstance(value["targetFolder"], str)
        or PurePosixPath(target["path"]).parent != PurePosixPath(value["targetFolder"])
        or removed != [item["path"] for item in deleted_files]
        or len({item["id"] for item in deleted_files}) != len(deleted_files)
        or target["id"] in {item["id"] for item in deleted_files}
    ):
        raise OrganizerEvidenceError("organizer_intent_invalid")
    decision = value["decision"]
    if value["keptExisting"]:
        kept = decision.get("kept") if isinstance(decision, dict) else None
        expected_removed = [
            {
                "name": item["name"], "size": item["size"],
                "origin": "incoming" if item["id"] == source["id"] else "library",
            }
            for item in deleted_files
        ]
        if (
            source["id"] == target["id"]
            or source["id"] not in {item["id"] for item in deleted_files}
            or not isinstance(decision, dict)
            or set(decision) != {"rule", "axis", "kept", "removed"}
            or decision.get("rule") != rule
            or not isinstance(kept, dict)
            or kept != {
                "name": target["name"], "size": target["size"], "origin": "library",
            }
            or decision.get("removed") != expected_removed
        ):
            raise OrganizerEvidenceError("organizer_intent_invalid")
    else:
        expected_removed = [
            {"name": item["name"], "size": item["size"], "origin": "library"}
            for item in deleted_files
        ]
        if not deleted_files:
            invalid_decision = decision is not None
        else:
            invalid_decision = (
                not isinstance(decision, dict)
                or set(decision) != {"rule", "axis", "kept", "removed"}
                or decision.get("rule") != rule
                or decision.get("kept") != {
                    "name": source["name"], "size": source["size"], "origin": "incoming",
                }
                or decision.get("removed") != expected_removed
            )
        if (
            (target["id"], target["pickcode"], target["size"]) != (
                source["id"], source["pickcode"], source["size"],
            )
            or source["id"] in {item["id"] for item in deleted_files}
            or invalid_decision
        ):
            raise OrganizerEvidenceError("organizer_intent_invalid")
    return value


def final_result(intent: dict[str, Any]) -> dict[str, Any]:
    """Project a verified journal into the organizer's existing result shape."""
    target = intent["target"]
    result = {
        "cloudPath": target["path"],
        "fileName": target["name"],
        "targetFolder": intent["targetFolder"],
        "removed": intent["removed"],
        "decision": intent["decision"],
        "organizerIntent": intent,
    }
    if intent["keptExisting"]:
        result.update({
            "cloudFileId": target["id"],
            "pickcode": target["pickcode"],
            "keptExisting": True,
            "organizerProof": {
                "schema": 1,
                "source": {
                    key: intent["source"][key] for key in ("id", "path", "pickcode")
                },
                "target": {
                    key: target[key] for key in ("id", "path", "pickcode")
                },
                "targetFolder": intent["targetFolder"],
                "rule": intent["rule"],
                "decision": intent["decision"],
            },
        })
    return result
