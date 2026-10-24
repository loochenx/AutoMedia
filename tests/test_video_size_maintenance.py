import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import pytest

from app.contracts.strm import redirect_signature
from app.services.strm_video_sizes import parse_video_pointer
from app.services.video_size_maintenance import (
    MaintenancePlan,
    VideoSizeMaintenanceError,
    merge_video_size_report,
    plan_video_size_maintenance,
    validate_current_video_sizes,
)
from app.services.video_size_publication import entry_validity

KEY = b"video-size-maintenance-signing-key-32-bytes"
DRIVES = {"drive-a"}


def strm_bytes(path: str, pickcode: str, drive_id: str = "drive-a") -> bytes:
    signature = redirect_signature(path, pickcode, drive_id, KEY)
    query = urlencode(
        {"path": path, "pickcode": pickcode, "driveId": drive_id, "sig": signature}
    )
    return f"http://127.0.0.1:11580/redirect?{query}".encode()


def write_strm(root: Path, ref: str, path: str, pickcode: str) -> bytes:
    raw = strm_bytes(path, pickcode)
    target = root / ref
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return raw


def entry(root: Path, ref: str, video_size: int = 10_000) -> dict:
    target = root / ref
    raw = target.read_bytes()
    pointer = parse_video_pointer(raw, KEY, frozenset(DRIVES))
    identity = hashlib.sha256(
        (pointer.drive_id + "\x00" + pointer.pickcode).encode()
    ).hexdigest()
    return {
        "ref": ref,
        "strm_sha256": hashlib.sha256(raw).hexdigest(),
        "cloud_identity_digest": identity,
        "strm_size_bytes": len(raw),
        "video_size_bytes": video_size,
        "mtime": target.stat().st_mtime_ns // 1_000_000_000,
    }


def interval(observed: datetime, expires: datetime) -> dict[str, str]:
    return {"observed_at": observed.isoformat(), "expires_at": expires.isoformat()}


def full_report(
    root: Path,
    entries: list[dict],
    times: dict[str, dict[str, str]] | None,
    *,
    job_id: str | None = None,
    source_job_ids: list[str] | None = None,
) -> dict:
    if times:
        observed = min(datetime.fromisoformat(item["observed_at"]) for item in times.values())
        expires = min(datetime.fromisoformat(item["expires_at"]) for item in times.values())
    else:
        observed = datetime(2026, 10, 1, tzinfo=timezone.utc)
        expires = observed + timedelta(days=30)
    result = {
        "schema": 1,
        "root": str(root.absolute()),
        "observed_at": observed.isoformat(),
        "expires_at": expires.isoformat(),
        "scope": "full",
        "scope_complete": True,
        "selected_refs": None,
        "complete": True,
        "entries": entries,
        "issues": [],
    }
    if times is not None:
        result["entry_times"] = times
    if job_id is not None:
        result["job_id"] = job_id
    if source_job_ids is not None:
        result["source_job_ids"] = source_job_ids
    return result


def selected_report(root: Path, entries: list[dict], times: dict[str, dict[str, str]]) -> dict:
    observed = min(datetime.fromisoformat(item["observed_at"]) for item in times.values())
    expires = min(datetime.fromisoformat(item["expires_at"]) for item in times.values())
    return {
        "schema": 1,
        "root": str(root.absolute()),
        "observed_at": observed.isoformat(),
        "expires_at": expires.isoformat(),
        "scope": "selected",
        "scope_complete": True,
        "selected_refs": sorted(item["ref"] for item in entries),
        "complete": False,
        "entries": entries,
        "entry_times": times,
        "issues": [],
        "job_id": str(uuid.uuid4()),
    }


def context() -> dict:
    return {
        "root_id": "media-root",
        "binding_version": 2,
        "job_id": str(uuid.uuid4()),
        "account_context": {"drive-a": "a" * 64},
    }


def test_plan_selects_missing_changed_and_near_expiry_while_retaining_valid(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    for ref in ("missing.strm", "changed.strm", "near.strm", "retained.strm"):
        write_strm(tmp_path, ref, f"/Media/{ref}.mkv", f"pc-{ref[:-5]}")
    previous_entries = [entry(tmp_path, ref) for ref in ("changed.strm", "near.strm", "retained.strm")]
    previous_entries[0]["strm_sha256"] = "0" * 64
    retired_entry = dict(previous_entries[-1], ref="retired.strm")
    previous_entries.append(retired_entry)
    observed = now - timedelta(days=1)
    times = {
        "changed.strm": interval(observed, now + timedelta(days=20)),
        "near.strm": interval(observed, now + timedelta(days=6)),
        "retained.strm": interval(observed, now + timedelta(days=20)),
        "retired.strm": interval(observed, now + timedelta(days=20)),
    }
    previous_job = str(uuid.uuid4())
    report = full_report(tmp_path, previous_entries, times, job_id=previous_job)

    plan = plan_video_size_maintenance(
        tmp_path,
        KEY,
        DRIVES,
        report,
        now=now,
        confirmed_retirements={"retired.strm"},
    )

    assert plan.selected_refs == {"missing.strm", "changed.strm", "near.strm"}
    assert plan.current_refs == {
        "missing.strm",
        "changed.strm",
        "near.strm",
        "retained.strm",
    }
    assert plan.retired_refs == {"retired.strm"}
    assert [item["ref"] for item in plan.retained_entries] == ["retained.strm"]
    assert plan.retained_times == {"retained.strm": times["retained.strm"]}
    assert plan.source_job_ids == (previous_job,)


def test_plan_renew_all_and_legacy_global_time(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    report = full_report(tmp_path, [entry(tmp_path, "a.strm")], None)

    retained = plan_video_size_maintenance(tmp_path, KEY, DRIVES, report, now=now)
    assert retained.selected_refs == frozenset()
    assert retained.retained_times["a.strm"] == {
        "observed_at": report["observed_at"],
        "expires_at": report["expires_at"],
    }

    renewed = plan_video_size_maintenance(
        tmp_path, KEY, DRIVES, report, now=now, renew_all=True
    )
    assert renewed.selected_refs == {"a.strm"}
    assert renewed.retained_entries == ()


def test_delivery_renewal_only_recollects_its_exact_file_and_keeps_other_times(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    for ref in ('delivered.strm', 'existing.strm'):
        write_strm(tmp_path, ref, '/Media/'+ref+'.mkv', 'pc-'+ref[:-5])
    report = full_report(tmp_path, [entry(tmp_path,ref) for ref in ('delivered.strm','existing.strm')], None)
    plan = plan_video_size_maintenance(tmp_path, KEY, DRIVES, report, now=now, renew_refs={'delivered.strm'})
    assert plan.selected_refs == {'delivered.strm'}
    assert [e['ref'] for e in plan.retained_entries] == ['existing.strm']
    assert plan.retained_times['existing.strm'] == {'observed_at':report['observed_at'],'expires_at':report['expires_at']}
    with pytest.raises(VideoSizeMaintenanceError, match='maintenance_renewal_target_missing'):
        plan_video_size_maintenance(tmp_path, KEY, DRIVES, report, now=now, renew_refs={'absent.strm'})


def test_plan_requires_exact_retirement_confirmation(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    write_strm(tmp_path, "kept.strm", "/Media/kept.mkv", "pc-kept")
    retired = dict(entry(tmp_path, "kept.strm"), ref="retired.strm")
    observed = now - timedelta(days=1)
    times = {"retired.strm": interval(observed, now + timedelta(days=20))}
    report = full_report(tmp_path, [retired], times)

    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_retirement_unconfirmed"):
        plan_video_size_maintenance(tmp_path, KEY, DRIVES, report, now=now)
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_retirements_invalid"):
        plan_video_size_maintenance(
            tmp_path,
            KEY,
            DRIVES,
            report,
            now=now,
            confirmed_retirements={"retired.strm", "not-in-report.strm"},
        )


def test_missing_root_and_partial_scan_are_not_treated_as_retirements(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    missing = tmp_path / "missing-root"
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_scan_incomplete"):
        plan_video_size_maintenance(missing, KEY, DRIVES, None, now=now)

    target = tmp_path / "target"
    target.mkdir()
    (target / "bad.strm").symlink_to(tmp_path / "outside.strm")
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_scan_incomplete"):
        plan_video_size_maintenance(target, KEY, DRIVES, None, now=now)


def test_empty_scope_is_explicitly_rejected(tmp_path):
    with pytest.raises(VideoSizeMaintenanceError, match="scope_empty"):
        plan_video_size_maintenance(
            tmp_path,
            KEY,
            DRIVES,
            None,
            now=datetime(2026, 10, 17, tzinfo=timezone.utc),
        )


def test_confirmed_retirement_of_every_entry_still_rejects_empty_scope(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    write_strm(tmp_path, "last.strm", "/Media/last.mkv", "pc-last")
    observed = now - timedelta(days=1)
    report = full_report(
        tmp_path,
        [entry(tmp_path, "last.strm")],
        {"last.strm": interval(observed, now + timedelta(days=20))},
    )
    (tmp_path / "last.strm").unlink()

    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_retirement_unconfirmed"):
        plan_video_size_maintenance(tmp_path, KEY, DRIVES, report, now=now)
    with pytest.raises(VideoSizeMaintenanceError, match="scope_empty"):
        plan_video_size_maintenance(
            tmp_path,
            KEY,
            DRIVES,
            report,
            now=now,
            confirmed_retirements={"last.strm"},
        )


def test_merge_selected_report_preserves_old_times_and_builds_full_report(tmp_path):
    old_observed = datetime(2026, 10, 1, tzinfo=timezone.utc)
    old_expires = datetime(2026, 10, 25, tzinfo=timezone.utc)
    new_observed = datetime(2026, 10, 17, tzinfo=timezone.utc)
    new_expires = new_observed + timedelta(days=30)
    write_strm(tmp_path, "selected.strm", "/Media/selected.mkv", "pc-selected")
    write_strm(tmp_path, "retained.strm", "/Media/retained.mkv", "pc-retained")
    retained_entry = entry(tmp_path, "retained.strm")
    selected_entry = entry(tmp_path, "selected.strm")
    retained_time = interval(old_observed, old_expires)
    selected_time = interval(new_observed, new_expires)
    previous_job = str(uuid.uuid4())
    plan = MaintenancePlan(
        root=str(tmp_path.absolute()),
        selected_refs=frozenset({"selected.strm"}),
        retired_refs=frozenset(),
        current_refs=frozenset({"selected.strm", "retained.strm"}),
        retained_entries=(retained_entry,),
        retained_times={"retained.strm": retained_time},
        source_job_ids=(previous_job,),
    )
    collected = selected_report(
        tmp_path,
        [selected_entry],
        {"selected.strm": selected_time},
    )
    merge_context = context()

    merged = merge_video_size_report(plan, collected, context=merge_context)

    assert merged["complete"] is True
    assert merged["scope"] == "full"
    assert merged["scope_complete"] is True
    assert merged["selected_refs"] is None
    assert [item["ref"] for item in merged["entries"]] == [
        "retained.strm",
        "selected.strm",
    ]
    assert merged["entry_times"]["retained.strm"] == retained_time
    assert merged["observed_at"] == old_observed.isoformat()
    assert merged["expires_at"] == old_expires.isoformat()
    assert merged["source_job_ids"][-1] == merge_context["job_id"]
    assert previous_job in merged["source_job_ids"]
    assert entry_validity(merged, required=True)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda report: report.update(scope_complete=False),
        lambda report: report.update(selected_refs=["other.strm"]),
        lambda report: report.update(issues=[{"ref": ".", "reason": "scan"}]),
        lambda report: report["entries"].append(dict(report["entries"][0])),
    ],
)
def test_merge_rejects_inexact_or_incomplete_selected_report(tmp_path, mutation):
    observed = datetime(2026, 10, 17, tzinfo=timezone.utc)
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    selected_entry = entry(tmp_path, "a.strm")
    report = selected_report(
        tmp_path,
        [selected_entry],
        {"a.strm": interval(observed, observed + timedelta(days=30))},
    )
    plan = MaintenancePlan(
        str(tmp_path.absolute()),
        frozenset({"a.strm"}),
        frozenset(),
        frozenset({"a.strm"}),
        (),
        {},
        (),
    )
    mutation(report)
    with pytest.raises(VideoSizeMaintenanceError):
        merge_video_size_report(plan, report, context=context())


def test_merge_accepts_only_genuinely_complete_full_collection(tmp_path):
    observed = datetime(2026, 10, 17, tzinfo=timezone.utc)
    for ref in ("a.strm", "b.strm"):
        write_strm(tmp_path, ref, f"/Media/{ref}.mkv", f"pc-{ref[0]}")
    entries = [entry(tmp_path, ref) for ref in ("a.strm", "b.strm")]
    times = {
        ref: interval(observed, observed + timedelta(days=30))
        for ref in ("a.strm", "b.strm")
    }
    plan = MaintenancePlan(
        str(tmp_path.absolute()),
        frozenset({"a.strm"}),
        frozenset(),
        frozenset({"a.strm", "b.strm"}),
        (entries[1],),
        {"b.strm": times["b.strm"]},
        (),
    )
    collected = full_report(tmp_path, entries, times, job_id=str(uuid.uuid4()))
    merged = merge_video_size_report(plan, collected, context=context())
    assert {item["ref"] for item in merged["entries"]} == {"a.strm", "b.strm"}

    collected["complete"] = False
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_collection_invalid"):
        merge_video_size_report(plan, collected, context=context())


def test_validate_current_detects_same_size_and_mtime_replacement(tmp_path):
    target = tmp_path / "a.strm"
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    original_stat = target.stat()
    observed = datetime(2026, 10, 17, tzinfo=timezone.utc)
    current_entry = entry(tmp_path, "a.strm")
    report = full_report(
        tmp_path,
        [current_entry],
        {"a.strm": interval(observed, observed + timedelta(days=30))},
    )
    validate_current_video_sizes(tmp_path, KEY, DRIVES, report)

    replacement = strm_bytes("/Media/b.mkv", "pc-b")
    assert len(replacement) == original_stat.st_size
    target.write_bytes(replacement)
    os.utime(target, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_current_changed"):
        validate_current_video_sizes(tmp_path, KEY, DRIVES, report)


def test_validate_current_rejects_addition_and_symlink(tmp_path):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    observed = datetime(2026, 10, 17, tzinfo=timezone.utc)
    report = full_report(
        tmp_path,
        [entry(tmp_path, "a.strm")],
        {"a.strm": interval(observed, observed + timedelta(days=30))},
    )
    write_strm(tmp_path, "new.strm", "/Media/new.mkv", "pc-new")
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_current_changed"):
        validate_current_video_sizes(tmp_path, KEY, DRIVES, report)

    (tmp_path / "link.strm").symlink_to(tmp_path / "a.strm")
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_scan_incomplete"):
        validate_current_video_sizes(tmp_path, KEY, DRIVES, report)


def test_source_job_history_is_uuid_only_and_bounded(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    times = {"a.strm": interval(now - timedelta(days=1), now + timedelta(days=20))}
    report = full_report(
        tmp_path,
        [entry(tmp_path, "a.strm")],
        times,
        source_job_ids=[str(uuid.uuid4()) for _ in range(101)],
    )
    with pytest.raises(VideoSizeMaintenanceError, match="maintenance_source_jobs_invalid"):
        plan_video_size_maintenance(tmp_path, KEY, DRIVES, report, now=now)

    old_jobs = tuple(str(uuid.uuid4()) for _ in range(100))
    current_entry = entry(tmp_path, "a.strm")
    plan = MaintenancePlan(
        str(tmp_path.absolute()),
        frozenset({"a.strm"}),
        frozenset(),
        frozenset({"a.strm"}),
        (),
        {},
        old_jobs,
    )
    collected = selected_report(tmp_path, [current_entry], times)
    merge_context = context()
    merged = merge_video_size_report(plan, collected, context=merge_context)
    assert len(merged["source_job_ids"]) == 100
    assert old_jobs[0] not in merged["source_job_ids"]
    assert merge_context["job_id"] == merged["source_job_ids"][-1]


def test_real_tree_replace_rename_delete_and_renew_require_new_evidence(tmp_path):
    now = datetime(2026, 10, 19, tzinfo=timezone.utc)
    refs = ('replace.strm', 'rename.strm', 'delete.strm', 'renew.strm', 'keep.strm')
    for ref in refs:
        write_strm(tmp_path, ref, '/Media/'+ref+'.mkv', 'pc-'+Path(ref).stem)
    observed = now - timedelta(days=20)
    times = {ref: interval(observed, now + timedelta(days=2 if ref=='renew.strm' else 10)) for ref in refs}
    previous = full_report(tmp_path, [entry(tmp_path, ref) for ref in refs], times)
    write_strm(tmp_path, 'replace.strm', '/Media/better.mkv', 'pc-better')
    (tmp_path/'rename.strm').rename(tmp_path/'renamed.strm')
    (tmp_path/'delete.strm').unlink()
    # Disappearance alone must not authorize retirement of evidence.
    with pytest.raises(VideoSizeMaintenanceError, match='maintenance_retirement_unconfirmed'):
        plan_video_size_maintenance(tmp_path, KEY, DRIVES, previous, now=now)
    plan = plan_video_size_maintenance(tmp_path, KEY, DRIVES, previous, now=now,
        confirmed_retirements={'rename.strm','delete.strm'})
    assert plan.selected_refs == {'replace.strm','renamed.strm','renew.strm'}
    assert [row['ref'] for row in plan.retained_entries] == ['keep.strm']
    assert plan.retained_times == {'keep.strm':times['keep.strm']}
    assert plan.retired_refs == {'rename.strm','delete.strm'}
    # Planning never extends old expiry or fabricates replacement/renewal data.
    assert previous['entry_times'] == times
    assert not any(row['ref']=='renew.strm' for row in plan.retained_entries)
