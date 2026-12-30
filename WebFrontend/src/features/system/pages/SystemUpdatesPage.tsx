import { CardSection } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { useEffect, useMemo, useState } from "react";
import { DiagnosticDetails } from "../../../shared/components/DiagnosticDetails";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { LoaderCircle } from "lucide-react";
import { Link } from "react-router-dom";
import { ApiError, copyText, timedApi } from "../../../api";
import { ActionNotice, ErrorState, Loading, PageHeader, Status, SwitchField } from "../../../shared/ui";
import { useActionFeedback } from "../../../hooks";
import { createRequestId } from "../../../requestId";
import type { SystemUpdateStatus, UpdateAccepted, UpdateRequestReceipt } from "../../../types";
import { dateTimeLabel, nasMigrationCodeLabels, nasMigrationStageLabels, nasMigrationStateLabels, updateAvailabilityLabels, updateComponentLabel, updatePhaseLabel, updateStageLabel, updateStepLabel, updateVersionLabel } from "../../../uiLabels";
import { activeUpdatePhases, fetchUpdateStatus, managedUpdateServices, readSavedRun, runHeading, runOperation, saveRun, suiteServices, updateQueryKey, updateStatusFreshMs, readUpdateIntent, saveUpdateIntent, type UpdateIntent, type UpdateOperation, type UpdateRun } from "../updates/model";

type Component = NonNullable<SystemUpdateStatus["components"]>[number];
const path = "/api/v1/system/updates";
const updateGuide = "https://github.com/loochenx/AutoMedia/blob/main/docs/system-updates.md";

function versionRange(current?: string | null, latest?: string | null) {
  const from = updateVersionLabel(current);
  const to = updateVersionLabel(latest);
  return latest && from !== to ? `${from} → ${to}` : from;
}

function availability(components: Component[]) {
  if (components.some(item => !item.canUpdate)) return updateAvailabilityLabels.unavailable;
  if (components.some(item => item.updateAvailable)) return updateAvailabilityLabels.available;
  return components.every(item => item.latestVersion && updateVersionLabel(item.currentVersion) !== "未知版本" && updateVersionLabel(item.latestVersion) !== "未知版本")
    ? updateAvailabilityLabels.latest : updateAvailabilityLabels.unchecked;
}

type CheckEvidence = { checking: boolean; checkedAt: string | null; previousOnly: boolean };

function AvailabilityBadge({ label, evidence }: { label: string; evidence: CheckEvidence }) {
  if (label === updateAvailabilityLabels.latest && evidence.checking) {
    return <Status value="pending" label="检查中" />;
  }
  if (label === updateAvailabilityLabels.latest && !evidence.checkedAt) {
    return <Status value="warning" label={updateAvailabilityLabels.unchecked} />;
  }
  if (label === updateAvailabilityLabels.latest && evidence.previousOnly) {
    return <Status value="warning" label="上次未发现更新" />;
  }
  return <Status value={label === updateAvailabilityLabels.latest ? "ok" : "warning"} label={label} />;
}

function VersionRow({ component, evidence }: { component: Component; evidence: CheckEvidence }) {
  const label = availability([component]);
  return <article className="list-row update-component">
    <div><strong>{component.name}</strong><p>{versionRange(component.currentVersion, component.latestVersion)}</p>{component.reason && <p>{component.reason}</p>}</div>
    <AvailabilityBadge label={label} evidence={evidence} />
  </article>;
}

type RunStep = NonNullable<UpdateRun["steps"]>[number];

function Steps({ steps, failure }: { steps: RunStep[]; failure?: string }) {
  if (!steps.length) return null;
  return <ul className="update-steps">{steps.map(step => <li key={step.service}>
    <span>{updateComponentLabel(step.service)}</span>
    <Status value={step.state === "recovered" ? "warning" : step.state || "pending"} label={updateStepLabel(step.state || "pending")} />
    {step.message && step.message !== "沿用当前数据" && step.message !== failure && <p>{step.message}</p>}
  </li>)}</ul>;
}

function CopyUpdateText({ text, label = "诊断信息" }: { text: string; label?: string }) {
  const [result, setResult] = useState<"copied" | "manual" | null>(null);
  return <div className="update-diagnostics">
    <Button variant="outline" type="button" onClick={async () => {
      try { await copyText(text); setResult("copied"); }
      catch { setResult("manual"); }
    }}>复制{label}</Button>
    {result === "copied" && <span role="status">已复制</span>}
    {result === "manual" && <Label>请手动复制{label}<Textarea readOnly rows={5} value={text} onFocus={event => event.target.select()} /></Label>}
  </div>;
}

function shortTaskId(id: string) {
  return id.length > 16 ? `${id.slice(0, 8)}…${id.slice(-4)}` : id;
}

function NasMigrationReceipt({ receipt }: { receipt: NonNullable<SystemUpdateStatus["nasMigration"]> }) {
  const recovery = receipt.nextStep === "resume_target" ? "在飞牛重新启动同一目标镜像，继续核对。"
    : receipt.nextStep === "review_required" ? "请保留现场，核对迁移记录后恢复。"
    : receipt.nextStep === "retry_target" ? "排除阻塞后，在飞牛重试目标镜像。" : null;
  const metadata = <p className="muted">{updateVersionLabel(receipt.targetVersion)} · {nasMigrationStageLabels[receipt.stage]} · {dateTimeLabel(receipt.updatedAt)}</p>;
  const diagnostics = <details>
    <summary>恢复镜像与诊断</summary>
    <p className="break-all">同版本暂停镜像 {receipt.holdImage}</p>
    <CopyUpdateText text={JSON.stringify(receipt, null, 2)} />
    {receipt.state !== "succeeded" && <p><a href={`${updateGuide}#镜像升级预检与回执`} target="_blank" rel="noreferrer">查看迁移排查说明</a></p>}
  </details>;
  if (receipt.state === "succeeded") return <section>
    <h3>最近一次迁移 · {nasMigrationStateLabels.succeeded}</h3>
    {metadata}
    <p>{receipt.pendingMigrations?.length
      ? `已核对 ${receipt.pendingMigrations.length} 项迁移${receipt.resumed ? "，已从中断处继续" : ""}。`
      : "数据库已是目标结构。"}</p>
    {diagnostics}
  </section>;

  const blockingTasks = [
    ...(receipt.blockers.taskIds ?? []).map(id => ({ id, kind: "media", label: "任务" })),
    ...(receipt.blockers.jobIds ?? []).map(id => ({ id, kind: "job", label: "作业" })),
  ];
  const counts = [receipt.tasks ? `${receipt.tasks} 个任务` : "", receipt.jobs ? `${receipt.jobs} 个作业` : ""].filter(Boolean);
  const needsAttention = receipt.state === "blocked" || receipt.state === "failed";
  return <section className={needsAttention ? "panel update-migration-warning" : "panel"} aria-label="镜像迁移回执">
    <div className="section-heading">
      <h2>镜像迁移回执</h2>
      <Status value={receipt.state === "failed" ? "failed" : receipt.state === "ready" ? "ok" : "warning"} label={nasMigrationStateLabels[receipt.state]} />
    </div>
    {receipt.code && <p>{nasMigrationCodeLabels[receipt.code]}</p>}
    {counts.length > 0 && <p><strong>{counts.join("、")}待结束</strong></p>}
    {blockingTasks.length > 0 ? <nav className="update-actions" aria-label="查看阻塞任务">
      {blockingTasks.map(({ id, kind, label }) => <Button asChild variant="outline" key={`${kind}:${id}`}><Link
        to={`/jobs/${kind}:${encodeURIComponent(id)}`}>{label} {shortTaskId(id)}</Link></Button>)}
    </nav> : counts.length > 0 && <Button asChild variant="outline"><Link to="/jobs">查看任务</Link></Button>}
    {recovery && <p>{recovery}</p>}
    {metadata}
    {diagnostics}
  </section>;
}

export function SystemUpdatesPage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const report = action.report;
  const [saved, setSaved] = useState(readSavedRun);
  const [pending, setPending] = useState<{ id: string; operation?: UpdateOperation; run?: UpdateRun } | null>(saved ? { id: saved.run.id, operation: saved.operation } : null);
  const [submitting, setSubmitting] = useState<UpdateOperation | null>(null);
  const [intent, setIntent] = useState<UpdateIntent | null>(readUpdateIntent);
  const [unconfirmedAt, setUnconfirmedAt] = useState<number | null>(() => readUpdateIntent()?.createdAt ?? null);
  const rememberIntent = (value: UpdateIntent | null) => { saveUpdateIntent(value); setIntent(value); };
  const cachedStatus = useMemo<SystemUpdateStatus | undefined>(() => saved ? { available: false, connected: false, run: saved.run } : undefined, [saved]);
  const status = useQuery({
    queryKey: updateQueryKey,
    queryFn: ({ signal }) => fetchUpdateStatus(signal),
    retry: false,
    refetchOnWindowFocus: true,
    staleTime: updateStatusFreshMs,
    placeholderData: cachedStatus,
    refetchInterval: query => {
      const data = query.state.data;
      if (data?.updateMode === "nas") return false;
      const phase = data ? data.run?.phase : saved?.run.phase;
      return activeUpdatePhases.has(phase || "") || pending?.run || unconfirmedAt ||
        data?.connected === false || query.state.status === "error" ? 1000 : 60_000;
    },
  });
  const observedId = status.isPlaceholderData ? undefined : status.data?.run?.id;
  useEffect(() => {
    if (!observedId) return;
    setPending(previous => previous?.run && previous.id === observedId ? { ...previous, run: undefined } : previous);
    if (intent?.id === observedId) {
      saveUpdateIntent(null); setIntent(null); setUnconfirmedAt(null); report(null);
    }
  }, [observedId, intent, report]);
  const received = useMemo(() => status.data && !(status.data.connected === false && !status.data.run && saved)
    ? status.data : cachedStatus ? { ...status.data, ...cachedStatus } : status.data, [status.data, saved, cachedStatus]);
  // An older poll must not replace a request the server just accepted.
  const awaitingRun = pending?.run && received?.run?.id !== pending.id;
  const value = useMemo(() => awaitingRun && pending?.run
    ? { ...received, available: received?.available ?? false, run: pending.run, runDetails: null } : received, [awaitingRun, pending, received]);
  const run = value?.run;
  const running = activeUpdatePhases.has(run?.phase || "");
  const noResponse = status.isError || status.isPlaceholderData;
  const disconnected = noResponse || value?.connected === false;
  const fresh = !disconnected && !status.isPending;
  const operation = runOperation(value) || (pending?.id === run?.id ? pending?.operation : undefined);
  const components = value?.components?.filter(component => managedUpdateServices.has(component.id)) || [];
  const eligible = components.filter(component => component.method !== "nas" && component.canUpdate && component.updateAvailable).map(component => component.id);
  const details = value?.runDetails?.runId === run?.id ? value?.runDetails : null;
  const suite = components.filter(component => suiteServices.has(component.id));
  const officials = components.filter(component => !suiteServices.has(component.id));
  const mixed = value?.suiteVersion === null && new Set(suite.map(component => component.currentVersion)).size > 1;
  const suiteCurrent = value?.suiteVersion ?? (mixed ? null : suite[0]?.currentVersion);
  const method = suite.find(component => component.id === "automedia")?.method;
  const suiteTarget = value?.targetVersion || suite[0]?.latestVersion;
  const targetLabel = updateVersionLabel(suiteTarget);
  const nasRequired = method === "nas" && targetLabel !== "未知版本" && targetLabel !== updateVersionLabel(suiteCurrent);
  const nasImage = nasRequired && /^v(?:\d+\.){2}\d+$/.test(targetLabel)
    ? `docker.io/loochenx/automedia:${targetLabel}` : null;
  const suiteLabel = nasRequired ? updateAvailabilityLabels.nas
    : method === "nas" ? (targetLabel === "未知版本" ? updateAvailabilityLabels.unchecked : updateAvailabilityLabels.latest)
    : availability(suite);

  useEffect(() => {
    if (value && fresh) {
      const next = saveRun(value, operation);
      setSaved(previous => JSON.stringify(previous) === JSON.stringify(next) ? previous : next);
    }
  }, [value, fresh, operation]);
  const receipt = useQuery({
    queryKey: ["update-request", intent?.id],
    queryFn: ({ signal }) => timedApi<UpdateRequestReceipt>(`${path}/requests/${intent!.id}/resolve`, { method: "POST", signal }),
    enabled: status.data?.updateMode !== "nas" && !!intent && (!!unconfirmedAt || !!awaitingRun),
    retry: false,
    refetchInterval: 1000,
  });
  useEffect(() => {
    const result = receipt.data;
    if (!intent || !result || result.requestId !== intent.id) return;
    if (result.state === "not_received" || result.state === "unconfirmed") {
      saveUpdateIntent(null); setIntent(null); setUnconfirmedAt(null); setPending(null);
      report({ tone: "warning", message: result.state === "unconfirmed" ? "未能确认请求结果，请核对当前更新记录。" : "请求未送达，请重试。" });
    } else if (result.run) {
      const confirmed = result.run;
      const operation = result.operation ?? intent.operation;
      client.setQueryData<SystemUpdateStatus>(updateQueryKey, current => {
        if (!current || (current.run && current.run.id !== intent.id && (activeUpdatePhases.has(current.run.phase) || Date.parse(current.run.startedAt) >= Date.parse(confirmed.startedAt)))) return current;
        return { ...current, run: confirmed, runDetails: { runId: confirmed.id, phase: confirmed.phase, operation, updatedAt: new Date().toISOString() } };
      });
      setPending({ id: intent.id, operation });
      saveUpdateIntent(null); setIntent(null); setUnconfirmedAt(null); report(null);
      if (["succeeded", "failed"].includes(confirmed.phase)) {
        void client.invalidateQueries({ queryKey: updateQueryKey });
      }
    }
  }, [receipt.data, intent, client, report]);
  const submit = (operation: "check" | "run" | "policy", body?: { services?: Component["id"][]; planToken?: string; automatic?: boolean; target?: "suite" }) => void action.run(async () => {
    const kind = operation === "run" ? "update" : operation;
    const submitted: UpdateIntent = { id: createRequestId(), operation: kind, createdAt: Date.now() };
    setSubmitting(kind);
    rememberIntent(submitted);
    try {
      await client.cancelQueries({ queryKey: updateQueryKey });
      const accepted = await timedApi<UpdateAccepted>(`${path}/${operation}`, {
        method: operation === "policy" ? "PUT" : "POST",
        headers: { "X-Update-Request-ID": submitted.id },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const queued: UpdateRun = { id: accepted.requestId, phase: "queued", services: operation === "run" ? body?.services || [] : [],
        startedAt: new Date().toISOString(), targetVersion: operation === "run" ? value?.targetVersion : undefined };
      saveUpdateIntent(null);
      setIntent({ ...submitted, id: accepted.requestId });
      setUnconfirmedAt(null);
      setPending({ id: accepted.requestId, operation: kind, run: queued });
      saveRun({ available: false, run: queued }, kind);
      void client.invalidateQueries({ queryKey: updateQueryKey });
      return accepted;
    } catch (error) {
      if (!(error instanceof ApiError) || error.status >= 500) {
        setUnconfirmedAt(Date.now());
        void status.refetch();
        throw new Error("提交结果待确认，正在重连。", { cause: error });
      }
      rememberIntent(null);
      void status.refetch();
      throw error;
    } finally {
      setSubmitting(null);
    }
  });

  const reconnect = () => void status.refetch();
  const cancelUpdate = (id: string) => void action.run(async () => {
    try {
      await timedApi<UpdateAccepted>(`${path}/requests/${id}/cancel`, { method: "POST" });
    } finally {
      await status.refetch();
    }
  }, "已请求取消更新");
  const failure = details?.failure;
  const steps = run?.steps || [];
  const visibleSteps = steps.filter(step => step.state !== "skipped" || step.message);
  const failureStage = failure ? updateStageLabel(failure.stage) || updatePhaseLabel(failure.phase) : null;
  const diagnostics = run && [`请求 ${run.id}`, failureStage, failure?.message, run.message,
    ...steps.filter(step => step.message).map(step => `${updateComponentLabel(step.service)} · ${step.message}`),
    value?.reason].filter(Boolean).join("\n");
  const previewComponents = components.filter(item => eligible.includes(item.id) ||
    (suiteServices.has(item.id) && eligible.some(id => suiteServices.has(id))));
  const previewReady = method ? !!value?.planToken : value?.planToken !== null;
  const preview = fresh && previewReady && value?.available && !running && eligible.length > 0;
  const applicationUpdate = (method === "web" || method === "backend") && eligible.length === 1 && eligible[0] === "automedia";
  const showInstallAction = !!method && previewReady && eligible.length > 0;
  const showLegacyInstall = !method && (components.some(item => item.method !== "nas" && item.updateAvailable)
    || (running && operation === "update") || (!!unconfirmedAt && intent?.operation === "update"));
  const reconnecting = disconnected || !!unconfirmedAt;
  const installed = run?.phase === "succeeded" && operation === "update" && run.services.length > 0;
  // checkedAt refers to the registry observation, not the controller heartbeat,
  // HTTP response time, policy change or mounting this page.
  const checkedAt = value?.checkedAt && Number.isFinite(Date.parse(value.checkedAt)) ? value.checkedAt : null;
  const finishedWithoutTime = !checkedAt && !disconnected && run?.phase === "succeeded" && operation === "check";
  const checkEvidence = {
    checkedAt, checking: submitting === "check" || (running && operation === "check"),
    previousOnly: disconnected || (run?.phase === "failed" && operation === "check"),
  };
  const title = run ? (running && updateStageLabel(details?.stage)) || runHeading(run, operation) : "";
  const migration = value?.nasMigration;
  if (status.data?.updateMode === "nas") {
    const version = status.data.suiteVersion;
    return <>
      <PageHeader title="系统更新" extra={<Button type="button" variant="outline" disabled={status.isFetching}
        onClick={() => void status.refetch()}>{status.isFetching ? "刷新中" : "刷新运行版本"}</Button>} />
      <CardSection className="update-versions" aria-label="飞牛镜像升级">
        <div className="section-heading"><h2>AutoMedia</h2>
          <span role="status">{status.isError ? "上次读取" : "运行版本"} {version === "dev" ? "开发版" : updateVersionLabel(version)}</span>
        </div>
        {status.isError && <p role="alert">读取失败，请等待服务启动后再刷新。</p>}
        <p>在飞牛 Docker 的原项目中更新 AutoMedia 镜像，保留网络和目录映射。</p>
        <div className="row-actions">
          <Button asChild><a href="https://hub.docker.com/r/loochenx/automedia/tags" target="_blank" rel="noreferrer">查看镜像版本</a></Button>
          <Button asChild variant="outline"><Link to="/jobs">查看在途任务</Link></Button>
        </div>
      </CardSection>
    </>;
  }
  const installButton = <Button key="install" type="button"
    disabled={!fresh || !previewReady || !value?.available || !eligible.length || running || action.busy || !!unconfirmedAt}
    aria-busy={submitting === "update" || (running && operation === "update")}
    aria-describedby={preview ? "install-preview" : undefined}
    onClick={() => submit("run", eligible.length === 1 && eligible[0] === "automedia"
      ? { services: eligible, planToken: value?.planToken ?? undefined }
      : { services: eligible })}>
    {(submitting === "update" || (running && operation === "update")) && <LoaderCircle size={16} className="spin" aria-hidden="true" />}
    {applicationUpdate ? method === "web" ? "安装网页更新" : "安装并重启应用" : "安装组件更新"}
  </Button>;

  return <>
    <PageHeader title="系统更新" extra={<div className={showLegacyInstall ? "update-actions" : "row-actions"}>
      {showInstallAction && !reconnecting ? installButton : <Button key={reconnecting ? "reconnect" : "check"} type="button"
        variant={!reconnecting && !nasRequired && !showLegacyInstall ? "default" : "outline"}
        disabled={action.busy || (!reconnecting && (!value?.available || running))}
        aria-busy={submitting === "check" || (running && operation === "check")}
        onClick={reconnecting ? () => { if (intent) void receipt.refetch(); reconnect(); }
          : () => submit("check")}>
        {(submitting === "check" || (running && operation === "check")) && <LoaderCircle size={16} className="spin" aria-hidden="true" />}
        {reconnecting ? "重新连接" : run?.phase === "failed" ? "重新检查" : "检查更新"}
      </Button>}
      {!!value && showLegacyInstall && installButton}
    </div>} />
    <ActionNotice feedback={action.feedback} />
    {status.isPending && !value ? <Loading /> : status.isError && !value ? <ErrorState error={status.error} /> : value && <div className="detail-stack">
      {migration && migration.state !== "succeeded" && <NasMigrationReceipt key={migration.targetRevision} receipt={migration} />}
      {disconnected && <p role="status" className="form-callout">{noResponse ? `正在重连${run ? "，已保留最后进度" : ""}。` : value.reason || "更新控制器离线。"}</p>}
      {!value.available && !disconnected && <p role="status" className="form-callout">{value.reason || "更新服务暂不可用"}</p>}
      {!method && fresh && !running && !previewReady && eligible.length > 0 && <p role="status">安装预览暂不可用，请重新检查更新。</p>}
      {run && (run.phase !== "succeeded" || installed) && <CardSection className="update-run" aria-labelledby="update-run-heading">
        <div className="section-heading"><h2 aria-live="polite" id="update-run-heading">{title}</h2></div>
        {run.message && run.message !== title && !failure && <p>{run.message}</p>}
        {failure && <p className="job-failure">{failure.service ? `${updateComponentLabel(failure.service)}：` : ""}{failure.message}</p>}
        {failureStage && <p className="muted">失败阶段：{failureStage}</p>}
        <Steps steps={visibleSteps} failure={failure?.message} />
        {run.phase === "failed" && run.message !== "更新已取消" && diagnostics && <CopyUpdateText key={run.id} text={diagnostics} />}
        {value.run?.id === run.id && <DiagnosticDetails url={`${path}/requests/${encodeURIComponent(run.id)}/diagnostics`} />}
        {run.steps?.some(step => step.message === "沿用当前数据") && <p className="muted">已恢复组件沿用当前数据。</p>}
        {run.phase === "waiting_idle" && value.drain && <p className="muted">待结束的任务 {value.drain.tasks} 项，作业 {value.drain.jobs} 项</p>}
        {run.phase === "waiting_idle" && value.blockers && <div className="update-blockers">
          {value.blockers.taskIds?.map(id => <Link key={`media:${id}`} to={`/jobs/media:${encodeURIComponent(id)}`}>任务 {id}</Link>)}
          {value.blockers.jobIds?.map(id => <Link key={`job:${id}`} to={`/jobs/job:${encodeURIComponent(id)}`}>作业 {id}</Link>)}
        </div>}
        {run.phase === "waiting_idle" && <div className="update-actions">
          <Button asChild variant="outline"><Link to="/jobs">查看任务</Link></Button>
          {value.canCancel && <Button variant="outline" type="button" disabled={!fresh || action.busy} onClick={() => cancelUpdate(run.id)}>取消本次更新</Button>}
        </div>}
        {installed && <Button variant="outline" type="button" onClick={() => window.location.reload()}>刷新页面</Button>}
      </CardSection>}
      <CardSection className="update-versions">
        <div className="section-heading"><h2>组件版本</h2>{checkedAt ? <span className="muted" role="status">上次检查 <time dateTime={checkedAt}>{dateTimeLabel(checkedAt)}</time></span> : finishedWithoutTime && <span className="muted" role="status">检查已结束，结果时间未知</span>}</div>
        {!!suite.length && <div className="update-suite">
          <div className="system-status-list"><div className="list-row suite-version">
            <div><h3>{method ? "AutoMedia" : "自建套件"}</h3><p>{method && "运行代码 "}{mixed ? "版本未统一" : versionRange(suiteCurrent, suiteTarget)}</p></div>
            <AvailabilityBadge label={suiteLabel} evidence={checkEvidence} />
          </div></div>
          {method && <p className="muted">飞牛镜像 {value.nativeImageVersion || "版本未核实"}</p>}
          {mixed && suite.map(component => <VersionRow key={component.id} component={component} evidence={checkEvidence} />)}
          {[...new Set(suite.map(component => component.reason).filter(reason => reason && !(method === "nas" && reason === "此版本需到飞牛更新镜像")))].map(reason => <p className="muted" key={reason}>{reason}</p>)}
        </div>}
        {officials.length > 0 && <div className="system-status-list">{officials.map(component => <VersionRow key={component.id} component={component} evidence={checkEvidence} />)}</div>}
        {nasRequired && <section className="update-path" aria-label="飞牛镜像升级">
          <div className="row-actions"><Button asChild variant="outline"><a href={`${updateGuide}#飞牛镜像升级`} target="_blank" rel="noreferrer">查看飞牛升级步骤</a></Button></div>
          <p>新镜像启动时会自动核对数据库并执行所需迁移。</p>
          {nasImage && <details><summary>目标镜像</summary>
            <p className="break-all"><code>{nasImage}</code></p>
            <CopyUpdateText key={nasImage} text={nasImage} label="镜像地址" />
          </details>}
        </section>}
        {preview && <section className="install-preview" aria-label="安装预览">
          <div id="install-preview">
            {applicationUpdate
              ? <p>{method === "web" ? "只更新网页，刷新后生效。后台任务继续运行。" : "任务结束后重启 AutoMedia，页面会短暂断开。"}</p>
              : <>
                <strong>{previewComponents.map(item => item.name).join(" · ")}</strong>
                <p>{eligible.some(id => suiteServices.has(id)) ? "当前执行器将在安装时核对套件，服务可能短暂中断。" : "更新所选组件时，该组件可能短暂中断。"}</p>
              </>}
          </div>
        </section>}
      </CardSection>
      <details className="panel update-settings"><summary>更新设置</summary>
        {showInstallAction && !reconnecting && <Button variant="outline" type="button" disabled={!fresh || !value.available || running || action.busy}
          onClick={() => submit("check")}>重新检查版本</Button>}
        {!method && <h3>自动更新</h3>}
        <div className="form-grid">
          <SwitchField label={method ? "自动更新应用代码" : "自建套件"} checked={value.suiteAutomatic ?? false} disabled={value.suiteAutomatic == null || !fresh || !value.available || running || action.busy || !!unconfirmedAt}
            onChange={automatic => submit("policy", { target: "suite", automatic })} />
          {!method && <SwitchField label="PanSou" checked={value.automatic ?? true} disabled={!fresh || !value.available || running || action.busy || !!unconfirmedAt}
            onChange={automatic => submit("policy", { automatic })} />}
        </div>
        {migration?.state === "succeeded" && <NasMigrationReceipt key={migration.targetRevision} receipt={migration} />}
      </details>
    </div>}
  </>;
}
