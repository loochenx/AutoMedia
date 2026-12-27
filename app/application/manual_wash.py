"""Work/season projection. Cached evidence only; a projection never authorizes a write."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3

from app.application import upgrade_acquisition as acquisition, upgrades
from app.application.verified_media_specs import (
    current_fingerprint,
    existing_inspection,
    exact_dimensions,
)
from app.contracts.episodes import AirState, schedule_state
from app.contracts.manual_wash import (
    WashGroup,
    WashInventory,
    WashPlan,
    WashQuality,
    WashRetainedMember,
    WashRetainedReason,
    WashSource,
    WashWorkspace,
    WashWorkspaceRequest,
    WashUnavailable,
)
from app.application.wash_reservations import conflict_reason
from app.security import redact_sensitive
from app.services.library_inventory import FilesystemLibrary, InventoryUnavailable
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader, CatalogReadError
from app.services.strm import parse_signed_redirect_url


@dataclass(frozen=True)
class Format:
    resolution: int
    codec: str
    dynamic: str
    depth: int
    long_edge: int = 0
    short_edge: int = 0


GOALS = {"4k_hdr10_hevc": (2160, "H.265", "HDR10"), "1080p_sdr_hevc": (1080, "H.265", "SDR")}


def _format(conn, identifier):
    if not identifier:
        return None
    try:
        track = existing_inspection(conn, identifier)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if (
        not track
        or track.conflicts
        or not track.resolution
        or not track.dynamic
        or not track.codec
        or not track.depth
        or type(track.resolution) is not int
        or type(track.depth) is not int
        or not isinstance(track.codec, str)
        or not isinstance(track.dynamic, str)
    ):
        return None
    dimensions = exact_dimensions(conn, identifier)
    if dimensions is None:
        return None  # A historical coarse bucket does not certify no downgrade.
    dynamic = track.dynamic
    if dynamic == "HDR":
        # Legacy parser merged HLG and HDR. Never infer HDR10 from a generic flag.
        fp = current_fingerprint(conn, identifier)
        incomplete = conn.execute(
            """SELECT 1 FROM media_specs_evidence v
            WHERE file_id=? AND fingerprint=? AND method='inspected_header_v1'
            AND NOT EXISTS (SELECT 1 FROM media_specs_evidence p
                WHERE p.file_id=v.file_id AND p.fingerprint=v.fingerprint
                AND p.payload_sha256=v.payload_sha256 AND p.method='hdr10_static_v1') LIMIT 1""",
            (identifier, fp),
        ).fetchone()
        if not incomplete:
            dynamic = "HDR10"
    return Format(track.resolution, track.codec, dynamic, track.depth, *dimensions)


def _eligible(current, goal):
    if current is None or goal is None:
        return False
    height, codec, dynamic = GOALS[goal]
    limit = (3840, 2160) if height == 2160 else (1920, 1080)
    return (
        0 < current.short_edge <= current.long_edge <= limit[0]
        and current.short_edge <= limit[1]
        and current.resolution <= height
        and current.dynamic in {"SDR", dynamic}
        and (current.resolution, current.codec, current.dynamic) != (height, codec, dynamic)
    )


def _matches(spec, goal, current):
    height, _, _ = GOALS[goal]
    limit = (3840, 2160) if height == 2160 else (1920, 1080)
    return bool(
        spec
        and (spec.resolution, spec.codec, spec.dynamic) == GOALS[goal]
        and 0 < current.long_edge <= spec.long_edge <= limit[0]
        and 0 < current.short_edge <= spec.short_edge <= limit[1]
        and spec.depth >= current.depth
    )


def _declared(name, goal, current, *, partial=False):
    # Display a conditional candidate, never inspected quality. Contradictory
    # HDR variants or multiple resolutions/codecs are not a declaration.
    words = set(re.findall(r"[A-Z0-9]+", name.upper()))
    res = {int(x.removesuffix("P")) for x in words & {"720P", "1080P", "2160P"}}
    if "4K" in words or "UHD" in words:
        res.add(2160)
    codecs = set()
    if re.search(r"(?:^|[^A-Za-z0-9])[HX][. ]?265(?=$|[^A-Za-z0-9])", name, re.I) or "HEVC" in words or "X265" in words or "H265" in words:
        codecs.add("H.265")
    if words & {"H264", "X264", "AVC", "AV1", "VP9"} or re.search(r"(?:^|[^A-Za-z0-9])H\.264(?=$|[^A-Za-z0-9])", name, re.I):
        codecs.add("other")
    dynamic = words & {"SDR", "HDR10", "DV", "HLG", "DOVI"}
    if re.search(r"HDR10\s*(?:\+|PLUS)|DOLBY[ ._-]*VISION", name, re.I):
        return False
    if "HDR" in words and "HDR10" not in words:
        dynamic.add("HDR")
    height, codec, rng = GOALS[goal]
    if partial:
        # Published resource and exact manifest are separate claims. Absence
        # of an axis is fine in a title; an explicit contradiction is not.
        allowed_range = {rng, "HDR"} if rng == "HDR10" else {rng}
        if not (res <= {height} and codecs <= {codec} and dynamic <= allowed_range):
            return False
    elif (res, codecs, dynamic) != ({height}, {codec}, {rng}):
        return False
    depth = {int(x[:-3]) for x in words & {"8BIT", "10BIT", "12BIT"}}
    return not depth or (len(depth) == 1 and min(depth) >= current.depth)


def _ep(s, e):
    return f"S{s:02d}E{e:02d}" if s is not None and e is not None else "movie"


def _order(k):
    if k == "movie":
        return (0, 0)
    s, e = k[1:].split("E")
    return int(s), int(e)


class Choice:
    def __init__(self, name, action, evidence):
        self.name, self.action, self.evidence = name, action, evidence
        self.files = {}
        self.conflicts = set()
        self.proofs: dict[str, dict] = {}

    def add(self, key, identity, size, proof=None):
        if key in self.files and self.files[key] != (identity, size):
            self.conflicts.add(key)
        self.files[key] = identity, size
        if proof is not None:
            # Ordered inputs choose one stable proof for an identical member.
            before = self.proofs.setdefault(key, proof)

            def physical(record):
                member = record.get("member")
                if self.action == "acquire" and isinstance(member, dict):
                    # Distinct preview tickets for the same verified physical selection
                    # are not contradictory. Retain the newest complete scope for recheck.
                    return {
                        k: v
                        for k, v in member.items()
                        if k not in {"run_id", "run_version", "item_id"}
                    }
                return member

            if physical(before) != physical(proof) or before.get("file") != proof.get("file"):
                self.conflicts.add(key)

    def costs(self):
        ids = Counter(fid for fid, _ in self.files.values())
        if self.action == "acquire" and len(self.files) > 40:
            # One share must remain one supported request; never split by surprise.
            return {}
        return {
            k: (size if self.action == "acquire" else 0)
            for k, (fid, size) in self.files.items()
            if k not in self.conflicts and ids[fid] == 1 and size > 0
        }


def _source(pool, raw_id, name, action, evidence):
    sid = sha256(json.dumps([action, *raw_id], ensure_ascii=False).encode()).hexdigest()
    if sid not in pool:
        cleaned = redact_sensitive(re.sub(r"(?:https?|magnet):\S+", "", name, flags=re.I))
        cleaned = " ".join(cleaned.split())
        pool[sid] = Choice(cleaned[:160] or "已有文件", action, evidence)
    return pool[sid]


def select_plan(req, candidates, present, inventory_ready):
    costs = {sid: c.costs() for sid, c in candidates.items() if c.costs()}
    source_ids = sorted(costs, key=lambda x: (candidates[x].action != "reuse", -len(costs[x]), x))
    sources = [
        WashSource(
            id=sid,
            name=candidates[sid].name,
            action=candidates[sid].action,
            evidence=candidates[sid].evidence,
            episodes=sorted(costs[sid], key=_order),
            additionalBytes=sum(costs[sid].values()),
        )
        for sid in source_ids
    ]
    picked: set[str] = set()
    groups = []
    if req.mode == "custom" and any(sid not in costs for sid in req.sourceIds):
        raise ValueError("所选资源已变化，请重新选择")
    remaining = list(req.sourceIds if req.mode == "custom" else source_ids)
    while remaining:
        if req.mode == "recommended":
            # Prefer exact reuse; then largest remaining file coverage and lowest
            # cost. A supplementary source never 'counts' already assigned episodes.
            remaining.sort(
                key=lambda s: (
                    candidates[s].action != "reuse",
                    -len(costs[s].keys() - picked),
                    sum(costs[s][e] for e in costs[s].keys() - picked),
                    s,
                )
            )
        sid = remaining.pop(0)
        keys = sorted(costs[sid].keys() - picked, key=_order)
        if keys:
            groups.append(
                WashGroup(
                    sourceId=sid, episodeKeys=keys, additionalBytes=sum(costs[sid][e] for e in keys)
                )
            )
            picked.update(keys)
    reason: WashUnavailable | None = None
    if not inventory_ready:
        reason = "inventory_unavailable"
    elif req.goal is None:
        reason = "goal_required"
    elif not costs:
        reason = "no_eligible_source"
    elif not groups:
        reason = "select_source"
    return sources, WashPlan(
        episodeKeys=sorted(picked, key=_order),
        retained=present - len(picked),
        additionalBytes=sum(g.additionalBytes for g in groups),
        groups=groups,
        unavailableReason=reason,
    )


def _current_file(conn, root, binding, row):
    """Proof for this exact current version and account, not a match on its title."""
    asset, version, digest = row["id"], row["version_id"], row["sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest or "") or not row["path"].lower().endswith(".strm"):
        return None
    old = conn.execute(
        """SELECT f.*, v.observation_json FROM cloud_file_reference ref
        JOIN cloud_file f ON f.id=ref.file_id JOIN asset_version v ON v.id=ref.owner
        WHERE ref.kind='asset' AND ref.owner=? AND ref.active=1""",
        (version,),
    ).fetchall()
    if len(old) != 1 or old[0]["state"] != "delivered" or not old[0]["identity_json"]:
        return None
    fact = old[0]
    try:
        obs = json.loads(fact["observation_json"])
        identity = json.loads(fact["identity_json"])
        if not isinstance(obs, dict) or not isinstance(identity, dict):
            return None
    except (ValueError, TypeError):
        return None
    if (
        obs.get("sha256") != digest
        or obs.get("identity") != identity
        or obs.get("path") != row["path"]
    ):
        return None
    if (
        identity.get("kind"),
        identity.get("tmdb_id"),
        identity.get("season"),
        identity.get("episode"),
    ) != (row["kind"], row["tmdb_id"], row["season"], row["episode"]):
        # Never reassign a native file from its display projection alone.
        return None
    proven = conn.execute(
        """SELECT 1 FROM asset_delivery_receipt r JOIN artifact_write_intent wi ON wi.id=r.intent_id
        WHERE r.asset_id=? AND r.asset_version_id=? AND r.root_id=? AND r.binding_version=?
        AND r.expected_sha256=? AND r.path=? AND r.drive_id=? AND r.cloud_file_id=? AND r.cloud_path=?
        AND wi.state='committed' AND wi.committed_change_seq=r.change_seq AND wi.expected_sha256=r.expected_sha256
        UNION ALL SELECT 1 FROM upgrade_receipt u JOIN upgrade_item i ON i.id=u.item_id
        JOIN upgrade_run r ON r.id=i.run_id WHERE i.asset_id=? AND u.new_version=? AND r.root_id=?
        AND i.state='completed' AND json_extract(u.evidence_json,'$.binding_version')=?
        AND json_extract(u.evidence_json,'$.new.id')=? AND json_extract(u.evidence_json,'$.new.fid')=?
        AND json_extract(u.evidence_json,'$.new.drive_id')=? AND json_extract(u.evidence_json,'$.dest')=?
        LIMIT 1""",
        (
            asset,
            version,
            root,
            binding,
            digest,
            row["path"],
            fact["drive_id"],
            fact["fid"],
            fact["path"],
            asset,
            version,
            root,
            binding,
            fact["id"],
            fact["fid"],
            fact["drive_id"],
            fact["path"],
        ),
    ).fetchone()
    if not proven or (row["kind"] == "tv" and not _episode_receipt_current(conn, root, row, fact)):
        return None
    return fact


def _selected_group_members(scope_json, selected_json):
    try:
        members = acquisition._members(json.loads(scope_json))
        selected = json.loads(selected_json or "[]")
        if (
            not isinstance(members, list)
            or not 1 <= len(members) <= 40
            or not isinstance(selected, list)
        ):
            return []
        for m in members:
            if (
                not isinstance(m, dict)
                or not all(
                    isinstance(m.get(key), str) and m[key]
                    for key in (
                        "item_id",
                        "root_id",
                        "drive_id",
                        "origin_id",
                        "origin_sha256",
                        "share_hash",
                        "resource_id",
                    )
                )
                or not isinstance(m.get("identity"), dict)
                or not isinstance(m.get("file"), dict)
            ):
                return []
            acquisition.ShareFile(**m["file"]).validate()
            if m["identity"].get("kind") == "tv" and not all(
                m.get(k)
                for k in (
                    "episode_id",
                    "source_dependency",
                    "source_statement",
                )
            ):
                return []
        expected = [m["file"]["fid"] for m in members]
        if len(set(expected)) != len(expected) or selected != expected:
            return []
        return members
    except (KeyError, TypeError, AttributeError, ValueError):
        return []


def _received_file(discovered_json, fid):
    try:
        values = json.loads(discovered_json or "[]")
        if isinstance(values, list):
            return [entry for entry in values if isinstance(entry, dict) and entry.get("id") == fid]
    except (ValueError, TypeError, AttributeError):
        pass
    return []


def _episode_receipt_current(conn, root, row, fact):
    """A historically misbound S02E36 can have a valid signed S01E36 path.

    Require current content ID + original received file proof, not a native
    output name or the mere existence of a historic successful receipt.
    """
    from app.services.episode_identity.store import EpisodeIdentityStore
    from app.services.episode_identity.execution_files import validated_output_task
    from app.services.episode_identity.files import assert_task_file_evidence
    from app.application.upgrade_episode_proof import exact_source_proof

    binding = conn.execute(
        "SELECT * FROM episode_asset_identity WHERE asset_version_id=?", (row["version_id"],)
    ).fetchone()
    expected = (row["tmdb_id"], row["season"], row["episode"])
    if (
        not binding
        or tuple(binding[k] for k in ("output_tmdb_id", "output_season", "output_episode"))
        != expected
    ):
        return False
    try:
        output = EpisodeIdentityStore(conn).output(binding["episode_id"])
        if output is None or (output.tmdb_id, output.season, output.episode) != expected:
            return False
    except ValueError:
        return False
    tasks = conn.execute(
        """SELECT t.*,r.id AS exact_receipt,e.proof_json AS receipt_proof,e.proof_sha256 AS receipt_proof_hash
        FROM asset_delivery_receipt r JOIN pipeline_task t ON t.id=r.task_id
        JOIN episode_asset_identity_evidence e ON e.asset_version_id=r.asset_version_id
            AND e.evidence_kind='delivery' AND e.evidence_id=r.id
        WHERE r.asset_version_id=? AND r.root_id=? AND r.drive_id=? AND r.cloud_file_id=?
            AND r.expected_sha256=? AND r.path=? AND r.cloud_path=? AND t.state='completed'""",
        (
            row["version_id"],
            root,
            fact["drive_id"],
            fact["fid"],
            row["sha256"],
            row["path"],
            fact["path"],
        ),
    ).fetchall()
    for task in tasks:
        try:
            context = json.loads(task["delivery_context_json"])
            live = validated_output_task(conn, dict(task))
            original = assert_task_file_evidence(conn, task["id"])
            from app.contracts.episode_identity import digest as identity_digest

            exact = conn.execute(
                "SELECT observation_id,file_id,proof_sha256 FROM episode_task_file_evidence WHERE task_id=?",
                (task["id"],),
            ).fetchone()
            if exact is None:
                continue
            expected_receipt_proof = dict(
                taskId=task["id"],
                receiptId=task["exact_receipt"],
                observationId=exact["observation_id"],
                fileId=exact["file_id"],
                fileProofSha256=exact["proof_sha256"],
            )
            if (
                json.loads(task["receipt_proof"]) != expected_receipt_proof
                or identity_digest(expected_receipt_proof) != task["receipt_proof_hash"]
            ):
                continue
            if (
                context.get("episode_identity_id") == binding["episode_id"]
                and tuple(live[k] for k in ("tmdb_id", "season", "episode")) == expected
                and original.file_id == fact["fid"]
                and original.size == fact["size"]
            ):
                return True
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    # A previous wash may have acquired the exact file separately. Unlike a
    # historical title-based manual replacement, it provides immutable
    # original manifest membership for this asset's current content ID.
    rows = conn.execute(
        """SELECT a.scope_json,a.share_hash,COALESCE(m.item_id,a.item_id) AS item_id,
                  m.share_fid,t.discovered_files_json,t.selected_file_ids_json
        FROM upgrade_acquisition a LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
        JOIN upgrade_item i ON i.id=COALESCE(m.item_id,a.item_id)
        JOIN upgrade_run r ON r.id=i.run_id AND r.root_id=?
        JOIN transfer_job t ON t.id=a.transfer_id AND t.drive_id=a.drive_id
          AND t.state='completed' AND t.receive_phase='completed' AND t.share_hash=a.share_hash AND t.transfer_type='share'
        WHERE a.transfer_id=? AND a.drive_id=? AND a.state='candidate' AND i.asset_id=?
        AND (m.cloud_file_id=? AND m.outcome='candidate' OR m.item_id IS NULL AND NOT EXISTS(
            SELECT 1 FROM cloud_file f WHERE f.transfer_id=a.transfer_id AND f.id!=?))""",
        (root, fact["transfer_id"], fact["drive_id"], row["id"], fact["id"], fact["id"]),
    )
    for saved in rows:
        try:
            members = [
                m
                for m in _selected_group_members(
                    saved["scope_json"], saved["selected_file_ids_json"]
                )
                if m["item_id"] == saved["item_id"]
            ]
            if len(members) != 1:
                continue
            m = members[0]
            file = m["file"]
            if (
                m["episode_id"] != binding["episode_id"]
                or m["identity"] != json.loads(fact["identity_json"])
                or m["root_id"] != root
                or m["drive_id"] != fact["drive_id"]
                or m["share_hash"] != saved["share_hash"]
                or file["size"] != fact["size"]
                or file["name"] != PurePosixPath(fact["original_path"]).name
                or (
                    saved["share_fid"] != file["fid"]
                    and (
                        saved["share_fid"] is not None
                        or json.loads(saved["selected_file_ids_json"] or "[]") != [file["fid"]]
                    )
                )
            ):
                continue
            received = _received_file(saved["discovered_files_json"], fact["fid"])
            if len(received) != 1 or tuple(
                received[0].get(k) for k in ("path", "size", "pickcode")
            ) != (fact["original_path"], fact["size"], fact["pickcode"]):
                continue
            proof = exact_source_proof(conn, m["episode_id"], m["origin_id"], m["origin_sha256"])
            if (
                m["source_dependency"] == proof.dependency_sha256
                and m["source_statement"] == proof.claim.declaration_id
            ):
                return True
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def _reuse(conn, req, root, rows, pool, *, reserved_by=None, allow_observed_mismatch=False):
    # Only completed, scoped wash acquisitions with an exact per-member receipt.
    # Bare identity_json or a filename alone does not bind a candidate to this library.
    for aid, (episode, old, current) in rows.items():
        items = conn.execute(
            """SELECT f.*,a.scope_json,a.share_hash,COALESCE(m.item_id,a.item_id) AS item_id,m.share_fid,
                t.selected_file_ids_json,t.discovered_files_json,a.id AS acquisition_id
            FROM upgrade_acquisition a LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
            JOIN upgrade_item i ON i.id=COALESCE(m.item_id,a.item_id) JOIN upgrade_run r ON r.id=i.run_id
            JOIN cloud_file f ON f.transfer_id=a.transfer_id AND f.drive_id=a.drive_id
              AND (m.cloud_file_id=f.id OR (m.item_id IS NULL AND NOT EXISTS(
                    SELECT 1 FROM cloud_file extra WHERE extra.transfer_id=a.transfer_id AND extra.id!=f.id)))
            JOIN cloud_drive_instance drive ON drive.id=f.drive_id
            JOIN transfer_job t ON t.id=a.transfer_id AND t.drive_id=f.drive_id AND t.state='completed' AND t.receive_phase='completed' AND t.share_hash=a.share_hash AND t.transfer_type='share'
            WHERE i.asset_id=? AND r.root_id=? AND a.state='candidate' AND (m.item_id IS NULL OR m.outcome='candidate')
            AND f.drive_id=? AND f.ownership='system' AND f.state='candidate' AND f.size>0
            AND NOT EXISTS(SELECT 1 FROM cloud_file_reference xr WHERE xr.file_id=f.id AND xr.active=1
                AND NOT (xr.kind='upgrade' AND xr.owner IS ?))
            ORDER BY a.id,f.id""",
            (aid, root, old["drive_id"], reserved_by),
        ).fetchall()
        for f in items:
            members = [
                m
                for m in _selected_group_members(f["scope_json"], f["selected_file_ids_json"])
                if m["item_id"] == f["item_id"]
            ]
            try:
                if len(members) != 1 or json.loads(f["identity_json"] or "null") != json.loads(
                    old["identity_json"]
                ):
                    continue
            except (ValueError, TypeError):
                continue
            m = members[0]
            if (
                m["identity"] != json.loads(old["identity_json"])
                or m["drive_id"] != f["drive_id"]
                or m["root_id"] != root
                or m["share_hash"] != f["share_hash"]
                or (f["share_fid"] is not None and m["file"]["fid"] != f["share_fid"])
                or (
                    f["share_fid"] is None
                    and json.loads(f["selected_file_ids_json"] or "[]") != [m["file"]["fid"]]
                )
            ):
                continue
            if (
                req.kind == "movie"
                and not conn.execute(
                    """SELECT 1 FROM resource_media_binding b JOIN catalog_media cm ON cm.id=b.media_id
                   WHERE b.id=? AND b.resource_id=? AND b.match_state='confirmed' AND cm.tmdb_id=?
                   AND cm.media_kind='movie'""",
                    (m.get("binding_id"), m["resource_id"], req.tmdbId),
                ).fetchone()
            ):
                continue
            if req.kind == "tv":
                from app.application.upgrade_episode_proof import exact_source_proof

                try:
                    stable = conn.execute(
                        """SELECT e.episode_id FROM media_asset a JOIN episode_asset_identity e
                        ON e.asset_version_id=a.current_version_id WHERE a.id=?""",
                        (aid,),
                    ).fetchone()
                    if stable is None or m["episode_id"] != stable["episode_id"]:
                        continue
                    proof = exact_source_proof(
                        conn, m["episode_id"], m["origin_id"], m["origin_sha256"]
                    )
                except ValueError:
                    continue
                if (
                    m["source_dependency"] != proof.dependency_sha256
                    or m["source_statement"] != proof.claim.declaration_id
                ):
                    continue
            received = _received_file(f["discovered_files_json"], f["fid"])
            if len(received) != 1 or (
                received[0].get("path"),
                received[0].get("size"),
                received[0].get("pickcode"),
            ) != (f["path"], f["size"], f["pickcode"]):
                continue
            name = m["file"]["name"]
            if PurePosixPath(f["original_path"]).name != name or m["file"]["size"] != f["size"]:
                continue
            title = _title(conn, m, name)
            if (
                allow_observed_mismatch or _matches(_format(conn, f["id"]), req.goal, current)
            ) and _declared(title, req.goal, current, partial=True):
                choice = _source(
                    pool,
                    (f["drive_id"], f["transfer_id"]),
                    title,
                    "reuse",
                    "verified",
                )
                choice.add(
                    episode,
                    f["id"],
                    f["size"],
                    {
                        "member": m,
                        "acquisition_id": f["acquisition_id"],
                        "transfer_id": f["transfer_id"],
                        "file": upgrades._cloud_fact(conn, f["id"]),
                        "inspection": inspection_digest(conn, f["id"]),
                    },
                )


def _title(conn, member, fallback):
    row = conn.execute(
        "SELECT title FROM resource_origin WHERE id=? AND resource_id=?",
        (member["origin_id"], member["resource_id"]),
    ).fetchone()
    return row[0] if row and row[0] else fallback


def _cached_sources(conn, req, root, eligible, pool):
    # Reuse an unexpired manifest already acquired for an explicit check.
    # Do not visit provider, mint a ticket, or use an expired or consumed one.
    items = conn.execute(
        """SELECT p.id,p.scope_json,p.expires_at FROM upgrade_acquisition_preview p
        JOIN upgrade_item i ON i.id=p.item_id JOIN upgrade_run r ON r.id=i.run_id
        WHERE r.root_id=? AND r.state='preview' AND r.rule_id IS NULL
        AND json_extract(r.policy_json,'$.tmdbId')=? AND json_extract(r.policy_json,'$.kind')=?
        AND julianday(p.expires_at)>julianday('now') ORDER BY p.expires_at DESC,p.id""",
        (root, req.tmdbId, req.kind),
    )
    for item in items:
        try:
            members = acquisition._members(json.loads(item["scope_json"]))
            # This helper only reads local current-source proofs. No manifest fetch.
            acquisition._select_members(conn, members)
            if acquisition._other_transfer(conn, members[0]):
                continue
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        for m in members:
            info = conn.execute(
                "SELECT asset_id,version_id FROM upgrade_item WHERE id=?", (m["item_id"],)
            ).fetchone()
            target = eligible.get(info["asset_id"]) if info else None
            if not target or info["version_id"] != m["version_id"]:
                continue
            key, old, current = target
            if (
                old["drive_id"] != m["drive_id"]
                or json.loads(old["identity_json"]) != m["identity"]
            ):
                continue
            if req.kind == "tv":
                stable = conn.execute(
                    "SELECT episode_id FROM episode_asset_identity WHERE asset_version_id=?",
                    (m["version_id"],),
                ).fetchone()
                if stable is None or stable["episode_id"] != m.get("episode_id"):
                    continue
            file = m["file"]
            title = _title(conn, m, file["name"])
            if not _declared(file["name"], req.goal, current) or not _declared(
                title, req.goal, current, partial=True
            ):
                continue
            if not conn.execute(
                "SELECT 1 FROM cloud_drive_instance WHERE id=?", (m["drive_id"],)
            ).fetchone():
                continue
            entry = _source(
                pool,
                (m["drive_id"], m["share_hash"], m["run_id"]),
                title,
                "acquire",
                "declared",
            )
            entry.add(
                key,
                file["fid"],
                file["size"],
                {
                    "member": m,
                    "ticket_id": item["id"],
                    "ticket_expires": item["expires_at"],
                    "file": file,
                    "manifest_hash": acquisition._hash(members),
                },
            )


def inspection_digest(conn, identifier):
    fingerprint = current_fingerprint(conn, identifier)
    return acquisition._hash(
        [
            fingerprint,
            [
                tuple(row)
                for row in conn.execute(
                    "SELECT method,payload_sha256 FROM media_specs_evidence WHERE file_id=? AND fingerprint=? ORDER BY method,payload_sha256",
                    (identifier, fingerprint),
                )
            ],
        ]
    )


def current_receipt_digest(conn, row):
    # Extends the qualifying exact-receipt check with a stable fingerprint
    # of its immutable receipt evidence, not an exposed DB identifier.
    receipts = [
        tuple(r)
        for r in conn.execute(
            """SELECT r.id,r.intent_id,r.expected_sha256,r.path,r.drive_id,r.cloud_file_id,r.cloud_path,
                  r.change_seq,wi.state,wi.expected_sha256,wi.committed_change_seq
        FROM asset_delivery_receipt r JOIN artifact_write_intent wi ON wi.id=r.intent_id
        WHERE r.asset_id=? AND r.asset_version_id=?
        ORDER BY r.id""",
            (row["id"], row["version_id"]),
        )
    ]
    upgrades_ = [
        tuple(r)
        for r in conn.execute(
            """SELECT u.id,u.item_id,u.old_version,u.new_version,u.evidence_json,i.state,r.root_id
        FROM upgrade_receipt u JOIN upgrade_item i ON i.id=u.item_id JOIN upgrade_run r ON r.id=i.run_id
        WHERE i.asset_id=? AND u.new_version=? ORDER BY u.id""",
            (row["id"], row["version_id"]),
        )
    ]
    identity_proofs = [
        tuple(r)
        for r in conn.execute(
            "SELECT evidence_kind,evidence_id,proof_sha256,proof_json FROM episode_asset_identity_evidence WHERE asset_version_id=? ORDER BY evidence_kind,evidence_id",
            (row["version_id"],),
        )
    ]
    mappings = [
        tuple(r)
        for r in conn.execute(
            "SELECT episode_id,output_tmdb_id,output_season,output_episode FROM episode_asset_identity WHERE asset_version_id=?",
            (row["version_id"],),
        )
    ]
    return acquisition._hash([receipts, upgrades_, mappings, identity_proofs])


def account_digest(conn, drive_id):
    # Never expose account settings or their low-entropy values. The entire
    # configuration contributes to a private immutable intent snapshot.
    drive = conn.execute(
        "SELECT id,kind FROM cloud_drive_instance WHERE id=?", (drive_id,)
    ).fetchone()
    if drive is None:
        return None
    settings = [
        tuple(r)
        for r in conn.execute(
            "SELECT key,value FROM cloud_drive_config WHERE drive_id=? ORDER BY key", (drive_id,)
        )
    ]
    return acquisition._hash([tuple(drive), settings])


def exact_strm(conn, root, binding, folder, row, old):
    """Verify the exact local artifact; never trust a stale scan alone."""
    registered = conn.execute("SELECT * FROM asset_root WHERE id=?", (root,)).fetchone()
    if (
        registered is None
        or registered["binding_version"] != binding
        or registered["path"] != folder
    ):
        return None
    try:
        with RootReader(Path(folder)) as reader:
            verify_binding(reader, dict(registered))
            file = reader.read(row["path"], 65536)
            if not reader.unchanged():
                return None
        digest = sha256(file.data).hexdigest()
        if digest != row["sha256"] or parse_signed_redirect_url(file.data.decode()) != (
            old["path"],
            old["pickcode"],
            old["drive_id"],
        ):
            return None
        return {
            "sha256": digest,
            "size": file.size,
            "device": file.device,
            "inode": file.inode,
            "mtime_ns": file.mtime_ns,
            "ctime_ns": file.ctime_ns,
        }
    except (OSError, CatalogReadError, UnicodeError, ValueError):
        return None


@dataclass
class Projection:
    view: WashWorkspace
    frozen: dict


def projection(
    conn: sqlite3.Connection, req: WashWorkspaceRequest, cfg: dict, folder: str
) -> Projection:
    root, binding = cfg.get("rootId"), cfg.get("bindingVersion")
    available = bool(
        cfg.get("source") == "filesystem"
        and isinstance(root, str)
        and root
        and type(binding) is int
        and binding > 0
        and folder
    )
    files: list[dict] = []
    if available and isinstance(root, str) and type(binding) is int:
        try:
            _, files = FilesystemLibrary(conn, root, binding, folder).verified_media_snapshot(
                req.kind, req.tmdbId
            )
        except InventoryUnavailable:
            available = False
    by_ep = defaultdict(list)
    seasons = {row["season"] for row in files if row["season"] is not None}
    scoped = [row for row in files if req.season is None or row["season"] == req.season]
    presence: dict[str, bool | None] = {}
    if available:
        try:
            registered = conn.execute("SELECT * FROM asset_root WHERE id=?", (root,)).fetchone()
            with RootReader(Path(folder)) as reader:
                verify_binding(reader, dict(registered))
                for row in scoped:
                    try:
                        presence[row["id"]] = reader.exists(row["path"])
                    except (CatalogReadError, OSError, ValueError):
                        presence[row["id"]] = None
                if not reader.unchanged():
                    presence.clear()
        except (CatalogReadError, OSError, ValueError, TypeError):
            presence.clear()
    for row in scoped:
        # A confirmed local absence is a gap immediately. An unsafe path or
        # a degraded mount is still unknown, never a known missing episode.
        if presence.get(row["id"]) is not False:
            by_ep[_ep(row["season"], row["episode"])].append(row)
    missing = None
    missing_keys: list[str] | None = None
    if scoped and any(value is None for value in (presence.get(row["id"]) for row in scoped)):
        inventory_missing_known = False
    else:
        inventory_missing_known = available
    if req.kind == "tv":
        head = conn.execute(
            """SELECT s.id,s.complete FROM episode_provider_head h
            JOIN episode_provider_snapshot s ON s.id=h.snapshot_id AND s.revision=h.revision AND s.tmdb_id=h.tmdb_id
            WHERE h.tmdb_id=?""",
            (req.tmdbId,),
        ).fetchone()
        if head:
            expected = set()
            known = bool(head["complete"])
            for s, e, date, state in conn.execute(
                """SELECT season,episode,air_date,state FROM episode_provider_episode
                WHERE snapshot_id=? AND tmdb_id=?""",
                (head["id"], req.tmdbId),
            ):
                seasons.add(s)
                if req.season is not None and s != req.season:
                    continue
                air = schedule_state(date)
                if air == AirState.UNKNOWN or state != "observed":
                    known = False
                if air == AirState.DUE:
                    expected.add(_ep(s, e))
            if inventory_missing_known and known and (req.season is None or req.season in seasons):
                missing_keys = sorted(expected - by_ep.keys(), key=_order)
                missing = len(missing_keys)
    elif inventory_missing_known:
        missing_keys = [] if by_ep else ["movie"]
        missing = len(missing_keys)
    pool: dict[str, Choice] = {}
    eligible = {}
    old_by_key: dict = {}
    quality: Counter[str] = Counter()
    unknown = 0
    reasons: dict[str, WashRetainedReason] = {}
    for key, targets in by_ep.items():
        row = targets[0]
        old = (
            _current_file(conn, root, binding, row)
            if len(targets) == 1 and presence.get(row["id"]) is True
            else None
        )
        snapshot = (
            exact_strm(conn, root, binding, folder, row, old)
            if old and len(by_ep) <= 1000
            else None
        )
        fmt = _format(conn, old["id"]) if old and snapshot else None
        blocked = conflict_reason(conn, row["id"]) if len(targets) == 1 else None
        if blocked:
            reasons[key] = blocked
        elif len(targets) != 1 or presence.get(row["id"]) is not True:
            reasons[key] = "inventory_unknown"
        elif not old or old["ownership"] != "system":
            reasons[key] = "ownership_unverified"
        elif not snapshot:
            reasons[key] = "inventory_unknown"
        elif fmt is None:
            reasons[key] = "specs_unverified"
        elif req.goal is None:
            reasons[key] = "goal_required"
        elif (fmt.resolution, fmt.codec, fmt.dynamic) == GOALS[req.goal] and (
            fmt.long_edge <= (3840 if fmt.resolution == 2160 else 1920)
            and fmt.short_edge <= (2160 if fmt.resolution == 2160 else 1080)
        ):
            reasons[key] = "goal_met"
        elif not _eligible(fmt, req.goal):
            reasons[key] = "quality_protected"
        if fmt is None:
            unknown += 1
            quality["规格未验证"] += 1
        else:
            cap = {720: (1280, 720), 1080: (1920, 1080), 2160: (3840, 2160)}[fmt.resolution]
            label = (
                f"{fmt.resolution}p"
                if fmt.long_edge <= cap[0] and fmt.short_edge <= cap[1]
                else f"{fmt.long_edge}×{fmt.short_edge}"
            )
            quality[f"{label} {fmt.codec} {fmt.dynamic}"] += 1
            if (
                key not in reasons
                and old
                and old["ownership"] == "system"
                and _eligible(fmt, req.goal)
            ):
                eligible[row["id"]] = (key, old, fmt)
                old_by_key[key] = old, fmt, snapshot
    if eligible:
        _reuse(conn, req, root, eligible, pool)
        _cached_sources(conn, req, root, eligible, pool)
    # The exact candidate is checked as well as the asset. Removing a single
    # reserved leg must not suppress unrelated available members of a pack.
    blocked_sources: dict[str, WashRetainedReason] = {}
    for choice in pool.values():
        for key, candidate_proof in list(choice.proofs.items()):
            row = by_ep[key][0]
            file = {**candidate_proof["file"], "drive_id": old_by_key[key][0]["drive_id"]}
            conflict = conflict_reason(conn, row["id"], file)
            if conflict:
                blocked_sources[key] = conflict
                choice.files.pop(key, None)
                choice.proofs.pop(key, None)
    # A stale source selector cannot be reused across works, goals, scopes or
    # changed coverage. This is an opaque display handle, never a write token.
    frame = [root, binding, req.kind, req.tmdbId, req.season, req.scope, req.goal]
    source_pool = {}
    for sid, choice in pool.items():
        legs = [
            (key, choice.files[key], by_ep[key][0]["version_id"]) for key in sorted(choice.costs())
        ]
        display_id = sha256(
            json.dumps([frame, sid, legs, choice.evidence], sort_keys=True).encode()
        ).hexdigest()
        source_pool[display_id] = choice
    sources, plan = select_plan(req, source_pool, len(by_ep), available)
    offered = {key for source in sources for key in source.episodes}
    plan.retainedMembers = [
        WashRetainedMember(
            episodeKey=key,
            reason=reasons.get(key)
            or (
                "not_selected" if key in offered else blocked_sources.get(key, "no_eligible_source")
            ),
        )
        for key in sorted(by_ep.keys() - set(plan.episodeKeys), key=_order)
    ]
    plan.missingEpisodeKeys = missing_keys
    selected = []
    within_budget = 1 <= len(plan.groups) <= 40 and 1 <= len(plan.episodeKeys) <= 1000
    complete = within_budget
    for group in plan.groups:
        choice = source_pool[group.sourceId]
        members = []
        for key in group.episodeKeys:
            row = by_ep[key][0]
            old, fmt, snapshot = old_by_key[key]
            proof = choice.proofs.get(key)
            snapshot = snapshot if within_budget else None
            account = account_digest(conn, old["drive_id"]) if within_budget else None
            complete = complete and bool(proof and snapshot and account)
            members.append(
                {
                    "episode": key,
                    "asset_id": row["id"],
                    "version_id": row["version_id"],
                    "path": row["path"],
                    "old": upgrades._cloud_fact(conn, old["id"]),
                    "old_format": asdict(fmt),
                    "old_inspection": inspection_digest(conn, old["id"]),
                    "old_receipt": current_receipt_digest(conn, row),
                    "artifact": snapshot,
                    "source": proof,
                }
            )
        first = members[0]["old"]["drive_id"]
        selected.append(
            {
                "source_id": group.sourceId,
                "action": choice.action,
                "evidence": choice.evidence,
                "name": choice.name,
                "drive_id": first,
                "account": account_digest(conn, first),
                "additional_bytes": group.additionalBytes,
                "members": members,
            }
        )
    for group in selected:
        if group["action"] == "acquire":
            group["target"] = cfg.get("manualWashTarget")
    frozen = {
        "root": root,
        "binding": binding,
        "request": req.model_dump(),
        "groups": selected,
        "complete": complete and bool(selected),
        "plan": plan.model_dump(),
        "missing": missing,
        "present": len(by_ep),
    }
    return Projection(
        WashWorkspace(
            kind=req.kind,
            tmdbId=req.tmdbId,
            scope=req.scope,
            season=req.season,
            seasons=sorted(seasons),
            goal=req.goal,
            mode=req.mode,
            inventory=WashInventory(
                present=len(by_ep),
                missing=missing,
                unverified=unknown,
                quality=[WashQuality(label=k, count=v) for k, v in sorted(quality.items())],
            ),
            sources=sources,
            plan=plan,
            planHash=acquisition._hash(frozen),
        ),
        frozen,
    )


def workspace(conn, req, cfg, folder):
    return projection(conn, req, cfg, folder).view
