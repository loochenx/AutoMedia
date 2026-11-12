import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, ApiError, post } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader, Status, SwitchField } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type { SystemUpdateStatus, UpdateAccepted } from "../types";
import { dateTimeLabel, updateComponentLabel, updateStageLabel, updateStepLabel, updateVersionLabel } from "../uiLabels";
import { activeUpdatePhases, elapsedLabel, fetchUpdateStatus, readSavedRun, runHeading, runOperation, saveRun, suiteServices, updateQueryKey, type UpdateOperation } from "./systemUpdateModel";

type Component = NonNullable<SystemUpdateStatus["components"]>[number];
const path = "/api/v1/system/updates";

function versionRange(current?: string | null, latest?: string | null) {
  const from = updateVersionLabel(current);
  const to = updateVersionLabel(latest);
  return latest && from !== to ? `${from} → ${to}` : from;
}

function availability(components: Component[]) {
  if (components.some(item => !item.canUpdate)) return "不可更新";
  if (components.some(item => item.updateAvailable)) return "有更新";
  return components.every(item => item.latestVersion && updateVersionLabel(item.currentVersion) !== "未知版本" && updateVersionLabel(item.latestVersion) !== "未知版本") ? "最新" : "待检查";
}

function VersionRow({ component }: { component: Component }) {
  const label = availability([component]);
  return <article className="list-row update-component">
    <div><strong>{component.name}</strong><p>{versionRange(component.currentVersion, component.latestVersion)}</p>{component.reason && <p>{component.reason}</p>}</div>
    <Status value={label === "最新" ? "ok" : "warning"} label={label} />
  </article>;
}

export function SystemUpdatesPage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const report = action.report;
  const [saved, setSaved] = useState(readSavedRun);
  const [pending, setPending] = useState<{ id: string; operation?: UpdateOperation } | null>(saved ? { id: saved.run.id, operation: saved.operation } : null);
  const [unconfirmedAt, setUnconfirmedAt] = useState<number | null>(null);
  const [clock, setClock] = useState(Date.now);
  const cachedStatus: SystemUpdateStatus | undefined = saved ? { available: false, connected: false, run: saved.run } : undefined;
  const status = useQuery({
    queryKey: updateQueryKey,
    queryFn: ({ signal }) => fetchUpdateStatus(signal),
    retry: false,
    refetchOnWindowFocus: true,
    placeholderData: cachedStatus,
    refetchInterval: query => activeUpdatePhases.has(query.state.data ? query.state.data.run?.phase || "" : saved?.run.phase || "") || unconfirmedAt ? 2000 : 60_000,
  });
  const value = status.data && !(status.data.connected === false && !status.data.run && saved)
    ? status.data : cachedStatus ? { ...status.data, ...cachedStatus } : status.data;
  const run = value?.run;
  const running = activeUpdatePhases.has(run?.phase || "");
  const noResponse = status.isError || status.isPlaceholderData;
  const disconnected = noResponse || value?.connected === false;
  const fresh = !disconnected && !status.isPending;
  const operation = runOperation(value) || (pending?.id === run?.id ? pending?.operation : undefined);
  const eligible = value?.components?.filter(component => component.canUpdate && component.updateAvailable).map(component => component.id) || [];
  const details = value?.runDetails?.runId === run?.id ? value?.runDetails : null;
  const suite = value?.components?.filter(component => suiteServices.has(component.id)) || [];
  const officials = value?.components?.filter(component => !suiteServices.has(component.id)) || [];
  const mixed = value?.suiteVersion === null && new Set(suite.map(component => component.currentVersion)).size > 1;
  const suiteCurrent = value?.suiteVersion ?? (mixed ? null : suite[0]?.currentVersion);
  const suiteTarget = value?.targetVersion || suite[0]?.latestVersion;

  useEffect(() => {
    if (value && fresh) {
      const next = saveRun(value, operation);
      setSaved(previous => JSON.stringify(previous) === JSON.stringify(next) ? previous : next);
    }
  }, [value, fresh, operation]);
  useEffect(() => {
    if (unconfirmedAt && status.dataUpdatedAt > unconfirmedAt) {
      setUnconfirmedAt(null);
      report(null);
    }
  }, [unconfirmedAt, status.dataUpdatedAt, report]);
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => { if (!document.hidden) setClock(Date.now()); }, 15_000);
    return () => clearInterval(timer);
  }, [running]);

  const submit = (operation: "check" | "run" | "policy", body?: { services?: Component["id"][]; automatic?: boolean }) => void action.run(async () => {
    const kind = operation === "run" ? "update" : operation;
    try {
      const accepted = operation === "policy"
        ? await api<UpdateAccepted>(`${path}/policy`, { method: "PUT", body: JSON.stringify(body) })
        : await post<UpdateAccepted>(`${path}/${operation}`, body);
      setPending({ id: accepted.requestId, operation: kind });
      client.setQueryData<SystemUpdateStatus>(updateQueryKey, current => {
        if (!current) return current;
        const next: SystemUpdateStatus = { ...current, runDetails: null,
          run: { id: accepted.requestId, phase: "queued", services: operation === "run" ? eligible : [], startedAt: new Date().toISOString(),
            targetVersion: operation === "run" ? current.targetVersion : undefined } };
        saveRun(next, kind);
        return next;
      });
      return accepted;
    } catch (error) {
      void status.refetch();
      if (!(error instanceof ApiError)) {
        setUnconfirmedAt(Date.now());
        throw new Error("提交结果待确认，正在重连。", { cause: error });
      }
      throw error;
    }
  });

  const reconnect = () => void status.refetch();
  const failure = details?.failure;
  const title = run ? updateStageLabel(details?.stage) || runHeading(run, operation) : "";
  const scope = [...(eligible.some(id => suiteServices.has(id)) ? ["自建套件"] : []), ...eligible.filter(id => !suiteServices.has(id)).map(updateComponentLabel)];

  return <>
    <Link to="/manage" className="detail-back">返回管理</Link>
    <PageHeader title="系统更新" actions={[
      { key: "check", label: disconnected ? "重新连接" : run?.phase === "failed" ? "重新检查" : "检查更新", disabled: action.busy || (!disconnected && (!value?.available || running)), onSelect: disconnected ? reconnect : () => submit("check") },
      { key: "update", label: "一键更新", primary: true, disabled: !fresh || !value?.available || !eligible.length || running || action.busy || !!unconfirmedAt, onSelect: () => submit("run", { services: eligible }) },
    ]} />
    <ActionNotice feedback={action.feedback} />
    {status.isPending && !value ? <Loading /> : status.isError && !value ? <ErrorState error={status.error} /> : value && <div className="detail-stack">
      {disconnected && <p role="status" className="form-callout">{noResponse ? `正在重连${run ? "，已保留最后进度" : ""}。` : value.reason || "更新控制器离线。"}</p>}
      {!value.available && !disconnected && <p role="status" className="form-callout">{value.reason || "更新服务暂不可用"}</p>}
      {run && <section className="panel update-run" aria-live="polite" aria-labelledby="update-run-heading">
        <div className="section-heading"><h2 id="update-run-heading">{title}</h2>{running && run.phase !== "queued" && <Status value="running" label="执行中" />}</div>
        {run.message && run.message !== title && !failure && <p>{run.message}</p>}
        {failure && <p className="job-failure">{failure.service ? `${updateComponentLabel(failure.service)}：` : ""}{failure.message}</p>}
        {failure?.stage && <p className="muted">失败阶段：{updateStageLabel(failure.stage)}</p>}
        <p className="muted">{run.finishedAt ? dateTimeLabel(run.finishedAt) : `用时 ${elapsedLabel(run.startedAt, clock)}`}</p>
        {!!run.steps?.length && <ul className="update-steps">{run.steps.map(step => <li key={step.service}>
          <span>{updateComponentLabel(step.service)}</span><Status value={step.state === "recovered" ? "warning" : step.state || "pending"} label={updateStepLabel(step.state || "pending")} />
          {step.message && step.message !== "沿用当前数据" && step.message !== failure?.message && <p className="muted">{step.message}</p>}
        </li>)}</ul>}
        {run.steps?.some(step => step.message === "沿用当前数据") && <p className="muted">已恢复组件沿用当前数据。</p>}
        {run.phase === "waiting_idle" && <Link className="button-link" to="/jobs?state=running">查看任务</Link>}
        {run.phase === "succeeded" && operation === "update" && <button type="button" onClick={() => window.location.reload()}>刷新页面</button>}
        {details?.stageStartedAt && running && <details className="secondary-details"><summary>进度详情</summary><p className="muted">阶段开始：{dateTimeLabel(details.stageStartedAt)}</p><p className="muted">最近进展：{dateTimeLabel(details.updatedAt)}</p></details>}
      </section>}
      <section className="panel update-versions">
        <div className="section-heading"><h2>组件版本</h2><span className="muted">{value.checkedAt ? `检查于 ${dateTimeLabel(value.checkedAt)}` : "尚未检查"}</span></div>
        {!!scope.length && !running && <p className="muted">本次：{scope.join("、")} · 更新时服务会短暂断开。</p>}
        {!!suite.length && <div className="update-suite">
          <div className="list-row"><div><h3>自建套件</h3><p>{mixed ? "版本未统一" : versionRange(suiteCurrent, suiteTarget)}</p></div><Status value={availability(suite) === "最新" ? "ok" : "warning"} label={availability(suite)} /></div>
          {mixed ? suite.map(component => <VersionRow key={component.id} component={component} />) : <details><summary>包含 {suite.length} 个组件</summary><ul>{suite.map(component => <li key={component.id}>{component.name}</li>)}</ul></details>}
          {[...new Set(suite.map(component => component.reason).filter(Boolean))].map(reason => <p className="muted" key={reason}>{reason}</p>)}
        </div>}
        <div className="list">{officials.map(component => <VersionRow key={component.id} component={component} />)}</div>
      </section>
      <details className="panel update-policy"><summary>自动更新</summary>
        <SwitchField label="官方组件自动更新" checked={value.automatic ?? true} disabled={!fresh || !value.available || running || action.busy}
          onChange={automatic => submit("policy", { automatic })} />
        <p className="muted">Agent、PanSou 每日检查；自建套件手动更新。</p>
      </details>
    </div>}
  </>;
}
