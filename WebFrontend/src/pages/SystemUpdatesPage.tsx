import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader, Status, SwitchField } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type { SystemUpdateStatus, UpdateAccepted } from "../types";
import { dateTimeLabel, updatePhaseLabel, updateComponentLabel, updateStepLabel, updateVersionLabel } from "../uiLabels";

const path = "/api/v1/system/updates";
const queryKey = ["system-updates"];
const active = new Set(["queued", "checking", "pulling", "waiting_idle", "backing_up", "validating", "updating", "restarting", "handing_over", "recovering", "cleaning"]);

export function SystemUpdatesPage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const status = useQuery({
    queryKey, queryFn: () => api<SystemUpdateStatus>(path),
    refetchInterval: (query) => active.has(query.state.data?.run?.phase || "") ? 2000 : 60_000,
  });
  const value = status.data;
  const running = active.has(value?.run?.phase || "");
  const eligible = value?.components?.filter(component => component.canUpdate && component.updateAvailable).map(component => component.id) || [];
  const submit = (operation: "check" | "run" | "policy", body?: object) => void action.run(async () => {
    const accepted = operation === "policy"
      ? await api<UpdateAccepted>(`${path}/policy`, { method: "PUT", body: JSON.stringify(body) })
      : await post<UpdateAccepted>(`${path}/${operation}`, body);
    client.setQueryData<SystemUpdateStatus>(queryKey, current => current ? {
      ...current,
      run: { id: accepted.requestId, phase: "queued", services: operation === "run" ? eligible : [], startedAt: new Date().toISOString(), message: "请求已排队" },
    } : current);
    return accepted;
  }, operation === "run" ? "更新已提交" : operation === "check" ? "版本检查已提交" : "自动更新设置已提交");

  return <>
    <Link to="/manage" className="detail-back">返回管理</Link>
    <PageHeader title="系统更新" actions={[
      { key: "check", label: "检查更新", disabled: !value?.available || status.isError || running || action.busy, onSelect: () => submit("check") },
      { key: "update", label: "一键更新", primary: true, disabled: !value?.available || status.isError || !eligible.length || running || action.busy, onSelect: () => submit("run", { services: eligible }) },
    ]} />
    <ActionNotice feedback={action.feedback} />
    {status.isPending ? <Loading /> : status.isError && !value ? <ErrorState error={status.error} /> : value && <div className="detail-stack">
      {status.isError && <p role="status" className="form-callout">连接暂时中断，正在重新连接。下方保留最后一次更新进度。</p>}
      {!value.available && <p role="status" className="form-callout">{value.reason || "更新服务暂不可用"}</p>}
      <section className="panel">
        <SwitchField label="自动更新上游组件" checked={value.automatic ?? true} disabled={!value.available || status.isError || running || action.busy}
          onChange={(automatic) => submit("policy", { automatic })} />
        <p className="muted">每天检查上游组件，发现新版本后自动更新。自建套件（MediaAuto、中继、更新控制器）由你点击确认并统一更新。</p>
        <p className="muted">更新会等待当前任务结束，服务重启时页面可能短暂断开。</p>
        <p className="muted">最近检查：{value.checkedAt ? dateTimeLabel(value.checkedAt) : "尚未检查"}</p>
      </section>
      {value.targetVersion && <p className="muted">自建套件：{updateVersionLabel(value.suiteVersion)} · 最新：{updateVersionLabel(value.targetVersion)}</p>}
      {value.run && <section className="panel" aria-live="polite">
        <h2>{updatePhaseLabel(value.run.phase)}</h2>
        <p>{value.run.message}</p>
        {!!value.run.steps?.length && <ul>{value.run.steps.map(step => <li key={step.service}>{updateComponentLabel(step.service)}：{updateStepLabel(step.state || "pending")}{step.message ? ` · ${step.message}` : ""}</li>)}</ul>}
        {value.run.finishedAt && <p className="muted">{dateTimeLabel(value.run.finishedAt)}</p>}
        {value.run.phase === "succeeded" && <button type="button" onClick={() => window.location.reload()}>刷新到当前版本</button>}
      </section>}
      <section className="panel">
        <h2>组件版本</h2>
        <div className="list">{(value.components || []).map(component => <article className="list-row update-component" key={component.id}>
          <div><strong>{component.name}</strong><p>当前：{updateVersionLabel(component.currentVersion)} · 最新：{component.latestVersion ? updateVersionLabel(component.latestVersion) : "尚未检查"}</p>{component.reason && <p>{component.reason}</p>}</div>
          <Status value={component.updateAvailable ? "warning" : "ok"} label={component.reason && !component.canUpdate ? "暂不可更新" : component.updateAvailable ? "有新版本" : component.latestVersion ? "已是最新" : "待检查"} />
        </article>)}</div>
      </section>
    </div>}
  </>;
}
