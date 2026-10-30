"""Real origin/cache evidence for tests that exercise automatic rule admission."""

from datetime import date, timedelta

from app.resource_catalog import ResourceCatalog
from app.services.episode_evidence import origin_fingerprint


def record_evidence(store, tmdb_id, publisher_season, decision, **kwargs):
    if kwargs.get("applied_by") == "user":
        return store.record(tmdb_id, publisher_season, decision, **kwargs)
    decision = {**decision, "matches": list(decision.get("matches", []))}
    catalog = ResourceCatalog(store.conn)
    title = f"编号对照测试{tmdb_id}"
    for index, segment in enumerate(decision["candidate"].segments):
        end = segment.publisher_to or segment.publisher_from + 2
        for top in (end, max(segment.publisher_from, end - 1)):
            canonical = segment.to_tmdb(top)
            air_date = (date(2000, 1, 1) + timedelta(days=canonical[1])).isoformat()
            with store.conn:
                store.conn.execute("""INSERT OR IGNORE INTO tmdb_episode_cache
                    (tmdb_id,season,episode,air_date,aired,fetched_at) VALUES (?,?,?,?,1,'2000-01-01')""",
                    (tmdb_id, *canonical, air_date))
            air_date = store.conn.execute("SELECT air_date FROM tmdb_episode_cache WHERE tmdb_id=? AND season=? AND episode=?",
                                           (tmdb_id, *canonical)).fetchone()[0]
            _, origin_id = catalog.ingest("fixture", f"{title} S{publisher_season:02d}E{segment.publisher_from:02d}-E{top:02d}",
                                         f"https://115.com/s/fixture-{tmdb_id}-{publisher_season}-{index}-{top}", published_at=air_date)
            origin = dict(store.conn.execute("SELECT * FROM resource_origin WHERE id=?", (origin_id,)).fetchone())
            decision["matches"].append({"originId": origin_id, "originFingerprint": origin_fingerprint(origin),
                "publisherEpisode": top, "publisherEpisodes": list(range(segment.publisher_from, top + 1)),
                "tmdbSeason": canonical[0], "tmdbEpisode": canonical[1], "airDate": air_date, "days": 0})
    return store.record(tmdb_id, publisher_season, decision, **kwargs)
