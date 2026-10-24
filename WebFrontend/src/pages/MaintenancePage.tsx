import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ListX, Play } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api, post } from "../api";
import { StrmOrphanDialog } from "../components/StrmOrphanDialog";
import { ActionNotice, ErrorState, Loading, PageHeader, Status, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import {
  cronLabel, dateTimeLabel, operationGroupLabels, operationHint, operationName,
  sourceLabel, stateLabel,
} from "../uiLabels";

type OperationRun = {
  jobId: string;
  state: string;
  source: string;
  completedAt?: string | null;
};

type Operation = {
  id: string;
  group: string;
  schedulable: boolean;
  danger: boolean;
  requires?: string | null;
  cron?: string | null;
  enabled?: boolean | null;
  nextRunAt?: string | null;
  available: boolean;
  unavailableReason?: string | null;
  active?: OperationRun | null;
  lastRun?: OperationRun | null;
  detail?: { queueDepth?: number; rateLimitedUntil?: string | null } | null;
};

const GROUP_ORDER = ["media", "resources", "maintenance"] as const;

// 不能定时的作业没有排期可说，「只能手动触发」写满八行只是噪声——没有启用
// 定时的按钮，本身就说明了这件事。停用状态下的「下次」同理：那是上一次算出来
// 的残值，说出来只会让人以为它还会跑。
function scheduleSummary(operation: Operation): string {
  if (!operation.schedulable) return "";
  if (!operation.enabled) return `定时已停用（${cronLabel(operation.cron)}）`;
  return `${cronLabel(operation.cron)} · 下次 ${dateTimeLabel(operation.nextRunAt)}`;
}

// 上一次跑成什么样，比「上一次几点跑的」有用：失败了要看得出来——所以「失败」
// 这两个字得跟「成功」长得不一样，否则这行字就白写了。
function LastRun({ operation }: { operation: Operation }) {
  if (operation.active) {
    return <>{stateLabel(operation.active.state)} · {sourceLabel(operation.active.source)}触发</>;
  }
  if (!operation.lastRun) return <>30 天内没跑过</>;
  const { state, source, completedAt } = operation.lastRun;
  return (
    <>
      {`上次 ${dateTimeLabel(completedAt)} · `}
      <span className={state === "failed" ? "op-failed" : undefined}>{stateLabel(state)}</span>
      {` · ${sourceLabel(source)}触发`}
    </>
  );
}

/**
 * 全站唯一的触发面。以前「跑一次某个作业」散在四个地方——自动化页、任务中心的
 * 「维护」菜单、配置中心的各服务面板、首页页头——同一件事有三个入口、两条 API、
 * 三种叫法。现在每一行都来自 /api/v1/operations，触发只发 /operations/{id}/run，
 * 定时是行上的一个可选属性而不是另一类东西。
 */
export function MaintenancePage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [orphansOpen, setOrphansOpen] = useState(false);
  const operations = useQuery({
    queryKey: ["operations"],
    queryFn: () => api<{ items: Operation[] }>("/api/v1/operations"),
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["operations"] });
  const items = operations.data?.items || [];

  const toggle = (operation: Operation) => void action.run(async () => {
    const result = await api(`/api/v1/operations/${operation.id}/schedule`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !operation.enabled, cron: operation.cron }),
    });
    await refresh();
    return result;
  }, operation.enabled ? "定时已停用" : "定时已启用");

  const run = (operation: Operation) => {
    const start = () => void action.run(async () => {
      const result = await post(`/api/v1/operations/${operation.id}/run`);
      await refresh();
      return result;
    }, "已开始");
    // 会动真文件的那几个先问一句，问的内容就是它自己那句说明——真要动手时
    // 再念一遍后果，比在按钮旁边常年挂个警告有用。所以那句说明必须自己就把
    // 后果说全了：整理临时目录那条要说出「删进回收站」，光说「清掉杂项」，
    // 弹出来的确认框等于什么都没问。
    if (!operation.danger) return start();
    confirmation.ask({
      title: operationName(operation.id),
      message: operationHint(operation.id),
      confirmLabel: "确认执行",
      onConfirm: start,
    });
  };

  return (
    <>
      <PageHeader title="计划与维护" />
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {orphansOpen && <StrmOrphanDialog onClose={() => setOrphansOpen(false)} />}
      {operations.isLoading ? <Loading /> : operations.error ? <ErrorState error={operations.error} /> : (
        <div className="panel-stack">
          <section className="panel op-panel">
            <div className="panel-head"><h2>人工视频入库</h2><span className="muted">目录：/MediaTemp/人工入库</span></div>
            <p className="muted">已匹配且无冲突的视频自动入库；选作品及回收站操作需逐组确认。</p>
            <Link className="button-link" to="/maintenance/temp-import">打开人工入库</Link>
          </section>
          {GROUP_ORDER.map((group) => {
            const rows = items.filter((item) => item.group === group);
            if (!rows.length) return null;
            return (
              <section className="panel op-panel" key={group}>
                <div className="panel-head">
                  <h2>{operationGroupLabels[group].name}</h2>
                  <span className="muted">{operationGroupLabels[group].hint}</span>
                </div>
                <div className="list">
                  {rows.map((operation) => (
                    <article className="list-row op-row" key={operation.id}>
                      <div className="op-main">
                        <strong>{operationName(operation.id)}</strong>
                        <p>{operationHint(operation.id)}</p>
                        <p className="op-meta">
                          {scheduleSummary(operation) && `${scheduleSummary(operation)} · `}
                          <LastRun operation={operation} />
                          {operation.detail?.queueDepth ? ` · 队列 ${operation.detail.queueDepth}` : ""}
                        </p>
                      </div>
                      <div className="row-actions">
                        {operation.danger && <Status value="warning" label="会改动文件" />}
                        {!operation.available && (
                          <>
                            <Status value="failed" label={operation.unavailableReason || "暂不可用"} />
                            {operation.requires === "telegram" && (
                              <Link className="button-link" to="/config?tab=telegram">去登录</Link>
                            )}
                          </>
                        )}
                        {operation.schedulable && (
                          <div className="op-schedule-control">
                            <span className="muted">定时计划</span>
                            <button disabled={action.busy} onClick={() => toggle(operation)}>
                              {operation.enabled ? "停用定时" : "启用定时"}
                            </button>
                          </div>
                        )}
                        <div className="op-run-control">
                          <span className="muted">手动执行</span>
                          <button
                            className="primary"
                            disabled={action.busy || !!operation.active || !operation.available}
                            onClick={() => run(operation)}
                          >
                            <Play size={15} />立即运行
                          </button>
                        </div>
                      </div>
                    </article>
                  ))}
                </div>
              </section>
            );
          })}
          <section className="panel op-panel">
            <div className="panel-head">
              <h2>报告</h2>
              <span className="muted">查看扫描和文件核验结果。</span>
            </div>
            <div className="list">
              <article className="list-row op-row">
                <div className="op-main">
                  <strong>本地资产索引</strong>
                  <p>查看扫描状态、待核对文件和历史版本。</p>
                </div>
                <div className="row-actions">
                  <Link className="button-link" to="/maintenance/assets">查看资产索引</Link>
                </div>
              </article>
              <article className="list-row op-row">
                <div className="op-main">
                  <strong>STRM 孤儿清单</strong>
                  <p>本地存在、云端文件缺失的 STRM，播放可能失败。</p>
                </div>
                <div className="row-actions">
                  <button onClick={() => setOrphansOpen(true)}><ListX size={16} />查看清单</button>
                </div>
              </article>
            </div>
          </section>
        </div>
      )}
    </>
  );
}
