"""Read known local artwork through the registered root; never follow symlinks."""

from pathlib import Path, PurePosixPath
import sqlite3

from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.store import CatalogStore
from app.services.library_inventory import FilesystemLibrary


def local_artwork(conn: sqlite3.Connection, asset_id: str, configured_root: str) -> tuple[bytes, str]:
    row = conn.execute('SELECT root_id,path FROM media_asset WHERE id=? AND state=\'present\'', (asset_id,)).fetchone()
    if row is None:
        raise CatalogReadError('artwork_missing')
    root = CatalogStore(conn).root(row['root_id'])
    library = FilesystemLibrary(conn, root['id'], root['binding_version'], configured_root)
    library.require_current()
    parent = PurePosixPath(row['path']).parent
    if parent.name.lower().startswith('season '):
        parent = parent.parent
    with RootReader(Path(root['path'])) as reader:
        verify_binding(reader, root)
        for name in ('poster.jpg', 'poster.png', 'folder.jpg', 'poster.webp'):
            try:
                content = reader.read(str(parent / name), 20 * 1024 * 1024).data
            except CatalogReadError as exc:
                if exc.reason in {'file_unavailable','entry_unavailable'}:
                    continue
                raise
            if content.startswith(b'\xff\xd8\xff'):
                return content, 'image/jpeg'
            if content.startswith(b'\x89PNG\r\n\x1a\n'):
                return content, 'image/png'
            if content.startswith(b'RIFF') and content[8:12] == b'WEBP':
                return content, 'image/webp'
    raise CatalogReadError('artwork_missing')
