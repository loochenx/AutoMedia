"""Read only evidence for one library's recycle decisions; no provider access."""
from __future__ import annotations

from app.application import replacement
from app.application.wash_reservations import reservation_predicate

# Entry and receipt must refer to the same asset and current library. A restore
# replaces exactly one current version; retaining a file never replaces one.
CAN_KEEP_SQL = "(e.state IN ('protected','review') AND f.state='protected')"
ROWS = f"""SELECT e.id,e.version,e.state,e.due_at,f.path,f.ownership,e.due_at AS sort_at,
    a.path AS asset_path,
    CASE WHEN a.state='present' AND json_valid(v.observation_json) THEN
      CASE WHEN json_extract(v.observation_json,'$.status')='verified'
        AND json_extract(v.observation_json,'$.path')=a.path
        AND json_extract(v.observation_json,'$.identity.kind') IN ('tv','movie')
        AND json_type(v.observation_json,'$.identity.tmdb_id')='integer'
        AND json_extract(v.observation_json,'$.identity.tmdb_id')>0
        THEN 'asset:'||r.root_id||':'||json_extract(v.observation_json,'$.identity.kind')||
          ':'||json_extract(v.observation_json,'$.identity.tmdb_id') END END AS mediaId,
    {CAN_KEEP_SQL} AS can_keep,
    e.state IN ('protected','kept') AND a.state='present' AND a.current_version_id=u.new_version
        AND f.state='protected' AND f.ownership='system'
        AND json_valid(u.evidence_json) AND CASE WHEN json_valid(u.evidence_json) THEN
        (json_extract(u.evidence_json,'$.old.ownership')='system' AND json_extract(u.evidence_json,'$.old.id')=f.id AND json_extract(u.evidence_json,'$.old.fid')=f.fid
        AND json_extract(u.evidence_json,'$.old.pickcode')=f.pickcode AND json_extract(u.evidence_json,'$.old.size')=f.size
        AND json_extract(u.evidence_json,'$.old.drive_id')=f.drive_id AND json_extract(u.evidence_json,'$.old.path')=f.path) ELSE 0 END
        AND NOT EXISTS(SELECT 1 FROM cloud_file_reference ref WHERE ref.file_id=f.id AND ref.active=1)
        AND NOT EXISTS(SELECT 1 FROM pipeline_task t WHERE t.cloud_drive_id=f.drive_id AND t.cloud_file_id=f.fid
                       AND t.state NOT IN ('completed','cancelled'))
        AND NOT EXISTS(SELECT 1 FROM organize_plan p WHERE p.target=a.id AND p.state IN ('authorized','executing','uncertain'))
        AND NOT EXISTS(SELECT 1 FROM wash_member w WHERE w.receipt_id=u.id)
        AND NOT EXISTS(SELECT 1 FROM wash_member w WHERE w.asset_id=a.id AND {reservation_predicate("w")})
        AND EXISTS(SELECT 1 FROM cloud_file_reference ref JOIN cloud_file cur ON cur.id=ref.file_id
                   WHERE ref.kind='asset' AND ref.owner=u.new_version AND ref.active=1 AND cur.ownership='system'
                   AND cur.state='delivered' AND cur.drive_id=f.drive_id
                   AND cur.id=CASE WHEN json_valid(u.evidence_json) THEN json_extract(u.evidence_json,'$.new.id') END)
        AS can_restore
    FROM recycle_entry e JOIN cloud_file f ON f.id=e.file_id
    JOIN upgrade_receipt u ON u.id=e.receipt_id JOIN upgrade_item i ON i.id=u.item_id
    JOIN upgrade_run r ON r.id=i.run_id JOIN media_asset a ON a.id=i.asset_id AND a.root_id=r.root_id
    LEFT JOIN asset_version v ON v.id=a.current_version_id AND v.asset_id=a.id
    WHERE r.root_id=?"""


def public(row):
    item = dict(row)
    item["canKeep"] = bool(item.pop("can_keep"))
    available = bool(item.pop("can_restore"))
    item["canRestore"] = available and replacement.enabled()
    return item
