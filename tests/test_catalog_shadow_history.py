import json
import sqlite3

from app.services.filesystem_catalog.shadow_history import DeliveryChange, audit_published_history, delivery_window

SHA = "a" * 64
OTHER = "b" * 64
EP = "Series/Season 1/S01E01.strm"
UNTOUCHED = "Series/Season 1/S01E02.strm"


def _observation(sha):
    return json.dumps({"ownership": "managed", "status": "verified", "sha256": sha,
                       "identity": {"kind": "tv", "tmdb_id": 100, "season": 1, "episode": 1}})


def history(*, unexpected=False, maintenance=False, unknown=False, bad_digest=False):
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE asset_root (id, binding_version, change_seq, health, published_scan_id);
        CREATE TABLE asset_scan (id, root_id, status, binding_version, base_change_seq,
            started_at, finished_at, strm_count);
        CREATE TABLE local_mutation_intent (root_id, binding_version, state, prepared_change_seq);
        CREATE TABLE artifact_write_intent (root_id, binding_version, state,
            prepared_change_seq, committed_change_seq, path, expected_sha256);
        CREATE TABLE asset_scan_observation (scan_id, path, observation_json);
        INSERT INTO asset_root VALUES ('r',1,12,'healthy','new');
        INSERT INTO asset_scan VALUES ('old','r','published',1,10,
            '2026-01-01T00:00:00Z','2026-01-01T00:00:01Z',2);
        INSERT INTO asset_scan VALUES ('new','r','published',1,12,
            '2026-01-01T01:00:00Z','2026-01-01T01:00:02Z',2);
    """)
    if not unknown:
        db.execute("INSERT INTO artifact_write_intent VALUES ('r',1,'committed',11,12,?,?)",
                   (EP, OTHER if bad_digest else SHA))
    if maintenance:
        db.execute("INSERT INTO local_mutation_intent VALUES ('r',1,'applied',11)")
    db.executemany("INSERT INTO asset_scan_observation VALUES (?,?,?)", [
        ("old", EP, _observation(OTHER)), ("old", UNTOUCHED, _observation(OTHER)),
        ("new", EP, _observation(SHA)), ("new", UNTOUCHED, _observation(SHA if unexpected else OTHER)),
    ])
    db.commit()
    return db


def test_history_uses_existing_full_scan_and_validates_journal_digest():
    with history() as db:
        assert audit_published_history(db, "r") == {
            "status": "equivalent", "journalStrmCount": 1, "fullStrmCount": 2,
            "outsideJournalDifferences": 0, "journalProofMismatches": 0, "fullScanElapsedMs": 2000,
        }
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
    with history(bad_digest=True) as db:
        assert audit_published_history(db, "r")["journalProofMismatches"] == 1


def test_untouched_changes_are_detected_without_a_new_full_scan():
    with history(unexpected=True) as db:
        result = audit_published_history(db, "r")
        assert result["status"] == "different"
        assert result["outsideJournalDifferences"] == 1


def test_unknown_maintenance_and_journal_gap_fail_closed():
    with history(maintenance=True) as db:
        assert audit_published_history(db, "r")["reason"] == "unsupported_generation_window"
    with history(unknown=True) as db:
        assert audit_published_history(db, "r")["reason"] == "delivery_sequence_unproven"


def test_interleaved_delivery_has_exact_generation_coverage():
    kept, reason = delivery_window(10, 14, [
        DeliveryChange(EP, 11, 14, SHA), DeliveryChange(UNTOUCHED, 12, 13, OTHER),
    ], maintenance_changed=False)
    assert reason is None
    assert kept == {EP: SHA, UNTOUCHED: OTHER}
    _, reason = delivery_window(10, 14, [
        DeliveryChange(EP, 11, 14, SHA), DeliveryChange(UNTOUCHED, 11, 13, OTHER),
    ], maintenance_changed=False)
    assert reason == "delivery_sequence_unproven"


def test_active_job_audit_does_not_attach_evidence_from_a_newer_scan():
    with history() as db:
        assert audit_published_history(db, "r", expected_scan_id="old") == {
            "status": "fallback", "reason": "scan_generation_changed",
        }


def test_journal_scope_requires_bounded_relative_strm_paths():
    for path in ("Show/tvshow.nfo", "../other.strm", "/outside.strm", "Show//S01E01.strm",
                 "bad\0.strm", "nested/" * 64 + "S01E01.strm"):
        result = delivery_window(10, 12, [DeliveryChange(path, 11, 12, SHA)], maintenance_changed=False)
        assert result == ({}, "unbounded_shadow_scope")
