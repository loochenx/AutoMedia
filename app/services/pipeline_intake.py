from __future__ import annotations
from typing import Callable
import sqlite3
from app.transactions import repository_write
from dataclasses import dataclass
from typing import Protocol
import logging
from typing import Any, Dict, Iterable, List, Sequence

from app.domain import (
    extract_resource_references,
    link_captions,
    normalize_share_url,
    normalize_title,
    parse_download_link_structure,
    parse_resource_structure,
    resource_share_hash,
    resource_url_with_access,
    transfer_label,
)
from app.contracts.torrent_manifest import ManifestProvenance, TorrentEvidence
from app.services.message_torrents import preview_scope, require_scope
from app.pipeline_store import PipelineStore
from app.services.pipeline_matching import (
    subscription_titles,
)


logger = logging.getLogger("pipeline.intake")


@dataclass(frozen=True)
class MessageLinkFills:
    items: list[dict]
    identity_confirmed: bool=False


class ShareScanQueue(Protocol):
    def enqueue_share_scan(self,subscription_id: str,url: str,source: str) -> dict: ...


class MessageIntake:
    def __init__(
        self,
        conn: sqlite3.Connection,
        store: PipelineStore,
        subscription: Callable[[str], dict],
        movie_gap: Callable[[str], dict | None],
        pack_gaps: Callable[[str], list[dict]],
        jobs: Callable[[], ShareScanQueue | None],
        *,checkpoint: Callable[[],None]=lambda:None,
    ):
        self.conn, self.store = conn, store
        self._subscription, self.manual_movie_gap, self.manual_pack_gaps = (
            subscription,
            movie_gap,
            pack_gaps,
        )
        self._jobs = jobs
        self.checkpoint=checkpoint

    @property
    def job_center(self) -> ShareScanQueue | None:
        return self._jobs()

    def _message_link_fills(
        self,
        subscription: Dict[str, Any],
        structure: Any,
        transfer_type: str,
        url: str,
        torrent: TorrentEvidence | None = None,
    ) -> MessageLinkFills:
        """Which of this subscription's gaps one pasted link could fill.

        The two link families are answered with different confidence on
        purpose:

        A 115 share's real contents are only knowable by reading its directory,
        which is what 手动补集 already does.  So a share is judged on the season
        alone and the per-episode question is deferred to that scan -- guessing
        here would only produce a table the scan then contradicts.

        An ed2k link identifies one file. A magnet can identify a collection:
        its editable display name is not proof of its scope or of an episode.
        Use only local metainfo bound to that magnet in the manual TV workflow.
        """

        if subscription.get("kind") == "movie":
            # 一个点名了季的链接不会是这部电影。
            if torrent is not None or structure.kind == "tv":
                return MessageLinkFills([])
            # 名字对不上就不补。剧集那条路上还有一次目录扫描兜底——文件名的
            # 集号对不上就自动落空；电影这条路一次外部核对都没有：确认之后直
            # 接转存，包里是什么文件就被改名成这部电影的正式名字。所以标题在
            # 这里不是提示，是闸门。读不出名字也算对不上：要补一部电影，消息
            # 里说出它叫什么不算苛求，而「不知道」正是最该停下的时候。
            if not self._title_agrees(structure, subscription):
                return MessageLinkFills([])
            gap = self.manual_movie_gap(subscription["id"])
            return MessageLinkFills([gap] if gap else [])

        gaps = self.manual_pack_gaps(subscription["id"])
        if not gaps:
            return MessageLinkFills([])
        from app.services.episode_identity.manual_preview import message_identity_gaps
        _, matched = message_identity_gaps(self.conn, subscription, url, transfer_type, gaps, torrent)
        return MessageLinkFills(matched, bool(matched) and transfer_type != "share")

    def preview_message_links(
        self,
        text: str,
        subscription_ids: Sequence[str],
        *, torrent: TorrentEvidence | None = None,
    ) -> Dict[str, Any]:
        """Read a pasted message and say what it could fill. Reads only.

        Nothing here talks to 115 and nothing is written -- not a resource, not
        a candidate, not a transfer.  The scope is the subscriptions the person
        named: matching against the whole library would make「认错作品」a
        judgement the system makes silently, and that is the only way this
        feature can go badly wrong.
        """

        wanted_ids = list(
            dict.fromkeys(str(value) for value in subscription_ids if str(value or "").strip())
        )
        if not wanted_ids:
            raise ValueError("请先选择要比对的订阅")
        subscriptions = [self._subscription(value) for value in wanted_ids]
        references = extract_resource_references(text)
        known = self._known_resources(reference.url for reference in references)
        rows: List[Dict[str, Any]] = []
        for reference in references:
            self.checkpoint()
            structure = self._message_link_structure(text, reference, subscriptions)
            matches = []
            for subscription in subscriptions:
                self.checkpoint()
                fills = self._message_link_fills(
                    subscription,
                    structure,
                    reference.transfer_type,
                    reference.url,
                    torrent,
                )
                if not fills.items:
                    continue
                matches.append(
                    {
                        "subscriptionId": subscription["id"],
                        "title": subscription["title"],
                        "kind": subscription.get("kind"),
                        "season": int(subscription.get("season") or 0),
                        # 每一部各自判断标题对不对得上。合成一个全局的布尔值会说
                        # 谎：一段消息同时命中两部时，另一部对得上并不能替这一部
                        # 作证——而「贴错了」恰恰是逐部发生的。
                        "titleAgrees": fills.identity_confirmed or self._title_agrees(structure, subscription),
                        "fills": fills.items,
                    }
                )
            details = {}
            if torrent is not None:
                details = preview_scope(torrent)
                if not matches:
                    details.update(issue="torrent_no_matching_gap", issueText="种子已核对，但正片与所选订阅的当前缺集不匹配")
            elif reference.transfer_type == "magnet" and any(sub.get("kind") == "tv" for sub in subscriptions):
                details.update(issue="torrent_metadata_required", issueText="暂未找到可核对的文件清单。可换一个来源，或补充对应的种子文件。")
            rows.append(
                {
                    # 回给界面的是分享的身份，不带访问码——normalize_share_url 摘掉
                    # password 一类的参数，ed2k/magnet 原样透传。确认那一步会拿同
                    # 一段原文重新提取，把码在服务端补回去，它一次都不用过网线。
                    **details,
                    "url": normalize_share_url(reference.url),
                    "transferType": reference.transfer_type,
                    "transferLabel": transfer_label(reference.transfer_type),
                    # 访问码只回一个「有没有」。它不回显，和资源库里那条早就移除的
                    # reveal-access 接口是同一个决定。
                    "hasAccessCode": bool(reference.access_code),
                    "structuredTitle": structure.title,
                    "season": structure.season,
                    # 一条链接和你选的每一部都对不上名字：多半是这段消息里夹带的
                    # 别的作品。仍然让勾——是你指名的作用域，不是系统的判断。
                    "titleAgrees": any(match["titleAgrees"] for match in matches),
                    "matches": matches,
                    "state": "matched" if matches else "unmatched",
                    # 这条链接资源库早就有了的话，说出来。分享的目录扫描每秒只发
                    # 一个请求，一个深包要烧掉账号几分钟的限速预算——花在系统已经
                    # 知道的东西上是纯粹的浪费。仍然让确认，是你指名的作用域。
                    "knownResource": known.get(resource_share_hash(reference.url)),
                }
            )
        return {
            "linkCount": len(rows),
            "subscriptionCount": len(subscriptions),
            "rows": rows,
        }

    def _known_resources(
        self,
        urls: Iterable[str],
    ) -> Dict[str, Dict[str, Any]]:
        """这些链接里，哪些资源库已经收录过了。

        认的是 ``resource_share_hash``：它先摘掉访问码，再把 115.com 和
        115cdn.com 这对别名归一。所以「同一个分享，这次带了码」不会被当成一条
        新链接——那正是转发补集最常见的形状。
        """

        hashes = list(dict.fromkeys(resource_share_hash(url) for url in urls))
        if not hashes:
            return {}
        slots = ", ".join("?" for _ in hashes)
        return {
            row["share_hash"]: {
                "resourceId": row["id"],
                "title": row["title"],
                "firstSeenAt": row["first_seen_at"],
                # 判过永久失效的也要说。资源库里有它，不等于它还能用。
                "permanentState": row["permanent_state"],
            }
            for row in self.conn.execute(
                f"""SELECT id, share_hash, title, first_seen_at, permanent_state
                      FROM resource_item WHERE share_hash IN ({slots})""",
                hashes,
            ).fetchall()
        }

    def _message_link_structure(
        self,
        text: str,
        reference: Any,
        subscriptions: Sequence[Dict[str, Any]],
    ) -> Any:
        """Read one link against the piece of the message that describes it.

        The channel indexer parses a link against the whole caption because a
        channel post is about one work.  A pasted message often is not, and a
        shared caption then makes every link claim the first work in the text.

        Which slice describes a given link cannot be decided by looking at the
        text alone -- 「第14集补链」 and 「另外 流浪地球2 2023」 are both the
        link's own line, and only one of them names a work.  The subscriptions
        settle it: they were named by a person, so the reading that agrees with
        one of them is the reading that was meant.  Nothing agrees -- a link
        for something not on the list -- and the most specific slice stands, so
        the row still says what it saw.
        """

        parse = (
            parse_resource_structure
            if reference.transfer_type == "share"
            else lambda caption: parse_download_link_structure(caption, reference.url)
        )
        # 整段消息只有链接时一条描述都挑不出来，那就照「什么都没说」解析：
        # 空标题在电影那条路上等于闸门关上，在剧集那条路上交给目录扫描。
        structures = [parse(caption) for caption in link_captions(text, reference.url)] or [
            parse("")
        ]
        return next(
            (
                structure
                for structure in structures
                if any(
                    self._title_agrees(structure, subscription) for subscription in subscriptions
                )
            ),
            structures[0],
        )

    @staticmethod
    def _title_agrees(structure: Any, subscription: Dict[str, Any]) -> bool:
        """Whether the pasted text names the work the person picked.

        Only a hint.  They named the subscription explicitly, so a string
        comparison does not get to overrule them -- but a paste that landed on
        the wrong show is worth one line of warning before it is confirmed.
        """

        haystack = normalize_title(structure.title or "")
        if not haystack:
            return False
        return any(
            normalize_title(title) and normalize_title(title) in haystack
            for title in subscription_titles(subscription)
        )

    def commit_message_links(
        self,
        text: str,
        selections: Sequence[Dict[str, Any]],
        *, torrent: TorrentEvidence | None = None, manifest_origin: ManifestProvenance = "unknown",
    ) -> Dict[str, Any]:
        """Act on the rows a person confirmed, through the paths that exist.

        Nothing new is invented here.  A 115 share bound for a series is handed
        to the same scan 手动补集 uses, because only that scan can say which
        file is which episode.  Everything else goes through
        ``attach_manual_candidate``: task-local, forced past candidate ranking,
        and deliberately not written to the catalog -- a link chosen for one
        episode must not be offered to episodes nobody chose it for. V2
        records real source proof in a demand-scoped sidecar instead of
        claiming that a manually selected title proved its identity.

        The original message comes back with the confirmation on purpose.  A
        115 share is useless without its access code, and the code was written
        beside the link in prose, not inside it -- re-reading the same text
        here recovers it without ever having sent it to a browser.
        """

        references = {
            normalize_share_url(item.url): item for item in extract_resource_references(text)
        }
        require_scope(text, selections, torrent)
        actions = {selection.get("action") for selection in selections}
        if actions != {None} and (len(actions) != 1 or None in actions):
            raise ValueError("扫描、转存和离线下载须分别确认")
        if actions and actions != {None}:
            targets = [task_id for selection in selections for task_id in selection.get("taskIds", [])]
            if len(set(targets)) != len(targets):
                raise ValueError("同一缺口只能选择一个来源")
        with repository_write(self.conn):
            current_scope: dict[tuple[str, str], set[str]] = {}
            if actions and actions != {None}:
                # Re-evaluate the same read-only preview inside the commit transaction.
                # An open gap alone is not evidence that this link covers that episode.
                subscriptions = [str(selection.get("subscriptionId") or "") for selection in selections]
                preview = self.preview_message_links(text, subscriptions, torrent=torrent)
                need_metadata = {
                    normalize_share_url(row["url"]) for row in preview["rows"]
                    if row.get("issue") == "torrent_metadata_required"
                }
                current_scope = {
                    (normalize_share_url(row["url"]), match["subscriptionId"]):
                    {fill["taskId"] for fill in match["fills"]}
                    for row in preview["rows"] for match in row["matches"]
                }
                for selection in selections:
                    target = normalize_share_url(str(selection.get("url") or "")), str(selection.get("subscriptionId") or "")
                    if target not in current_scope and target[0] in need_metadata and self._subscription(target[1]).get("kind") == "tv":
                        raise ValueError("请提供对应的种子文件，核对正片和整包范围后再提交")
                    if target not in current_scope or not set(selection.get("taskIds") or []).issubset(current_scope[target]):
                        raise ValueError("所选链接已不覆盖指定缺口，请重新预览")
            scan_jobs: List[Dict[str, Any]] = []
            attached: List[Dict[str, Any]] = []
            for selection in selections:
                self.checkpoint()
                url = str(selection.get("url") or "").strip()
                subscription_id = str(selection.get("subscriptionId") or "").strip()
                if not url or not subscription_id:
                    raise ValueError("缺少链接或订阅")
                reference = references.get(normalize_share_url(url))
                if reference is None:
                    raise ValueError("这条链接不在刚才那段消息里，请重新预览")
                subscription = self._subscription(subscription_id)
                transfer_type = reference.transfer_type
                if transfer_type == "magnet" and subscription.get("kind") == "tv" and torrent is None:
                    raise ValueError("请提供对应的种子文件，核对正片和整包范围后再提交")
                scan_only = transfer_type == "share" and subscription.get("kind") != "movie"
                if selection.get("action") is not None:
                    actual_action = "scan_share" if scan_only else "transfer_share" if transfer_type == "share" else "offline_download"
                    if selection["action"] != actual_action or (scan_only and selection.get("taskIds")):
                        raise ValueError("所选链接与已确认的操作不一致，请重新预览")
                url = (
                    resource_url_with_access(reference.url, reference.access_code)
                    if transfer_type == "share"
                    else reference.url
                )
                if scan_only:
                    if not self.job_center:
                        raise ValueError("作业中心未就绪，无法扫描分享链接")
                    job = self.job_center.enqueue_share_scan(subscription_id, url, "manual")
                    scan_jobs.append(
                        {
                            "subscriptionId": subscription_id,
                            "title": subscription["title"],
                            "jobId": job["jobId"],
                        }
                    )
                    continue
                task_ids = [
                    str(item) for item in (selection.get("taskIds") or []) if str(item or "").strip()
                ]
                if not task_ids:
                    raise ValueError("这一条没有可以补的任务，请重新预览")
                open_gaps = {
                    gap["taskId"]
                    for gap in (
                        [self.manual_movie_gap(subscription_id)]
                        if subscription.get("kind") == "movie"
                        else self.manual_pack_gaps(subscription_id)
                    )
                    if gap
                }
                for task_id in task_ids:
                    self.checkpoint()
                    if task_id not in open_gaps:
                        raise ValueError("这一集已经不在等待资源，请重新预览")
                    self.store.attach_manual_candidate(
                        task_id,
                        url,
                        subscription["title"],
                        work_title=subscription.get("title"),
                        torrent_evidence=torrent,
                        manifest_origin=manifest_origin,
                    )
                    attached.append({"taskId": task_id, "subscriptionId": subscription_id})
            self.checkpoint()
            return {
                "scanJobs": scan_jobs,
                "attachedTaskCount": len(attached),
                "attachedTasks": attached,
            }
