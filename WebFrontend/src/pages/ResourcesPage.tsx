import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Copy, Search, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, copyText, post, safeExternalUrl } from "../api";
import { Drawer } from "../components/Drawer";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Stat, Status } from "../components/UI";
import { useActionFeedback, useFilters } from "../hooks";
import type { CursorPage } from "../types";

export function ResourcesPage() {
  const [params, setParams] = useSearchParams();
  const [filters, update] = useFilters({ query: "", cloudType: "", provider: "", linkState: "", accessCode: "", sourceState: "", sort: "last_seen" });
  const selected = params.get("id");
  const cursor = params.get("cursor") || "";
  const qs = new URLSearchParams({ ...filters, limit: "50" });
  if (cursor) qs.set("cursor", cursor);
  const client = useQueryClient();
  const action = useActionFeedback();
  const stats = useQuery({ queryKey: ["resource-stats"], queryFn: () => api<any>("/api/v1/resources/stats") });
  const list = useQuery({ queryKey: ["resources", qs.toString()], queryFn: () => api<CursorPage<any>>(`/api/v1/resources?${qs}`) });
  const detail = useQuery({ queryKey: ["resource", selected], queryFn: () => api<any>(`/api/v1/resources/${selected}`), enabled: Boolean(selected) });
  const mediaOptions = useQuery({ queryKey: ["resource-media-options"], queryFn: () => api<any[]>("/api/v1/resources/media-options") });
  const [mediaId, setMediaId] = useState("");
  const [season, setSeason] = useState("");
  const [episodes, setEpisodes] = useState("");
  const [coverageKind, setCoverageKind] = useState("");
  const refresh = () => { void client.invalidateQueries({ queryKey: ["resources"] }); void client.invalidateQueries({ queryKey: ["resource-stats"] }); };
  const updateParams = (mutate: (next: URLSearchParams) => void) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      mutate(next);
      return next;
    });
  };
  const run = (permanent = false) => {
    if (!selected) return;
    void action.run(async () => {
      const result = await post(permanent ? "/api/v1/resources/recheck-permanent" : "/api/v1/resources/check", { resourceIds: [selected], ...(permanent ? {} : { force: true }) });
      refresh();
      await detail.refetch();
      return result;
    }, permanent ? "已创建永久失效复核作业" : "已创建链接检测作业");
  };
  const bindMedia = () => {
    if (!selected || !mediaId) return;
    const media = (mediaOptions.data || []).find((item) => item.id === mediaId);
    if (!media) return;
    const resource = detail.data;
    void action.run(async () => {
      const result = await post(`/api/v1/resources/${selected}/bind-media`, {
        tmdbId: media.tmdbId, mediaKind: media.mediaKind, title: media.title,
        originalTitle: media.originalTitle, releaseDate: media.releaseDate,
        firstAirDate: media.firstAirDate,
        season: Number(season || resource.structuredSeason) || undefined,
        episodes: parseEpisodes(episodes),
        coverageKind: coverageKind || undefined,
      });
      setMediaId("");
      setSeason("");
      setEpisodes("");
      setCoverageKind("");
      await detail.refetch();
      refresh();
      return result;
    }, "媒体归类已确认，等待资源的订阅任务可重新匹配")
  };
  return (
    <>
      <PageHeader eyebrow="RESOURCE CATALOG" title="资源库" description="统一查看数据库中的 115 分享及其 PanSou、Telegram 来源；页面浏览不会触发外部请求。" />
      <section className="stat-grid compact">
        <Stat label="资源总数" value={stats.data?.total ?? 0} />
        <Stat label="当前可用" value={stats.data?.ok ?? stats.data?.available ?? 0} tone="success" />
        <Stat label="待处理" value={(stats.data?.unchecked || 0) + (stats.data?.suspected || 0)} tone="warning" />
        <Stat label="永久失效" value={stats.data?.permanentInvalid ?? stats.data?.permanent_invalid ?? 0} tone="danger" />
      </section>
      <div className="filter-bar">
        <label className="filter-search"><Search size={16} /><input value={filters.query} onChange={(event) => update("query", event.target.value)} placeholder="标题、原始标题或分享链接" /></label>
        <select value={filters.cloudType} onChange={(event) => update("cloudType", event.target.value)}><option value="">全部网盘</option><option value="115">115 网盘</option></select>
        <select value={filters.provider} onChange={(event) => update("provider", event.target.value)}><option value="">全部来源</option><option value="pansou">PanSou</option><option value="telegram">Telegram</option></select>
        <select value={filters.linkState} onChange={(event) => update("linkState", event.target.value)}><option value="">全部状态</option><option value="ok">可用</option><option value="unchecked">待检测</option><option value="suspected_invalid">疑似失效</option><option value="permanent_invalid">永久失效</option></select>
        <select value={filters.accessCode} onChange={(event) => update("accessCode", event.target.value)}><option value="">全部访问码</option><option value="configured">已配置访问码</option><option value="missing">未配置访问码</option></select>
        <select value={filters.sourceState} onChange={(event) => update("sourceState", event.target.value)}><option value="">全部来源状态</option><option value="active">来源正常</option><option value="disabled">来源停用</option><option value="stale">来源过期</option></select>
        <select value={filters.sort} onChange={(event) => update("sort", event.target.value)}><option value="last_seen">最近发现</option><option value="first_seen">首次发现</option><option value="title">标题</option></select>
      </div>
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty>没有符合条件的资源</Empty> : (
        <section className="resource-table">
          {list.data.items.map((item: any) => (
            <button className="resource-row" key={item.id} onClick={() => updateParams((next) => next.set("id", item.id))}>
              <div><strong>{item.title}</strong><p>{item.workTitle || item.shareURL}</p></div>
              <span>{(item.providers || []).join(" · ")}</span>
              <span>{item.sourceCount} 个来源</span>
              <Status value={item.linkState} label={linkLabel(item.linkState)} />
              <time>{item.lastSeenAt ? new Date(item.lastSeenAt).toLocaleDateString("zh-CN") : "—"}</time>
            </button>
          ))}
        </section>
      )}
      {list.data?.nextCursor && <div className="pagination"><button onClick={() => updateParams((next) => next.set("cursor", list.data!.nextCursor!))}>下一页</button></div>}
      {selected && (
        <Drawer title={detail.data?.title || "资源详情"} onClose={() => updateParams((next) => next.delete("id"))}>
          {detail.isLoading ? <Loading /> : detail.error ? <ErrorState error={detail.error} /> : (
            <div className="detail-stack">
              <div className="detail-hero"><Status value={detail.data.linkState} label={linkLabel(detail.data.linkState)} /><p>{detail.data.linkSummary || detail.data.permanentReason}</p></div>
              <dl className="detail-grid"><dt>分享地址</dt><dd className="break-all">{detail.data.shareURL}</dd><dt>结构化标题</dt><dd>{detail.data.structuredTitle || "待识别"}</dd><dt>媒体类型</dt><dd>{detail.data.structuredKind === "tv" ? "剧集" : detail.data.structuredKind === "movie" ? "电影" : "待识别"}</dd><dt>年份 / 季集</dt><dd>{detail.data.structuredYear || "—"} · {detail.data.structuredSeason ? `S${detail.data.structuredSeason}` : "—"}{detail.data.structuredEpisodeCount ? ` · ${detail.data.structuredEpisodeCount} 集` : ""}</dd><dt>分类状态</dt><dd>{classificationLabel(detail.data.classificationState)}</dd><dt>首次发现</dt><dd>{detail.data.firstSeenAt}</dd><dt>最近发现</dt><dd>{detail.data.lastSeenAt}</dd><dt>永久确认</dt><dd>{detail.data.permanentVerifiedAt || "—"}</dd></dl>
              <div className="button-row"><button disabled={action.busy} onClick={() => void action.run(() => copyText(detail.data.shareURL), "分享地址已复制") }><Copy size={16} />复制地址</button><button disabled={action.busy} onClick={() => run(false)}><CheckCircle2 size={16} />重新检测</button>{detail.data.canRecheckPermanent && <button className="danger" disabled={action.busy} onClick={() => { if (confirm("将先调用 PanSou，通过后由 115 执行一次只读验证，不会转存。确认继续？")) run(true); }}><ShieldCheck size={16} />永久失效复核</button>}</div>
              <ActionNotice feedback={action.feedback} />
              <h3>媒体归类</h3>
              {!!detail.data.mediaBindings?.length ? <div className="list">{detail.data.mediaBindings.map((binding: any) => <article className="list-row" key={binding.id}><div><strong>{binding.media.title}</strong><p>TMDB {binding.media.tmdbId} · {binding.media.mediaKind === "tv" ? "剧集" : "电影"} · {binding.matchState === "confirmed" ? "人工确认" : "自动匹配"}</p></div><span>{binding.coverage.map((item: any) => item.kind === "movie" ? "电影" : item.episode ? `S${item.season}E${String(item.episode).padStart(2, "0")}` : `S${item.season} 季包`).join("、")}</span></article>)}</div> : <p className="muted">尚未关联到媒体，订阅任务不会将它作为候选。</p>}
              <div className="button-row"><select value={mediaId} onChange={(event) => setMediaId(event.target.value)}><option value="">选择已有订阅媒体进行确认</option>{(mediaOptions.data || []).map((media: any) => <option key={media.id} value={media.id}>{media.title} · {media.mediaKind === "tv" ? "剧集" : "电影"}</option>)}</select><input aria-label="季度" type="number" min="1" value={season} onChange={(event) => setSeason(event.target.value)} placeholder={detail.data.structuredSeason ? `S${detail.data.structuredSeason}` : "剧集请填季度"} /><input aria-label="覆盖集数" value={episodes} onChange={(event) => setEpisodes(event.target.value)} placeholder="覆盖集数，例如 1-12,15" /><select aria-label="资源覆盖类型" value={coverageKind} onChange={(event) => setCoverageKind(event.target.value)}><option value="">按结构自动判断</option><option value="season_pack">整季资源</option><option value="episode">指定集数</option></select><button disabled={action.busy || !mediaId} onClick={bindMedia}>确认媒体归类</button></div>
              <h3>全部来源</h3>
              <div className="list">{(detail.data.origins || []).map((origin: any) => <article className="origin-card" key={origin.id}><div><strong>{origin.sourceName || origin.provider}</strong><p>{origin.title}</p><span>{origin.publishedAt || "发布时间未知"} · 可信度 {origin.trustScore}{origin.provider === "telegram" && origin.messageCount > 1 ? ` · ${origin.messageCount} 条消息` : ""}</span></div><Status value={origin.linkState || "unchecked"} label={linkLabel(origin.linkState)} />{safeExternalUrl(origin.sourceURL) && <a href={safeExternalUrl(origin.sourceURL)!} target="_blank" rel="noreferrer">原消息</a>}<button disabled={action.busy} onClick={() => void action.run(() => reveal(selected, origin.id), "完整链接已复制，访问码不会写入浏览器存储")}>复制完整链接</button></article>)}</div>
              <h3>验证历史</h3>
              <ol className="timeline">{(detail.data.validationEvents || []).map((event: any) => <li key={event.id}><strong>{event.resultCode}</strong><p>{event.detail}</p><time>{event.createdAt}</time></li>)}</ol>
            </div>
          )}
        </Drawer>
      )}
    </>
  );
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

async function reveal(resourceId: string, originId: string) {
  const value = await post<{ shareUrl: string }>(`/api/v1/resources/${resourceId}/origins/${originId}/reveal-access`);
  await copyText(value.shareUrl);
  window.setTimeout(() => { value.shareUrl = ""; }, 60_000);
}
function linkLabel(value?: string) {
  return ({ ok: "可用", unchecked: "待检测", bad: "临时失效", locked: "需要访问码", uncertain: "不确定", unsupported: "不支持", suspected_invalid: "疑似失效", permanent_invalid: "永久失效", no_active_source: "无有效来源" } as Record<string, string>)[value || ""] || value || "未知";
}
function classificationLabel(value?: string) {
  return ({ unresolved: "待识别", structured: "已结构化，待关联", matched: "已关联媒体" } as Record<string, string>)[value || ""] || value || "待识别";
}
