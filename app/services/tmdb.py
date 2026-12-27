import logging
import asyncio
from time import monotonic
from typing import List, Dict, Any, Optional

import httpx

from app.config import DEFAULT_TMDB_API_BASE_URL
from app.contracts.episodes import AirState, schedule_state
from app.services.http_clients import service_client

logger = logging.getLogger("tmdb")


def _first_runtime(row: Dict[str, Any]) -> Optional[int]:
    """Minutes per episode (tv) or per feature (movie), whichever TMDB gave."""
    for value in (row.get("runtime"), *(row.get("episode_run_time") or [])):
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            continue
        if minutes > 0:
            return minutes
    return None

class TMDBCandidate:
    def __init__(self, id: int, title: str, original_title: Optional[str],
                 year: Optional[int], poster_path: Optional[str],
                 origin_country: List[str], original_language: Optional[str],
                 release_date: Optional[str] = None, first_air_date: Optional[str] = None):
        self.id = id
        self.title = title
        self.original_title = original_title
        self.year = year
        self.poster_path = poster_path
        self.origin_country = origin_country
        self.original_language = original_language
        self.release_date = release_date
        self.first_air_date = first_air_date

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "originalTitle": self.original_title,
            "year": self.year,
            "posterPath": self.poster_path,
            "originCountry": self.origin_country,
            "originalLanguage": self.original_language,
            "releaseDate": self.release_date,
            "firstAirDate": self.first_air_date
        }

class TMDBTVDetailsResult:
    def __init__(self, expected_episodes: Dict[int, int], last_episode_to_air: Optional[str],
                 next_episode_to_air: Optional[str], last_aired_season: Optional[int],
                 last_aired_episode: Optional[int], next_aired_season: Optional[int],
                 next_aired_episode: Optional[int], next_episode_air_date: Optional[str],
                 status: Optional[str], poster_path: Optional[str],
                 overview: Optional[str], first_air_date: Optional[str]):
        self.expected_episodes = expected_episodes
        self.last_episode_to_air = last_episode_to_air
        self.next_episode_to_air = next_episode_to_air
        self.last_aired_season = last_aired_season
        self.last_aired_episode = last_aired_episode
        self.next_aired_season = next_aired_season
        self.next_aired_episode = next_aired_episode
        self.next_episode_air_date = next_episode_air_date
        self.status = status
        self.poster_path = poster_path
        self.overview = overview
        self.first_air_date = first_air_date
        self.fetch_error: Exception | None = None
        self.english_title: str | None = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "expectedEpisodes": self.expected_episodes,
            "lastEpisodeToAir": self.last_episode_to_air,
            "nextEpisodeToAir": self.next_episode_to_air,
            "lastAiredSeason": self.last_aired_season,
            "lastAiredEpisode": self.last_aired_episode,
            "nextAiredSeason": self.next_aired_season,
            "nextAiredEpisode": self.next_aired_episode,
            "nextEpisodeAirDate": self.next_episode_air_date,
            "status": self.status,
            "posterPath": self.poster_path,
            "overview": self.overview,
            "firstAirDate": self.first_air_date
        }

class TMDBSearchUnavailable(RuntimeError):
    pass


def _english_series_title(detail: dict, tmdb_id: int) -> str | None:
    if detail.get("id") != tmdb_id:
        return None
    payload = detail.get("translations")
    rows = payload.get("translations") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    titles: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("iso_639_1") != "en":
            continue
        data = row.get("data")
        name = data.get("name") if isinstance(data, dict) else None
        region = row.get("iso_3166_1")
        if isinstance(name, str) and isinstance(region, str) and 4 <= len(name.strip()) <= 200:
            titles.setdefault(region, " ".join(name.split()))
    return titles.get("US") or titles.get("GB") or next(iter(titles.values()), None)


class TMDBClient:
    def __init__(
        self,
        api_key: str,
        proxy: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        self.api_key = api_key
        self.base_url = (base_url or DEFAULT_TMDB_API_BASE_URL).strip().rstrip("/")
        self.proxy = (proxy or "").strip() or None
        self.tv_details_cache: Dict[int, TMDBTVDetailsResult] = {}
        self.tv_details_expiry: dict[int, float] = {}
        self.cache_lock = asyncio.Lock()

    def _httpx_client(self) -> httpx.AsyncClient:
        limits = httpx.Limits(max_keepalive_connections=5, max_connections=10)
        if self.proxy and self.proxy.strip():
            return httpx.AsyncClient(proxy=self.proxy.strip(), limits=limits, timeout=15.0)
        return httpx.AsyncClient(limits=limits, timeout=15.0)

    async def search_movie(self, title: str, year: Optional[int] = None, *, strict: bool = False) -> List[TMDBCandidate]:
        params = {
            "api_key": self.api_key,
            "query": title,
            "language": "zh-CN"
        }
        if year:
            params["year"] = str(year)

        try:
            async with service_client("tmdb", self.proxy, self._httpx_client) as client:
                resp = await client.get(f"{self.base_url}/search/movie", params=params)
                resp.raise_for_status()
                results = resp.json()["results"]
                if not isinstance(results, list):
                    raise ValueError("invalid TMDB search results")
                candidates = []
                for row in results:
                    r_date = row.get("release_date")
                    candidates.append(TMDBCandidate(
                        id=row["id"],
                        title=row.get("title", ""),
                        original_title=row.get("original_title"),
                        year=int(r_date[:4]) if r_date else None,
                        poster_path=row.get("poster_path"),
                        origin_country=row.get("origin_country") or [],
                        original_language=row.get("original_language"),
                        release_date=r_date
                    ))
                return candidates
        except Exception as e:
            logger.warning("TMDB search failed (%s)", type(e).__name__)
            if strict:
                raise TMDBSearchUnavailable() from None
            return []

    async def search_tv(self, title: str, year: Optional[int] = None, *, strict: bool = False) -> List[TMDBCandidate]:
        params = {
            "api_key": self.api_key,
            "query": title,
            "language": "zh-CN"
        }
        if year:
            params["first_air_date_year"] = str(year)

        try:
            async with service_client("tmdb", self.proxy, self._httpx_client) as client:
                resp = await client.get(f"{self.base_url}/search/tv", params=params)
                resp.raise_for_status()
                results = resp.json()["results"]
                if not isinstance(results, list):
                    raise ValueError("invalid TMDB search results")
                candidates = []
                for row in results:
                    f_date = row.get("first_air_date")
                    candidates.append(TMDBCandidate(
                        id=row["id"],
                        title=row.get("name", ""),
                        original_title=row.get("original_name"),
                        year=int(f_date[:4]) if f_date else None,
                        poster_path=row.get("poster_path"),
                        origin_country=row.get("origin_country") or [],
                        original_language=row.get("original_language"),
                        first_air_date=f_date
                    ))
                return candidates
        except Exception as e:
            logger.warning("TMDB search failed (%s)", type(e).__name__)
            if strict:
                raise TMDBSearchUnavailable() from None
            return []

    async def tv_show_details(self, tmdb_id: int, *, force: bool = False) -> TMDBTVDetailsResult:
        async with self.cache_lock:
            if not force and self.tv_details_expiry.get(tmdb_id, 0) > monotonic():
                return self.tv_details_cache[tmdb_id]

        params = {
            "api_key": self.api_key,
            "language": "zh-CN",
            "append_to_response": "translations",
        }

        try:
            async with service_client("tmdb", self.proxy, self._httpx_client) as client:
                resp = await client.get(f"{self.base_url}/tv/{tmdb_id}", params=params, timeout=10.0)
                resp.raise_for_status()
                detail = resp.json()

                # Parse expected episodes per season
                expected_episodes = {}
                for s in detail.get("seasons", []) or []:
                    expected_episodes[int(s["season_number"])] = max(0, int(s.get("episode_count") or 0))

                # Last/Next episode formatting
                last_ep_info = detail.get("last_episode_to_air")
                last_ep_str = None
                if last_ep_info:
                    name = f" - {last_ep_info['name']}" if last_ep_info.get("name") else ""
                    air_date = f" ({last_ep_info['air_date']})" if last_ep_info.get("air_date") else ""
                    last_ep_str = f"S{last_ep_info['season_number']}E{last_ep_info['episode_number']}{name}{air_date}"

                next_ep_info = detail.get("next_episode_to_air")
                next_ep_str = None
                if next_ep_info:
                    name = f" - {next_ep_info['name']}" if next_ep_info.get("name") else ""
                    air_date = f" ({next_ep_info['air_date']})" if next_ep_info.get("air_date") else ""
                    next_ep_str = f"S{next_ep_info['season_number']}E{next_ep_info['episode_number']}{name}{air_date}"

                last_aired_s = last_ep_info.get("season_number") if last_ep_info else None
                last_aired_e = last_ep_info.get("episode_number") if last_ep_info else None
                next_aired_s = next_ep_info.get("season_number") if next_ep_info else None
                next_aired_e = next_ep_info.get("episode_number") if next_ep_info else None
                next_air_date = next_ep_info.get("air_date") if next_ep_info else None

                result = TMDBTVDetailsResult(
                    expected_episodes=expected_episodes,
                    last_episode_to_air=last_ep_str,
                    next_episode_to_air=next_ep_str,
                    last_aired_season=last_aired_s,
                    last_aired_episode=last_aired_e,
                    next_aired_season=next_aired_s,
                    next_aired_episode=next_aired_e,
                    next_episode_air_date=next_air_date,
                    status=detail.get("status"),
                    poster_path=detail.get("poster_path"),
                    overview=detail.get("overview"),
                    first_air_date=detail.get("first_air_date")
                )
                result.english_title = _english_series_title(detail, tmdb_id)
        except Exception as e:
            logger.warning("Failed to fetch TMDB details for %s (%s)", tmdb_id, type(e).__name__)
            # Cache a dummy empty response with a short TTL (5 min) to avoid hammering
            result = TMDBTVDetailsResult(
                expected_episodes={},
                last_episode_to_air=None,
                next_episode_to_air=None,
                last_aired_season=None,
                last_aired_episode=None,
                next_aired_season=None,
                next_aired_episode=None,
                next_episode_air_date=None,
                status=None,
                poster_path=None,
                overview=None,
                first_air_date=None
            )
            result.fetch_error = e

        async with self.cache_lock:
            self.tv_details_cache[tmdb_id] = result
            self.tv_details_expiry[tmdb_id] = monotonic() + (300 if result.fetch_error else 1800)
        return result

    async def season_episodes(self, tmdb_id: int, season: int) -> List[Dict[str, Any]]:
        """Return episode air dates for one season; future episodes stay cached but are not aired."""
        params = {"api_key": self.api_key, "language": "zh-CN"}
        async with service_client("tmdb", self.proxy, self._httpx_client) as client:
            response = await client.get(
                f"{self.base_url}/tv/{int(tmdb_id)}/season/{int(season)}",
                params=params,
                timeout=10.0,
            )
            response.raise_for_status()
        result = []
        for row in response.json().get("episodes", []) or []:
            air_date = row.get("air_date")
            aired = schedule_state(air_date) == AirState.DUE
            result.append({
                "id": int(row["id"]) if row.get("id") is not None else None,
                "season": int(row["season_number"]) if row.get("season_number") is not None else int(season),
                "episode": int(row.get("episode_number") or 0),
                "title": row.get("name"),
                "air_date": air_date,
                "aired": aired,
            })
        return [item for item in result if item["episode"] > 0]

    async def season_details(self, tmdb_id: int, season: int) -> Dict[str, Any]:
        """Return one season and its episodes, in the shape the scraper writes out.

        ``season_episodes`` answers a different question -- which episodes have
        aired -- and deliberately drops everything an NFO needs.  One TMDB call
        covers both the season record and every episode in it.
        """
        params = {"api_key": self.api_key, "language": "zh-CN"}
        async with service_client("tmdb", self.proxy, self._httpx_client) as client:
            response = await client.get(
                f"{self.base_url}/tv/{int(tmdb_id)}/season/{int(season)}",
                params=params,
                timeout=10.0,
            )
            response.raise_for_status()
        row = response.json()
        number = row.get("season_number")
        raw_episodes = row.get("episodes")
        return {
            "season": int(number) if number is not None else int(season),
            "name": row.get("name") or "",
            "overview": row.get("overview"),
            "posterPath": row.get("poster_path"),
            "airDate": row.get("air_date"),
            "rawEpisodeCount": len(raw_episodes) if isinstance(raw_episodes, list) else None,
            "episodeRowsComplete": isinstance(raw_episodes, list) and all(
                isinstance(item, dict) and type(item.get("season_number")) is int
                and type(item.get("episode_number")) is int and item["episode_number"] > 0
                for item in raw_episodes),
            "episodes": [
                {
                    "id": int(item["id"]) if item.get("id") is not None else None,
                    "season": int(item["season_number"]) if item.get("season_number") is not None else int(season),
                    "episode": int(item.get("episode_number") or 0),
                    "title": item.get("name") or "",
                    "overview": item.get("overview"),
                    "airDate": item.get("air_date"),
                    "rating": round(float(item.get("vote_average") or 0.0), 1) or None,
                }
                for item in row.get("episodes", []) or []
                if int(item.get("episode_number") or 0) > 0
            ],
        }

    async def episode_groups(self, tmdb_id: int) -> List[Dict[str, Any]]:
        """这部剧有哪些「剧集组」——发布组的季，多半就在里面。

        TMDB 的剧集组是编号的第二套说法：一念永恒 TMDB 只有一季 200 集，而
        「分季（Seasons）」这一组把它切成磨砺篇 52 集、传承篇 54 集、质子篇
        59 集、最终篇 35 集——发布组说的「第 3 季」就是质子篇。

        只报形状，不下判断：``episode_count`` 为 0 的空组照样返回，由调用方
        决定信不信。沧元图那 6 组里就有两组是空的。
        """

        params = {"api_key": self.api_key, "language": "zh-CN"}
        async with service_client("tmdb", self.proxy, self._httpx_client) as client:
            response = await client.get(
                f"{self.base_url}/tv/{int(tmdb_id)}/episode_groups",
                params=params, timeout=10.0,
            )
            response.raise_for_status()
        return [
            {
                "id": str(row["id"]),
                "name": row.get("name") or "",
                "type": int(row.get("type") or 0),
                "groupCount": int(row.get("group_count") or 0),
                "episodeCount": int(row.get("episode_count") or 0),
                "countsKnown": type(row.get("group_count")) is int and type(row.get("episode_count")) is int,
            }
            for row in response.json().get("results", []) or []
        ]

    async def episode_group(self, group_id: str) -> List[Dict[str, Any]]:
        """一个剧集组里各段的分界：每段第一集在 TMDB 本体的什么位置。

        ``order`` 是段序号，``episodes`` 里每一集都带着它自己的
        ``season_number`` / ``episode_number``——那是 TMDB 本体的坐标，正是
        我们要的偏移。
        """

        params = {"api_key": self.api_key, "language": "zh-CN"}
        async with service_client("tmdb", self.proxy, self._httpx_client) as client:
            response = await client.get(
                f"{self.base_url}/tv/episode_group/{group_id}",
                params=params, timeout=10.0,
            )
            response.raise_for_status()
        groups = []
        for row in response.json().get("groups", []) or []:
            episodes = [
                {
                    "id": int(item["id"]) if item.get("id") is not None else None,
                    "order": int(item["order"]) if item.get("order") is not None else None,
                    "season": int(item.get("season_number") or 0),
                    "episode": int(item.get("episode_number") or 0),
                    "airDate": item.get("air_date"),
                }
                for item in row.get("episodes", []) or []
                if int(item.get("episode_number") or 0) > 0
            ]
            groups.append({
                "id": str(row["id"]) if row.get("id") is not None else None,
                "providerOrder": int(row["order"]) if row.get("order") is not None else None,
                "order": int(row.get("order") or 0),
                "name": row.get("name") or "",
                "rawEpisodeCount": len(row["episodes"]) if isinstance(row.get("episodes"), list) else None,
                "episodes": episodes,
            })
        return groups

    async def media_details(self, media_type: str, tmdb_id: int, *, include_specials: bool = False) -> Dict[str, Any]:
        kind = "movie" if media_type == "movie" else "tv"
        params = {"api_key": self.api_key, "language": "zh-CN"}
        async with service_client("tmdb", self.proxy, self._httpx_client) as client:
            response = await client.get(
                f"{self.base_url}/{kind}/{int(tmdb_id)}", params=params, timeout=10.0
            )
            response.raise_for_status()
        row = response.json()
        return {
            "id": int(row["id"]),
            "mediaType": kind,
            "title": row.get("title") or row.get("name") or "",
            "originalTitle": row.get("original_title") or row.get("original_name"),
            "overview": row.get("overview"),
            "posterPath": row.get("poster_path"),
            "backdropPath": row.get("backdrop_path"),
            "releaseDate": row.get("release_date") or row.get("first_air_date"),
            "firstAirDate": row.get("first_air_date"),
            "status": row.get("status"),
            "rating": round(float(row.get("vote_average") or 0.0), 1) or None,
            "runtime": _first_runtime(row),
            "genres": [item.get("name") for item in row.get("genres", []) if item.get("name")],
            "seasonRowsComplete": isinstance(row.get("seasons"), list) and all(
                isinstance(item, dict) and type(item.get("season_number")) is int
                and item["season_number"] >= 0 for item in row["seasons"]),
            "seasons": [
                {
                    "season": int(item.get("season_number") or 0),
                    "episodeCount": int(item.get("episode_count") or 0),
                    "episodeCountKnown": type(item.get("episode_count")) is int and item["episode_count"] >= 0,
                    "name": item.get("name"),
                }
                for item in row.get("seasons", [])
                if int(item.get("season_number") or 0) > 0 or include_specials and item.get("season_number") == 0
            ],
        }

    async def ping(self, *, reuse: bool = True) -> bool:
        params = {"api_key": self.api_key}
        try:
            async with service_client("tmdb", self.proxy, self._httpx_client, reuse=reuse) as client:
                resp = await client.get(f"{self.base_url}/configuration", params=params, timeout=5.0)
                return resp.status_code == 200
        except Exception:
            return False
