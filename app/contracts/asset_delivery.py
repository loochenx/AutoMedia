"""Frozen inputs and verified filesystem facts for asset delivery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class DeliveryRequest:
    task_id: str
    root_id: str
    relative_path: str
    frozen_cloud_root: str
    binding_version: int
    transfer_job_id: str
    expected_sha256: str
    expected_size: int


@dataclass(frozen=True, slots=True)
class DeliveryIntent:
    id: str
    root_id: str
    relative_path: str
    frozen_cloud_root: str
    binding_version: int
    prepared_change_seq: int
    base_version_id: str | None
    expected_sha256: str
    expected_size: int
    drive_id: str
    cloud_path: str
    cloud_file_id: str
    pickcode_sha256: str
    state: str


@dataclass(frozen=True, slots=True)
class FileVerification:
    intent_id: str
    sha256: str
    size: int
    mtime_ns: int
    drive_id: str
    cloud_path: str
    pickcode_sha256: str
    verified_at: datetime


@dataclass(frozen=True, slots=True)
class OrganizerFileProof:
    id: str
    path: str
    pickcode: str


@dataclass(frozen=True, slots=True)
class OrganizerProof:
    schema: int
    transfer_job_id: str
    source: OrganizerFileProof
    target: OrganizerFileProof
    target_folder: str
    rule: str
    decision: dict[str, Any]
