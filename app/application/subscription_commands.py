"""One owner for subscription, source and durable queue writes."""

import re
import sqlite3
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from app.application.subscriptions import (
    SubscriptionAlreadyExists, SubscriptionApplicationService, SubscriptionNotFound, SubscriptionValidationError,
    validate_preferences,
)
from app.contracts.media import TMDB_POSTER_BASE_URL, tmdb_poster_path
from app.contracts.moviepilot import MoviePilotSubscription
from app.contracts.subscriptions import SubscriptionCommand
from app.db import SubscriptionRepo
from app.pipeline_store import iso


PLAYER_SOURCE = "player:account"


class SubscriptionConflict(ValueError):
    pass


@contextmanager
def command_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        raise RuntimeError("subscription_command_requires_idle_connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


class _TransactionRepository:
    """The shared rules cannot commit the outer command's transaction."""

    def __init__(self, conn: sqlite3.Connection, source: str | None):
        self.repo = SubscriptionRepo(conn)
        self.source = source

    def fetch_all(self, include_archived=False):
        return self.repo.fetch_all(include_archived)

    def add(self, item):
        return self.repo.add(item, commit=False, source=self.source)

    def delete(self, identifier):
        self.repo.delete(identifier, commit=False)

    def restore(self, identifier):
        return self.repo.restore(identifier, commit=False)


class SubscriptionCommands:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def _enqueue(self, subscription_id, source, *, mode="reconcile", **_options):
        from app.job_center.store import JobStore

        token = self.conn.execute("SELECT reconcile_token FROM subscription WHERE id=?", (subscription_id,)).fetchone()[0]
        result = JobStore(self.conn).enqueue(
            module="system", kind="subscription_reconcile", title="订阅缺集核对",
            source=source, target_type="subscription", target_id=subscription_id,
            mode=f"scope:{token}" if token else mode,
            metadata={"prewarmAfterReconcile": True, "classifyResources": True},
            progress_unit="订阅", indeterminate=True, commit=False,
        )
        return {"jobId": result["job"]["id"]}

    def _rules(self, source: str | None = "native"):
        return SubscriptionApplicationService(
            _TransactionRepository(self.conn, source), lambda _: 0, self._enqueue,
        )

    def create(self, command: SubscriptionCommand, *, create_only: bool = False):
        with command_transaction(self.conn):
            stored = self.conn.execute(
                """SELECT id FROM subscription WHERE tmdb_id=? AND kind=? AND archived_at IS NOT NULL
                   AND (kind='movie' OR season IS ?) ORDER BY archived_at DESC LIMIT 1""",
                (command.tmdb_id, command.kind, command.season),
            ).fetchone()
            if create_only and stored:
                raise SubscriptionAlreadyExists("该范围已有归档订阅，请查看原记录后恢复")
            if command.kind == "tv" and self.conn.execute(
                """SELECT 1 FROM subscription WHERE kind='tv' AND tmdb_id=? AND archived_at IS NULL
                   AND (season IS NULL OR ? IS NULL) AND (season IS NOT ? OR ?)""",
                (command.tmdb_id, command.season, command.season, create_only),
            ).fetchone():
                raise SubscriptionAlreadyExists("整剧与分季订阅的范围重叠，请查看原订阅")
            if stored:
                self._require_reconcile(stored["id"])
            return self._rules().create(command)

    def _check_scope(self, row: sqlite3.Row, season: int | None) -> None:
        if row["kind"] == "tv" and self.conn.execute(
            """SELECT 1 FROM subscription WHERE id<>? AND kind='tv' AND tmdb_id=?
               AND archived_at IS NULL AND (season IS NULL OR ? IS NULL OR season=?)""",
            (row["id"], row["tmdb_id"], season, season),
        ).fetchone():
            raise SubscriptionConflict("整剧或分季范围与已有订阅重叠，请查看原订阅")

    def _expire_selection(self, subscription_id: str) -> None:
        # Invalidate forms opened before a pause, including after a later restore.
        self.conn.execute("""UPDATE pipeline_task SET updated_at=?
            WHERE subscription_id=? AND state='awaiting_selection'""", (iso(), subscription_id))

    def update_native(self, subscription_id: str, changes: dict[str, Any]) -> None:
        """Apply management preferences atomically, preserving player identity."""
        columns = {"enabled": "enabled", "season": "season", "startEpisode": "start_episode",
                   "category": "category", "aliases": "aliases", "resolution": "resolution", "quality": "quality",
                   "preferredSource": "preferred_source"}
        preferences = {"resolution", "quality", "preferredSource"}
        if changes.keys() - columns.keys() - {"wholeSeries"}:
            raise SubscriptionValidationError("不支持的订阅字段")
        values = {key: value for key, value in changes.items()
                  if key != "wholeSeries" and (value is not None or key in preferences)}
        if "preferredSource" in values and values["preferredSource"] not in (None, "pansou", "rss", "telegram", "torznab"):
            raise SubscriptionValidationError("不支持的来源偏好")
        for key in ("resolution", "quality"):
            if key in values and values[key] == "":
                values[key] = None
        if changes.get("wholeSeries") is True:
            if "season" in values:
                raise SubscriptionValidationError("请选择整剧或指定季")
            values["season"] = None
        validate_preferences(values.get("resolution"), values.get("quality"))
        if values.get("season") is not None and (type(values["season"]) is not int or values["season"] < 0):
            raise SubscriptionValidationError("季号无效")
        if "startEpisode" in values and (type(values["startEpisode"]) is not int or values["startEpisode"] < 1):
            raise SubscriptionValidationError("起始集数无效")
        try:
            with command_transaction(self.conn):
                current = self.conn.execute("SELECT * FROM subscription WHERE id=?", (subscription_id,)).fetchone()
                if current is None:
                    raise SubscriptionNotFound("订阅不存在")
                if current["archived_at"] is not None and (values.get("enabled") or preferences.intersection(values)):
                    raise SubscriptionConflict("归档订阅请先恢复")
                if current["kind"] == "movie" and "season" in values:
                    values["season"] = None
                if "season" in values and current["archived_at"] is None:
                    self._check_scope(current, values["season"])
                if any(k in values and current[columns[k]] != values[k] for k in ("season", "enabled", "startEpisode")):
                    self._expire_selection(subscription_id)
                for key, value in values.items():
                    if key == "enabled":
                        value = int(value)
                    self.conn.execute(f"UPDATE subscription SET {columns[key]}=? WHERE id=?", (value, subscription_id))
                if values.keys() - preferences:
                    self.conn.execute("UPDATE subscription SET player_cancelled_at=NULL WHERE id=?", (subscription_id,))
                    self._source(subscription_id, "native", True)
                if values.get("enabled") is False:
                    self._cancel_queued_jobs(subscription_id)
                elif (
                    current["archived_at"] is None and values.get("enabled", current["enabled"])
                    and any(key in values and values[key] != current[columns[key]]
                            for key in ("enabled", "season", "startEpisode"))
                ):
                    self._require_reconcile(subscription_id)
                    self._enqueue(subscription_id, "subscription")
        except sqlite3.IntegrityError:
            raise SubscriptionConflict("已有相同季范围的订阅，请先核对") from None

    def archive(self, subscription_id: str) -> None:
        with command_transaction(self.conn):
            self._rules().archive(subscription_id)
            self._expire_selection(subscription_id)
            self._cancel_unstarted(subscription_id, strict=False)
            self.conn.execute("UPDATE subscription SET player_cancelled_at=NULL WHERE id=?", (subscription_id,))
            self._source(subscription_id, "native", False)

    def restore(self, subscription_id: str) -> str:
        with command_transaction(self.conn):
            self._require_reconcile(subscription_id)
            current = self.conn.execute("SELECT * FROM subscription WHERE id=?", (subscription_id,)).fetchone()
            if current is not None:
                self._check_scope(current, current["season"])
            job_id = self._rules().restore(subscription_id)
            self._source(subscription_id, "native", True)
            return job_id

    def _require_reconcile(self, subscription_id: str) -> None:
        self.conn.execute("UPDATE subscription SET reconcile_token=? WHERE id=?", (uuid.uuid4().hex, subscription_id))

    def _source(self, subscription_id: str, source: str, active: bool):
        now = iso()
        self.conn.execute(
            """INSERT INTO subscription_source VALUES(?,?,?,?,?)
               ON CONFLICT(subscription_id,source) DO UPDATE SET
                 active=excluded.active,updated_at=excluded.updated_at""",
            (subscription_id, source, int(active), now, now),
        )

    def add_player(self, request: MoviePilotSubscription) -> int:
        command = request.command
        with command_transaction(self.conn):
            rows = [item for item in SubscriptionRepo(self.conn).fetch_all(True)
                    if item["tmdb_id"] == command.tmdb_id and item["kind"] == command.kind]
            if command.kind == "tv" and any(
                item["archived_at"] is None and item["season"] is None for item in rows
            ):
                raise SubscriptionConflict("已有整剧订阅，请在管理端处理范围")
            exact = [item for item in rows if command.kind == "movie" or item["season"] == command.season]
            if command.kind == "movie" and sum(item["archived_at"] is None for item in exact) > 1:
                raise SubscriptionConflict("存在重复电影订阅，请先在管理端保留一条并归档其余记录")
            item = next((item for item in exact if item["archived_at"] is None),
                        exact[0] if exact else None)
            if item and (not item["enabled"] or item["archived_at"] is not None):
                protected = self.conn.execute(
                    "SELECT 1 FROM subscription_source WHERE subscription_id=? AND source NOT LIKE 'player:%'",
                    (item["id"],),
                ).fetchone()
                if item["archived_at"] is None or (protected and not item.get("player_cancelled_at")):
                    raise SubscriptionConflict("订阅已由管理端暂停或归档")
            if not item:
                item = self._rules(None).create(command).subscription
            elif item["archived_at"] is not None:
                # A Rex cancellation can be undone by Rex without losing the
                # original title, category or quality preferences.
                self._require_reconcile(item["id"])
                self._rules(None).restore(item["id"])
            self._source(item["id"], PLAYER_SOURCE, True)
            return SubscriptionRepo(self.conn).player_id(item["id"], request.year, commit=False)

    def player_items(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            """SELECT sub.*,external.id AS player_id,external.year AS player_year
               FROM subscription sub JOIN player_subscription_id external ON external.subscription_id=sub.id
               WHERE sub.enabled=1 AND sub.archived_at IS NULL
               ORDER BY external.id""",
        )]

    def player_lookup(self, tmdb_id: int, season: int | None) -> dict | None:
        items = [item for item in self.player_items() if item["tmdb_id"] == tmdb_id
                 and (season is None or (item["kind"] == "tv" and item["season"] == season))]
        if len(items) > 1:
            raise SubscriptionConflict("媒体范围不明确，请指定季号或在管理端处理")
        return items[0] if items else None

    def remove_player(self, tmdb_id: int, season: int | None) -> None:
        with command_transaction(self.conn):
            items = [item for item in self.player_items() if item["tmdb_id"] == tmdb_id]
            if season is None:
                if any(item["kind"] == "tv" and item["season"] is not None for item in items):
                    raise SubscriptionConflict("取消剧集须指定季号")
                if len(items) > 1:
                    raise SubscriptionConflict("媒体范围不明确，请在管理端处理")
            else:
                items = [item for item in items if item["kind"] == "tv" and item["season"] == season]
                if not items and any(item["tmdb_id"] == tmdb_id and item["kind"] == "tv" and item["season"] is None
                                     for item in self.player_items()):
                    raise SubscriptionConflict("这是整剧订阅，请取消整剧或在管理端处理季范围")
            for item in items:
                self._cancel_unstarted(item["id"])
                now = iso()
                self.conn.execute("UPDATE subscription SET enabled=0,archived_at=?,player_cancelled_at=? WHERE id=?",
                                  (now, now, item["id"]))
                self.conn.execute("UPDATE subscription_source SET active=0,updated_at=? WHERE subscription_id=?",
                                  (now, item["id"]))

    def _cancel_queued_jobs(self, subscription_id: str) -> None:
        from app.job_center.store import JobStore
        JobStore(self.conn).cancel_queued_for_subscription(subscription_id, commit=False)

    def _cancel_unstarted(self, subscription_id: str, *, strict: bool = True):
        from app.application.delivery_reservation import DeliveryReservationService

        tasks = [dict(row) for row in self.conn.execute(
            """SELECT * FROM pipeline_task WHERE subscription_id=?
               AND state NOT IN ('completed','adopted','cancelled')""", (subscription_id,),
        )]
        running = self.conn.execute(
            """SELECT 1 FROM job_run WHERE state='running' AND
               ((target_type='subscription' AND target_id=?) OR
                (kind='subscription_reconcile' AND target_id='all'))""", (subscription_id,),
        ).fetchone()
        safe = (
            {"pending_search", "waiting_resource", "awaiting_selection", "pending_transfer", "failed"}
            if strict else {"pending_search"}
        )
        reservations = DeliveryReservationService(self.conn)
        cancellable = [task for task in tasks if not (task["state"] not in safe or any(task.get(key) for key in (
                              "delivery_hold_reason", "delivery_intent_id",
                              "delivery_receipt_id", "drivemby_gate_json"))
                          or (
                              task.get("delivery_reservation_id")
                              and not reservations.can_cancel_task_claim(task["id"])
                          )
                          or (
                              not task.get("delivery_reservation_id")
                              and task.get("transfer_job_id")
                          )
                          or (task.get("lease_until") and task["lease_until"] > iso()))]
        if strict and (running or len(cancellable) != len(tasks)):
            raise SubscriptionConflict("任务正在处理，请稍后取消")
        self._cancel_queued_jobs(subscription_id)
        for task in cancellable:
            now = iso()
            if task.get("delivery_reservation_id"):
                reservations.cancel_task_claim_in_transaction(task["id"])
                continue
            self.conn.execute(
                """UPDATE pipeline_task SET state='cancelled',retryable=0,lease_until=NULL,
                   next_run_at=NULL,updated_at=? WHERE id=?""",
                (now, task["id"]),
            )
            self.conn.execute(
                """INSERT INTO pipeline_event
                   (id,task_id,subscription_id,stage,from_state,to_state,level,detail,created_at)
                   VALUES(?,?,?,'cancel',?,'cancelled','info','订阅归档，结束未执行任务',?)""",
                (str(uuid.uuid4()), task["id"], subscription_id, task["state"], now),
            )


def player_item(item: dict | None = None) -> dict:
    result: dict[str, Any] = {"id": None, "name": None, "year": None, "type": None,
              "media_source": None, "media_id": None, "tmdbid": None,
              "season": None, "poster": None, "state": None, "vote": 0.0,
              "total_episode": 0, "start_episode": 0, "lack_episode": 0}
    if item:
        date = item.get("release_date") if item["kind"] == "movie" else item.get("first_air_date")
        year = item.get("player_year") or str(date or "")[:4]
        poster = tmdb_poster_path(item.get("poster_path"))
        result.update(id=item["player_id"], name=item["title"], year=year if re.fullmatch(r"[0-9]{4}", year) else None,
                      type="电影" if item["kind"] == "movie" else "电视剧",
                      media_source="themoviedb", media_id=str(item["tmdb_id"]),
                      tmdbid=item["tmdb_id"], season=None if item["kind"] == "movie" else item["season"], state="N",
                      poster=TMDB_POSTER_BASE_URL + poster if poster else None,
                      start_episode=int(item.get("start_episode") or 1) if item["kind"] == "tv" else 0)
    return result
