"""Local, signed filesystem fixture for business-stage integration tests."""
from pathlib import Path

from app.application.asset_inventory import register_root, scan_root
from app.config import AppPaths


def configure_delivery(engine, directory: Path) -> None:
    media = Path(engine.config.localMediaRoot)
    media.mkdir(parents=True, exist_ok=True)
    key = directory / 'strm-sign.key'
    key.write_bytes(b'current-pipeline-test-signing-key-32')
    AppPaths.STRM_KEY = key
    root = register_root(engine.conn, media, initialize_marker=True, mount_confirmed=True)
    scan_root(engine.conn, root['id'], signing_key=key.read_bytes())
    engine.drive_repo.add({'id': 'drive', 'name': '115 fixture', 'kind': 'pan115', 'configs': {'cookie': 'test-cookie'}})
    engine.config.inventory = {'source': 'filesystem', 'rootId': root['id'], 'bindingVersion': root['binding_version']}
    engine.config.assetDelivery = {'enabled': True, 'scope': 'all', 'rootId': root['id'], 'driveId': 'drive'}
    capture = engine.store.delivery_context_factory

    def scheduled_fixture(subscription, season, episode):
        # Business-stage fixtures represent already-due episodes. Tests of
        # missing/future schedules supply their own row and are never replaced.
        if subscription.get('kind') == 'tv':
            with engine.conn:
                engine.conn.execute("""INSERT OR IGNORE INTO tmdb_episode_cache
                    (tmdb_id,season,episode,air_date,aired,fetched_at)
                    VALUES (?,?,?,'2000-01-01',1,'2000-01-01T00:00:00+00:00')""",
                    (subscription['tmdb_id'], season, episode))
        return capture(subscription, season, episode)

    engine.store.delivery_context_factory = scheduled_fixture
