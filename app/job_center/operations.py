"""可触发作业的目录表。

「能触发一次的作业」此前散在三个地方：4 条定时计划走 automation_schedule，
5 个维护作业各有一条 /system/... 端点，3 个 Telegram 动作各有一条
/telegram/... 端点。同一件事（同步 Emby）三个入口、两条 API、三种叫法。

这里把它们收成一张表。表里每一条回答两个问题：怎么把它排进队列
（``enqueue``），以及怎么在 job_run 里回查它上一次跑成什么样
（``kind`` / ``mode`` / ``target_id`` 三元组）。

界面文案不在这里——中文显示名归 WebFrontend/src/uiLabels.ts，和状态名、
阶段名放在一起。这里只放事实：它属于哪一组、能不能定时、会不会写盘、
有没有前置条件。
"""

from dataclasses import dataclass
from typing import Dict, Optional, Tuple


# 分组决定它在「计划与维护」页里落在哪一段，不决定它跑在哪条 lane。
GROUPS = ("media", "resources", "maintenance")


@dataclass(frozen=True)
class Operation:
    id: str
    group: str
    # job_run 里的定位三元组。同一个 kind 会有多个变体——strm_generate 的
    # preview 与 apply、metadata_scrape 的 sweep 与 force——靠 mode 区分；
    # target_id 用来把「全库」那一条和按标题排的那些分开。
    kind: str
    mode: Optional[str] = None
    target_id: Optional[str] = None
    schedulable: bool = False
    # 会在数据库之外动真文件——写媒体盘、覆盖已有文件、把文件删进回收站。
    # 是关于这个作业的事实，不是文案；界面据此决定要不要弹二次确认。
    danger: bool = False
    # 前置条件。目前只有 telegram：没登录的话点了也只会失败。
    requires: Optional[str] = None


OPERATIONS: Tuple[Operation, ...] = (
    Operation(
        id="emby.sync", group="media", schedulable=True,
        kind="emby_sync", mode="force", target_id="all",
    ),
    Operation(
        id="subscription.reconcile", group="media", schedulable=True,
        kind="subscription_reconcile", mode="with_emby", target_id="all",
    ),
    Operation(
        id="resource.refresh", group="resources", schedulable=True,
        kind="subscription_resource_refresh", mode="conditional",
        target_id="eligible",
    ),
    Operation(
        id="temp.organize.preview", group="maintenance",
        kind="temp_organize", mode="preview", target_id="all",
    ),
    # 执行这一条不带 mode：它已经在 automation_schedule 里定时跑着，历史的
    # job_run 也都是这个三元组。给它补一个 mode 会把「上次执行」断在今天。
    # danger 是它删东西：输掉的那份进 115 回收站，被顶替的那份连本地
    # .strm/.nfo 一起删。定时跑不问，手动点了要问一句——现在旁边就有预演，
    # 拿不准的人有地方去，二次确认才不只是一道多余的门。
    Operation(
        id="temp.organize", group="maintenance", schedulable=True, danger=True,
        kind="temp_organize", target_id="all",
    ),
    Operation(
        id="strm.rebuild", group="maintenance",
        kind="strm_rebuild", target_id="all",
    ),
    Operation(
        id="strm.generate.preview", group="maintenance",
        kind="strm_generate", mode="preview", target_id="all",
    ),
    # 预览与写入分成两条，不是一条带参数的。页面要显示「上次执行」，
    # 合成一条的话就答不出「上一次真的写盘是什么时候」。
    Operation(
        id="strm.generate.apply", group="maintenance", danger=True,
        kind="strm_generate", mode="apply", target_id="all",
    ),
    Operation(
        id="metadata.rebuild", group="maintenance",
        kind="metadata_scrape", mode="sweep", target_id="all",
    ),
    Operation(
        id="metadata.force", group="maintenance", danger=True,
        kind="metadata_scrape", mode="force", target_id="all",
    ),
    Operation(
        id="telegram.index.recent", group="resources", requires="telegram",
        kind="telegram_recent_index", mode="recent_30d", target_id="enabled",
    ),
    Operation(
        id="telegram.accesscode.backfill", group="resources", requires="telegram",
        kind="telegram_access_code_backfill", mode="existing_origins",
        target_id="all",
    ),
    Operation(
        id="telegram.accesscode.reconcile", group="resources", requires="telegram",
        kind="telegram_access_code_reconcile", mode="existing_origins",
        target_id="all",
    ),
)

OPERATIONS_BY_ID: Dict[str, Operation] = {item.id: item for item in OPERATIONS}

# 调度循环读 automation_schedule 表，表里应当只有这几行。
SCHEDULABLE_IDS: Tuple[str, ...] = tuple(
    item.id for item in OPERATIONS if item.schedulable
)
