import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Copy, ExternalLink, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { JobReceipt, useJobReceipt } from "../components/JobReceipt";
import { api, copyText, post, safeExternalUrl } from "../api";
import { ActionNotice, DetailBackLink, Empty, ErrorState, Loading, PageHeader, Status, Tabs, useConfirm, SegmentedFilter } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { EpisodeNumberingPanel } from "../components/EpisodeNumberingPanel";
import type { AsyncJobResponse, ResourceDetail, ResourceMediaOption, ResourceOrigin } from "../types";
import { dateTimeLabel, linkStateLabel, sourceLabel, validationResultLabels } from "../uiLabels";
import { listUrl } from "./detailNav";
import { resourceDate, resourceKind, transferLabel } from "./resourceParts";

type DetailTab = "info" | "sources" | "classification" | "history";

export function ResourceDetailPage() {
  const { resourceId = "" } = useParams();
  return <ResourceDetailPageContent key={resourceId} resourceId={resourceId} />;
}

function ResourceDetailPageContent({ resourceId }: { resourceId: string }) {
  const [params] = useSearchParams();
  const client = useQueryClient();
  const action = useActionFeedback();
  const receipt = useJobReceipt();
  const [activeTab, setActiveTab] = useState<DetailTab>("info");
  const [editingClassification, setEditingClassification] = useState(false);
  const [showAllEvents, setShowAllEvents] = useState(false);
  const [mediaId, setMediaId] = useState("");
  const [season, setSeason] = useState("");
  const [episodes, setEpisodes] = useState("");
  const [coverageKind, setCoverageKind] = useState("");
  const back = <DetailBackLink to={listUrl("/resources", params)}>返回资源检索</DetailBackLink>;
  const detail = useQuery({
    queryKey: ["resource", resourceId],
    queryFn: ({ signal }) => api<ResourceDetail>(`/api/v1/resources/${encodeURIComponent(resourceId)}`, { signal }),
    enabled: Boolean(resourceId),
  });
  const mediaOptions = useQuery({
    queryKey: ["resource-media-options"],
    queryFn: ({ signal }) => api<ResourceMediaOption[]>("/api/v1/resources/media-options", { signal }),
  });
  const refresh = () => {
    void client.invalidateQueries({ queryKey: ["resources"] });
    void client.invalidateQueries({ queryKey: ["resource-stats"] });
  };
  const run = (permanent = false) => void action.run(async () => {
    const result = await post<AsyncJobResponse>(
      permanent ? "/api/v1/resources/recheck-permanent" : "/api/v1/resources/check",
      { resourceIds: [resourceId], ...(permanent ? {} : { force: true }) },
    );
    receipt.record(result);
    refresh();
    await detail.refetch();
    return result;
  }, permanent ? "复核已开始" : "检测已提交");
  const copyCurrent = () => {
    if (!detail.data) return;
    void action.run(
      () => copyText(detail.data!.transferUrl || detail.data!.shareURLWithAccess || detail.data!.shareURL),
      "已复制",
    );
  };
  const bindMedia = () => {
    if (!mediaId || !detail.data) return;
    const media = (mediaOptions.data || []).find((item) => item.id === mediaId);
    if (!media) return;
    const resource = detail.data;
    void action.run(async () => {
      const result = await post(`/api/v1/resources/${encodeURIComponent(resourceId)}/bind-media`, {
        tmdbId: media.tmdbId,
        mediaKind: media.mediaKind,
        title: media.title,
        originalTitle: media.originalTitle,
        releaseDate: media.releaseDate,
        firstAirDate: media.firstAirDate,
        season: Number(season || resource.coverageGroups?.[0]?.season) || undefined,
        episodes: parseEpisodes(episodes),
        coverageKind: coverageKind || undefined,
      });
      setMediaId("");
      setSeason("");
      setEpisodes("");
      setCoverageKind("");
      setEditingClassification(false);
      await detail.refetch();
      refresh();
      return result;
    }, "媒体归类已更新");
  };

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>资源不存在或已被清理</Empty></>;

  const resource = detail.data;
  const transferType = resource.transferType || "share";
  const link = resource.transferUrl || resource.shareURLWithAccess || resource.shareURL;
  const external = transferType === "share" ? safeExternalUrl(link) : null;
  const addressLabel = transferType === "ed2k" ? "电驴地址" : transferType === "magnet" ? "磁力地址" : "转存地址";
  const events = showAllEvents ? resource.validationEvents : resource.validationEvents.slice(0, 10);
  return (
    <>
      {back}
      <PageHeader
        title={resource.displayName || "资源详情"}
        actions={[{
          key: "copy",
          label: "复制链接",
          icon: <Copy size={16} />,
          disabled: action.busy,
          onSelect: copyCurrent,
        }]}
      />
      <div className="resource-detail">
        <section className="resource-detail-summary">
          <div><Status value={resource.linkState} label={linkStateLabel(resource.linkState)} /><span>{resourceKind(resource.structuredKind)} · {resource.sourceCount} 个来源 · {resourceDate(resource.latestPublishedAt)}</span></div>
          {(resource.linkSummary || resource.permanentReason) && <p>{resource.linkSummary || resource.permanentReason}</p>}
        </section>
        <section className="share-panel">
          <div><span>{addressLabel}</span><strong>{link || "—"}</strong></div>
          {transferType === "share" && <div className="share-code"><span>访问码</span><strong>{resource.accessCode || "无"}</strong></div>}
          <div className="share-actions"><button disabled={action.busy} onClick={copyCurrent}><Copy size={16} />复制完整链接</button>{external && <a className="button-link" href={external} target="_blank" rel="noreferrer"><ExternalLink size={16} />打开链接</a>}</div>
        </section>
        <ActionNotice feedback={action.feedback} />
        <JobReceipt jobId={receipt.jobId} />
        <Tabs
          label="资源详情"
          className="tabs resource-detail-tabs"
          value={activeTab}
          onChange={setActiveTab}
          items={[
            { key: "info", label: "资源信息" },
            { key: "sources", label: `全部来源 ${resource.origins.length}` },
            { key: "classification", label: "媒体归类" },
            { key: "history", label: "验证记录" },
          ]}
        >
          {activeTab === "info" && <>
            <ResourceInfo resource={resource} busy={action.busy} onCheck={() => run(false)} onPermanentCheck={() => run(true)} />
            {(resource.structuredKind === "tv" || resource.mediaBindings?.some(binding => binding.media.mediaKind === "tv")) &&
              <EpisodeNumberingPanel resourceId={resourceId} origins={Object.fromEntries(resource.origins.map(origin => [origin.id, origin.sourceName || sourceLabel(origin.provider)]))} />}
          </>}
          {activeTab === "sources" && <ResourceSources origins={resource.origins} busy={action.busy} onCopy={url => void action.run(() => copyText(url), "已复制")} />}
          {activeTab === "classification" && (
            <ClassificationPanel
              resource={resource}
              busy={action.busy}
              editing={editingClassification}
              setEditing={setEditingClassification}
              mediaOptions={mediaOptions.data || []}
              mediaId={mediaId}
              setMediaId={setMediaId}
              season={season}
              setSeason={setSeason}
              episodes={episodes}
              setEpisodes={setEpisodes}
              coverageKind={coverageKind}
              setCoverageKind={setCoverageKind}
              onBind={bindMedia}
            />
          )}
          {activeTab === "history" && (
            <section className="resource-tab-panel">
              {!events.length ? (
                <Empty>暂无验证记录</Empty>
              ) : (
                <ol className="timeline">
                  {events.map((event) => (
                    <li key={String(event.id)}>
                      <strong>{validationResultLabels[String(event.resultCode)] || "状态更新"}</strong>
                      {event.detail && <p>{String(event.detail)}</p>}
                      {event.accessCode && <p>访问码 {String(event.accessCode)}</p>}
                      {safeExternalUrl(String(event.shareUrl || "")) && (
                        <p className="break-all">
                          <a href={safeExternalUrl(String(event.shareUrl))!} target="_blank" rel="noreferrer">{String(event.shareUrl)}</a>
                        </p>
                      )}
                      <time>{dateTimeLabel(String(event.createdAt))}</time>
                    </li>
                  ))}
                </ol>
              )}
              {!showAllEvents && resource.validationEvents.length > 10 && <button className="quiet" onClick={() => setShowAllEvents(true)}>查看全部</button>}
            </section>
          )}
        </Tabs>
      </div>
    </>
  );
}

function ResourceInfo({ resource, busy, onCheck, onPermanentCheck }: { resource: ResourceDetail; busy: boolean; onCheck: () => void; onPermanentCheck: () => void }) {
  const confirmation = useConfirm();
  return (
    <section className="resource-tab-panel">
      <dl className="detail-grid">
        <dt>资源名称</dt><dd>{resource.displayTitle || resource.title}</dd>
        <dt>媒体类型</dt><dd>{resourceKind(resource.structuredKind)}</dd>
        <dt>季集覆盖</dt><dd>{resource.coverageLabel || "待识别"}</dd>
      </dl>
      <div className="button-row resource-state-actions">
        {resource.linkCheckApplicable !== false && <button disabled={busy || !resource.canCheck} onClick={onCheck}><CheckCircle2 size={16} />{resource.linkState === "unchecked" ? "检测链接" : "重新检测"}</button>}
        {resource.canRecheckPermanent && <button className="danger" disabled={busy} onClick={() => confirmation.ask({ title: "复核永久失效", message: "将进行一次 115 只读验证，不会转存。", confirmLabel: "开始复核", danger: false, onConfirm: onPermanentCheck })}><ShieldCheck size={16} />复核永久失效</button>}
      </div>
      {confirmation.element}
      <details className="secondary-details resource-technical-details">
        <summary>技术信息</summary>
        <dl className="detail-grid">
          <dt>原始标题</dt><dd className="break-all">{resource.title}</dd>
          <dt>首次发现</dt><dd>{dateTimeLabel(resource.firstSeenAt)}</dd>
          <dt>最近发布</dt><dd>{dateTimeLabel(resource.latestPublishedAt)}</dd>
          <dt>最近收录</dt><dd>{dateTimeLabel(resource.lastSeenAt)}</dd>
          <dt>链接检测</dt><dd>{resource.linkCheckApplicable === false ? "无需检测" : dateTimeLabel(resource.linkCheckedAt)}</dd>
        </dl>
      </details>
    </section>
  );
}

function ResourceSources({ origins, busy, onCopy }: { origins: ResourceOrigin[]; busy: boolean; onCopy: (url: string) => void }) {
  return (
    <section className="resource-tab-panel resource-origin-list">
      {!origins.length ? <Empty>暂无来源</Empty> : origins.map((origin) => (
        <article className="origin-card" key={origin.id}>
          <div>
            <strong>{origin.sourceName || sourceLabel(origin.provider)}</strong>
            <span> · {origin.transferLabel || transferLabel(origin.transferType)}</span>
            <p className="origin-title">{origin.title}</p>
            <span>
              {origin.transferType === "share" && origin.accessCode ? `访问码 ${origin.accessCode} · ` : ""}
              {origin.transferType === "share" && (
                origin.accessCodeState === "needs_review" ? "访问码待确认 · "
                : origin.accessCodeState === "source_unavailable" ? "原消息待复核 · "
                : origin.accessCodeState === "configured" ? "访问码已确认 · "
                : ""
              )}
              {origin.coverageLabel || "覆盖范围待识别"} · {origin.publishedAt ? dateTimeLabel(origin.publishedAt) : "时间未知"}
              {origin.provider === "telegram" && (origin.messageCount || 0) > 1 ? ` · ${origin.messageCount} 条消息` : ""}
            </span>
          </div>
          <Status value={origin.linkState || "unchecked"} label={linkStateLabel(origin.linkState)} />
          {safeExternalUrl(origin.sourceURL) && <a href={safeExternalUrl(origin.sourceURL)!} target="_blank" rel="noreferrer">原消息</a>}
          <button disabled={busy} onClick={() => onCopy(origin.shareURL)}>复制链接</button>
        </article>
      ))}
    </section>
  );
}

function ClassificationPanel(props: {
  resource: ResourceDetail;
  busy: boolean;
  editing: boolean;
  setEditing: (value: boolean) => void;
  mediaOptions: ResourceMediaOption[];
  mediaId: string;
  setMediaId: (value: string) => void;
  season: string;
  setSeason: (value: string) => void;
  episodes: string;
  setEpisodes: (value: string) => void;
  coverageKind: string;
  setCoverageKind: (value: string) => void;
  onBind: () => void;
}) {
  const bindings = props.resource.mediaBindings || [];
  return (
    <section className="resource-tab-panel classification-panel">
      <header><h3>当前归类</h3>{!props.editing && <button onClick={() => props.setEditing(true)}>修改归类</button>}</header>
      {bindings.length ? <div className="list">{bindings.map((binding) => {
        const media = binding.media;
        return <article className="list-row" key={String(binding.id)}><div><strong>{String(media.title || "未命名媒体")}</strong><p>TMDB {String(media.tmdbId || "—")} · {media.mediaKind === "tv" ? "剧集" : "电影"} · {binding.matchState === "confirmed" ? "人工确认" : "自动匹配"}</p></div><span>{props.resource.coverageLabel || "覆盖范围待识别"}</span></article>;
      })}</div> : <p className="muted">未关联媒体</p>}
      {props.editing && (
        <div className="classification-form">
          <label>关联媒体<select value={props.mediaId} onChange={(event) => props.setMediaId(event.target.value)}><option value="">选择已有订阅媒体</option>{props.mediaOptions.map((media) => <option key={media.id} value={media.id}>{media.title} · {media.mediaKind === "tv" ? "剧集" : "电影"}</option>)}</select></label>
          <div className="form-grid">
            <label>季度
              <input
                type="number"
                min="1"
                value={props.season}
                onChange={(event) => props.setSeason(event.target.value)}
                placeholder={props.resource.coverageGroups?.[0] ? `S${String(props.resource.coverageGroups[0].season).padStart(2, "0")}` : "剧集请填季度"}
              />
            </label>
            <SegmentedFilter label="覆盖类型" showLabel value={props.coverageKind} onChange={props.setCoverageKind}
              options={[["", "按结构自动判断"], ["season_pack", "整季资源"], ["episode", "指定集数"]]} />
          </div>
          <label>覆盖集数<input value={props.episodes} onChange={(event) => props.setEpisodes(event.target.value)} placeholder="例如 1-12,15" /></label>
          <p className="form-hint">请核对季号与覆盖集数。</p>
          <div className="button-row"><button className="quiet" onClick={() => props.setEditing(false)}>取消</button><button disabled={props.busy || !props.mediaId} onClick={props.onBind}>确认归类</button></div>
        </div>
      )}
    </section>
  );
}

function parseEpisodes(value: string): number[] {
  const result = new Set<number>();
  for (const raw of value.split(/[，,]/).map((item) => item.trim()).filter(Boolean)) {
    const match = /^(\d+)(?:\s*-\s*(\d+))?$/.exec(raw);
    if (!match) throw new Error("覆盖集数仅支持 1-12,15 这样的格式");
    const start = Number(match[1]);
    const end = Number(match[2] || match[1]);
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1 || end < start || end - start > 299) throw new Error("覆盖集数范围无效");
    for (let episode = start; episode <= end; episode += 1) result.add(episode);
    if (result.size > 300) throw new Error("单个资源最多确认 300 集");
  }
  return [...result].sort((a, b) => a - b);
}
