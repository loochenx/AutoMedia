"""Freeze provider request parameters and the source that justified them."""

from dataclasses import asdict, dataclass, field
import json
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, SourceClaim, canonical_json, digest
from app.domain import resource_access_code, resource_share_hash, transfer_type_for_url
from app.pipeline_store import PipelineStore
from .files import MAX_FILE_OBSERVATION_BYTES, MAX_ORIGINAL_FILES
from .source_store import EpisodeSourceStore
from .torrent_scope import from_origin, from_statement


@dataclass(frozen=True, slots=True)
class ProviderSubmission:
    url: str = field(repr=False)
    drive_id: str
    target_dir: str
    transfer_type: str
    selected_file_ids: tuple[str, ...]


def _request(transfer: sqlite3.Row) -> ProviderSubmission:
    raw = transfer['selected_file_ids_json']
    try:
        if raw is not None and len(raw.encode()) > MAX_FILE_OBSERVATION_BYTES:
            raise ValueError('selection too large')
        ids = json.loads(raw) if raw is not None else []
    except ValueError:
        ids = None
    if (not isinstance(ids, list) or len(ids) > MAX_ORIGINAL_FILES
            or any(not isinstance(value, str) or not value or len(value) > 256 for value in ids)
            or len(set(ids)) != len(ids)):
        raise EpisodeIdentityError('original_file_transfer_selection_invalid')
    return ProviderSubmission(transfer['url'], transfer['drive_id'], transfer['target_dir'],
                              transfer['transfer_type'], tuple(ids))


def freeze_submission(conn: sqlite3.Connection, transfer: sqlite3.Row, task_id: str,
                      proof: sqlite3.Row, expected_source: str) -> None:
    """Called in the same transaction that consumes the transfer's permit."""
    request = _request(transfer)
    task = conn.execute('SELECT delivery_context_json,selected_candidate_id FROM pipeline_task WHERE id=?', (task_id,)).fetchone()
    context = json.loads(task['delivery_context_json'])
    candidate = PipelineStore(conn).selected_candidate(task_id)
    resource = conn.execute('SELECT share_hash,share_url FROM resource_item WHERE id=?',
                            (candidate['resource_id'],)).fetchone() if candidate else None
    scope = None
    if candidate and resource:
        origin = conn.execute("SELECT * FROM resource_origin WHERE id=?", (candidate["origin_id"],)).fetchone()
        if origin:
            scope = from_origin({**dict(origin), "share_url": resource["share_url"]})
    if scope is not None and candidate is not None:
        scope.verify_url(request.url, exact=True)
        scope.verify_url(candidate["transfer_url"], exact=True)
        if request.selected_file_ids or request.transfer_type != "magnet":
            raise EpisodeIdentityError('identity_torrent_scope_changed')
    if (candidate is None or resource is None or candidate['id'] != task['selected_candidate_id']
            or request.drive_id != context['drive_id'] or request.target_dir != context['transfer_target_dir']
            or request.transfer_type != transfer_type_for_url(request.url)
            or resource_share_hash(request.url) != expected_source
            or resource_share_hash(candidate['transfer_url']) != expected_source
            or (resource['share_hash'] != expected_source and scope is None)
            or resource_access_code(request.url) != resource_access_code(candidate['transfer_url'])):
        raise EpisodeIdentityError('identity_submit_request_changed')
    manual = conn.execute('''SELECT m.original_file_id,s.drive_id,s.share_hash FROM episode_manual_source_scope m
        LEFT JOIN episode_manual_pack_scan s ON s.job_id=m.scan_job_id WHERE m.origin_id=?''',
        (candidate['origin_id'],)).fetchone()
    if manual is not None and request.transfer_type == 'share' and (
        manual['drive_id'] != request.drive_id or manual['share_hash'] != expected_source
        or manual['original_file_id'] not in request.selected_file_ids
    ):
        raise EpisodeIdentityError('identity_manual_file_selection_changed')
    # A new destination or transfer ID must not recreate the same provider
    # operation. A whole-pack request also covers a later explicit selection.
    whole_pack = not request.selected_file_ids
    if conn.execute('''SELECT 1 FROM episode_transfer_submission s WHERE s.drive_id=? AND (s.source_sha256=? OR s.resource_id=?)
        AND s.no_effect_at IS NULL AND (? OR s.whole_pack=1 OR EXISTS(
            SELECT 1 FROM json_each(?) selected JOIN episode_transfer_selection f
            ON f.transfer_job_id=s.transfer_job_id AND f.file_id=selected.value)) LIMIT 1''',
        (request.drive_id, expected_source, candidate['resource_id'] if scope else None, whole_pack, canonical_json(request.selected_file_ids))).fetchone():
        raise EpisodeIdentityError('identity_prior_acquisition_requires_reconciliation')
    conn.execute('''INSERT INTO episode_transfer_submission
        (transfer_job_id,task_id,resource_id,drive_id,source_sha256,whole_pack,request_sha256,proof_json,proof_sha256)
        VALUES(?,?,?,?,?,?,?,?,?)''', (transfer['id'], task_id, candidate['resource_id'], request.drive_id,
        expected_source, whole_pack, digest(asdict(request)), proof['proof_json'], proof['proof_sha256']))
    conn.executemany('INSERT INTO episode_transfer_selection VALUES(?,?)',
                     ((transfer['id'], file_id) for file_id in request.selected_file_ids))


def authorized_request(conn: sqlite3.Connection, transfer: sqlite3.Row, task_id: str,
                       proof: sqlite3.Row) -> ProviderSubmission:
    frozen, request = _read_submission(conn, transfer)
    if (frozen['task_id'] != task_id or frozen['proof_sha256'] != proof['proof_sha256']
            or frozen['proof_json'] != proof['proof_json']):
        raise EpisodeIdentityError('identity_submit_request_changed')
    return request


def _read_submission(conn: sqlite3.Connection, transfer: sqlite3.Row) -> tuple[sqlite3.Row, ProviderSubmission]:
    if not conn.in_transaction:
        raise RuntimeError('identity_submission_requires_snapshot')
    row = conn.execute('SELECT * FROM episode_transfer_submission WHERE transfer_job_id=?', (transfer['id'],)).fetchone()
    if row is None or row['no_effect_at'] is not None or len(row['proof_json'].encode()) > 1048576:
        raise EpisodeIdentityError('identity_consumed_proof_missing')
    request = _request(transfer)
    if digest(asdict(request)) != row['request_sha256']:
        raise EpisodeIdentityError('identity_submit_request_changed')
    return row, request


def _checked_receipt_source(conn: sqlite3.Connection, task_id: str, source: SourceClaim,
                            request: ProviderSubmission) -> tuple[SourceClaim, ProviderSubmission]:
    scope = from_statement(EpisodeSourceStore(conn).frozen_statement(source))
    if scope:
        scope.verify_url(request.url, exact=True)
        if request.transfer_type != "magnet" or request.selected_file_ids:
            raise EpisodeIdentityError("identity_torrent_scope_changed")
    # An old permit may authenticate a prior acquisition with different file
    # evidence. Never use its general episode proof in place of this task's
    # explicit manifest approval, even when the two URLs have the same BTIH.
    selected = conn.execute("""SELECT o.*,r.share_url FROM pipeline_task t
        JOIN resource_candidate c ON c.id=t.selected_candidate_id
        JOIN resource_origin o ON o.id=c.origin_id JOIN resource_item r ON r.id=o.resource_id
        WHERE t.id=?""", (task_id,)).fetchone()
    if selected:
        approved = from_origin(dict(selected))
        if approved and approved != scope:
            raise EpisodeIdentityError("identity_torrent_scope_changed")
    return source, request


def received_submission(conn: sqlite3.Connection, transfer: sqlite3.Row, task_id: str) -> tuple[SourceClaim, ProviderSubmission]:
    """Use the submitting task's evidence, even when another demand is consuming the result."""
    inherited = conn.execute("""SELECT r.request_sha256,o.source_json FROM episode_cutover_request r
        LEFT JOIN episode_cutover_owner o ON o.transfer_id=r.transfer_id AND o.task_id=? WHERE r.transfer_id=? AND NOT EXISTS(SELECT 1 FROM episode_transfer_submission WHERE transfer_job_id=?)""",
        (task_id, transfer['id'], transfer['id'])).fetchone()
    if inherited:
        request = _request(transfer)
        if not inherited['source_json'] or digest(asdict(request)) != inherited['request_sha256']:
            raise EpisodeIdentityError('identity_original_transfer_review')
        old = json.loads(inherited['source_json'])
        old['episodes'] = tuple(old['episodes'])
        inherited_claim = SourceClaim(**old)
        return _checked_receipt_source(conn,task_id,inherited_claim,request)
    row, request = _read_submission(conn, transfer)
    value = json.loads(row['proof_json'])
    if digest(value) != row['proof_sha256']:
        raise EpisodeIdentityError('identity_consumed_proof_invalid')
    claim = dict(value['claim'])
    claim['episodes'] = tuple(claim['episodes'])
    source = SourceClaim(**claim)
    origin = conn.execute('SELECT resource_id FROM resource_origin WHERE id=?', (source.origin_id,)).fetchone()
    if source.declaration_id is None or origin is None or origin['resource_id'] != row['resource_id']:
        raise EpisodeIdentityError('identity_consumed_source_changed')
    return _checked_receipt_source(conn,task_id,source,request)
