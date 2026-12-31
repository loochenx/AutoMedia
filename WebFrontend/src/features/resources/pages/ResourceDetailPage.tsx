import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { Textarea } from "@/components/ui/textarea";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Copy, ExternalLink, ShieldCheck } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { JobReceipt, useJobReceipt } from "../../jobs/components/JobReceipt";
import { api, post, safeExternalUrl } from "../../../api";
import { ActionNotice, DetailBackLink, Dialog, Empty, ErrorState, Loading, PageHeader, Status, Tabs, useConfirm, SegmentedFilter } from "../../../shared/ui";
import { useActionFeedback } from "../../../hooks";
import { EpisodeNumberingPanel } from "../../episodes/components/EpisodeNumberingPanel";
import type { AsyncJobResponse, ResourceDetail, ResourceMediaOption, ResourceOrigin } from "../../../types";
import { dateTimeLabel, linkStateLabel, sourceLabel, validationResultLabels } from "../../../uiLabels";
import { useRetainPosterPages } from "../../../shared/components/posterReturn";
import { listUrl } from "../../../shared/lib/detailNav";
import { resourceDate, resourceKind, transferLabel } from "../model/resourceParts";

type DetailTab = "info" | "sources" | "classification" | "history";
type LinkCopy = { clipboard: string; manual: string; trimmedMagnet?: boolean };

function resourceLink(value: string): LinkCopy | null {
  // Clipboard copy preserves the accepted address. A manual field is not a
  // clipboard and must not render magnet tracker URLs, passkeys or extras.
  if (!value) return null;
  for (const char of value) {
    const code = char.charCodeAt(0);
    if (code < 0x20 || code === 0x7f) return null;
  }
  // ED2K filenames may contain spaces. Keep optional fields out of the manual copy.
  if (/^ed2k:\/\//i.test(value)) {
    const file = /^(ed2k:\/\/\|file\|[^|<>]+\|[0-9]+\|[a-f0-9]{32}\|)(?:[a-z]=[^|\s<>]*\|)*\/?$/i.exec(value);
    return file ? {clipboard:value, manual:file[1] + "/"} : null;
  }
  if (value.includes(" ")) return null;
  if (value.startsWith("magnet:?")) {
    const ids = [...new Set(new URLSearchParams(value.slice(8)).getAll("xt"))].filter(id =>
      /^urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})$/i.test(id));
    if (!ids.length) return null;
    return {clipboard:value,manual:"magnet:?"+ids.map(id=>"xt="+id).join("&"),trimmedMagnet:true};
  }
  const normalized = safeExternalUrl(value);
  if (!normalized) return null;
  const url = new URL(normalized);
  if (url.username || url.password) return null;
  return {clipboard:normalized,manual:normalized};
}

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
  const [copyOriginId, setCopyOriginId] = useState<string | null>(null);
  const [copyFallback, setCopyFallback] = useState<Pick<LinkCopy,"manual"|"trimmedMagnet"> | null>(null);
  const copyTrigger = useRef<HTMLButtonElement | null>(null);
  const [editingClassification, setEditingClassification] = useState(false);
  const [showAllEvents, setShowAllEvents] = useState(false);
  const [mediaId, setMediaId] = useState("");
  const [season, setSeason] = useState("");
  const [episodes, setEpisodes] = useState("");
  const [coverageKind, setCoverageKind] = useState("");
  const list = listUrl("/resources", params);
  useRetainPosterPages(list);
  const back = <DetailBackLink to={list}>返回资源检索</DetailBackLink>;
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
  const clearCopy = () => {
    setCopyOriginId(null);
    setCopyFallback(null);
  };
  const run = (permanent = false) => void action.run(async () => {
    clearCopy();
    const result = await post<AsyncJobResponse>(
      permanent ? "/api/v1/resources/recheck-permanent" : "/api/v1/resources/check",
      { resourceIds: [resourceId], ...(permanent ? {} : { force: true }) },
    );
    receipt.record(result);
    refresh();
    await detail.refetch();
    return result;
  }, permanent ? "复核已开始" : "检测已提交");
  const copyResource = (value: string, originId: string | null, trigger: HTMLButtonElement) => {
    copyTrigger.current = trigger;
    trigger.focus({ preventScroll: true });
    void action.run(async () => {
      clearCopy();
      setCopyOriginId(originId);
      const target = resourceLink(value);
      if (!target) throw new Error("链接格式不受支持，未复制");
      if (window.isSecureContext && navigator.clipboard?.writeText) {
        try {
          await navigator.clipboard.writeText(target.clipboard);
          action.report({tone:"success",message:"已复制"});
          return;
        } catch { /* The copy dialog handles a denied clipboard without a second click. */ }
      }
      setCopyFallback({ manual: target.manual, trimmedMagnet: target.trimmedMagnet });
    });
  };
  const bindMedia = () => {
    if (!mediaId || !detail.data) return;
    const media = (mediaOptions.data || []).find((item) => item.id === mediaId);
    if (!media) return;
    const resource = detail.data;
    void action.run(async () => {
      clearCopy();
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

  const copyFeedback = (originId: string | null) =>
    copyOriginId === originId && action.feedback ? <ActionNotice feedback={action.feedback} /> : null;

  if (detail.isLoading) return <>{back}<Loading /></>;
  if (detail.error) return <>{back}<ErrorState error={detail.error} /></>;
  if (!detail.data) return <>{back}<Empty>资源不存在或已被清理</Empty></>;

  const resource = detail.data;
  const transferType = resource.transferType || "share";
  const link = resource.transferUrl || resource.shareURLWithAccess || resource.shareURL;
  const external = transferType === "share" ? safeExternalUrl(resourceLink(link)?.manual) : null;
  const addressLabel = transferType === "ed2k" ? "电驴地址" : transferType === "magnet" ? "磁力地址" : "转存地址";
  const name = resource.displayName || resource.displayTitle || resource.title || "资源详情";
  const events = showAllEvents ? (resource.validationEvents || []) : (resource.validationEvents || []).slice(0, 10);
  return (
    <>
      {back}
      <PageHeader title={name} />
      <div className="resource-detail">
        <section className="resource-detail-summary">
          <div><Status value={resource.linkState} label={linkStateLabel(resource.linkState)} /><span>{resourceKind(resource.structuredKind)}{resource.latestPublishedAt && " · " + resourceDate(resource.latestPublishedAt)}</span></div>
          {(resource.linkSummary || resource.permanentReason) && <p>{resource.linkSummary || resource.permanentReason}</p>}
        </section>
        {link && <div className="row-actions">
          <Button type="button" variant="ghost" disabled={action.busy} onClick={event => copyResource(link, null, event.currentTarget)}><Copy size={16} />复制链接</Button>
          {external && <Button asChild variant="ghost"><a href={external} target="_blank" rel="noreferrer"><ExternalLink size={16} />打开链接</a></Button>}
        </div>}
        {copyFeedback(null)}
        {copyFallback && <ManualCopyDialog target={copyFallback} onClose={() => {
          setCopyFallback(null);
          requestAnimationFrame(() => copyTrigger.current?.focus({ preventScroll: true }));
        }} />}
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
            <ResourceInfo resource={resource} addressLabel={addressLabel} busy={action.busy} onCheck={() => run(false)} onPermanentCheck={() => run(true)} />
            {(resource.structuredKind === "tv" || resource.mediaBindings?.some(binding => binding.media?.mediaKind === "tv")) &&
              <EpisodeNumberingPanel resourceId={resourceId} origins={Object.fromEntries(resource.origins.map(origin => [origin.id, origin.sourceName || sourceLabel(origin.provider)]))} />}
          </>}
          {activeTab === "sources" && <ResourceSources origins={resource.origins} busy={action.busy}
            onCopy={copyResource} feedbackFor={copyFeedback} />}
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
              {!showAllEvents && resource.validationEvents?.length > 10 && <Button variant="ghost" onClick={() => setShowAllEvents(true)}>查看全部</Button>}
            </section>
          )}
        </Tabs>
      </div>
    </>
  );
}

function ResourceInfo({ resource, addressLabel, busy, onCheck, onPermanentCheck }: { resource: ResourceDetail; addressLabel: string; busy: boolean; onCheck: () => void; onPermanentCheck: () => void }) {
  const confirmation = useConfirm();
  const hasCheck = resource.linkCheckApplicable !== false || resource.canRecheckPermanent;
  return (
    <section className="resource-tab-panel">
      {resource.structuredKind !== "movie" && <dl className="detail-grid">
        <dt>资源包覆盖</dt><dd>{resource.coverageLabel || "尚未确认"}</dd>
      </dl>}
      {hasCheck && <div className="button-row resource-state-actions">
        {resource.linkCheckApplicable !== false && <Button variant="outline" disabled={busy || !resource.canCheck} onClick={onCheck}><CheckCircle2 size={16} />{resource.linkState === "unchecked" ? "检测链接" : "重新检测"}</Button>}
        {resource.canRecheckPermanent && <Button variant="destructive" disabled={busy} onClick={() => confirmation.ask({ title: "复核永久失效", message: "将进行一次 115 只读验证，不会转存。", confirmLabel: "开始复核", danger: false, onConfirm: onPermanentCheck })}><ShieldCheck size={16} />复核永久失效</Button>}
      </div>}
      {confirmation.element}
      <details className="secondary-details resource-technical-details">
        <summary>技术信息</summary>
        <dl className="detail-grid">
          <dt>链接类型</dt><dd>{addressLabel}</dd>
          {resource.accessCode && resource.transferType !== "magnet" && resource.transferType !== "ed2k" && <><dt>访问码</dt><dd>{resource.accessCode}</dd></>}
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

function ManualCopyDialog({target, onClose}: {
  target: Pick<LinkCopy, "manual" | "trimmedMagnet">; onClose: () => void;
}) {
  const field = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    // Read-only: select on touch devices too, without requesting a keyboard.
    field.current?.focus({ preventScroll: true });
    field.current?.select();
  }, []);
  return <Dialog title="手动复制链接" presentation="sheet" initialFocus="#manual-resource-link" onClose={onClose}>
    <Label>链接<Textarea ref={field} id="manual-resource-link" readOnly rows={3} value={target.manual}
      aria-describedby="manual-copy-help" onFocus={event => event.currentTarget.select()} /></Label>
    <p id="manual-copy-help">按 ⌘C / Ctrl+C 复制，手机上长按复制。</p>
    {target.trimmedMagnet && <p className="muted">磁力链接不含追踪器参数。</p>}
  </Dialog>;
}

function ResourceSources({ origins, busy, onCopy, feedbackFor }: {
  origins: ResourceOrigin[];
  busy: boolean;
  onCopy: (url: string, originId: string, trigger: HTMLButtonElement) => void;
  feedbackFor: (originId: string) => ReactNode;
}) {
  return (
    <section className="resource-tab-panel resource-origin-list">
      {!origins.length ? <Empty>暂无来源</Empty> : origins.map((origin) => {
        const feedback = feedbackFor(origin.id);
        return <article className="origin-card" key={origin.id}>
          <div>
            <strong>{origin.sourceName || sourceLabel(origin.provider)}</strong>
            <span> · {origin.transferLabel || transferLabel(origin.transferType)}</span>
            <p className="origin-title">{origin.title}</p>
            <span>
              {origin.transferType === "share" && origin.accessCode ? `访问码 ${origin.accessCode} · ` : ""}
              {origin.transferType === "share" && (
                origin.accessCodeState === "needs_review" ? "访问码待确认 · "
                : origin.accessCodeState === "source_unavailable" ? "原消息待复核 · "
                : ""
              )}
              {origin.coverageLabel || "覆盖范围待识别"} · {origin.publishedAt ? dateTimeLabel(origin.publishedAt) : "时间未知"}
              {origin.provider === "telegram" && (origin.messageCount || 0) > 1 ? ` · ${origin.messageCount} 条消息` : ""}
            </span>
          </div>
          <Status value={origin.linkState || "unchecked"} label={linkStateLabel(origin.linkState)} />
          {safeExternalUrl(origin.sourceURL) && <a href={safeExternalUrl(origin.sourceURL)!} target="_blank" rel="noreferrer">原消息</a>}
          <Button type="button" variant="ghost" disabled={busy} onClick={event => onCopy(origin.shareURL, origin.id, event.currentTarget)}><Copy size={16} />复制链接</Button>
          {feedback && <div className="row-actions origin-copy-feedback">{feedback}</div>}
        </article>;
      })}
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
  const bindings = (props.resource.mediaBindings || []).filter(binding => binding.media);
  return (
    <section className="resource-tab-panel classification-panel">
      <header><h3>当前归类</h3>{!props.editing && <Button variant="outline" onClick={() => props.setEditing(true)}>修改归类</Button>}</header>
      {bindings.length ? <div className="list">{bindings.map((binding) => {
        const media = binding.media;
        return <article className="list-row" key={String(binding.id)}><div><strong>{String(media.title || "未命名媒体")}</strong><p>TMDB {String(media.tmdbId || "—")} · {media.mediaKind === "tv" ? "剧集" : "电影"} · {binding.matchState === "confirmed" ? "人工确认" : "自动匹配"}</p></div><span>{props.resource.coverageLabel || "覆盖范围待识别"}</span></article>;
      })}</div> : <p className="muted">未关联媒体</p>}
      {props.editing && (
        <div className="classification-form">
          <Label>关联媒体<NativeSelect value={props.mediaId} onChange={(event) => props.setMediaId(event.target.value)}><option value="">选择已有订阅媒体</option>{props.mediaOptions.map((media) => <option key={media.id} value={media.id}>{media.title} · {media.mediaKind === "tv" ? "剧集" : "电影"}</option>)}</NativeSelect></Label>
          <div className="form-grid">
            <Label>季度
              <Input
                type="number"
                min="1"
                value={props.season}
                onChange={(event) => props.setSeason(event.target.value)}
                placeholder={props.resource.coverageGroups?.[0] ? `S${String(props.resource.coverageGroups[0].season).padStart(2, "0")}` : "剧集请填季度"}
              />
            </Label>
            <SegmentedFilter label="覆盖类型" showLabel value={props.coverageKind} onChange={props.setCoverageKind}
              options={[["", "按结构自动判断"], ["season_pack", "整季资源"], ["episode", "指定集数"]]} />
          </div>
          <Label>覆盖集数<Input value={props.episodes} onChange={(event) => props.setEpisodes(event.target.value)} placeholder="例如 1-12,15" /></Label>
          <div className="button-row"><Button variant="ghost" onClick={() => props.setEditing(false)}>取消</Button><Button variant="outline" disabled={props.busy || !props.mediaId} onClick={props.onBind}>确认归类</Button></div>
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
