import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, Copy, ExternalLink, Search, ShieldCheck } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api, copyText, post, safeExternalUrl } from "../api";
import { Drawer } from "../components/Drawer";
import { ActionNotice, Empty, ErrorState, ImeInput, Loading, PageHeader, Stat, Status } from "../components/UI";
import { useActionFeedback, useFilters } from "../hooks";
import type { CursorPage, ResourceDetail, ResourceListItem, ResourceOrigin } from "../types";
import { dateTimeLabel, linkStateLabel, sourceLabel, validationResultLabels } from "../uiLabels";

type ResourceStats = {
  resourceCount: number;
  availableCount: number;
  uncheckedCount: number;
  suspectedCount: number;
  permanentInvalidCount: number;
  latestResourceAt?: string | null;
  latestResourceProvider?: string | null;
  latestTelegramSyncAt?: string | null;
  transferTypeCounts?: Record<string, number>;
  notCheckableCount?: number;
};

type TelegramStats = {
  channelCount?: number;
  channelHealth?: "ok" | "retrying" | "error";
  lastSyncedAt?: string | null;
};

type MediaOption = {
  id: string;
  tmdbId: number;
  mediaKind: "movie" | "tv";
  title: string;
  originalTitle?: string | null;
  releaseDate?: string | null;
  firstAirDate?: string | null;
};

type DetailTab = "info" | "sources" | "classification" | "history";

export function ResourcesPage() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const [filters, update] = useFilters({ query: "", cloudType: "", transferType: "", provider: "", linkState: "" });
  const selected = params.get("id");
  const cursor = params.get("cursor") || "";
  const qs = new URLSearchParams({ ...filters, sort: "latest_published", limit: "50" });
  if (cursor) qs.set("cursor", cursor);
  const client = useQueryClient();
  const action = useActionFeedback();
  const stats = useQuery({
    queryKey: ["resource-stats"],
    queryFn: () => api<ResourceStats>("/api/v1/resources/stats"),
    refetchInterval: () => document.hidden ? false : 30_000,
  });
  const telegram = useQuery({
    queryKey: ["telegram-resource-freshness"],
    queryFn: () => api<TelegramStats>("/api/v1/telegram/stats"),
    refetchInterval: () => document.hidden ? false : 30_000,
  });
  const list = useQuery({
    queryKey: ["resources", qs.toString()],
    queryFn: () => api<CursorPage<ResourceListItem>>(`/api/v1/resources?${qs}`),
    refetchInterval: () => document.hidden || Boolean(cursor) ? false : 30_000,
  });
  const detail = useQuery({
    queryKey: ["resource", selected],
    queryFn: () => api<ResourceDetail>(`/api/v1/resources/${selected}`),
    enabled: Boolean(selected),
  });
  const mediaOptions = useQuery({
    queryKey: ["resource-media-options"],
    queryFn: () => api<MediaOption[]>("/api/v1/resources/media-options"),
  });
  const [detailTab, setDetailTab] = useState<DetailTab>("info");
  const [editingClassification, setEditingClassification] = useState(false);
  const [showAllEvents, setShowAllEvents] = useState(false);
  const [mediaId, setMediaId] = useState("");
  const [season, setSeason] = useState("");
  const [episodes, setEpisodes] = useState("");
  const [coverageKind, setCoverageKind] = useState("");

  useEffect(() => {
    setParams((current) => {
      if (!["accessCode", "sourceState", "sort"].some((key) => current.has(key))) return current;
      const next = new URLSearchParams(current);
      next.delete("accessCode");
      next.delete("sourceState");
      next.delete("sort");
      next.delete("cursor");
      return next;
    }, { replace: true });
  }, [setParams]);

  useEffect(() => {
    setDetailTab("info");
    setEditingClassification(false);
    setShowAllEvents(false);
  }, [selected]);

  const telegramLastSync = telegram.data?.lastSyncedAt || stats.data?.latestTelegramSyncAt;
  const telegramStale = Boolean(
    telegram.data?.channelCount
    && telegramLastSync
    && Date.now() - Date.parse(telegramLastSync) > 30 * 60 * 1000,
  );
  const telegramUnhealthy = telegram.data?.channelHealth === "error"
    || telegram.data?.channelHealth === "retrying"
    || telegramStale;
  const refresh = () => {
    void client.invalidateQueries({ queryKey: ["resources"] });
    void client.invalidateQueries({ queryKey: ["resource-stats"] });
  };
  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };
  const openResource = (resourceId: string) => {
    updateParams((next) => next.set("id", resourceId));
  };
  const run = (permanent = false) => {
    if (!selected) return;
    void action.run(async () => {
      const result = await post(
        permanent ? "/api/v1/resources/recheck-permanent" : "/api/v1/resources/check",
        { resourceIds: [selected], ...(permanent ? {} : { force: true }) },
      );
      refresh();
      await detail.refetch();
      return result;
    }, permanent ? "复核已开始" : "检测已提交");
  };
  const bindMedia = () => {
    if (!selected || !mediaId || !detail.data) return;
    const media = (mediaOptions.data || []).find((item) => item.id === mediaId);
    if (!media) return;
    const resource = detail.data;
    void action.run(async () => {
      const result = await post(`/api/v1/resources/${selected}/bind-media`, {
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
  const copyCurrent = () => {
    if (!detail.data) return;
    void action.run(
      () => copyText(detail.data!.transferUrl || detail.data!.shareURLWithAccess || detail.data!.shareURL),
      "已复制",
    );
  };

  return (
    <>
      <PageHeader title="网络资源库" />
      {telegramUnhealthy && (
        <aside className="global-alert warning" role="alert">
          <AlertTriangle size={18} aria-hidden="true" />
          <div>
            Telegram 同步异常
            {stats.data?.latestResourceAt ? `，资源更新停留在 ${shortDateTime(stats.data.latestResourceAt)}` : ""}
          </div>
          <button type="button" onClick={() => navigate("/config?section=services&tab=telegram")}>检查 Telegram</button>
        </aside>
      )}
      {stats.error && <ErrorState error={stats.error} />}
      <section className="stat-grid compact">
        <Stat label="资源总数" value={stats.error ? "—" : stats.data?.resourceCount ?? 0} />
        <Stat label="当前可用" value={stats.error ? "—" : stats.data?.availableCount ?? 0} tone="success" />
        <Stat label="待检测 / 复核" value={stats.error ? "—" : (stats.data?.uncheckedCount || 0) + (stats.data?.suspectedCount || 0)} tone="warning" />
        <Stat label="永久失效" value={stats.error ? "—" : stats.data?.permanentInvalidCount ?? 0} tone="danger" />
      </section>
      <div className="filter-bar resource-filters">
        <label className="filter-search"><Search size={16} /><ImeInput value={filters.query} onChange={(event) => update("query", event.target.value)} placeholder="标题或分享链接" /></label>
        <select aria-label="网盘类型" value={filters.cloudType} onChange={(event) => update("cloudType", event.target.value)}><option value="">全部网盘</option><option value="115">115 网盘</option></select>
        <select aria-label="传输类型" value={filters.transferType} onChange={(event) => update("transferType", event.target.value)}><option value="">全部类型</option><option value="share">115 分享</option><option value="ed2k">电驴</option><option value="magnet">磁力</option></select>
        <select aria-label="资源来源" value={filters.provider} onChange={(event) => update("provider", event.target.value)}><option value="">全部来源</option><option value="pansou">PanSou</option><option value="telegram">Telegram</option></select>
        <select aria-label="链接状态" value={filters.linkState} onChange={(event) => update("linkState", event.target.value)}><option value="">全部状态</option><option value="ok">可用</option><option value="unchecked">待检测</option><option value="suspected_invalid">疑似失效</option><option value="permanent_invalid">永久失效</option></select>
      </div>
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty>没有符合条件的资源</Empty> : (
        <ResourceResults items={list.data.items} onOpen={openResource} />
      )}
      {list.data?.nextCursor && <div className="pagination"><button onClick={() => updateParams((next) => next.set("cursor", list.data!.nextCursor!))}>下一页</button></div>}
      {selected && (
        <Drawer
          title={detail.data?.displayName || "资源详情"}
          actions={detail.data && <button className="quiet" disabled={action.busy} onClick={copyCurrent}><Copy size={16} />复制链接</button>}
          onClose={() => updateParams((next) => next.delete("id"))}
        >
          {detail.isLoading ? <Loading /> : detail.error ? <ErrorState error={detail.error} /> : detail.data && (
            <ResourceDetailPanel
              resource={detail.data}
              activeTab={detailTab}
              setActiveTab={setDetailTab}
              actionBusy={action.busy}
              actionFeedback={action.feedback}
              onCopy={copyCurrent}
              onCheck={() => run(false)}
              onPermanentCheck={() => run(true)}
              editingClassification={editingClassification}
              setEditingClassification={setEditingClassification}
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
              showAllEvents={showAllEvents}
              setShowAllEvents={setShowAllEvents}
            />
          )}
        </Drawer>
      )}
    </>
  );
}

function ResourceResults({ items, onOpen }: { items: ResourceListItem[]; onOpen: (id: string) => void }) {
  return (
    <>
      <div className="resource-table-wrap">
        <table className="resource-data-table">
          <thead><tr><th>资源</th><th>传输方式</th><th>媒体类型</th><th>来源</th><th>状态</th><th>发布时间</th></tr></thead>
          <tbody>{items.map((item) => (
            <tr key={item.id}>
              <td><button className="resource-name-button" onClick={() => onOpen(item.id)} title={item.displayName || item.title}>{resourceName(item)}</button></td>
              <td>{item.transferLabel || transferLabel(item.transferType)}</td>
              <td>{resourceKind(item.structuredKind)}</td>
              <td>{sourceSummary(item)}</td>
              <td><Status value={item.linkState} label={linkStateLabel(item.linkState)} /></td>
              <td><time>{resourceDate(item.latestPublishedAt)}</time></td>
            </tr>
          ))}</tbody>
        </table>
      </div>
      <section className="resource-mobile-list">{items.map((item) => (
        <button className="resource-mobile-card" key={item.id} onClick={() => onOpen(item.id)}>
          <strong>{resourceName(item)}</strong>
          <span>{item.transferLabel || transferLabel(item.transferType)} · {resourceKind(item.structuredKind)} · {sourceSummary(item)}</span>
          <div><Status value={item.linkState} label={linkStateLabel(item.linkState)} /><time>{resourceDate(item.latestPublishedAt)}</time></div>
        </button>
      ))}</section>
    </>
  );
}

function ResourceDetailPanel(props: {
  resource: ResourceDetail;
  activeTab: DetailTab;
  setActiveTab: (tab: DetailTab) => void;
  actionBusy: boolean;
  actionFeedback: { tone: "success" | "error"; message: string } | null;
  onCopy: () => void;
  onCheck: () => void;
  onPermanentCheck: () => void;
  editingClassification: boolean;
  setEditingClassification: (value: boolean) => void;
  mediaOptions: MediaOption[];
  mediaId: string;
  setMediaId: (value: string) => void;
  season: string;
  setSeason: (value: string) => void;
  episodes: string;
  setEpisodes: (value: string) => void;
  coverageKind: string;
  setCoverageKind: (value: string) => void;
  onBind: () => void;
  showAllEvents: boolean;
  setShowAllEvents: (value: boolean) => void;
}) {
  const { resource } = props;
  const transferType = resource.transferType || "share";
  const link = resource.transferUrl || resource.shareURLWithAccess || resource.shareURL;
  const external = transferType === "share" ? safeExternalUrl(link) : null;
  const addressLabel = transferType === "ed2k" ? "电驴地址" : transferType === "magnet" ? "磁力地址" : "转存地址";
  const events = props.showAllEvents ? resource.validationEvents : resource.validationEvents.slice(0, 10);
  return (
    <div className="resource-detail">
      <section className="resource-detail-summary">
        <div><Status value={resource.linkState} label={linkStateLabel(resource.linkState)} /><span>{resourceKind(resource.structuredKind)} · {resource.sourceCount} 个来源 · {resourceDate(resource.latestPublishedAt)}</span></div>
        {(resource.linkSummary || resource.permanentReason) && <p>{resource.linkSummary || resource.permanentReason}</p>}
      </section>
      <section className="share-panel">
        <div><span>{addressLabel}</span><strong>{link || "—"}</strong></div>
        {transferType === "share" && <div className="share-code"><span>访问码</span><strong>{resource.accessCode || "无"}</strong></div>}
        <div className="share-actions"><button disabled={props.actionBusy} onClick={props.onCopy}><Copy size={16} />复制完整链接</button>{external && <a className="button-link" href={external} target="_blank" rel="noreferrer"><ExternalLink size={16} />打开链接</a>}</div>
      </section>
      <nav className="tabs resource-detail-tabs" aria-label="资源详情">
        {([
          ["info", "资源信息"], ["sources", `全部来源 ${resource.origins.length}`],
          ["classification", "媒体归类"], ["history", "验证记录"],
        ] as Array<[DetailTab, string]>).map(([value, label]) => (
          <button key={value} className={props.activeTab === value ? "active" : ""} onClick={() => props.setActiveTab(value)}>{label}</button>
        ))}
      </nav>
      <ActionNotice feedback={props.actionFeedback} />
      {props.activeTab === "info" && <ResourceInfo resource={resource} busy={props.actionBusy} onCheck={props.onCheck} onPermanentCheck={props.onPermanentCheck} />}
      {props.activeTab === "sources" && <ResourceSources origins={resource.origins} busy={props.actionBusy} />}
      {props.activeTab === "classification" && <ClassificationPanel {...props} />}
      {props.activeTab === "history" && (
        <section className="resource-tab-panel">
          {!events.length ? <Empty>暂无验证记录</Empty> : <ol className="timeline">{events.map((event) => <li key={String(event.id)}><strong>{validationResultLabels[String(event.resultCode)] || "状态更新"}</strong>{event.detail && <p>{String(event.detail)}</p>}{event.accessCode && <p>访问码 {String(event.accessCode)}</p>}{safeExternalUrl(String(event.shareUrl || "")) && <p className="break-all"><a href={safeExternalUrl(String(event.shareUrl))!} target="_blank" rel="noreferrer">{String(event.shareUrl)}</a></p>}<time>{dateTimeLabel(String(event.createdAt))}</time></li>)}</ol>}
          {!props.showAllEvents && resource.validationEvents.length > 10 && <button className="quiet" onClick={() => props.setShowAllEvents(true)}>查看全部</button>}
        </section>
      )}
    </div>
  );
}

function ResourceInfo({ resource, busy, onCheck, onPermanentCheck }: { resource: ResourceDetail; busy: boolean; onCheck: () => void; onPermanentCheck: () => void }) {
  return (
    <section className="resource-tab-panel">
      <dl className="detail-grid">
        <dt>资源名称</dt><dd>{resource.displayTitle || resource.title}</dd>
        <dt>媒体类型</dt><dd>{resourceKind(resource.structuredKind)}</dd>
        <dt>季集覆盖</dt><dd>{resource.coverageLabel || "待识别"}</dd>
        <dt>原始标题</dt><dd><details className="resource-original-title"><summary>查看原始标题</summary><p>{resource.title}</p></details></dd>
        <dt>首次发现</dt><dd>{dateTimeLabel(resource.firstSeenAt)}</dd>
        <dt>最近发布</dt><dd>{dateTimeLabel(resource.latestPublishedAt)}</dd>
        <dt>最近收录</dt><dd>{dateTimeLabel(resource.lastSeenAt)}</dd>
        <dt>链接检测</dt><dd>{resource.linkCheckApplicable === false ? "无需检测" : dateTimeLabel(resource.linkCheckedAt)}</dd>
      </dl>
      <div className="button-row resource-state-actions">
        {resource.linkCheckApplicable !== false && <button disabled={busy || !resource.canCheck} onClick={onCheck}><CheckCircle2 size={16} />{resource.linkState === "unchecked" ? "检测链接" : "重新检测"}</button>}
        {resource.canRecheckPermanent && <button className="danger" disabled={busy} onClick={() => { if (confirm("将进行一次 115 只读验证，不会转存。继续？")) onPermanentCheck(); }}><ShieldCheck size={16} />复核永久失效</button>}
      </div>
    </section>
  );
}

function ResourceSources({ origins, busy }: { origins: ResourceOrigin[]; busy: boolean }) {
  return (
    <section className="resource-tab-panel resource-origin-list">
      {!origins.length ? <Empty>暂无来源</Empty> : origins.map((origin) => (
        <article className="origin-card" key={origin.id}>
          <div><strong>{origin.sourceName || sourceLabel(origin.provider)}</strong><span> · {origin.transferLabel || transferLabel(origin.transferType)}</span><p className="origin-title">{origin.title}</p><span>{origin.transferType === "share" && origin.accessCode ? `访问码 ${origin.accessCode} · ` : ""}{origin.transferType === "share" && (origin.accessCodeState === "needs_review" ? "访问码待确认 · " : origin.accessCodeState === "source_unavailable" ? "原消息待复核 · " : origin.accessCodeState === "configured" ? "访问码已确认 · " : "")}{origin.coverageLabel || "覆盖范围待识别"} · {origin.publishedAt ? dateTimeLabel(origin.publishedAt) : "时间未知"}{origin.provider === "telegram" && (origin.messageCount || 0) > 1 ? ` · ${origin.messageCount} 条消息` : ""}</span></div>
          <Status value={origin.linkState || "unchecked"} label={linkStateLabel(origin.linkState)} />
          {safeExternalUrl(origin.sourceURL) && <a href={safeExternalUrl(origin.sourceURL)!} target="_blank" rel="noreferrer">原消息</a>}
          <button disabled={busy} onClick={() => void copyText(origin.shareURL)}>复制链接</button>
        </article>
      ))}
    </section>
  );
}

function ClassificationPanel(props: Parameters<typeof ResourceDetailPanel>[0]) {
  const bindings = props.resource.mediaBindings || [];
  return (
    <section className="resource-tab-panel classification-panel">
      <header><h3>当前归类</h3>{!props.editingClassification && <button onClick={() => props.setEditingClassification(true)}>修改归类</button>}</header>
      {bindings.length ? <div className="list">{bindings.map((binding) => {
        const media = binding.media as Record<string, unknown>;
        return <article className="list-row" key={String(binding.id)}><div><strong>{String(media.title || "未命名媒体")}</strong><p>TMDB {String(media.tmdbId || "—")} · {media.mediaKind === "tv" ? "剧集" : "电影"} · {binding.matchState === "confirmed" ? "人工确认" : "自动匹配"}</p></div><span>{props.resource.coverageLabel || "覆盖范围待识别"}</span></article>;
      })}</div> : <p className="muted">未关联媒体</p>}
      {props.editingClassification && (
        <div className="classification-form">
          <label>关联媒体<select value={props.mediaId} onChange={(event) => props.setMediaId(event.target.value)}><option value="">选择已有订阅媒体</option>{props.mediaOptions.map((media) => <option key={media.id} value={media.id}>{media.title} · {media.mediaKind === "tv" ? "剧集" : "电影"}</option>)}</select></label>
          <div className="form-grid"><label>季度<input type="number" min="1" value={props.season} onChange={(event) => props.setSeason(event.target.value)} placeholder={props.resource.coverageGroups?.[0] ? `S${String(props.resource.coverageGroups[0].season).padStart(2, "0")}` : "剧集请填季度"} /></label><label>覆盖类型<select value={props.coverageKind} onChange={(event) => props.setCoverageKind(event.target.value)}><option value="">按结构自动判断</option><option value="season_pack">整季资源</option><option value="episode">指定集数</option></select></label></div>
          <label>覆盖集数<input value={props.episodes} onChange={(event) => props.setEpisodes(event.target.value)} placeholder="例如 1-12,15" /></label>
          <p className="form-hint">保存前请确认季度和覆盖集数，避免资源关联到错误分集。</p>
          <div className="button-row"><button className="quiet" onClick={() => props.setEditingClassification(false)}>取消</button><button disabled={props.actionBusy || !props.mediaId} onClick={props.onBind}>确认归类</button></div>
        </div>
      )}
    </section>
  );
}

function resourceName(item: ResourceListItem) {
  return item.compactDisplayName || item.displayName || item.displayTitle || item.title;
}

function resourceKind(value?: string | null) {
  return value === "tv" ? "剧集" : value === "movie" ? "电影" : "待识别";
}

function transferLabel(value?: string | null) {
  return value === "ed2k" || value === "magnet" ? "115 离线下载" : "转存";
}

function sourceSummary(item: ResourceListItem) {
  const sources = (item.providers || []).map((provider) => sourceLabel(provider)).join(" · ") || "未知来源";
  return `${sources} · ${item.sourceCount} 个`;
}

function resourceDate(value?: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleDateString("zh-CN");
}

function parseEpisodes(value: string): number[] {
  const result = new Set<number>();
  for (const raw of value.split(/[，,]/).map((item) => item.trim()).filter(Boolean)) {
    const match = /^(\d+)(?:\s*-\s*(\d+))?$/.exec(raw);
    if (!match) throw new Error("覆盖集数仅支持 1-12,15 这样的格式");
    const start = Number(match[1]);
    const end = Number(match[2] || match[1]);
    if (start < 1 || end < start || end - start > 299) throw new Error("覆盖集数范围无效");
    for (let episode = start; episode <= end; episode += 1) result.add(episode);
    if (result.size > 300) throw new Error("单个资源最多确认 300 集");
  }
  return [...result].sort((a, b) => a - b);
}

function shortDateTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "未知时间";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(date);
}
