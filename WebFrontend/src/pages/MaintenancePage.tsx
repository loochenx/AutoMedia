import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ListX, Play } from "lucide-react";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { configTabUrl } from "./configPaths";
import { JobReceipt, useJobReceipt } from "../components/JobReceipt";
import { api, post } from "../api";
import { StrmOrphanDialog } from "../components/StrmOrphanDialog";
import { ActionNotice, ErrorState, Loading, PageHeader, Status, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type { AsyncJobResponse, InventoryOverview, OperationItem as Operation } from "../types";
import {
  cronLabel, dateTimeLabel, operationGroupLabels, operationHint, operationName,
  sourceLabel, stateLabel,
} from "../uiLabels";

const previewFor: Record<string, string> = {
  "temp.organize": "temp.organize.preview", "strm.generate.apply": "strm.generate.preview",
};
const runLabels: Record<string, string> = {
  "temp.organize.preview": "预览清理", "temp.organize": "整理并移入回收站",
  "strm.generate.preview": "预览 STRM", "strm.generate.apply": "写入 STRM",
  "metadata.force": "覆盖元数据", "strm.rebuild": "更新 STRM 地址",
};
const runLabel = (id: string) => runLabels[id] || "立即运行";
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
  if (!operation.lastRun) return <>近 30 天无记录</>;
  const { state, source, completedAt } = operation.lastRun;
  return (
    <>
      {`上次 ${dateTimeLabel(completedAt)} · `}
      <span className={state === "failed" ? "op-failed" : undefined}>{stateLabel(state)}</span>
      {` · ${sourceLabel(source)}触发`}
    </>
  );
}

function InventoryScanSchedule() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const inventory = useQuery({
    queryKey: ["asset-inventory", "overview"],
    queryFn: ({ signal }) => api<InventoryOverview>("/api/v1/assets/overview", { signal }),
  });
  const roots = inventory.data?.roots ?? [];
  return <section className="panel" id="inventory-schedule">
    <h2>媒体目录定时扫描</h2>
    <ActionNotice feedback={action.feedback} />
    {inventory.isLoading ? <Loading /> : inventory.error ? <ErrorState error={inventory.error} /> : !roots.length
      ? <p className="muted">暂无已登记目录。<Link to="/library/assets">查看媒体目录</Link></p>
      : roots.map(root => <div className="list-row" key={root.id}>
        <div><strong className="break-all">{root.path}</strong>
          <p>{root.schedule.enabled ? `每 15 分钟扫描 · 下次 ${dateTimeLabel(root.schedule.nextScanAt)}` : "定时扫描已停用"}</p>
        </div>
        <button disabled={action.busy} onClick={() => void action.run(async () => {
          const result = await api(`/api/v1/assets/roots/${encodeURIComponent(root.id)}/schedule`, {
            method: "PUT", body: JSON.stringify({ enabled: !root.schedule.enabled }),
          });
          await client.invalidateQueries({ queryKey: ["asset-inventory"] });
          return result;
        }, root.schedule.enabled ? "定时扫描已停用" : "定时扫描已启用")}>
          {root.schedule.enabled ? "停用定时扫描" : "启用定时扫描"}
        </button>
      </div>)}
  </section>;
}

export function MaintenancePage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const receipt = useJobReceipt("operation");
  const [params] = useSearchParams();
  const scope = params.get("operation");
  const confirmation = useConfirm();
  const [orphansOpen, setOrphansOpen] = useState(false);
  const operations = useQuery({
    queryKey: ["operations"],
    queryFn: () => api<{ items: Operation[] }>("/api/v1/operations"),
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["operations"] });
  const items = (operations.data?.items || []).filter(item => scope === null || item.id === scope);

  // Pair controls, not operational records: preview and apply have separate IDs and receipts.
  const paired = new Map(items.flatMap(item => {
    const preview = items.find(candidate => candidate.id === previewFor[item.id] && !candidate.schedulable && !candidate.danger);
    return preview ? [[item.id, preview] as const] : [];
  }));
  const previews = new Set([...paired.values()].map(item => item.id));

  const toggle = (operation: Operation) => {
    const change = () => void action.run(async () => {
      const result = await api(`/api/v1/operations/${encodeURIComponent(operation.id)}/schedule`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !operation.enabled, cron: operation.cron }),
      });
      await refresh();
      return result;
    }, operation.enabled ? "定时已停用" : "定时已启用");
    if (operation.enabled || !operation.danger) return change();
    confirmation.ask({
      title: `定时运行：${operationName(operation.id)}`,
      message: `${cronLabel(operation.cron)} 自动执行。${operationHint(operation.id) || "此操作会改动文件。"}`,
      confirmLabel: "确认启用定时",
      onConfirm: change,
    });
  };

  const run = (operation: Operation) => {
    const start = () => void action.run(async () => {
      const result = await post<AsyncJobResponse>(`/api/v1/operations/${encodeURIComponent(operation.id)}/run`);
      receipt.record(result);
      await refresh();
      return result;
    }, "已排队");
    // 会动真文件的那几个先问一句，问的内容就是它自己那句说明——真要动手时
    // 再念一遍后果，比在按钮旁边常年挂个警告有用。所以那句说明必须自己就把
    // 后果说全了：整理临时目录那条要说出「删进回收站」，光说「清掉杂项」，
    // 弹出来的确认框等于什么都没问。
    if (!operation.danger) return start();
    confirmation.ask({
      title: operationName(operation.id),
      message: operationHint(operation.id),
      confirmLabel: runLabels[operation.id] ? `确认${runLabel(operation.id)}` : "确认执行",
      onConfirm: start,
    });
  };

  return (
    <>
      <PageHeader title="计划与维护" extra={scope !== null && <Link to="/maintenance" className="button-link">查看全部计划</Link>} />
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      <JobReceipt jobId={receipt.jobId} />
      {orphansOpen && <StrmOrphanDialog onClose={() => setOrphansOpen(false)} />}
      <div className="panel-stack">
        {scope === null && <InventoryScanSchedule />}
        {scope !== null && operations.isSuccess && !items.length && <p role="status">原维护事项已不可用。</p>}
        {operations.isLoading ? <Loading /> : operations.error ? <ErrorState error={operations.error} /> :
          GROUP_ORDER.map((group) => {
            const rows = items.filter(item => item.group === group && !previews.has(item.id));
            if (!rows.length) return null;
            return (
              <section className="panel op-panel" key={group}>
                <div className="panel-head">
                  <h2>{operationGroupLabels[group]}</h2>
                </div>
                <div className="list">
                  {rows.map((operation) => {
                    const preview = paired.get(operation.id);
                    return (
                      <article className="list-row op-row" key={operation.id} aria-labelledby={`op-title-${operation.id}`}>
                        <div className="op-main">
                          <strong id={`op-title-${operation.id}`}>{operationName(operation.id)}</strong>
                          {operationHint(operation.id) && <p>{operationHint(operation.id)}</p>}
                          {scheduleSummary(operation) && <p className="op-meta">{scheduleSummary(operation)}</p>}
                          {(operation.active || operation.lastRun?.state === "failed") && <p className="op-meta"><LastRun operation={operation} /></p>}
                          {!operation.active && operation.lastRun && operation.lastRun.state !== "failed" &&
                            <details><summary>最近执行</summary><LastRun operation={operation} /></details>}
                          {preview && (preview.active || preview.lastRun?.state === "failed") && <p className="op-meta">预览：<LastRun operation={preview} /></p>}
                          {preview && !preview.available && <p className="op-meta">暂不能预览{preview.unavailableReason ? `：${preview.unavailableReason}` : ""}</p>}
                          {preview && !preview.active && preview.lastRun && preview.lastRun.state !== "failed" && <details><summary>上次预览</summary><LastRun operation={preview} /></details>}
                        </div>
                        <div className="row-actions">
                          {operation.danger && <Status value="warning" label="会改动文件" />}
                          {!operation.available && (
                            <>
                              <Status value="failed" label={operation.unavailableReason || "暂不可用"} />
                              {operation.requires === "telegram" && (
                                <Link className="button-link" to={configTabUrl("telegram", operation.id)}>去登录</Link>
                              )}
                            </>
                          )}
                          {operation.schedulable && (
                            <div className="op-schedule-control">
                              <button aria-describedby={`op-title-${operation.id}`} disabled={action.busy} onClick={() => toggle(operation)}>
                                {operation.enabled ? "停用定时" : "启用定时"}
                              </button>
                            </div>
                          )}
                          <div className="op-run-control">
                            {preview && <button
                              disabled={action.busy || !!operation.active || !!preview.active || !preview.available}
                              onClick={() => run(preview)}>{runLabel(preview.id)}</button>}
                            <button
                              className={scope !== null ? "primary" : undefined}
                              aria-describedby={`op-title-${operation.id}`}
                              disabled={action.busy || !!operation.active || !!preview?.active || !operation.available}
                              onClick={() => run(operation)}
                            >
                              <Play size={15} />{runLabel(operation.id)}
                            </button>
                          </div>
                        </div>
                      </article>
                    );
                  })}
                </div>
              </section>
            );
          })}
        {scope === null && <section className="panel op-panel">
          <div className="panel-head"><h2>STRM 孤儿清单</h2><button onClick={() => setOrphansOpen(true)}><ListX size={16} />查看清单</button></div>
          <p className="muted">云端文件缺失，可能无法播放。</p>
        </section>}
      </div>
    </>
  );
}
