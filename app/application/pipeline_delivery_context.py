"""Freeze an opt-in task's delivery boundary without a provider client.

Disabling delivery stops new task capture. Existing tasks keep their policy and
must pass the frozen account, mount, paths, naming and key checks on recovery.
No function here creates a signing key or upgrades an existing legacy task.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.organizer import identity_title


class DeliveryContextError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def read_delivery_key(path: Path) -> bytes:
    """Read the existing regular key, without a cache or a creation fallback."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 32 <= info.st_size <= 4096:
                raise DeliveryContextError("delivery_key_invalid")
            raw = os.read(fd, 4097)
            current = os.stat(path, follow_symlinks=False)
            if len(raw) != info.st_size or (info.st_dev, info.st_ino, info.st_mtime_ns) != (
                current.st_dev, current.st_ino, current.st_mtime_ns
            ):
                raise DeliveryContextError("delivery_key_changed")
            return raw
        finally:
            os.close(fd)
    except OSError:
        raise DeliveryContextError("delivery_key_unavailable") from None


def prepare_delivery_config(value: Any) -> dict:
    if value is None:
        return {"enabled": False}
    if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
        raise DeliveryContextError("delivery_config_invalid")
    if set(value) - {"enabled", "rootId", "driveId", "scope"}:
        raise DeliveryContextError("delivery_config_invalid")
    if value["enabled"] and (value.get("scope") != "all" or any(
        not isinstance(value.get(key), str) or not value[key].strip() for key in ("rootId", "driveId")
    )):
        raise DeliveryContextError("delivery_scope_required")
    return dict(value)


def _settings(config: Any) -> dict:
    values = {key: getattr(config, key, None) for key in (
        "localMediaRoot", "targetDir", "tempDir", "redirectBaseURL", "organizeDedupeRule", "strReplaceRules",
    )}
    for key in ("targetDir", "tempDir"):
        path = values[key]
        if (
            not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or path == "/"
            or str(PurePosixPath(path)) != path or ".." in PurePosixPath(path).parts
            or "\\" in path or "\x00" in path
        ):
            raise DeliveryContextError("delivery_config_path_invalid")
    local = values["localMediaRoot"]
    if not isinstance(local, str) or not Path(local).is_absolute() or str(Path(local)) != local or ".." in Path(local).parts:
        raise DeliveryContextError("delivery_config_path_invalid")
    try:
        url = urlsplit(values["redirectBaseURL"])
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.hostname.lower() in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise DeliveryContextError("delivery_redirect_invalid") from None
    return values


@dataclass(frozen=True)
class FrozenDeliveryContext:
    schema: int
    root_id: str
    binding_version: int
    root_binding_sha256: str
    local_root: str
    cloud_root: str
    temp_root: str
    transfer_target_dir: str
    drive_id: str
    credentials_sha256: str
    signing_key_sha256: str
    settings_sha256: str
    redirect_base_url: str
    naming_json: str
    tmdb_id: int
    media_kind: str
    season: int
    episode: int

    def serialize(self) -> str:
        return _json(asdict(self))


@dataclass(frozen=True)
class FrozenDeliveryContextV2(FrozenDeliveryContext):
    episode_identity_id: str
    mapping_revision: int
    output_tmdb_id: int
    output_season: int
    output_episode: int
    quality_policy_sha256: str


def freeze_episode_context(
    conn: sqlite3.Connection, context: FrozenDeliveryContext, episode_id: str,
    snapshot_id: str, *, output_naming: dict, quality_policy: dict,
) -> FrozenDeliveryContextV2:
    """Create a new V2 envelope; never rewrite a pre-existing task here."""
    from app.services.episode_identity import EpisodeIdentityStore
    if not conn.in_transaction:
        raise RuntimeError('episode_context_requires_caller_transaction')
    identities=EpisodeIdentityStore(conn)
    output=identities.output(episode_id)
    snapshot=conn.execute("SELECT * FROM episode_index_snapshot WHERE id=? AND state='published'",(snapshot_id,)).fetchone()
    identity=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(episode_id,)).fetchone()
    request=conn.execute("SELECT episode_id FROM episode_external_alias WHERE tmdb_id=? AND season=? AND episode=? AND state='active'",
                         (context.tmdb_id,context.season,context.episode)).fetchone()
    if (context.schema!=1 or context.media_kind!='tv' or not snapshot or not identity
            or snapshot['series_id']!=identity['series_id'] or not request or request['episode_id']!=episode_id
            or output is None or output_naming.get('tmdb_id')!=output.tmdb_id
            or not isinstance(output_naming.get('title'),str) or not output_naming['title'].strip()):
        raise DeliveryContextError('episode_output_not_ready')
    naming={key:output_naming.get(key) for key in ('title','release_date','first_air_date','tmdb_id','category')}
    values={**asdict(context),'schema':2,'naming_json':_json(naming),
            'transfer_target_dir':f"{context.temp_root}/{identity_title(naming,naming)}"}
    return FrozenDeliveryContextV2(**values,episode_identity_id=episode_id,mapping_revision=snapshot['revision'],
                                   output_tmdb_id=output.tmdb_id,output_season=output.season,
                                   output_episode=output.episode,quality_policy_sha256=_digest(quality_policy))


def output_task_projection(task: dict, context: FrozenDeliveryContext) -> dict:
    """Only the renderer sees export coordinates; request identity stays frozen."""
    if not isinstance(context,FrozenDeliveryContextV2):
        return dict(task)
    naming=json.loads(context.naming_json)
    return {**task,**{k:naming.get(k) for k in ('title','release_date','first_air_date','category')},
            'tmdb_id':context.output_tmdb_id,'season':context.output_season,'episode':context.output_episode}


def frozen_output_task(task: dict) -> dict:
    """Project an already settled record without consulting live metadata.

    Notifications and scrape jobs must retain the committed output even when
    an administrator later withdraws the current numbering relationship.
    """
    value=json.loads(task.get('delivery_context_json') or '{}')
    if value.get('schema')!=2:
        return dict(task)
    try:
        context=FrozenDeliveryContextV2(**value)
        if ((task['tmdb_id'],task['media_kind'],task['season'],task['episode'])!=
                (context.tmdb_id,context.media_kind,context.season,context.episode)
                or context.output_tmdb_id<1 or context.output_season<0 or context.output_episode<1
                or json.loads(context.naming_json).get('tmdb_id')!=context.output_tmdb_id):
            raise ValueError
    except (ValueError,KeyError,TypeError,AttributeError):
        raise DeliveryContextError('delivery_context_invalid') from None
    return output_task_projection(task,context)


def frozen_episode_output(task: dict) -> dict[str, int] | None:
    """Expose differing output coordinates from the recorded task only."""
    if task.get("media_kind") != "tv":
        return None
    try:
        projected = frozen_output_task(task)
        coordinate = projected["tmdb_id"], projected["season"], projected["episode"]
        if coordinate == (task["tmdb_id"], task["season"], task["episode"]):
            return None
        tmdb_id, season, episode = coordinate
        if not all(type(value) is int for value in coordinate):
            return None
        return {"tmdbId": tmdb_id, "season": season, "episode": episode}
    except (TypeError, ValueError, KeyError, AttributeError):
        # A damaged envelope must not prevent inspection of a historical task.
        return None


def _episode_binding_naming(context: FrozenDeliveryContextV2) -> dict:
    from uuid import UUID
    try:
        if str(UUID(context.episode_identity_id))!=context.episode_identity_id:raise ValueError
    except (ValueError,TypeError,AttributeError):
        raise DeliveryContextError('delivery_episode_identity_invalid') from None
    try:
        naming=json.loads(context.naming_json)
        if not isinstance(naming,dict) or set(naming)-{'title','release_date','first_air_date','tmdb_id','category'}:raise ValueError
    except (ValueError,TypeError):
        raise DeliveryContextError('delivery_context_invalid') from None
    return naming


def validate_episode_bindings(conn: sqlite3.Connection,values: list[tuple[dict,FrozenDeliveryContextV2]]) -> None:
    """Batch the same frozen facts for a bounded preview/coordination operation."""
    if len(values)>1000 or len({task['id'] for task,_ in values})!=len(values):
        raise DeliveryContextError('delivery_episode_binding_input_invalid')
    names={task['id']:_episode_binding_naming(context) for task,context in values}
    bindings={};requests={};outputs: dict[str,list[tuple[int,int,int]]]={}
    for offset in range(0,len(values),400):
        batch=values[offset:offset+400];marks=','.join('?' for _ in batch)
        for row in conn.execute(f"""SELECT b.*,s.revision,s.state FROM episode_task_binding b
            JOIN episode_index_snapshot s ON s.id=b.snapshot_id WHERE b.task_id IN({marks})""",[task['id'] for task,_ in batch]):
            bindings[row['task_id']]=row
        raw=json.dumps([[task['id'],context.tmdb_id,context.season,context.episode] for task,context in batch])
        for row in conn.execute("""SELECT json_extract(q.value,'$[0]') task_id,a.episode_id FROM json_each(?) q
            JOIN episode_external_alias a ON a.tmdb_id=json_extract(q.value,'$[1]') AND a.season=json_extract(q.value,'$[2]')
            AND a.episode=json_extract(q.value,'$[3]') WHERE a.state='active'""",(raw,)):
            requests[row['task_id']]=row['episode_id']
        identifiers=list({context.episode_identity_id for _,context in batch})
        id_marks=','.join('?' for _ in identifiers)
        for identifier in identifiers:outputs[identifier]=[]
        for row in conn.execute(f"""SELECT a.episode_id,a.tmdb_id,a.season,a.episode FROM episode_identity e
            JOIN episode_series s ON s.id=e.series_id JOIN episode_external_alias a ON a.episode_id=e.id
            WHERE e.id IN({id_marks}) AND a.tmdb_id=s.primary_tmdb_id AND a.state='active'
            AND NOT EXISTS(SELECT 1 FROM episode_content_redirect r WHERE r.episode_id=e.id AND r.state='active')""",identifiers):
            outputs[row['episode_id']].append((row['tmdb_id'],row['season'],row['episode']))
    for task,context in values:
        binding=bindings.get(task['id']);expected=(context.output_tmdb_id,context.output_season,context.output_episode)
        if (not binding or binding['episode_id']!=context.episode_identity_id or binding['revision']!=context.mapping_revision
                or binding['state']!='published' or outputs.get(context.episode_identity_id)!=[expected]
                or tuple(binding[k] for k in ('output_tmdb_id','output_season','output_episode'))!=expected
                or requests.get(task['id'])!=context.episode_identity_id or names[task['id']].get('tmdb_id')!=context.output_tmdb_id):
            raise DeliveryContextError('delivery_episode_mapping_changed')


def validate_episode_binding(conn: sqlite3.Connection, task: dict, context: FrozenDeliveryContextV2) -> None:
    validate_episode_bindings(conn,[(task,context)])


def _root(conn: sqlite3.Connection, root_id: str) -> dict:
    row = conn.execute("SELECT * FROM asset_root WHERE id=?", (root_id,)).fetchone()
    if row is None:
        raise DeliveryContextError("delivery_root_missing")
    root = dict(row)
    try:
        with RootReader(Path(root["path"])) as reader:
            verify_binding(reader, root)
    except (CatalogReadError, OSError, ValueError):
        raise DeliveryContextError("delivery_root_binding_invalid") from None
    return root


_MUTABLE_ROOT_FIELDS = frozenset({
    "change_seq", "health", "reason", "published_scan_id", "created_at", "updated_at",
})
_VOLATILE_BINDING_FIELDS = _MUTABLE_ROOT_FIELDS | {"device"}


def _binding(root: dict) -> str:
    # Change sequences, scan freshness and dynamic filesystem st_dev legitimately
    # change across scans or NAS reboots. All stable mount identity fields remain
    # bound here, while _root() verifies the live marker and inode.
    return _digest({key: value for key, value in root.items() if key not in _VOLATILE_BINDING_FIELDS})


def _legacy_binding(root: dict) -> str:
    # Pre-fix frozen tasks hashed asset_root including its persisted device value.
    # Accepting that exact legacy digest alongside live verify_binding preserves
    # existing frozen tasks across upgrades without mutating historical records.
    return _digest({key: value for key, value in root.items() if key not in _MUTABLE_ROOT_FIELDS})


def capture_delivery_context(
    conn: sqlite3.Connection, config: Any, drives: list[dict], subscription: dict,
    season: int, episode: int, *, signing_key_path: Path,
) -> FrozenDeliveryContext | None:
    policy = prepare_delivery_config(getattr(config, "assetDelivery", None))
    if not policy["enabled"]:
        return None
    settings = _settings(config)
    root = _root(conn, policy["rootId"])
    if root["path"] != settings["localMediaRoot"] or root["health"] != "healthy":
        raise DeliveryContextError("delivery_root_not_ready")
    drive = next((d for d in drives if d["id"] == policy["driveId"] and d["kind"] == "pan115"), None)
    if drive is None:
        raise DeliveryContextError("delivery_drive_missing")
    kind = str(subscription["kind"])
    if type(season) is not int or type(episode) is not int or (
        kind == "movie" and (season, episode) != (0, 0)
    ) or (kind == "tv" and (season < 0 or episode < 1)):
        raise DeliveryContextError("delivery_episode_invalid")
    naming = {key: subscription.get(key) for key in (
        "title", "release_date", "first_air_date", "tmdb_id", "category",
    )}
    identity = identity_title({"title": subscription["title"], "tmdb_id": subscription["tmdb_id"]}, naming)
    return FrozenDeliveryContext(
        schema=1, root_id=root["id"], binding_version=int(root["binding_version"]),
        root_binding_sha256=_binding(root), local_root=root["path"], cloud_root=settings["targetDir"],
        temp_root=settings["tempDir"], transfer_target_dir=f"{settings['tempDir']}/{identity}",
        drive_id=drive["id"], credentials_sha256=_digest(drive.get("configs", {})),
        signing_key_sha256=hashlib.sha256(read_delivery_key(signing_key_path)).hexdigest(),
        settings_sha256=_digest(settings), redirect_base_url=settings["redirectBaseURL"],
        naming_json=_json(naming), tmdb_id=int(subscription["tmdb_id"]), media_kind=kind,
        season=season, episode=episode,
    )


def validate_recorded_task_context(conn: sqlite3.Connection, task: dict) -> FrozenDeliveryContext:
    """Validate persisted identity and mapping only. No filesystem, credentials or provider I/O.

    Read models may use this to attribute historical evidence to a current task.
    Commands must still validate the entire live delivery context below.
    """
    policy = task.get("completion_policy", "legacy_emby")
    if policy in {"legacy_emby", "legacy_dual"}:
        raise DeliveryContextError("delivery_policy_retired")
    if policy != "asset_delivery_v1":
        raise DeliveryContextError("delivery_policy_unknown")
    try:
        value = json.loads(task["delivery_context_json"])
        context = (FrozenDeliveryContextV2(**value) if task["media_kind"] == "tv" else FrozenDeliveryContext(**value))
        integer_fields={"schema","binding_version","tmdb_id","season","episode"}
        if isinstance(context,FrozenDeliveryContextV2):
            integer_fields.update({"mapping_revision","output_tmdb_id","output_season","output_episode"})
        if (
            type(context.schema) is not int or context.schema != (2 if task["media_kind"] == "tv" else 1)
            or any(type(value[field]) is not int for field in integer_fields)
            or context.binding_version < 1 or context.tmdb_id <= 0
            or any(not isinstance(v, str) or not v for k, v in value.items() if k not in integer_fields)
            or any(re.fullmatch(r"[0-9a-f]{64}", value[field]) is None for field in (
                "root_binding_sha256", "credentials_sha256", "signing_key_sha256", "settings_sha256",
            ))
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise DeliveryContextError("delivery_context_invalid") from None
    if isinstance(context,FrozenDeliveryContextV2):
        if (context.mapping_revision<1 or context.output_tmdb_id<1 or context.output_season<0
                or context.output_episode<1 or re.fullmatch(r'[0-9a-f]{64}',context.quality_policy_sha256) is None):
            raise DeliveryContextError('delivery_context_invalid')
        validate_episode_binding(conn,task,context)
    if (task["tmdb_id"], task["media_kind"], task["season"], task["episode"]) != (
        context.tmdb_id, context.media_kind, context.season, context.episode,
    ) or task.get("frozen_cloud_root") != context.cloud_root:
        raise DeliveryContextError("delivery_task_identity_changed")
    return context


def validate_delivery_context(
    conn: sqlite3.Connection, config: Any, drives: list[dict], task: dict, *, signing_key_path: Path,
) -> FrozenDeliveryContext | None:
    context = validate_recorded_task_context(conn, task)
    settings = _settings(config)
    if _digest(settings) != context.settings_sha256 or any((
        settings["localMediaRoot"] != context.local_root, settings["targetDir"] != context.cloud_root,
        settings["tempDir"] != context.temp_root, settings["redirectBaseURL"] != context.redirect_base_url,
    )):
        raise DeliveryContextError("delivery_configuration_changed")
    root = _root(conn, context.root_id)
    if (
        context.root_binding_sha256 not in {_binding(root), _legacy_binding(root)}
        or root["binding_version"] != context.binding_version
    ):
        raise DeliveryContextError("delivery_binding_changed")
    drive = next((d for d in drives if d["id"] == context.drive_id and d["kind"] == "pan115"), None)
    if drive is None or _digest(drive.get("configs", {})) != context.credentials_sha256:
        raise DeliveryContextError("delivery_account_changed")
    if hashlib.sha256(read_delivery_key(signing_key_path)).hexdigest() != context.signing_key_sha256:
        raise DeliveryContextError("delivery_key_changed")
    if task.get("cloud_drive_id") not in {None, context.drive_id}:
        raise DeliveryContextError("delivery_task_drive_changed")
    return context
