"""Read-only file selection and season evidence for the ingestion pipeline."""

from collections.abc import Sequence
from pathlib import Path
import sqlite3
import json
from typing import Any

from app.domain import (
    CandidateMatcher,
    EpisodeFileMatcher,
    download_link_size,
    observed_season_from_files,
    parse_resource_structure,
)
from app.repositories import SubscriptionRepo
from app.services.organizer import VIDEO_EXTENSIONS
from app.services.season_alias import SeasonAliasStore, untranslate
from app.services.share_pick import names_work


Row = dict[str, Any]


def subscription_titles(subscription: Row) -> list[str]:
    values = [subscription.get("title"), subscription.get("original_title")]
    values.extend(str(subscription.get("aliases") or "").replace("，", ",").split(","))
    return list(dict.fromkeys(value.strip() for value in values if value and value.strip()))


def file_sizes(files: Sequence[Row]) -> list[tuple[str, int]]:
    return sorted((str(item["id"]), int(item.get("size") or 0)) for item in files)


def names_movie(path: str, titles: Sequence[str], root: str = "") -> bool:
    # The transfer root is named by us; only the share's own names count.
    value = str(path)
    base = str(root or "").rstrip("/")
    relative = value[len(base) + 1 :] if base and value.startswith(base + "/") else value
    parts = [part for part in relative.split("/") if part][-3:]
    return any(CandidateMatcher.title_matched(part, titles) for part in parts)


def path_names_series(path: str, titles: Sequence[str], root: str = "") -> bool:
    # A series transfer root also identifies unnamed files buried in its share.
    value = str(path)
    parts = [part for part in value.split("/") if part][-3:]
    base = str(root or "").rstrip("/")
    if base and value.startswith(base + "/"):
        parts.append(base.rsplit("/", 1)[-1])
    return any(CandidateMatcher.title_matched(part, titles) for part in parts)


def file_declared_by_link(transfer: Row | None, videos: Sequence[Row]) -> Row | None:
    # Offline downloads can lose spaces in names. A unique declared byte size
    # survives the rename, but a share names a pack and cannot supply this proof.
    if not transfer or transfer.get("transfer_type") == "share":
        return None
    size = download_link_size(str(transfer.get("url") or ""))
    if not size:
        return None
    matches = [item for item in videos if int(item.get("size") or 0) == size]
    return matches[0] if len(matches) == 1 else None


def observed_season_pack(task: Row, files: Sequence[Row]) -> tuple[int, list[int]] | None:
    return observed_season_from_files(files, int(task["season"] or 0))


class PipelineFileMatcher:
    def __init__(
        self, conn: sqlite3.Connection, subscriptions: SubscriptionRepo, aliases: SeasonAliasStore
    ):
        if subscriptions.conn is not conn or aliases.conn is not conn:
            raise ValueError("matching_connection_mismatch")
        self.conn = conn
        self.subscriptions = subscriptions
        self.aliases = aliases

    def subscription(self, subscription_id: str) -> Row:
        row = self.conn.execute(
            "SELECT * FROM subscription WHERE id = ?", (subscription_id,)
        ).fetchone()
        if not row:
            raise KeyError(subscription_id)
        result = dict(row)
        result["enabled"] = bool(result["enabled"])
        return result

    def applied_aliases(self, task: Row) -> dict[int, list[Row]]:
        tmdb_id = task.get("tmdb_id")
        return self.aliases.applied_map(int(tmdb_id)) if tmdb_id else {}

    def alias_coordinates(self, task: Row) -> list[tuple[int, int]]:
        if not task.get("tmdb_id"):
            return []
        candidate = self.conn.execute("SELECT origin_id FROM resource_candidate WHERE id=? AND task_id=?",
                                      (task.get("selected_candidate_id"), task.get("id"))).fetchone()
        return untranslate(self.applied_aliases(task), int(task["season"] or 0), int(task["episode"] or 0),
                           origin_id=str(candidate["origin_id"]) if candidate and candidate["origin_id"] else None)

    def season_is_guessed(self, task: Row, candidate: Row) -> bool:
        if candidate.get("coverage_kind") == "unverified_episode":
            return True
        if not candidate.get("season_guessed"):
            return False
        title = str(candidate.get("title") or "")
        if not title:
            return True
        try:
            titles = subscription_titles(self.subscription(task["subscription_id"]))
        except KeyError:
            return True
        mine = [
            work
            for work in parse_resource_structure(title).works
            if work.title and names_work(work.title, titles)
        ]
        # Multi-show captions can contain a guessed season for a different show.
        return any(work.season_guessed for work in mine) if mine else True

    def observed_wrong_season(
        self, task: Row, files: Sequence[Row]
    ) -> tuple[int, list[int]] | None:
        observed = observed_season_pack(task, files)
        if not observed or any(season == observed[0] for season, _ in self.alias_coordinates(task)):
            return None
        # Compare season aliases, not whether this pack contains the target
        # episode: a partial pack must not rewrite a correct resource's season.
        return observed

    def select_file(
        self, task: Row, files: Sequence[Row], transfer: Row | None = None
    ) -> Row | None:
        if json.loads(task.get('delivery_context_json') or '{}').get('schema')==2:
            from app.services.episode_identity.execution_files import select_received_file
            if transfer is None:return None
            return select_received_file(self.conn,task,list(files),transfer)
        videos = [item for item in files if Path(item["name"]).suffix.lower() in VIDEO_EXTENSIONS]
        titles = subscription_titles(self.subscription(task["subscription_id"]))
        target_dir = str((transfer or {}).get("target_dir") or "")
        if task["media_kind"] == "movie":
            matched = [
                item
                for item in videos
                if names_movie(item.get("path") or item["name"], titles, target_dir)
            ]
            if matched:
                return max(matched, key=lambda item: int(item.get("size") or 0))
            return (
                max(videos, key=lambda item: int(item.get("size") or 0))
                if len(videos) == 1
                else None
            )

        named = [
            item
            for item in videos
            if path_names_series(item.get("path") or item["name"], titles, target_dir)
        ]
        if not named:
            others = [
                title
                for other in self.subscriptions.fetch_all(include_archived=True)
                if other["id"] != task["subscription_id"]
                for title in subscription_titles(other)
            ]
            named = [
                item
                for item in videos
                if not path_names_series(item.get("path") or item["name"], others)
            ]

        # Keep the original fuzzy scorer, including applied publisher aliases.
        coordinates = [(int(task["season"]), int(task["episode"]))]
        coordinates.extend(self.alias_coordinates(task))
        ranked = []
        for item in named:
            value = item.get("path") or item["name"]
            score = max(
                EpisodeFileMatcher.score(value, season, episode) for season, episode in coordinates
            )
            if score:
                ranked.append((score, item))
        if ranked:
            best = max(score for score, _ in ranked)
            winners = [item for score, item in ranked if score == best]
            if len(winners) > 1:
                # A filename's own title breaks a tie created by shared folders.
                self_named = [
                    item
                    for item in winners
                    if CandidateMatcher.title_matched(
                        Path(item.get("path") or item["name"]).name, titles
                    )
                ]
                if len(self_named) == 1:
                    winners = self_named
            if len(winners) == 1:
                return winners[0]
        return file_declared_by_link(transfer, videos)
