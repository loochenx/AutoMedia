"""Offline registration -> collection -> exact proof; no item URL is opened."""
import asyncio
import base64
from datetime import timedelta
from xml.sax.saxutils import escape

import httpx

from app.contracts.external_sources import ExternalSourceCreate, ExternalSourceTest, ExternalSourceUpdate
from app.pipeline_store import iso, utcnow
from app.services.external_feed import FeedClient, _feed, _xml
from app.services.external_manifests import feed_torrent_manifest, resolve_registered_feed
from app.services.external_sources import delete_source, fetch_source, save_source
from current_pipeline import engine_for
from test_resource_gaps import series
from test_torrent_manifest import _args, _encode, _info


def doc(url, value, *, namespace="http://www.w3.org/2005/Atom", content=None, links=None):
    return (f'<feed xmlns="{namespace}"><entry><title>测试剧 S01E06</title>'
            + (links if links is not None else f'<link href="{escape(url)}"/>')
            + (content if content is not None else f'<content type="application/x-bittorrent">{value}</content>')
            + '</entry></feed>').encode()


def parsed(data, kind="rss"):
    return _feed(_xml(data), httpx.Headers(), ExternalSourceTest(kind=kind, url="https://source.invalid/atom"))


def test_bounded_owning_atom_entry_and_namespace_only():
    url, value = _args(_info())
    content = f'<content type="application/x-bittorrent">{value}</content>'
    link = f'<link href="{url}"/>'
    variants = [
        doc(url, value, namespace=""), doc(url, value, namespace="urn:lookalike"),
        doc(url, value, content=content.replace("<content ", '<content xmlns="urn:other" ')),
        doc(url, value, content=content.replace("<content ", '<content src="https://ignored.invalid/x" ')),
        doc(url, value, content=content.replace('x-bittorrent','octet-stream')),
        doc(url, value, links=link.replace("<link ", '<link rel="related" ')),
        doc(url, value, content=content + content), doc(url, value, links=link + link),
        doc(url, value, content=content.replace(value, f"<b>{value}</b>")),
        doc(url, value + "?"), doc(url, "a" * 400_000), doc(url, value, links=link.replace(url, url + "&amp;so=0")),
        doc(url.replace(url[-40:], "a"*40), value),
        doc(url, value, links=link + f'<summary>magnet:?xt=urn:btih:{"a"*40}</summary>'),
        doc(url, value).replace(b'</entry>', b'</entry><entry><title>other</title>' + link.encode() + b'</entry>'),
    ]
    assert all(not any(entry.inline for entry in parsed(body).entries.values()) for body in variants)
    assert not next(iter(parsed(doc(url, value), "torznab").entries.values())).inline
    with_extra = base64.b64encode(_encode({b"announce": b"https://private.invalid/PRIVATE", b"info": _info()})).decode()
    entry = next(iter(parsed(doc(url, with_extra[:10] + "\n" + with_extra[10:])).entries.values()))
    assert entry.inline[0] == base64.b64decode(value)
    assert b"PRIVATE" not in entry.inline[0] and "PRIVATE" not in repr(entry)


def test_registered_revision_selected_work_and_freshness(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path)
    try:
        tv = series(engine)
        url, value = _args(_info())
        source = save_source(conn, ExternalSourceCreate(name="registered", kind="rss", url="https://source.invalid/feed"))
        body = doc(url, value)
        calls = []
        async def get(self, params, validators=None):
            calls.append(params)
            return (_xml(body), httpx.Headers({"ETag": "ver1"})) if body is not None else None
        monkeypatch.setattr(FeedClient, "_get", get)
        def fetch():
            return asyncio.run(fetch_source(conn, source["id"]))
        def resolved(link=url, subs=None):
            return resolve_registered_feed(conn, link, [tv["id"]] if subs is None else subs)
        assert fetch() == 1
        row = conn.execute("SELECT i.origin_id,o.resource_id FROM external_source_item i JOIN resource_origin o ON o.id=i.origin_id").fetchone()
        oid, rid = row
        assert feed_torrent_manifest(conn, resource_id=rid, origin_id=oid, url=url) == value
        assert not feed_torrent_manifest(conn, resource_id="other", origin_id=oid, url=url)
        m = engine.resources.ensure_media_for_subscription(tv)
        engine.resources._upsert_binding(rid, m["id"], "confirmed", 100, "test", {}, [])
        assert resolved().main_path == "Example.Show.S01E06.avi"
        other_sid = save_source(conn, ExternalSourceCreate(name="another registration", kind="rss", url="https://mirror.invalid/"))["id"]
        asyncio.run(fetch_source(conn, other_sid))
        assert not resolved()  # don't choose between two configured authorities
        delete_source(conn, other_sid)
        assert resolved()
        assert not resolved(url + "&so=1") and not resolved(url + "&xl=1")
        assert not resolved(subs=[]) and not resolved(subs=["other"]) and not resolved(subs=[tv["id"], "other"])
        # A different work bound to the same item blocks reuse.
        other = engine.resources.ensure_media_for_subscription({**tv, "tmdb_id": int(tv["tmdb_id"]) + 1})
        engine.resources._upsert_binding(rid, other["id"], "auto", 90, "test", {}, [])
        assert not resolved()
        conn.execute("DELETE FROM resource_media_binding WHERE media_id=?", (other["id"],))
        conn.execute("UPDATE external_atom_manifest SET checked_at=?", (iso(utcnow() - timedelta(hours=25)),))
        conn.commit()
        assert not resolved()
        body = None
        assert fetch() == 0 and resolved()  # same validator/same enabled registration
        conn.execute("UPDATE external_atom_manifest SET fingerprint='wrong'")
        conn.commit()
        assert not resolved()
        body = doc(url, value)
        assert fetch() == 0 and resolved()  # previously cataloged link is still processed
        body = doc(url, value, content='<content type="application/x-bittorrent" src="https://ignored.invalid/file"/>')
        assert fetch() == 0 and not resolved()
        body = doc(url, value)
        assert fetch() == 0 and resolved()
        save_source(conn, ExternalSourceUpdate(enabled=False), source['id'])
        assert not resolved()
        save_source(conn, ExternalSourceUpdate(enabled=True), source['id'])
        assert not resolved()
        assert fetch() == 0 and resolved()
        body = b'<feed xmlns="http://www.w3.org/2005/Atom"/>'
        assert fetch() == 0 and not resolved()
        assert calls == [{}] * 8 and not conn.execute("SELECT 1 FROM transfer_job").fetchone()
        delete_source(conn, source['id'])
        assert not resolved()
    finally:
        conn.close()
