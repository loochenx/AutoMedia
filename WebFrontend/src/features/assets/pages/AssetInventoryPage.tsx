import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, post } from "../../../api";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, OffsetPager, PageHeader, Status, useConfirm, SegmentedFilter } from "../../../shared/ui";
import { useActionFeedback, useVisiblePollInterval } from "../../../hooks";
import { InventoryScheduleSummary } from "../components/InventoryScheduleControl";
import {
  assetInventoryLabels, assetIssueLabel, assetObservationLabels, assetPresenceLabels,
  assetRootHealthLabels, assetScanLabels, dateTimeLabel, episodeCode, episodeOutputLabel, stateLabel,
} from "../../../uiLabels";

import type {
  AssetObservation as Observation, AssetProvenance, InventoryAssetPage,
  InventoryOverview as Overview, InventoryScan as Scan, InventoryVersion as Version,
} from "../../../types";

type Page<T> = { total: number; items: T[] };
const PAGE_SIZE = 50;

function Provenance({ items }: { items?: AssetProvenance[] }) {
  if (!items?.length) return null;
  return <div className="muted">{items.map((item) => <p key={`${item.kind}:${item.recordId}`}>
    {item.kind === "subscription_delivery" ? "订阅交付凭据" : item.kind === "manual_import" ? "人工导入记录" : "本地扫描证据"}
    {item.observedAt ? ` · ${dateTimeLabel(item.observedAt)}` : ""}
    {item.taskId ? <> · <Link to={`/jobs/media:${encodeURIComponent(item.taskId)}`}>查看交付任务</Link></>
      : item.jobId ? <> · <Link to={`/jobs/job:${encodeURIComponent(item.jobId)}`}>查看导入作业</Link></>
      : <> · <code title={item.recordId}>{item.recordId.slice(0, 12)}</code></>}
  </p>)}</div>;
}

function identityLabel(observation: Observation): string {
  const identity = observation.identity;
  if (!identity) return "身份待核对";
  return identity.kind === "tv"
    ? `文件编号 ${identity.season != null && identity.episode != null ? `${episodeCode(identity.season, identity.episode)} · ` : ""}TMDB ${identity.tmdbId}`
    : `电影 · TMDB ${identity.tmdbId}`;
}

export function AssetInventoryPage() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const [refreshing, setRefreshing] = useState(false);
  const confirmation = useConfirm();
  const [params, setParams] = useSearchParams();
  const rootId = params.get("root");
  const [scanChoice, setScanChoice] = useState({ rootId: "", scanId: "" });
  const [historyRoot, setHistoryRoot] = useState("");
  const [issuePage, setIssuePage] = useState({ scanId: "", offset: 0 });
  const [assetPage, setAssetPage] = useState({ key: "", offset: 0 });
  const [filter, setFilter] = useState("all");
  const [versionChoice, setVersionChoice] = useState({ rootId: "", assetId: "", opening: 0 });
  const visiblePoll = useVisiblePollInterval(3000);
  const overview = useQuery({
    queryKey: ["asset-inventory", "overview"],
    queryFn: ({ signal }) => api<Overview>("/api/v1/assets/overview", { signal }),
    refetchInterval: query => (query.state.data?.activeJobs.length ? visiblePoll : false),
    refetchOnWindowFocus: true,
  });
  const roots = overview.data?.roots || [];
  const root = roots.find((item) => item.id === rootId)
    || roots.find((item) => item.path === overview.data?.configuredPath) || roots[0];
  const scanning = !!overview.data?.activeJobs.some(job => job.targetId === root?.id);
  const scans = useQuery({
    queryKey: ["asset-inventory", "scans", root?.id, scanning], enabled: !!root,
    queryFn: ({ signal }) => api<Scan[]>(`/api/v1/assets/roots/${encodeURIComponent(root!.id)}/scans?limit=20`, { signal }),
    staleTime: 0,
    refetchInterval: scanning ? visiblePoll : false,
  });
  const scanId = scanChoice.rootId === root?.id && scans.data?.some((item) => item.id === scanChoice.scanId)
    ? scanChoice.scanId : root?.latestScan?.id || "";
  const chosenScan = scans.data?.find((item) => item.id === scanId) || root?.latestScan;
  const issueOffset = issuePage.scanId === scanId ? issuePage.offset : 0;
  const issues = useQuery({
    queryKey: ["asset-inventory", "issues", scanId, issueOffset], enabled: !!scanId,
    queryFn: ({ signal }) => api<Page<{ path: string; reason: string }>>(`/api/v1/assets/scans/${encodeURIComponent(scanId ?? "")}/issues?limit=${PAGE_SIZE}&offset=${issueOffset}`, { signal }),
    refetchInterval: chosenScan?.status === "running" || chosenScan?.status === "staged" ? visiblePoll : false,
  });
  const historyOpen = !!root && historyRoot === root.id;
  const showScanIssues = !!issues.data?.total || !!issues.error || issues.isLoading || !!scans.error ||
    !!chosenScan?.reason || ["delivery", "running", "staged"].includes(chosenScan?.status ?? "");
  const assetKey = `${root?.id}:${filter}`;
  const assetOffset = assetPage.key === assetKey ? assetPage.offset : 0;
  const assets = useQuery({
    queryKey: ["asset-inventory", "assets", root?.id, filter, assetOffset, root?.publishedScanId], enabled: !!root,
    queryFn: ({ signal }) => api<InventoryAssetPage>(`/api/v1/assets/roots/${encodeURIComponent(root!.id)}/assets?limit=${PAGE_SIZE}&offset=${assetOffset}${filter === "quarantined" ? "&quarantined=true" : filter !== "all" ? `&state=${filter}` : ""}`, { signal }),
  });
  const selectedAsset = versionChoice.rootId === root?.id ? versionChoice.assetId : "";
  const versions = useQuery({
    queryKey: ["asset-inventory", "versions", selectedAsset, root?.publishedScanId], enabled: !!selectedAsset,
    queryFn: ({ signal }) => api<Version[]>(`/api/v1/assets/${encodeURIComponent(selectedAsset)}/versions`, { signal }),
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["asset-inventory"] });
  const refreshStatus = () => void action.run(async () => {
    setRefreshing(true);
    const before = overview.data;
    try {
      await client.invalidateQueries({ queryKey: ["asset-inventory"] }, { throwOnError: true });
      return client.getQueryData<Overview>(["asset-inventory", "overview"]) !== before;
    } finally {
      setRefreshing(false);
    }
  }, changed => changed ? "状态已更新" : "已核对，目录状态无变化");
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
    <PageHeader title="媒体目录" actions={[{
      key: "refresh", label: refreshing ? "刷新中…" : "刷新状态", disabled: action.busy,
      busy: refreshing, onSelect: refreshStatus,
    }]} />
    {confirmation.element}
    <ActionNotice feedback={action.feedback} />
    {overview.data && overview.data.inventorySource !== "filesystem" &&
      <p className="muted">当前库存仅供核对，不参与补集。</p>}
    {overview.isLoading ? <Loading /> : overview.error && !overview.data ? <ErrorState error={overview.error} /> : <div className="panel-stack asset-report">
      {!roots.some((item) => item.path === overview.data?.configuredPath) && <CardSection>
        <h2>登记媒体目录</h2>
        <p className="break-all">{overview.data?.configuredPath}</p>
        <p className="muted">确认挂载并登记后开始首次扫描；周期刷新默认关闭。</p>
        {registration ? <Button asChild variant="ghost"><Link to={`/jobs/${encodeURIComponent(registration.id)}`}>查看登记作业 · {stateLabel(registration.state)}</Link></Button>
          : <Button disabled={action.busy} onClick={register}>确认并登记</Button>}
      </CardSection>}
      {root && <>
        <CardSection>
          <div className="panel-head"><h2>目录</h2></div>
          {roots.length > 1 && <Label>选择目录<NativeSelect aria-label="选择媒体目录" value={root.id} onChange={(event) => {
            const next = new URLSearchParams(params);
            next.set("root", event.target.value);
            setParams(next, { replace: true });
          }}>
            {roots.map((item) => <option value={item.id} key={item.id}>{item.path}</option>)}
          </NativeSelect></Label>}
          {roots.length===1 && <p className="break-all">{root.path}</p>}
          <div className="row-actions">
            {root.health !== "healthy" && <Status value="warning" label={assetRootHealthLabels[root.health] || "待核对"} />}
            <Status value={root.inventoryState === "current" ? "succeeded" : "warning"} label={assetInventoryLabels[root.inventoryState] || "待核对"} />
            {root.lastCompleteAt && !root.isFresh && <Status value="warning" label="索引已过期" />}
          </div>
          <p className="muted">上次完整扫描：{root.lastCompleteAt ? dateTimeLabel(root.lastCompleteAt) : "尚未完成"}</p>
          {root.reason && <p role="status">{assetIssueLabel(root.reason)}</p>}
          {root.publishedScanId && (scanning || root.health === "incomplete") &&
            <p role="status">本次扫描尚未形成完整库存，仍显示上次完整结果。</p>}
          {!!root.issueCount && <p><a href="#inventory-scan-issues" onClick={()=>{
            setScanChoice({rootId:"",scanId:""}); setHistoryRoot(root.id);
          }}>查看扫描异常 · {root.issueCount} 项</a></p>}
          {!!root.localChanges?.pendingCount && <p role="status">本地修改待核对：{root.localChanges.pendingCount} 项；扫描目录会先核对修改结果。</p>}
          {!!root.localChanges?.recentConflicts.length && <div role="status">
            <p>最近的本地修改有冲突记录，核对文件后可重新扫描。</p>
            {root.localChanges.recentConflicts.map((conflict) => <p className="muted break-all" key={conflict.id}>
              {conflict.relativePath} · {conflict.operation === "delete" ? "删除" : "写入"} · {assetIssueLabel(conflict.errorCode || "local_mutation_conflict")} · {dateTimeLabel(conflict.updatedAt)}
            </p>)}
          </div>}
          <div className="asset-counts">
            {root.isFresh ? <span>文件存在 <strong>{root.counts.present || 0}</strong></span>
              : root.lastCompleteAt && root.counts.previousPresent != null ? <span>上次盘点存在 <strong>{root.counts.previousPresent}</strong></span>
              : <span>文件存在 <strong>未核实</strong></span>}
            {root.quarantinedCount > 0 && <span>待核对 <strong>{root.quarantinedCount}</strong></span>}
            {(root.counts.missingCandidate ?? 0) > 0 && <span>疑似缺失 <strong>{root.counts.missingCandidate}</strong></span>}
            {(root.counts.missingConfirmed ?? 0) > 0 && <span>累计已确认缺失 <strong>{root.counts.missingConfirmed}</strong></span>}
          </div>
          <div className="button-row">
            <Button disabled={action.busy || !!active} onClick={() => void action.run(async () => {
              const result = await post(`/api/v1/assets/roots/${encodeURIComponent(root.id)}/scan`); await refresh(); return result;
            }, "目录扫描已完成")}>扫描目录</Button>
            {lastJob && <Button asChild variant="ghost"><Link to={`/jobs/${encodeURIComponent(lastJob.id)}`}>查看扫描作业 · {stateLabel(lastJob.state)}</Link></Button>}
            <Button variant="ghost" type="button" aria-expanded={historyOpen} aria-controls={historyOpen || showScanIssues ? "inventory-scan-issues" : undefined}
              onClick={()=>setHistoryRoot(historyOpen ? "" : root.id)}>扫描历史</Button>
          </div>
          <InventoryScheduleSummary root={root} />
        </CardSection>
        {(showScanIssues || historyOpen) && <section id="inventory-scan-issues">
          {showScanIssues && <h2>扫描问题</h2>}
          {historyOpen && (scans.isLoading ? <Loading /> : scans.data?.length
            ? <NativeSelect aria-label="选择扫描记录" value={scanId} onChange={(event) => setScanChoice({ rootId: root.id, scanId: event.target.value })}>
              {scans.data.map((item) => <option key={item.id} value={item.id}>{dateTimeLabel(item.startedAt)} · {assetScanLabels[item.status] || "待核对"}</option>)}
            </NativeSelect>
            : !scans.error && <p role="status">尚无扫描记录</p>) }
          {scans.error && <ErrorState error={scans.error} />}
          {chosenScan?.status === "delivery" && <p role="status">交付登记：只记录已交付资产，非完整目录扫描。</p>}
          {chosenScan?.reason && <p role="status">{assetIssueLabel(chosenScan.reason)}</p>}
          {issues.isLoading ? <Loading /> : issues.error ? <ErrorState error={issues.error} /> : issues.data?.items.length ? <>
            <div className="list">{issues.data.items.map((item, index) => <article className="list-row asset-row" key={`${item.path}:${item.reason}:${index}`}>
              <span className="break-all">{item.path}</span><span className="muted">{assetIssueLabel(item.reason)}</span>
            </article>)}</div>
            <OffsetPager label="扫描问题分页" limit={PAGE_SIZE} total={issues.data.total} offset={issueOffset} onChange={(offset) => setIssuePage({ scanId, offset })} />
          </> : chosenScan && (historyOpen || showScanIssues) && <p className="muted" role="status">{
            ["running", "staged"].includes(chosenScan.status) ? "扫描中，结束后显示问题" : "本轮未发现文件问题"
          }</p>}
        </section>}
        <section>
          <div className="panel-head"><h2>文件与版本</h2><SegmentedFilter label="筛选文件" value={filter} onChange={setFilter}
            options={[["all", "全部文件"], ["quarantined", "待核对"], ["missing_candidate", "疑似缺失"], ["missing_confirmed", "已确认缺失"]]} /></div>
          {assets.isLoading ? <Loading /> : assets.error ? <ErrorState error={assets.error} /> : !assets.data?.items.length ? <Empty action={filter !== "all" && <Button variant="outline" type="button" onClick={() => setFilter("all")}>清除筛选</Button>}>
            {filter === "all" ? "暂无文件记录" : "没有匹配的文件"}
          </Empty> : <>
            <div className="list">{assets.data.items.map((asset) => {
              const identity = asset.observation.identity;
              const tmdbId = asset.episodeOutput?.tmdbId ?? identity?.tmdbId;
              const mediaUrl = asset.state === "present" && ["verified", "signature_unchecked"].includes(asset.observation.status) &&
                identity && tmdbId && root.id
                ? `/library/${encodeURIComponent(`asset:${root.id}:${identity.kind}:${tmdbId}`)}` : null;
              return <article className="list-row asset-row asset-file-row" key={asset.id}>
                <div>
                  <strong className="break-all">{asset.observation.path.split("/").filter(Boolean).at(-1)}</strong>
                  <p><Badge variant="secondary">{assetPresenceLabels[asset.state] || "待核对"}</Badge></p>
                </div>
                <div className="button-row">
                  {mediaUrl && <Button asChild variant="ghost"><Link to={mediaUrl}>查看媒体</Link></Button>}
                  <Button type="button" variant="ghost" onClick={() => setVersionChoice(previous => ({ rootId: root.id, assetId: asset.id, opening: previous.opening + 1 }))}>查看版本</Button>
                </div>
                <details>
                  <summary>文件信息</summary>
                  <p className="break-all">{asset.observation.path}</p>
                  <p>{identityLabel(asset.observation)}</p>
                  {asset.episodeOutput && <p className="muted">当前整理编号 {episodeOutputLabel(asset.episodeOutput)}</p>}
                  <Provenance items={asset.provenance} />
                </details>
              </article>;
            })}</div>
            <OffsetPager label="资产文件分页" limit={PAGE_SIZE} total={assets.data.total} offset={assetOffset} onChange={(offset) => setAssetPage({ key: assetKey, offset })} />
          </>}
          {selectedAsset && <Dialog key={versionChoice.opening} title="版本记录" onClose={() => {
            // Native close is queued. A late event from the previous opening
            // must not dismiss the same asset when it has already been reopened.
            setVersionChoice(current => current.opening === versionChoice.opening
              ? { ...current, assetId: "" } : current);
          }}>
            {versions.isLoading ? <Loading /> : versions.error ? <ErrorState error={versions.error} /> : !versions.data?.length ? <Empty>暂无版本记录</Empty> : <div className="list asset-versions">{versions.data.map((version) => <div key={version.id} className="list-row asset-row">
              <div><p className="break-all"><strong>{version.observation.path}</strong></p><p>{dateTimeLabel(version.createdAt)} · {assetObservationLabels[version.observation.status] || "待核对"}</p><p className="muted">{identityLabel(version.observation)}</p><Provenance items={version.provenance} /></div>
              <code title={version.observation.sha256}>{version.observation.sha256.slice(0, 12)}</code>
            </div>)}</div>}
          </Dialog>}
        </section>
      </>}
    </div>}
  </>;
}
