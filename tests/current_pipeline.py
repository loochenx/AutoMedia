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
