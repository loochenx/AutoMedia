import copy
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services.video_size_publication import (
    SizePublicationError, SizePublicationStore, decode, encode, load_size_publication, publication_read_lock,
)


def documents(tmp_path):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    times = {'observed_at': now.isoformat(), 'expires_at': (now + timedelta(days=30)).isoformat()}
    entries = [{'ref': '电影/fixture/movie.strm', 'strm_sha256': '1' * 64,
                'cloud_identity_digest': '2' * 64, 'strm_size_bytes': 200,
                'video_size_bytes': 123456789, 'mtime': 100}]
    evidence = {'schema': 1, 'complete': True, 'scope': 'full', 'root': str(tmp_path / 'media'),
                'entries': entries, 'issues': [], 'entry_times': {entries[0]['ref']: times}, **times}
    relay = {'schema': 1, 'enabled': True, 'agent_id': 'fixture', 'drive_account_id': 'fixture',
             'agent_token_sha256': '3' * 64, 'entries': copy.deepcopy(entries),
             'entry_times': copy.deepcopy(evidence['entry_times']), **times}
    return evidence, relay


def setup_store(tmp_path):
    return SizePublicationStore(tmp_path / 'evidence' / 'active.json')


def test_atomic_generation_is_shared_by_both_readers_and_candidate_is_private(tmp_path):
    store = setup_store(tmp_path)
    evidence, relay = documents(tmp_path)
    candidate = store.prepare(evidence, relay)
    assert not store.active_path.exists()
    bundle = store.active_path.parent / 'generations' / (candidate.generation + '.json')
    assert bundle.stat().st_mode & 0o777 == 0o600
    assert bundle.parent.stat().st_mode & 0o777 == 0o700
    assert hashlib.sha256(bundle.read_bytes()).hexdigest() == candidate.bundle_sha256
    checked = []
    assert store.activate(candidate, None, validate=lambda: checked.append(True)) == candidate.pointer_sha256
    app = load_size_publication(store.active_path, 'evidence')
    agent = load_size_publication(store.active_path, 'relay')
    assert checked == [True] and app.revision == agent.revision == candidate
    assert app.manifest == evidence and agent.manifest == relay


def test_stale_publisher_cannot_replace_newer_generation(tmp_path):
    store = setup_store(tmp_path)
    evidence, relay = documents(tmp_path)
    first, second = store.prepare(evidence, relay), store.prepare(evidence, relay)
    store.activate(first, None, validate=lambda: None)
    with pytest.raises(SizePublicationError, match='size_publication_conflict'):
        store.activate(second, None, validate=lambda: pytest.fail('stale candidate validation'))
    assert load_size_publication(store.active_path, 'relay').revision == first


def test_validation_failure_keeps_old_pointer_and_abandoned_candidate(tmp_path):
    store = setup_store(tmp_path)
    evidence, relay = documents(tmp_path)
    first = store.prepare(evidence, relay)
    store.activate(first, None, validate=lambda: None)
    second = store.prepare(evidence, relay)

    def fail():
        raise ValueError('fixture_validation_failed')

    with pytest.raises(ValueError, match='fixture_validation_failed'):
        store.activate(second, first.pointer_sha256, validate=fail)
    assert load_size_publication(store.active_path, 'evidence').revision == first
    assert len(list((store.active_path.parent / 'generations').glob('*.json'))) == 2


def test_shared_relay_lock_prevents_pointer_switch_until_upstream_is_finished(tmp_path):
    store = setup_store(tmp_path)
    evidence, relay = documents(tmp_path)
    first = store.prepare(evidence, relay)
    store.activate(first, None, validate=lambda: None)
    second = store.prepare(evidence, relay)
    with publication_read_lock(store.active_path):
        with pytest.raises(SizePublicationError, match='size_publication_busy'):
            store.activate(second, first.pointer_sha256, validate=lambda: None)
        assert load_size_publication(store.active_path, 'relay').revision == first
    store.activate(second, first.pointer_sha256, validate=lambda: None)
    assert load_size_publication(store.active_path, 'relay').revision == second


@pytest.mark.parametrize('damage', ['digest', 'truncated', 'missing', 'symlink', 'projection'])
def test_broken_active_bundle_never_falls_back_to_old_generation(tmp_path, damage):
    store = setup_store(tmp_path)
    evidence, relay = documents(tmp_path)
    first = store.prepare(evidence, relay)
    store.activate(first, None, validate=lambda: None)
    second = store.prepare(evidence, relay)
    store.activate(second, first.pointer_sha256, validate=lambda: None)
    bundle = store.active_path.parent / 'generations' / (second.generation + '.json')
    if damage == 'digest':
        bundle.write_bytes(bundle.read_bytes() + b' ')
    elif damage == 'truncated':
        bundle.write_bytes(b'{')
    elif damage == 'missing':
        bundle.unlink()
    elif damage == 'symlink':
        bundle.unlink()
        bundle.symlink_to(store.active_path.parent / 'generations' / (first.generation + '.json'))
    else:
        value = json.loads(bundle.read_bytes())
        value['relay']['entries'][0]['video_size_bytes'] += 1
        raw = encode(value)
        bundle.write_bytes(raw)
        pointer = json.loads(store.active_path.read_bytes())
        pointer['bundle_sha256'] = hashlib.sha256(raw).hexdigest()
        store.active_path.write_bytes(encode(pointer))
    with pytest.raises(SizePublicationError):
        load_size_publication(store.active_path, 'evidence')


@pytest.mark.parametrize('damage', ['missing', 'partial', 'mismatch', 'future', 'too_long'])
def test_new_generation_requires_actual_per_file_times(tmp_path, damage):
    evidence, relay = documents(tmp_path)
    ref = evidence['entries'][0]['ref']
    if damage == 'missing':
        evidence.pop('entry_times'); relay.pop('entry_times')
    elif damage == 'partial':
        evidence['entry_times'] = {}; relay['entry_times'] = {}
    elif damage == 'mismatch':
        relay['entry_times'][ref]['expires_at'] = '2026-10-18T00:00:00+00:00'
    else:
        value = '2026-10-18T00:00:00+00:00' if damage == 'future' else '2027-10-18T00:00:00+00:00'
        field = 'observed_at' if damage == 'future' else 'expires_at'
        evidence['entry_times'][ref][field] = value
        relay['entry_times'][ref][field] = value
        if damage == 'future':
            # A global start newer than the actual per-file observation is invalid.
            evidence['observed_at'] = relay['observed_at'] = '2026-10-19T00:00:00+00:00'
    with pytest.raises(SizePublicationError):
        setup_store(tmp_path).prepare(evidence, relay)


def test_standalone_document_cannot_replace_a_generation_pointer(tmp_path):
    evidence, _ = documents(tmp_path)
    path = tmp_path / "flat.json"
    path.write_bytes(encode(evidence))
    with pytest.raises(SizePublicationError, match="generation_required"):
        load_size_publication(path, "evidence")


def test_duplicate_keys_and_unsafe_pointer_or_directory_are_rejected(tmp_path):
    with pytest.raises(SizePublicationError):
        decode(b'{"schema":1,"schema":1}')
    store = setup_store(tmp_path)
    evidence, relay = documents(tmp_path)
    candidate = store.prepare(evidence, relay)
    store.activate(candidate, None, validate=lambda: None)
    pointer = json.loads(store.active_path.read_bytes())
    pointer['generation'] = '../escape'
    store.active_path.write_bytes(encode(pointer))
    with pytest.raises(SizePublicationError):
        load_size_publication(store.active_path, 'relay')


def test_pointer_changed_during_load_or_final_validation_is_rejected(tmp_path, monkeypatch):
    store = setup_store(tmp_path)
    evidence, relay = documents(tmp_path)
    first = store.prepare(evidence, relay)
    store.activate(first, None, validate=lambda: None)
    original = store.active_path.read_bytes()
    import app.services.video_size_publication as publication
    real_read = publication.RootReader.read

    def changed(reader, ref, limit):
        result = real_read(reader, ref, limit)
        if ref.startswith('generations/'):
            store.active_path.write_bytes(original + b' ')
        return result

    monkeypatch.setattr(publication.RootReader, 'read', changed)
    with pytest.raises(SizePublicationError, match='size_publication_changed'):
        load_size_publication(store.active_path, 'evidence')
    monkeypatch.setattr(publication.RootReader, 'read', real_read)
    store.active_path.write_bytes(original)
    second = store.prepare(evidence, relay)
    with pytest.raises(SizePublicationError, match='size_publication_conflict'):
        store.activate(second, first.pointer_sha256,
                       validate=lambda: store.active_path.write_bytes(original + b' '))
