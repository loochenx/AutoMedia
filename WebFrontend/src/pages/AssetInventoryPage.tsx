import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status, useConfirm } from "../components/UI";
import { VideoSizeMaintenance } from "../components/VideoSizeMaintenance";
import { useActionFeedback } from "../hooks";
import {
  assetInventoryLabels, assetIssueLabel, assetObservationLabels, assetPresenceLabels,
  assetRootHealthLabels, assetScanLabels, dateTimeLabel, stateLabel,
} from "../uiLabels";

import type {
  AssetObservation as Observation, AssetProvenance, InventoryAssetPage,
  InventoryOverview as Overview, InventoryScan as Scan, InventoryVersion as Version,
} from "../types";

type Page<T> = { total: number; items: T[] };
const PAGE_SIZE = 50;

function Pager({ total, offset, onChange }: { total: number; offset: number; onChange: (value: number) => void }) {
  if (total <= PAGE_SIZE) return null;
  return <div className="button-row asset-pager">
    <span className="muted">{offset + 1}–{Math.min(offset + PAGE_SIZE, total)} / {total}</span>
    <button disabled={!offset} onClick={() => onChange(Math.max(0, offset - PAGE_SIZE))}>上一页</button>
    <button disabled={offset + PAGE_SIZE >= total} onClick={() => onChange(offset + PAGE_SIZE)}>下一页</button>
  </div>;
}

function Provenance({ items }: { items?: AssetProvenance[] }) {
  if (!items?.length) return null;
  return <div className="muted">{items.map((item) => <p key={`${item.kind}:${item.recordId}`}>
    {item.kind === "subscription_delivery" ? "订阅交付凭据" : item.kind === "manual_import" ? "人工导入记录" : "本地扫描证据"}
    {item.observedAt ? ` · ${dateTimeLabel(item.observedAt)}` : ""}
    {item.taskId ? <> · <Link to={`/jobs/media:${item.taskId}`}>查看交付任务</Link></>
      : item.jobId ? <> · <Link to={`/jobs/job:${item.jobId}`}>查看导入作业</Link></>
      : <> · <code title={item.recordId}>{item.recordId.slice(0, 12)}</code></>}
  </p>)}</div>;
}

function identityLabel(observation: Observation): string {
  const identity = observation.identity;
  if (!identity) return "身份待核对";
  return identity.kind === "tv"
    ? `剧集 · TMDB ${identity.tmdbId} · S${String(identity.season).padStart(2, "0")}E${String(identity.episode).padStart(2, "0")}`
    : `电影 · TMDB ${identity.tmdbId}`;
}

export function AssetInventoryPage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [rootId, setRootId] = useState("");
  const [scanChoice, setScanChoice] = useState({ rootId: "", scanId: "" });
  const [issuePage, setIssuePage] = useState({ scanId: "", offset: 0 });
  const [assetPage, setAssetPage] = useState({ key: "", offset: 0 });
  const [filter, setFilter] = useState("all");
  const [versionChoice, setVersionChoice] = useState({ rootId: "", assetId: "" });
  const overview = useQuery({
    queryKey: ["asset-inventory", "overview"], queryFn: () => api<Overview>("/api/v1/assets/overview"),
    refetchInterval: query => query.state.data?.activeJobs.length ? 3000 : false,
    refetchOnWindowFocus: true,
  });
  const roots = overview.data?.roots || [];
  const root = roots.find((item) => item.id === rootId) || roots[0];
  const scanning = !!overview.data?.activeJobs.some(job => job.targetId === root?.id);
  const scans = useQuery({
    queryKey: ["asset-inventory", "scans", root?.id, scanning], enabled: !!root,
    queryFn: () => api<Scan[]>(`/api/v1/assets/roots/${root!.id}/scans?limit=20`),
    staleTime: 0,
    refetchInterval: scanning ? 3000 : false,
  });
  const scanId = scanChoice.rootId === root?.id && scans.data?.some((item) => item.id === scanChoice.scanId)
    ? scanChoice.scanId : root?.latestScan?.id || "";
  const chosenScan = scans.data?.find((item) => item.id === scanId) || root?.latestScan;
  const issueOffset = issuePage.scanId === scanId ? issuePage.offset : 0;
  const issues = useQuery({
    queryKey: ["asset-inventory", "issues", scanId, issueOffset], enabled: !!scanId,
    queryFn: () => api<Page<{ path: string; reason: string }>>(`/api/v1/assets/scans/${scanId}/issues?limit=${PAGE_SIZE}&offset=${issueOffset}`),
    refetchInterval: chosenScan?.status === "running" || chosenScan?.status === "staged" ? 3000 : false,
  });
  const assetKey = `${root?.id}:${filter}`;
  const assetOffset = assetPage.key === assetKey ? assetPage.offset : 0;
  const assets = useQuery({
    queryKey: ["asset-inventory", "assets", root?.id, filter, assetOffset, root?.publishedScanId], enabled: !!root,
    queryFn: () => api<InventoryAssetPage>(`/api/v1/assets/roots/${root!.id}/assets?limit=${PAGE_SIZE}&offset=${assetOffset}${filter === "quarantined" ? "&quarantined=true" : filter !== "all" ? `&state=${filter}` : ""}`),
  });
  const selectedAsset = versionChoice.rootId === root?.id ? versionChoice.assetId : "";
  const versions = useQuery({
    queryKey: ["asset-inventory", "versions", selectedAsset, root?.publishedScanId], enabled: !!selectedAsset,
    queryFn: () => api<Version[]>(`/api/v1/assets/${selectedAsset}/versions`),
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["asset-inventory"] });
  const active = overview.data?.activeJobs.find((item) => item.targetId === root?.id);
  const lastJob = active || overview.data?.recentJobs.find((item) => item.targetId === root?.id);
  const registration = overview.data?.activeJobs.find((item) => item.kind === "asset_root_register" && item.targetId === overview.data?.configuredPath);
  const register = () => confirmation.ask({
    title: "登记媒体目录",
    message: `请确认 ${overview.data?.configuredPath} 是已挂载的 NAS 媒体目录。首次登记会写入标识文件，后续扫描只读。`,
    confirmLabel: "已确认挂载，登记目录",
    onConfirm: () => void action.run(async () => {
      const result = await post("/api/v1/assets/register", { configuredPath: overview.data?.configuredPath, mountConfirmed: true });
      await refresh(); return result;
    }, "登记作业已排队"),
  });

  return <>
    <PageHeader title="本地资产索引" actions={[{ key: "refresh", label: "刷新状态", onSelect: () => void refresh() }]} />
    {confirmation.element}
    <ActionNotice feedback={action.feedback} />
    <p className="muted">{overview.data?.inventorySource === "filesystem"
      ? "本地库存已接管；目录异常时暂停补集。"
      : "试运行：仅供核对，不参与自动补集或任务完成。"}</p>
    {overview.isLoading ? <Loading /> : overview.error ? <ErrorState error={overview.error} /> : <div className="panel-stack asset-report">
      {!roots.some((item) => item.path === overview.data?.configuredPath) && <section className="panel">
        <h2>登记媒体目录</h2>
        <p className="break-all">{overview.data?.configuredPath}</p>
        <p className="muted">确认挂载并登记后开始首次扫描；周期刷新默认关闭。</p>
        {registration ? <Link to={`/jobs/${registration.id}`}>查看登记作业 · {stateLabel(registration.state)}</Link>
          : <button className="primary" disabled={action.busy} onClick={register}>确认并登记</button>}
      </section>}
      {root && <>
        <section className="panel">
          <div className="panel-head"><h2>媒体目录</h2></div>
          {roots.length > 1 && <label>选择目录<select aria-label="选择媒体目录" value={root.id} onChange={(event) => setRootId(event.target.value)}>
            {roots.map((item) => <option value={item.id} key={item.id}>{item.path}</option>)}
          </select></label>}
          <p className="break-all">{root.path}</p>
          <div className="button-row">
            <Status value={root.health === "healthy" ? "succeeded" : "warning"} label={assetRootHealthLabels[root.health] || "待核对"} />
            <Status value={root.inventoryState === "current" ? "succeeded" : "warning"} label={assetInventoryLabels[root.inventoryState] || "待核对"} />
            {root.lastCompleteAt && !root.isFresh && <Status value="warning" label="索引已过期" />}
          </div>
          <p className="muted">上次完整扫描：{root.lastCompleteAt ? dateTimeLabel(root.lastCompleteAt) : "尚未完成"}</p>
          {root.reason && <p role="status">{assetIssueLabel(root.reason)}</p>}
          {!!root.localChanges?.pendingCount && <p role="status">本地修改待核对：{root.localChanges.pendingCount} 项；扫描目录会先核对修改结果。</p>}
          {!!root.localChanges?.recentConflicts.length && <div role="status">
            <p>最近的本地修改有冲突记录，核对文件后可重新扫描。</p>
            {root.localChanges.recentConflicts.map((conflict) => <p className="muted break-all" key={conflict.id}>
              {conflict.relativePath} · {conflict.operation === "delete" ? "删除" : "写入"} · {assetIssueLabel(conflict.errorCode || "local_mutation_conflict")} · {dateTimeLabel(conflict.updatedAt)}
            </p>)}
          </div>}
          <div className="asset-counts">
            <span>文件存在 <strong>{root.counts.present || 0}</strong></span>
            <span>待核对 <strong>{root.quarantinedCount}</strong></span>
            <span>疑似缺失 <strong>{root.counts.missingCandidate || 0}</strong></span>
            <span>已确认缺失 <strong>{root.counts.missingConfirmed || 0}</strong></span>
          </div>
          <div className="button-row">
            <button className="primary" disabled={action.busy || !!active} onClick={() => void action.run(async () => {
              const result = await post(`/api/v1/assets/roots/${root.id}/scan`); await refresh(); return result;
            }, "扫描作业已排队")}>扫描目录</button>
            <button disabled={action.busy} onClick={() => void action.run(async () => {
              const result = await api(`/api/v1/assets/roots/${root.id}/schedule`, { method: "PUT", body: JSON.stringify({ enabled: !root.schedule.enabled }) });
              await refresh(); return result;
            }, root.schedule.enabled ? "周期刷新已停用" : "周期刷新已启用")}>{root.schedule.enabled ? "停用周期刷新" : "启用每 15 分钟刷新"}</button>
            {lastJob && <Link to={`/jobs/${lastJob.id}`}>查看扫描作业 · {stateLabel(lastJob.state)}</Link>}
          </div>
          {!!root.schedule.enabled && <p className="muted">每 15 分钟扫描 · 下次 {dateTimeLabel(root.schedule.nextScanAt)}</p>}
        </section>
        {overview.data?.videoSizeMaintenanceAvailable && <VideoSizeMaintenance key={root.id} rootId={root.id} />}
        <section className="panel">
          <div className="panel-head"><h2>扫描问题</h2>{scans.data?.length ? <select aria-label="选择扫描记录" value={scanId} onChange={(event) => setScanChoice({ rootId: root.id, scanId: event.target.value })}>
            {scans.data.map((item) => <option key={item.id} value={item.id}>{dateTimeLabel(item.startedAt)} · {assetScanLabels[item.status] || "待核对"}</option>)}
          </select> : null}</div>
          {scans.error && <ErrorState error={scans.error} />}
          {chosenScan?.status === "delivery" && <p role="status">交付登记：只记录已交付资产，非完整目录扫描。</p>}
          {chosenScan?.reason && <p role="status">{assetIssueLabel(chosenScan.reason)}</p>}
          {issues.isLoading ? <Loading /> : issues.error ? <ErrorState error={issues.error} /> : issues.data?.items.length ? <>
            <div className="list">{issues.data.items.map((item, index) => <article className="list-row asset-row" key={`${item.path}:${item.reason}:${index}`}>
              <span className="break-all">{item.path}</span><span className="muted">{assetIssueLabel(item.reason)}</span>
            </article>)}</div>
            <Pager total={issues.data.total} offset={issueOffset} onChange={(offset) => setIssuePage({ scanId, offset })} />
          </> : <Empty>{!chosenScan ? "尚无扫描记录" : ["running", "staged"].includes(chosenScan.status) ? "扫描中，结束后显示问题" : "本轮没有文件问题记录"}</Empty>}
        </section>
        <section className="panel">
          <div className="panel-head"><h2>文件与版本</h2><select aria-label="筛选文件" value={filter} onChange={(event) => setFilter(event.target.value)}>
            <option value="all">全部文件</option><option value="quarantined">待核对</option>
            <option value="missing_candidate">疑似缺失</option><option value="missing_confirmed">已确认缺失</option>
          </select></div>
          {assets.isLoading ? <Loading /> : assets.error ? <ErrorState error={assets.error} /> : !assets.data?.items.length ? <Empty>没有符合条件的文件</Empty> : <>
            <div className="list">{assets.data.items.map((asset) => <article className="list-row asset-row" key={asset.id}>
              <div><strong className="break-all">{asset.observation.path}</strong><p className="muted">{identityLabel(asset.observation)} · {assetPresenceLabels[asset.state] || "待核对"}</p><Provenance items={asset.provenance} /></div>
              <button onClick={() => setVersionChoice({ rootId: root.id, assetId: asset.id })}>查看版本</button>
            </article>)}</div>
            <Pager total={assets.data.total} offset={assetOffset} onChange={(offset) => setAssetPage({ key: assetKey, offset })} />
          </>}
          {selectedAsset && <div className="asset-versions">
            <div className="panel-head"><h3>版本记录</h3><button onClick={() => setVersionChoice({ rootId: "", assetId: "" })}>收起版本</button></div>
            {versions.isLoading ? <Loading /> : versions.error ? <ErrorState error={versions.error} /> : versions.data?.map((version) => <div key={version.id} className="list-row asset-row">
              <div><p className="break-all">{version.observation.path}</p><p>{dateTimeLabel(version.createdAt)} · {assetObservationLabels[version.observation.status] || "待核对"}</p><p className="muted">{identityLabel(version.observation)}</p><Provenance items={version.provenance} /></div>
              <code title={version.observation.sha256}>{version.observation.sha256.slice(0, 12)}</code>
            </div>)}
          </div>}
        </section>
      </>}
    </div>}
  </>;
}
