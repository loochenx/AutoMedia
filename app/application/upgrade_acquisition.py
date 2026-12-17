"""Use confirmed catalogue coverage without creating subscription tasks."""

from __future__ import annotations
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
import os
from pathlib import PurePosixPath
from uuid import uuid4

from app.application import acquisition, upgrades
from app.application.replacement import require
from app.domain import (
    download_link_hash,
    resource_share_hash,
    resource_url_hash,
    transfer_type_for_url,
)
from app.pipeline_store import PipelineStore
from app.repositories import write_transaction
from app.services.episode_identity.files import capture_original_files, resolve_file_coordinates
from app.services.organizer import VIDEO_EXTENSIONS, is_movie_extra
from app.services.share_pick import names_work
from app.services.pan115 import Pan115Client


def enabled():
    return (
        os.getenv("AUTOMEDIA_ENABLE_UPGRADE_ACQUISITION") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_ACQUISITION") != "1"
    )


def catalogue(conn, policy):
    return [
        dict(r)
        for r in conn.execute(
            """SELECT r.id,r.title,r.share_url,r.transfer_type,r.share_hash,
        b.id AS binding,b.updated_at,m.title AS work,c.season,c.episode,c.coverage_kind,
        EXISTS(SELECT 1 FROM resource_origin o WHERE o.resource_id=r.id AND o.provider=?) AS preferred
        FROM catalog_media m JOIN resource_media_binding b ON b.media_id=m.id AND b.match_state='confirmed'
        JOIN resource_item r ON r.id=b.resource_id JOIN resource_episode_coverage c ON c.binding_id=b.id
        WHERE m.media_kind=? AND m.tmdb_id=? AND r.cloud_type='115' AND coalesce(r.permanent_state,'')=''
        AND NOT EXISTS(SELECT 1 FROM resource_media_binding b2 WHERE b2.resource_id=r.id AND b2.id!=b.id
            AND b2.match_state='confirmed') ORDER BY preferred DESC,r.last_seen_at DESC,r.id LIMIT 10000""",
            (policy.preferredSource, policy.kind, policy.tmdbId),
        )
    ]


def digest(source):
    return sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()


def covers(source, identity):
    if identity["kind"] == "movie":
        return source["coverage_kind"] == "movie"
    return (
        source["season"] == identity["season"]
        and source["coverage_kind"] == "episode"
        and source["episode"] == identity["episode"]
    )


def propose(conn, options, asset, identity, policy, item, automatic):
    if not asset["drive_id"] or not options or (automatic and not policy.autoAcquire):
        return
    old = upgrades.specs(asset["original_path"] or asset["path"])
    matches = []
    for source in options:
        if not covers(source, identity):
            continue
        new = upgrades.specs(source["title"])
        if upgrades.compare(policy, old, new, source["title"], 0) != "upgrade":
            continue
        if conn.execute(
            "SELECT 1 FROM upgrade_attempt WHERE version_id=? AND candidate=? AND policy=?",
            (asset["current_version_id"], digest(source), policy.model_dump_json()),
        ).fetchone():
            continue
        matches.append(
            (
                upgrades.reached(policy, new),
                new["resolution"] or 0,
                new["depth"] or 0,
                source["preferred"],
                source,
            )
        )
    if matches:
        source = max(matches, key=lambda x: x[:4])[-1]
        conn.execute(
            "INSERT INTO upgrade_source VALUES(?,?,?,?,?,?,?,NULL)",
            (
                item,
                source["id"],
                digest(source),
                source["title"][:240],
                asset["drive_id"],
                f"{policy.kind}/{policy.tmdbId}",
                automatic,
            ),
        )


def valid(conn, run, config):
    r = require(
        conn.execute(
            """SELECT r.* FROM upgrade_run r JOIN asset_root b ON b.id=r.root_id
        LEFT JOIN upgrade_rule u ON u.id=r.rule_id WHERE r.id=? AND r.root_id=? AND r.state='preview'
        AND b.health='healthy' AND b.binding_version=? AND b.path=?
        AND (r.rule_id IS NULL OR (u.enabled=1 AND u.deleted_at IS NULL AND r.rule_version=u.version))""",
            (
                run,
                config.inventory["rootId"],
                config.inventory["bindingVersion"],
                config.localMediaRoot,
            ),
        ).fetchone()
    )
    require(not r["rule_id"] or os.getenv("AUTOMEDIA_PAUSE_UPGRADES") != "1")
    return r


def authorize(conn, run, version, items, config, *, automatic=False):
    require(enabled() and items)
    r = valid(conn, run, config)
    require(r["version"] == version and bool(r["rule_id"]) == automatic)
    policy = upgrades.Policy.model_validate_json(r["policy_json"])
    options = {digest(s): s for s in catalogue(conn, policy)}
    now = acquisition.stamp()
    batch = str(uuid4())
    shared = None
    for item, signature in items.items():
        source = require(options.get(signature))
        row = require(
            conn.execute(
                """SELECT s.*,i.version_id FROM upgrade_source s JOIN upgrade_item i ON i.id=s.item_id
            JOIN media_asset a ON i.asset_id=a.id AND a.current_version_id=i.version_id AND a.state='present'
            WHERE i.run_id=? AND i.id=? AND i.state='search' AND s.digest=? AND s.authorized_at IS NULL""",
                (run, item, signature),
            ).fetchone()
        )
        if not shared:
            shared = (row["resource_id"], row["drive_id"])
            if automatic:
                count = conn.execute(
                    """SELECT count(DISTINCT i.transfer_id),count(DISTINCT CASE WHEN s.scope=? THEN i.transfer_id END)
                    FROM upgrade_source s JOIN upgrade_item i ON i.id=s.item_id WHERE s.automatic=1 AND s.authorized_at>=?""",
                    (row["scope"], now[:10]),
                ).fetchone()
                require(
                    count[0] < int(os.getenv("AUTOMEDIA_UPGRADE_DAILY_LIMIT", "3"))
                    and count[1] == 0
                )
            url = source["share_url"]
            share = resource_share_hash(url)
            require(
                not conn.execute(
                    """SELECT 1 FROM transfer_job WHERE drive_id=? AND (share_hash=? OR url_hash=?)
                AND (state NOT IN ('failed','cancelled') OR submitted_at IS NOT NULL)""",
                    (row["drive_id"], share, resource_url_hash(url)),
                ).fetchone()
            )
            root = str(PurePosixPath(config.tempDir) / f"洗版-{policy.kind}-{policy.tmdbId}")
            acquisition.batch_path(root, batch)
            conn.execute(
                """INSERT INTO transfer_job(id,url,url_hash,share_hash,drive_id,target_dir,transfer_type,state,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,'pending',?,?)""",
                (
                    batch,
                    url,
                    resource_url_hash(url),
                    share,
                    row["drive_id"],
                    root,
                    transfer_type_for_url(url),
                    now,
                    now,
                ),
            )
        require(shared == (row["resource_id"], row["drive_id"]))
        conn.execute(
            "INSERT INTO upgrade_attempt VALUES(?,?,?,?,?)",
            (row["version_id"], signature, r["policy_json"], item, now),
        )
        conn.execute("UPDATE upgrade_source SET authorized_at=? WHERE item_id=?", (now, item))
        conn.execute(
            "UPDATE upgrade_item SET state='acquiring',transfer_id=? WHERE id=?", (batch, item)
        )
    conn.execute("UPDATE upgrade_run SET version=version+1 WHERE id=?", (run,))
    return {"id": batch, "version": version + 1}


def check_scope(conn, t, config):
    items = conn.execute(
        """SELECT i.run_id,s.digest,a.current_version_id,i.version_id,a.state FROM upgrade_item i
        JOIN upgrade_source s ON s.item_id=i.id JOIN media_asset a ON a.id=i.asset_id WHERE i.transfer_id=?""",
        (t["id"],),
    ).fetchall()
    require(enabled() and items)
    policy = upgrades.Policy.model_validate_json(
        valid(conn, items[0]["run_id"], config)["policy_json"]
    )
    require(
        str(PurePosixPath(config.tempDir) / f"洗版-{policy.kind}-{policy.tmdbId}")
        == t["target_dir"]
    )
    options = {digest(r): r for r in catalogue(conn, policy)}
    for item in items:
        require(item["current_version_id"] == item["version_id"] and item["state"] == "present")
        require(require(options.get(item["digest"]))["share_url"] == t["url"])


async def submit(engine, t, client, now):
    conn = engine.conn
    check_scope(conn, t, engine.config)
    url = t["url"]
    expected = []
    ids = None
    if t["transfer_type"] == "share":
        listing = await client.walk_share(url, names_work=lambda _: True)
        require(not listing["truncated"] and listing["files"])
        expected = [(f["name"], f["size"]) for f in listing["files"]]
        ids = require(await client.share_root_file_ids(url))
        initial: dict[str, str | None] = dict(
            type="share", share_code=Pan115Client._share_credentials(url)[0]
        )
    else:
        initial = dict(type="offline", provider_receive_id=download_link_hash(url))
    path, cid = await acquisition.bind_empty(conn, client, t, expected)
    with write_transaction(conn):
        check_scope(conn, t, engine.config)
        require(
            conn.execute(
                """UPDATE transfer_job SET state='submitting',submitted_at=?,deadline_at=?,provider_target_cid=?,
            last_checked_at=?,submit_result_json=? WHERE id=? AND state='pending'""",
                (
                    now.isoformat(),
                    (now + timedelta(hours=24)).isoformat(),
                    cid,
                    now.isoformat(),
                    json.dumps(dict(result=initial)),
                    t["id"],
                ),
            ).rowcount
        )
    result = await client.offload(url, path, target_cid=cid, file_ids=ids)
    PipelineStore(conn).update_transfer(
        t["id"],
        state="transferring",
        provider_receive_id=result.get("provider_receive_id"),
        provider_target_cid=result.get("provider_target_cid") or cid,
        submit_result=dict(result=result),
    )


def identify(conn, t, files):
    items = conn.execute(
        """SELECT i.*,v.observation_json,r.policy_json,s.digest FROM upgrade_item i
        JOIN asset_version v ON v.id=i.version_id JOIN upgrade_run r ON r.id=i.run_id
        JOIN upgrade_source s ON s.item_id=i.id WHERE i.transfer_id=?""",
        (t["id"],),
    ).fetchall()
    policy = upgrades.Policy.model_validate_json(items[0]["policy_json"])
    sources = {digest(r): r for r in catalogue(conn, policy)}
    matched: dict[str | None, list[str]] = {}
    source = sources.get(items[0]["digest"])
    if source and policy.kind == "movie":
        videos = [
            f
            for f in files
            if PurePosixPath(f["name"]).suffix.lower() in VIDEO_EXTENSIONS
            and not is_movie_extra(f["name"])
        ]
        if len(videos) == 1 and names_work(videos[0]["name"], [source["work"]]):
            matched[None] = [videos[0]["id"]]
    elif source:
        series = conn.execute(
            "SELECT id FROM episode_series WHERE primary_tmdb_id=?", (policy.tmdbId,)
        ).fetchone()
        if series:
            captured = capture_original_files(files, acquisition.physical_root(conn, t))
            for match in resolve_file_coordinates(conn, series["id"], captured, [source["work"]]):
                if match.state == "resolved" and len(match.episode_ids) == 1:
                    matched.setdefault(match.episode_ids[0], []).append(match.file.file_id)
    for item in items:
        episode = None
        if policy.kind == "tv":
            record = conn.execute(
                "SELECT episode_id FROM episode_asset_identity WHERE asset_version_id=?",
                (item["version_id"],),
            ).fetchone()
            episode = record[0] if record else ""
        ids = matched.get(episode, []) if item["digest"] in sources else []
        file_id = None
        if len(ids) == 1:
            identity = json.loads(item["observation_json"])["identity"]
            file_id = conn.execute(
                "SELECT id FROM cloud_file WHERE transfer_id=? AND fid=?", (t["id"], ids[0])
            ).fetchone()[0]
            conn.execute(
                "UPDATE cloud_file SET identity_json=? WHERE id=?",
                (json.dumps(identity, sort_keys=True), file_id),
            )
        conn.execute(
            "UPDATE upgrade_item SET file_id=?,state='review',reason=? WHERE id=?",
            (file_id, "probe_required" if file_id else "file_identity_unconfirmed", item["id"]),
        )


async def step(engine, now=None):
    if os.getenv("AUTOMEDIA_ENABLE_UPGRADE_ACQUISITION") != "1":
        return False
    conn = engine.conn
    now = now or datetime.now(timezone.utc)
    row = conn.execute(
        """SELECT t.id FROM transfer_job t JOIN upgrade_item i ON i.transfer_id=t.id
       WHERE i.state='acquiring' AND (t.state IN ('submitting','transferring') OR (t.state='pending' AND ?))
       AND (t.last_checked_at IS NULL OR t.last_checked_at<=?) ORDER BY t.state='pending',t.created_at LIMIT 1""",
        (enabled(), (now - timedelta(seconds=30)).isoformat()),
    ).fetchone()
    if not row:
        return False
    store = PipelineStore(conn)
    t = store.get_transfer(row[0])
    try:
        _, client = engine.drive(t["drive_id"])
        if t["state"] == "pending":
            await submit(engine, t, client, now)
            return True
        binding = require(
            conn.execute(
                "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (row[0],)
            ).fetchone()
        )
        require(now.isoformat() < t["deadline_at"])
        state, files = await acquisition.observe(client, t, binding)
        require(state not in {"failed", "conflict"})
        with write_transaction(conn):
            complete = bool(files and t["discovered_files"] == files)
            if complete:
                acquisition.register_files(conn, t, files)
                identify(conn, t, files)
            conn.execute(
                """UPDATE transfer_job SET state=?,last_checked_at=?,updated_at=?,discovered_files_json=?,
                receive_phase=? WHERE id=?""",
                (
                    "completed" if complete else "transferring",
                    now.isoformat(),
                    now.isoformat(),
                    json.dumps(files),
                    "completed" if complete else "waiting_confirmation",
                    row[0],
                ),
            )
    except Exception:
        current = store.get_transfer(row[0])
        if current["state"] == "submitting" and t["state"] == "pending":
            return True
        if current["state"] != "pending" and now.isoformat() < current["deadline_at"]:
            store.update_transfer(row[0], last_checked_at=now.isoformat())
            return True
        with write_transaction(conn):
            conn.execute(
                "UPDATE transfer_job SET state='failed',failure_code='provider_unconfirmed' WHERE id=?",
                (row[0],),
            )
            conn.execute(
                "UPDATE upgrade_item SET state='review',reason='provider_unconfirmed' WHERE transfer_id=?",
                (row[0],),
            )
    return True


def auto_queue(conn, run, config):
    if not enabled():
        return
    options = conn.execute(
        """SELECT s.* FROM upgrade_source s JOIN upgrade_item i ON s.item_id=i.id
        WHERE i.run_id=? AND s.automatic=1 ORDER BY s.resource_id""",
        (run,),
    ).fetchall()
    if options:
        try:
            conn.execute("SAVEPOINT upgrade_quota")
            authorize(
                conn,
                run,
                1,
                {
                    o["item_id"]: o["digest"]
                    for o in options
                    if o["resource_id"] == options[0]["resource_id"]
                },
                config,
                automatic=True,
            )
        except (ValueError, KeyError):
            conn.execute("ROLLBACK TO upgrade_quota")
        finally:
            conn.execute("RELEASE upgrade_quota")
