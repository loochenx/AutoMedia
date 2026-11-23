import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, Status, SwitchField, useConfirm } from "./UI";
import { useActionFeedback } from "../hooks";
import { dateTimeLabel, stateLabel } from "../uiLabels";

type Summary = {
  enabled: boolean;
  autoPublish: boolean;
  state: string;
  coverageCount: number;
  strmCount: number;
  pendingCount: number;
  observedAt: string | null;
  earliestExpiresAt: string | null;
  nextCheckAt: string | null;
  lastError: string | null;
  lastJob: { jobId: string; state: string } | null;
  publication: { generation: string; state: string; relayConfirmedAt: string | null } | null;
};

const maintenanceLabels: Record<string, string> = {
  not_configured: "尚未配置",
  valid: "大小已核验",
  expiring: "临近续证",
  expired: "需要续证",
  pending: "等待核验",
  publishing: "正在发布",
  failed: "核验失败",
};

const publicationLabels: Record<string, string> = {
  verified: "待发布",
  prepared: "准备发布",
  switched: "等待大小保护确认",
  confirmed: "已确认",
  superseded: "已替换",
  failed: "发布失败",
};

function timeLabel(value: string | null): string {
  return value ? dateTimeLabel(value) : "待核验";
}

function maintenanceLabel(state: string, observedAt: string | null): string {
  if (state === "valid" && !observedAt) return "待核验";
  return maintenanceLabels[state] || "状态待核验";
}

function publicationLabel(state: string): string {
  return publicationLabels[state] || "状态待核验";
}

export function VideoSizeMaintenance({ rootId }: { rootId: string }) {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [enabled, setEnabled] = useState(false);
  const [autoPublish, setAutoPublish] = useState(false);
  const syncedRoot = useRef<string | null>(null);
  const path = `/api/v1/assets/roots/${rootId}/video-size-maintenance`;
  const summary = useQuery({
    queryKey: ["asset-inventory", "video-size-maintenance", rootId],
    queryFn: () => api<Summary>(path),
    refetchInterval: query => {
      const state = query.state.data?.lastJob?.state;
      const running = state != null && ["queued", "running", "waiting_retry"].includes(state);
      return running || query.state.data?.state === "publishing" ? 3000 : false;
    },
    refetchOnWindowFocus: true,
  });

  useEffect(() => {
    // 切目录时允许新目录在首次数据抵达后初始化自己的草稿。
    syncedRoot.current = null;
  }, [rootId]);

  useEffect(() => {
    // 轮询只更新服务端摘要。用户正在编辑的策略必须留在草稿里，不能被下一次
    // 轮询悄悄改回去；每个目录只在首次读到数据时同步一次。
    if (!summary.data || syncedRoot.current === rootId) return;
    setEnabled(summary.data.enabled);
    setAutoPublish(summary.data.autoPublish);
    syncedRoot.current = rootId;
  }, [rootId, summary.data]);

  const refresh = () => client.invalidateQueries({ queryKey: ["asset-inventory", "video-size-maintenance", rootId] });
  const save = () => void action.run(async () => {
    const result = await api<Summary>(path, {
      method: "PUT",
      body: JSON.stringify({ enabled, autoPublish }),
    });
    setEnabled(result.enabled);
    setAutoPublish(result.autoPublish);
    syncedRoot.current = rootId;
    await refresh();
    return result;
  }, enabled ? "大小维护策略已保存" : "大小维护已停用");
  const requestSave = () => {
    if (!summary.data?.autoPublish && autoPublish) {
      confirmation.ask({
        title: "启用自动发布",
        message: "启用后会将核验到的视频大小同步到 Drivemby；不转存或下载视频。",
        confirmLabel: "确认启用并保存",
        danger: false,
        onConfirm: save,
      });
      return;
    }
    save();
  };
  const run = (renewAll: boolean) => void action.run(async () => {
    const result = await post(`${path}/run`, { renewAll });
    await refresh();
    return result;
  }, renewAll ? "全量大小核验已排队" : "大小核验已排队");

  return <section className="panel">
    <div className="panel-head"><h2>原视频大小维护</h2>{summary.data && <Status value={summary.data.state === "failed" ? "failed" : summary.data.state === "valid" && !!summary.data.observedAt ? "succeeded" : "warning"} label={maintenanceLabel(summary.data.state, summary.data.observedAt)} />}</div>
    <p className="muted">仅核验原视频大小，到期前 7 天续证；不转存、不下载视频。</p>
    {summary.isLoading ? <Loading /> : summary.error ? <ErrorState error={summary.error} /> : summary.data && <>
      <div className="asset-counts">
        <span>已覆盖 <strong>{summary.data.coverageCount} / {summary.data.strmCount}</strong></span>
        <span>待核验 <strong>{summary.data.pendingCount}</strong></span>
      </div>
      <p className="muted">最近采集：{timeLabel(summary.data.observedAt)} · 最早到期：{timeLabel(summary.data.earliestExpiresAt)}</p>
      <p className="muted">下次检查：{timeLabel(summary.data.nextCheckAt)}</p>
      <SwitchField label="启用自动维护" checked={enabled} disabled={action.busy} onChange={setEnabled} />
      <SwitchField label="自动向 Drivemby 更新大小元数据" checked={autoPublish} disabled={action.busy || !enabled} onChange={setAutoPublish} />
      <div className="button-row">
        <button disabled={action.busy} onClick={requestSave}>保存维护策略</button>
        <button className="primary" disabled={action.busy} onClick={() => run(false)}>核验并更新大小</button>
        <button disabled={action.busy} onClick={() => run(true)}>重新核验全部大小</button>
      </div>
      {summary.data.lastJob && <p><Link to={`/jobs/${summary.data.lastJob.jobId}`}>查看大小核验作业 · {stateLabel(summary.data.lastJob.state)}</Link></p>}
      {summary.data.publication && <p className="muted">发布状态：{publicationLabel(summary.data.publication.state)} · 大小保护加载确认：{timeLabel(summary.data.publication.relayConfirmedAt)}</p>}
      {summary.data.publication && <details><summary>发布诊断</summary><p className="muted">发布代次：{summary.data.publication.generation}</p></details>}
      {summary.data.lastError && <p role="status">最近失败：{summary.data.lastError}</p>}
    </>}
    <ActionNotice feedback={action.feedback} />
    {confirmation.element}
  </section>;
}
