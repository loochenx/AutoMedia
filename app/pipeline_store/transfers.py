from __future__ import annotations
from dataclasses import dataclass
from typing import Callable
import json
import sqlite3
from app.contracts.torrent_manifest import ManifestProvenance, TorrentEvidence
from app.transactions import repository_write
import uuid
from typing import Any, Dict, List, Optional, Sequence

from app.domain import (
    CandidateMatcher,
    TaskState,
    resource_share_hash,
    resource_url_hash,
    transfer_type_for_url,
)

from app.repositories import require_drive_for_binding, write_transaction
from app.services.replacement_sources import replaced_source_keys, replacement_source_key
from app.pipeline_store.common import (
    TERMINAL_TRANSFER_STATES,
    SHARED_NOT_RECEIVABLE_WINDOW,
    TransferAlreadySubmittedError,
    utcnow,
    iso,
    _task_dict,
)


def _guard_upgrade_share(conn: sqlite3.Connection, drive: str, digest: str, kind: str) -> None:
    # Both entry points run inside the same SQLite write transaction as the
    # reservation. Upgrade authorization in turn checks for existing transfers.
    if kind != "share" or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_acquisition'"
    ).fetchone():
        return  # Older databases cannot have wash acquisition permissions.
    if conn.execute(
        """SELECT 1 FROM upgrade_acquisition WHERE drive_id=? AND share_hash=?
           AND state IN ('authorized','observe_only','candidate') LIMIT 1""", (drive, digest),
    ).fetchone():
        raise TransferAlreadySubmittedError("同一分享已有洗版获取记录，请先核对原结果，未再次请求 115")


@dataclass(frozen=True)
class PipelineStoreTransfersDependencies:
    get_task: Callable[..., Dict[str, Any]]
    transition: Callable[..., Dict[str, Any]]


class PipelineStoreTransfers:
    def __init__(self, conn: sqlite3.Connection, dependencies: PipelineStoreTransfersDependencies):
        self.conn = conn
        self.dependencies = dependencies

    def completed_transfer_for(
        self,
        url: str,
        drive_id: str,
        target_dir: str,
    ) -> Optional[Dict[str, Any]]:
        """The finished receive this resource already has on this drive.

        A season pack is received once and read many times, so a sibling
        episode is meant to find this record and take its own file out of
        it.  Whether the record still answers a given task is not something
        this layer can tell -- the caller matches it against the task and
        decides, see `find_or_create_transfer(reuse_completed=...)`.
        """
        finished = self.completed_transfers_for(url, drive_id, target_dir)
        return finished[0] if finished else None

    def completed_transfers_for(
        self,
        url: str,
        drive_id: str,
        target_dir: str,
    ) -> List[Dict[str, Any]]:
        """每一次收完的同分享转存，新的在前。

        同一个分享可以被收进来不止一次：先按人挑的那一集收一次窄的，后来又
        整包收一次。只看最新的那一条，窄的那次会把整包挡在后面——任务在里面
        找不到自己的一集，就当作「没有现成的」，转头再去敲一次 115。谁手里
        真有这一集，得让调用方一条条比过去。
        """
        rows = self.conn.execute(
            """SELECT id FROM transfer_job
               WHERE COALESCE(share_hash, url_hash) = ? AND drive_id = ?
                 AND target_dir = ? AND transfer_type = ? AND state = 'completed'
               ORDER BY updated_at DESC""",
            (
                resource_share_hash(url),
                drive_id,
                target_dir,
                transfer_type_for_url(url),
            ),
        ).fetchall()
        return [self.get_transfer(row["id"]) for row in rows]

    def create_manual_transfer(
        self,
        url: str,
        drive_id: str,
        target_dir: str,
        task_ids: Sequence[str],
        file_ids: Sequence[str],
    ) -> Dict[str, Any]:
        """Open a receive that will take only ``file_ids`` out of ``url``.

        This is the hand-pasted pack: the person picked the episodes, so no
        candidate ranking, link health or resource record is involved.  The
        record is left in ``pending`` on purpose -- ``PipelineEngine`` owns
        every request to 115, and submitting from a request handler would
        bypass its baseline snapshot, its deadline and its error handling.

        A share already being received cannot take more files: 115 was told
        what to send before this selection existed, so saying so is better
        than silently attaching episodes to a receive that will never carry
        them.  A receive that is still pending but was opened by the search
        flow is refused for the mirror-image reason -- merging into it would
        narrow a whole-pack receive down to this selection.

        The lookup key is the one the transfer's unique index uses (link,
        drive and target directory), so the row created here is the row
        ``find_or_create_transfer`` finds when the engine picks the task up.
        """

        digest = resource_url_hash(url)
        share_digest = resource_share_hash(url)
        transfer_type = transfer_type_for_url(url)
        row = self.conn.execute(
            """SELECT * FROM transfer_job
               WHERE COALESCE(share_hash, url_hash) = ? AND drive_id = ?
                 AND target_dir = ? AND transfer_type = ?
                 AND state NOT IN ('completed', 'failed', 'cancelled')
               LIMIT 1""",
            (share_digest, drive_id, target_dir, transfer_type),
        ).fetchone()
        selected = [str(item).strip() for item in file_ids if str(item).strip()]
        if not selected:
            raise ValueError("没有选择任何文件")
        now = iso()
        with write_transaction(self.conn):
            require_drive_for_binding(self.conn, drive_id)
            _guard_upgrade_share(self.conn, drive_id, share_digest, transfer_type)
            source = replacement_source_key(url)
            for task_id in task_ids:
                task = self.dependencies.get_task(task_id)
                if source in replaced_source_keys(self.conn, task.get("replaces_task_id")):
                    raise ValueError("这条分享已用于本集的原转存，请选择其他来源")
            if row is None:
                transfer_id = str(uuid.uuid4())
                self.conn.execute(
                    """INSERT INTO transfer_job
                       (id, url, url_hash, share_hash, drive_id, target_dir,
                        transfer_type, state, selected_file_ids_json,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        transfer_id,
                        url,
                        digest,
                        share_digest,
                        drive_id,
                        target_dir,
                        transfer_type,
                        json.dumps(selected, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            else:
                if row["state"] != "pending":
                    raise TransferAlreadySubmittedError(
                        "这个链接的转存正在进行中，等它完成后才能再补其他集"
                    )
                try:
                    existing = json.loads(row["selected_file_ids_json"] or "[]")
                except (TypeError, json.JSONDecodeError):
                    existing = []
                if not existing:
                    raise TransferAlreadySubmittedError(
                        "这个链接已经排了一次全量转存，等它完成后再来补集"
                    )
                transfer_id = row["id"]
                merged = list(dict.fromkeys([*existing, *selected]))
                self.conn.execute(
                    """UPDATE transfer_job SET selected_file_ids_json = ?,
                              updated_at = ? WHERE id = ?""",
                    (json.dumps(merged, ensure_ascii=False), now, transfer_id),
                )
            for task_id in task_ids:
                self.conn.execute(
                    "DELETE FROM transfer_job_task WHERE task_id = ? AND transfer_job_id != ?",
                    (task_id, transfer_id),
                )
                self.conn.execute(
                    "INSERT OR IGNORE INTO transfer_job_task (transfer_job_id, task_id) VALUES (?, ?)",
                    (transfer_id, task_id),
                )
                self.conn.execute(
                    """UPDATE pipeline_task SET transfer_job_id = ?, cloud_drive_id = ?,
                              updated_at = ? WHERE id = ?""",
                    (transfer_id, drive_id, now, task_id),
                )
        return self.get_transfer(transfer_id)

    def attach_manual_candidate(
        self,
        task_id: str,
        url: str,
        title: str,
        *,
        work_title: Optional[str] = None,
        evidence_title: Optional[str] = None,
        torrent_evidence: TorrentEvidence | None = None,
        manifest_origin: ManifestProvenance = "unknown",
    ) -> Dict[str, Any]:
        """Point one waiting episode at a hand-pasted link and queue its receive.

        V2 delegates to the identity source boundary and scopes real source
        evidence to this demand. The behavior below remains the V1 boundary.

        The candidate row exists so the rest of the transfer path -- which
        reads the link, the access code and the transfer type off the selected
        candidate -- keeps working unchanged.  It is task-local: no resource
        record is written, because nothing here was discovered, ranked or
        health-checked, and putting it in the catalog would offer it to
        episodes nobody chose it for.

        ``forced_candidate_id`` is set for the same reason it exists: a person
        looked at the pack's contents and said yes, so the PanSou link gate has
        nothing left to decide.

        四个匹配标志从前是硬写的 1。它们描述的是「自动比对得出了什么」，人工
        链接上没有比对过任何东西，写 1 就是替一次没发生的比对签字——界面上一
        排勾，八仙那次正是这么一路绿灯转存回一部《遮天》的。现在只认
        ``evidence_title``：那是**外面**给的名字（手动补集里人挑中的那个文件
        名），拿它跟订阅标题和本集季集实打实比一次。没有外部证据就四个都记 0，
        这不挡任何事——候选是被指定选中的——只是不再谎称比对过。
        """

        with repository_write(self.conn):
            digest = resource_url_hash(url)
            share_digest = resource_share_hash(url)
            transfer_type = transfer_type_for_url(url)
            row = self.conn.execute(
                "SELECT id FROM resource_candidate WHERE task_id = ? AND url_hash = ?",
                (task_id, digest),
            ).fetchone()
            candidate_id = row["id"] if row else str(uuid.uuid4())
            task_row = self.dependencies.get_task(task_id)
            if replacement_source_key(url) in replaced_source_keys(self.conn, task_row.get("replaces_task_id")):
                raise ValueError("这条来源已用于本集的原转存，请选择其他来源")
            if torrent_evidence is not None and (task_row['media_kind'] != 'tv' or transfer_type != 'magnet'):
                raise ValueError('种子清单仅适用于已核对的剧集磁力链接')
            if task_row['media_kind'] == 'tv':
                from app.contracts.resources import download_link_filename
                from app.services.episode_identity.manual_sources import attach_manual_source
                external_name=download_link_filename(url) if transfer_type!='share' else None
                if torrent_evidence is not None:
                    external_name = torrent_evidence.main_path
                if not external_name:raise ValueError('新身份任务的分享文件必须先通过原始目录扫描核对')
                with repository_write(self.conn):
                    return attach_manual_source(self.conn,task_id,url,external_name,torrent_evidence=torrent_evidence,
                                                manifest_origin=manifest_origin)
            titles = [value for value in (work_title, task_row.get("title")) if value]
            verdict = (
                CandidateMatcher.evaluate(
                    evidence_title,
                    titles,
                    int(task_row.get("season") or 0),
                    int(task_row.get("episode") or 0),
                    str(task_row.get("media_kind") or "tv"),
                )
                if evidence_title and titles
                else {
                    "title_matched": False,
                    "season_matched": False,
                    "episode_matched": False,
                    "high_confidence": False,
                }
            )
            flags = tuple(
                int(bool(verdict[key]))
                for key in (
                    "title_matched",
                    "season_matched",
                    "episode_matched",
                    "high_confidence",
                )
            )
            now = iso()
            with repository_write(self.conn):
                if row is None:
                    self.conn.execute(
                        """INSERT INTO resource_candidate
                           (id, task_id, title, url, transfer_type, url_hash,
                            share_hash, source, title_matched, season_matched,
                            episode_matched, high_confidence, work_title,
                            selected, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, '人工链接', ?, ?, ?, ?, ?, 1, ?)""",
                        (
                            candidate_id,
                            task_id,
                            title[:200],
                            url,
                            transfer_type,
                            digest,
                            share_digest,
                            *flags,
                            work_title,
                            now,
                        ),
                    )
                else:
                    self.conn.execute(
                        """UPDATE resource_candidate
                           SET title = ?, selected = 1, title_matched = ?,
                               season_matched = ?, episode_matched = ?,
                               high_confidence = ?
                           WHERE id = ?""",
                        (title[:200], *flags, candidate_id),
                    )
                self.conn.execute(
                    "UPDATE resource_candidate SET selected = 0 WHERE task_id = ? AND id != ?",
                    (task_id, candidate_id),
                )
            if TaskState(task_row["state"]) == TaskState.WAITING_RESOURCE:
                # 等待资源 cannot reach 待转存 in one step, and the intermediate
                # state is the honest description of what just happened: a source
                # is on the table and someone picked it.
                self.dependencies.transition(
                    task_id,
                    TaskState.AWAITING_SELECTION,
                    "search",
                    "已收到手动提供的分享链接", commit=False,
                )
            return self.dependencies.transition(
                task_id,
                TaskState.PENDING_TRANSFER,
                "search",
                f"手动指定分享中的文件：{title}"[:200],
                {
                    "selected_candidate_id": candidate_id,
                    "forced_candidate_id": candidate_id,
                },
                utcnow(), commit=False,
            )

    def find_or_create_transfer(
        self,
        task_id: str,
        url: str,
        drive_id: str,
        target_dir: str,
        *,
        reuse_unconfirmed_failure: bool = True,
        reuse_completed: bool = True,
        reuse_transfer_id: Optional[str] = None,
        exclude_transfer_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        digest = resource_url_hash(url)
        share_digest = resource_share_hash(url)
        transfer_type = transfer_type_for_url(url)
        has_upgrade_acquisition = (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_acquisition'"
            ).fetchone()
            is not None
        )
        no_upgrade_clause_1 = (
            "AND NOT EXISTS (SELECT 1 FROM upgrade_acquisition ua WHERE ua.transfer_id = transfer_job.id)"
            if has_upgrade_acquisition
            else ""
        )
        no_upgrade_clause_2 = (
            "AND NOT EXISTS (SELECT 1 FROM upgrade_acquisition ua WHERE ua.transfer_id = transfer.id)"
            if has_upgrade_acquisition
            else ""
        )
        row = self.conn.execute(
            # 未确认的失败记录可以被重试接手——但同一分享、同一目录后来已经转存
            # 成功，就说明那次接收其实完成了，这条失败只是履历。留着它，新任务
            # 会先撞上一句「没有确认成功」，永远读不到旁边那份现成的结果。
            #
            # share_not_receivable 不一样：它是 115 对这个分享给过的明确答复，不是
            # 「没问出结果」。十集任务选中同一个包，第一集问完之后剩下九集不必再
            # 各问一遍——同样的分享、同样的目录，答案不会变。但它也不是永久判决,
            # 115 隔一阵子会改口，所以只在这句话还新鲜的时候共享；过了窗口就让下
            # 一个任务重新问一次。
            f"""SELECT * FROM transfer_job
               WHERE COALESCE(share_hash, url_hash)=? AND drive_id=? AND target_dir=? AND transfer_type=?
                 AND id<>?
                 {no_upgrade_clause_1}
               AND (
                 state NOT IN ('completed','failed','cancelled') OR (
                   state='failed' AND (
                     failure_code='offline_unconfirmed' OR (?=1 AND failure_code IN ('share_receive_rejected','share_unavailable_uncertain',
                                              'provider_unconfirmed','duplicate_unresolved'))
                     OR (failure_code IN ('share_not_receivable','share_receive_rejected') AND updated_at>=?)
                   ) AND NOT EXISTS (
                     SELECT 1 FROM transfer_job done WHERE COALESCE(done.share_hash,done.url_hash)=?
                       AND done.drive_id=? AND done.target_dir=? AND done.transfer_type=? AND done.state='completed'
                   )
                 )
               ) LIMIT 1""",
            (
                share_digest,
                drive_id,
                target_dir,
                transfer_type,
                exclude_transfer_id or "",
                int(reuse_unconfirmed_failure),
                iso(utcnow() - SHARED_NOT_RECEIVABLE_WINDOW),
                share_digest,
                drive_id,
                target_dir,
                transfer_type,
            ),
        ).fetchone()
        if row is None:
            row = self.conn.execute(
                f"""SELECT transfer.* FROM transfer_job transfer
                   WHERE COALESCE(transfer.share_hash, transfer.url_hash) = ?
                     AND transfer.id <> ?
                     AND transfer.drive_id = ? AND transfer.target_dir = ?
                     AND transfer.transfer_type = ?
                     {no_upgrade_clause_2}
                     AND (
                       (? = 1 AND transfer.state = 'completed') OR (
                       transfer.state = 'failed' AND (
                         EXISTS (
                             SELECT 1 FROM resource_item item
                             WHERE item.share_hash =
                                   COALESCE(transfer.share_hash, transfer.url_hash)
                               AND item.permanent_state IS NOT NULL
                         ) OR (
                             NOT EXISTS (
                                 SELECT 1 FROM resource_item item
                                 WHERE item.share_hash =
                                       COALESCE(transfer.share_hash, transfer.url_hash)
                             ) AND (
                                 transfer.failure_code IN (
                                     'share_invalid', 'share_expired', 'share_cancelled'
                                 ) OR EXISTS (
                                     SELECT 1 FROM transfer_job_task link
                                     JOIN pipeline_task task ON task.id = link.task_id
                                     WHERE link.transfer_job_id = transfer.id
                                       AND task.failure_code = 'share_invalid'
                                 )
                             )
                         )
                       )
                       )
                     )
                   ORDER BY CASE WHEN transfer.id = ? THEN 0 ELSE 1 END,
                            CASE transfer.state WHEN 'completed' THEN 0 ELSE 1 END,
                            transfer.updated_at DESC LIMIT 1""",
                (
                    share_digest,
                    exclude_transfer_id or "",
                    drive_id,
                    target_dir,
                    transfer_type,
                    int(reuse_completed),
                    reuse_transfer_id or "",
                ),
            ).fetchone()
        now = iso()
        # 一次手工补集只想收分享里的那几集。替换掉失败的转存记录时若不把这份
        # 名单带过去，重试会悄悄放大成整包转存——用户挑的那一下就白挑了。
        inherited = self._inherited_file_selection(
            task_id,
            share_digest,
            drive_id,
            target_dir,
            transfer_type,
        )
        with write_transaction(self.conn):
            require_drive_for_binding(self.conn, drive_id)
            _guard_upgrade_share(self.conn, drive_id, share_digest, transfer_type)
            if row is None:
                transfer_id = str(uuid.uuid4())
                self.conn.execute(
                    """INSERT INTO transfer_job
                       (id, url, url_hash, share_hash, drive_id, target_dir,
                        transfer_type, state, selected_file_ids_json,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        transfer_id,
                        url,
                        digest,
                        share_digest,
                        drive_id,
                        target_dir,
                        transfer_type,
                        inherited,
                        now,
                        now,
                    ),
                )
            else:
                transfer_id = row["id"]
            # A task may be retried after a transient transfer failure. Its
            # one-to-one link must follow the replacement job, while other
            # episode tasks can continue sharing the previous season-pack job.
            self.conn.execute(
                "DELETE FROM transfer_job_task WHERE task_id = ? AND transfer_job_id != ?",
                (task_id, transfer_id),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO transfer_job_task (transfer_job_id, task_id) VALUES (?, ?)",
                (transfer_id, task_id),
            )
            self.conn.execute(
                "UPDATE pipeline_task SET transfer_job_id = ?, cloud_drive_id = ?, updated_at = ? WHERE id = ?",
                (transfer_id, drive_id, now, task_id),
            )
        return self.get_transfer(transfer_id)

    def _inherited_file_selection(
        self,
        task_id: str,
        share_digest: str,
        drive_id: str,
        target_dir: str,
        transfer_type: str,
    ) -> Optional[str]:
        """这个任务上一次转存挑中的文件，前提是换的还是同一个分享。

        只在同一分享、同一云盘、同一目标目录之间继承：换了任何一项，这份
        文件 id 名单说的就不是同一批文件了。整包转存本来就没有名单，继承
        回来的仍然是空，行为不变。
        """

        row = self.conn.execute(
            """SELECT transfer.selected_file_ids_json AS selection,
                      (SELECT COUNT(*) FROM transfer_job_task link
                       WHERE link.transfer_job_id = transfer.id) AS tasks
               FROM pipeline_task task
               JOIN transfer_job transfer ON transfer.id = task.transfer_job_id
               WHERE task.id = ?
                 AND COALESCE(transfer.share_hash, transfer.url_hash) = ?
                 AND transfer.drive_id = ? AND transfer.target_dir = ?
                 AND transfer.transfer_type = ?""",
            (task_id, share_digest, drive_id, target_dir, transfer_type),
        ).fetchone()
        if not row or not row["selection"]:
            return None
        try:
            selected = json.loads(row["selection"])
        except json.JSONDecodeError:
            return None
        if not isinstance(selected, list) or not selected:
            return None
        if len(selected) < int(row["tasks"] or 0):
            # 名单比挂在这条转存上的任务还短，它就不可能是这一组人挑的——这个
            # 任务只是后来并进来的，挑的是别人的文件。带着它去替换，115 会照单
            # 收下别人那几个，本任务再在结果里找不到自己的一集。宁可不继承。
            return None
        return json.dumps([str(item) for item in selected], ensure_ascii=False)

    def get_transfer(self, transfer_id: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM transfer_job WHERE id = ?", (transfer_id,)
        ).fetchone()
        if row is None:
            raise KeyError(transfer_id)
        result = dict(row)
        for key in (
            "submit_result_json",
            "discovered_files_json",
            "provider_file_refs_json",
            "selected_file_ids_json",
        ):
            try:
                result[key.removesuffix("_json")] = json.loads(result.get(key) or "null")
            except json.JSONDecodeError:
                result[key.removesuffix("_json")] = None
        return result

    def tasks_for_transfer(self, transfer_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT task.* FROM pipeline_task task
               JOIN transfer_job_task link ON link.task_id = task.id
               WHERE link.transfer_job_id = ? ORDER BY task.season, task.episode""",
            (transfer_id,),
        ).fetchall()
        return [_task_dict(row) for row in rows]

    def update_transfer(self, transfer_id: str, **fields: Any) -> Dict[str, Any]:
        values = dict(fields)
        request_receipt = values.pop("request_receipt", None)
        request_account_key = values.pop("request_account_key",None)
        if values.get("state") in TERMINAL_TRANSFER_STATES and "receive_phase" not in values:
            # A transfer that has stopped is not still waiting to be received.
            # Six failure branches used to leave the phase reading 'submitted'
            # forever; carrying the state across keeps the two from drifting
            # apart again the next time a branch is added.
            values["receive_phase"] = values["state"]
        for key in (
            "submit_result",
            "discovered_files",
            "provider_file_refs",
            "selected_file_ids",
        ):
            if key in values:
                values[f"{key}_json"] = json.dumps(values.pop(key), ensure_ascii=False)
        values["updated_at"] = iso()
        columns = ", ".join(f"{key} = ?" for key in values)
        with self.conn:
            self.conn.execute(
                f"UPDATE transfer_job SET {columns} WHERE id = ?",
                (*values.values(), transfer_id),
            )
            if request_receipt is not None:
                from app.application.transfer_evidence import save_receipt
                attempt, cid, fact = request_receipt
                save_receipt(self.conn, transfer_id, attempt, cid, fact, values["updated_at"], request_account_key)
        return self.get_transfer(transfer_id)
