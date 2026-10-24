import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader } from "../components/UI";
import { useUnsavedChanges } from "../contexts/NavigationContext";
import { useActionFeedback } from "../hooks";

type Candidate = { id: number; title: string; year?: number; kind: "tv" | "movie"; exact?: boolean };
type Summary = { runId: string | null; state?: string; stage?: string; error?: string;
  directories?: { done: number; total: number }; videos?: number; sidecars?: number;
  counts?: Record<string, number> };
type Group = { groupId: string; folder: string; query: string; status: string; reason?: string;
  fileCount: number; revision: number; candidates: Candidate[];
  selection?: { tmdbId: number; kind: string; category: string; title: string }; jobId?: string;
};
type FileItem = { fileId: string; source: { name: string; path: string; size: number };
  status: string; error?: string; season?: number; episode?: number; target?: string;
  sameEpisode: { path: string; name: string; size: number }[]; recycle: string[];
  result?: { status?: string; actualPath?: string; error?: string; strmDone?: boolean };
};
type Detail = Group & { files: FileItem[] };
type Conflict = { selection: { title: string }; mismatch: boolean; recycle: boolean;
  files: { fileId: string; source: FileItem["source"]; target?: string;
    sameEpisode: FileItem["sameEpisode"]; toRecycle: string[] }[] };
type Page = { total: number; offset: number; items: Group[] };

const statuses: Record<string, string> = {
  attention: "待处理", imported: "已入库", needs_identification: "待识别",
  recycle: "涉及回收站", unsupported: "暂不支持", failed: "失败", queued: "处理中",
  discovered: "待扫描", auto_ready: "待自动入库", all: "全部",
};
const filters = ["attention", "imported", "needs_identification", "recycle", "unsupported", "failed", "all"];
const numberOrUndefined = (value: string) => value.trim() && Number.isInteger(Number(value)) ? Number(value) : undefined;

function previousPreviewId(): string {
  try { return window.localStorage.getItem("mediaauto.manual-temp-preview") || ""; }
  catch { return ""; }
}

export function TempImportPage() {
  const client = useQueryClient();
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<{ tempDir?: string }>("/api/v1/settings") });
  const tempDir = settings.data?.tempDir?.trim() || "";
  const manualPath = tempDir ? `${tempDir.replace(/\/+$/, "")}/人工入库` : "";
  const action = useActionFeedback();
  const [runId, setRunId] = useState<string | null>(null);
  const [filter, setFilter] = useState("attention");
  const [offset, setOffset] = useState(0);
  const [openGroup, setOpenGroup] = useState<string | null>(null);
  const [previousId] = useState(previousPreviewId);
  const summary = useQuery({ queryKey: ["temp-import-latest"],
    queryFn: () => api<Summary>("/api/v1/temp-import/runs/latest"), refetchInterval: 3000 });
  useEffect(() => { if (summary.data?.runId) setRunId(summary.data.runId); }, [summary.data?.runId]);
  const active = useQuery({ queryKey: ["temp-import-run", runId],
    queryFn: () => api<Summary>(`/api/v1/temp-import/runs/${runId}`), enabled: !!runId,
    refetchInterval: 3000 });
  const current = active.data || summary.data;
  const groups = useQuery({ queryKey: ["temp-import-groups", runId, filter, offset],
    queryFn: () => api<Page>(`/api/v1/temp-import/runs/${runId}/groups?status=${filter}&offset=${offset}&limit=30`),
    enabled: !!runId, refetchInterval: 3000 });
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["temp-import-latest"] }),
      client.invalidateQueries({ queryKey: ["temp-import-run"] }),
      client.invalidateQueries({ queryKey: ["temp-import-groups"] }),
      client.invalidateQueries({ queryKey: ["temp-import-group"] }),
    ]);
  };
  const start = () => void action.run(async () => {
    const result = await post<{ jobId: string }>("/api/v1/temp-import/runs");
    setRunId(result.jobId); setOffset(0); setFilter("attention");
    await refresh();
    return result;
  }, "已开始整理");

  return <>
    <PageHeader title="人工入库" />
    <p className="muted"><Link to="/maintenance">计划与维护</Link> · 已匹配且无冲突的视频自动入库。</p>
    <ActionNotice feedback={action.feedback} />
    <section className="panel temp-import-hero">
      <div>
        <h2>整理入库</h2>
        <dl className="temp-import-scope">
          <div><dt>扫描目录</dt><dd>{settings.isPending ? "读取配置中…" : settings.error ? "无法读取目录配置" : manualPath || "尚未配置临时目录"}</dd></div>
          <div><dt>处理范围</dt><dd>扫描该目录下全部视频；字幕、海报和 NFO 保留原处</dd></div>
          <div><dt>需确认的项目</dt><dd>作品不匹配、同集冲突和回收站操作逐组确认；此次整理不创建订阅</dd></div>
        </dl>
      </div>
      {!manualPath && !settings.isPending && <Link to="/config?tab=paths">配置临时目录</Link>}
      <button className="primary" type="button" onClick={start} disabled={action.busy || !manualPath || !!settings.error || (!!current && ["queued", "running", "waiting_retry"].includes(current.state || ""))}>开始整理</button>
    </section>
    {summary.error && <ErrorState error={summary.error} />}
    {current?.runId && <>
      <section className="panel">
        <strong>{current.state === "succeeded" ? "扫描完成" : current.state === "failed" ? "扫描失败" : "扫描处理中"}</strong>
        <p className="muted">目录 {current.directories?.done || 0}/{current.directories?.total || 0} · 视频 {current.videos || 0} · 其他文件 {current.sidecars || 0}</p>
        {current.error && <p className="op-failed">{current.error}</p>}
        <div className="temp-import-counts">
          {(["discovered", "auto_ready", "queued", "imported", "needs_identification", "recycle", "unsupported", "failed"] as const).map(key =>
            <span key={key}>{statuses[key]} {current.counts?.[key] || 0}</span>)}</div>
      </section>
      <div className="temp-import-filters">{filters.map(key => <button type="button" key={key}
        className={filter === key ? "active" : ""} onClick={() => { setFilter(key); setOffset(0); setOpenGroup(null); }}>
        {statuses[key]}</button>)}</div>
      {groups.isLoading ? <Loading /> : groups.error ? <ErrorState error={groups.error} /> :
        <section className="panel temp-import-list">
          {!groups.data?.items.length && <p className="muted">{["running", "queued", "waiting_retry"].includes(current.state || "") ? "扫描完成后显示待处理项目。" : "暂无项目。"}</p>}
          {groups.data?.items.map(group => <article className="temp-import-row" key={group.groupId}>
            <div className="temp-import-row-head">
              <div><strong>{group.folder}</strong><p className="muted">{statuses[group.status] || group.status} · {group.fileCount} 个视频{group.reason ? ` · ${group.reason}` : ""}</p></div>
              <button type="button" onClick={() => setOpenGroup(openGroup === group.groupId ? null : group.groupId)}>{openGroup === group.groupId ? "收起" : "查看"}</button>
            </div>
            {openGroup === group.groupId && <GroupEditor runId={runId!} groupId={group.groupId} onChanged={refresh} />}
          </article>)}
          {!!groups.data?.total && <div className="temp-import-pages">
            <button type="button" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 30))}>上一页</button>
            <span>{offset + 1}–{Math.min(offset + 30, groups.data.total)} / {groups.data.total}</span>
            <button type="button" disabled={offset + 30 >= groups.data.total} onClick={() => setOffset(offset + 30)}>下一页</button>
          </div>}
        </section>}
    </>}
    {previousId && <p className="muted"><Link to={`/maintenance/temp-import/history/${previousId}`}>查看旧预演记录</Link></p>}
  </>;
}

type HistoricalPreview = { jobId: string; state: string; total: number;
  groups: { groupId: string; folder: string; title?: string }[];
  items: { fileId: string; source: { path: string }; status: string;
    plan?: { cloudPath?: string }; recycle?: string[]; result?: { status?: string; actualPath?: string } }[] };

export function TempImportHistoryPage() {
  const { previewId } = useParams();
  const [offset, setOffset] = useState(0);
  const history = useQuery({ queryKey: ["temp-import-history", previewId, offset],
    queryFn: () => api<HistoricalPreview>(`/api/v1/temp-import/previews/${previewId}?offset=${offset}&limit=50`),
    enabled: !!previewId });
  return <>
    <PageHeader title="旧预演记录" />
    <p className="muted"><Link to="/maintenance/temp-import">返回人工入库</Link> · 历史记录只供查看。</p>
    {history.isLoading ? <Loading /> : history.error ? <ErrorState error={history.error} /> :
      <section className="panel temp-import-list">
        <p className="muted">{history.data?.state} · 共 {history.data?.total || 0} 个视频</p>
        {history.data?.items.map(item => <article className="temp-import-row" key={item.fileId}>
          <strong>{item.source.path}</strong><p className="muted">{item.result?.status || item.status}</p>
          {item.plan?.cloudPath && <p>目标：{item.plan.cloudPath}</p>}
          {item.recycle?.map(path => <p className="op-failed" key={path}>回收站：{path}</p>)}
        </article>)}
        {!!history.data?.total && <div className="temp-import-pages">
          <button type="button" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 50))}>上一页</button>
          <span>{offset + 1}–{Math.min(offset + 50, history.data.total)} / {history.data.total}</span>
          <button type="button" disabled={offset + 50 >= history.data.total} onClick={() => setOffset(offset + 50)}>下一页</button>
        </div>}
      </section>}
  </>;
}

function GroupEditor({ runId, groupId, onChanged }: { runId: string; groupId: string; onChanged: () => Promise<void> }) {
  const action = useActionFeedback();
  const [candidate, setCandidate] = useState("");
  const [tmdbId, setTmdbId] = useState("");
  const [kind, setKind] = useState("tv");
  const [category, setCategory] = useState("剧集");
  const [season, setSeason] = useState("");
  const [offset, setOffset] = useState("");
  const [overrides, setOverrides] = useState<Record<string, { skip?: boolean; season?: number; episode?: number }>>({});
  const [conflict, setConflict] = useState<{ token: string; detail: Conflict } | null>(null);
  const [baseline, setBaseline] = useState<string | null>(null);
  const initialized = useRef("");
  const detail = useQuery({ queryKey: ["temp-import-group", runId, groupId],
    queryFn: () => api<Detail>(`/api/v1/temp-import/runs/${runId}/groups/${groupId}`) });
  const group = detail.data;
  const draftKey = JSON.stringify({ candidate, tmdbId, kind, category, season, offset, overrides });
  const { markSaved } = useUnsavedChanges(
    baseline !== null && (draftKey !== baseline || conflict !== null),
  );
  useEffect(() => {
    if (!group || initialized.current === `${runId}:${group.groupId}`) return;
    initialized.current = `${runId}:${group.groupId}`;
    const selected = group.selection;
    let nextCandidate = "";
    let nextTmdbId = "";
    let nextKind = "tv";
    let nextCategory = "剧集";
    if (selected) {
      nextTmdbId = String(selected.tmdbId);
      nextKind = selected.kind;
      nextCategory = selected.category;
    }
    else if (group.candidates[0]) {
      const first = group.candidates[0];
      nextCandidate = `${first.kind}:${first.id}`;
      nextTmdbId = String(first.id);
      nextKind = first.kind;
      nextCategory = first.kind === "movie" ? "电影" : "剧集";
    }
    setCandidate(nextCandidate);
    setTmdbId(nextTmdbId);
    setKind(nextKind);
    setCategory(nextCategory);
    setSeason("");
    setOffset("");
    setOverrides({});
    setBaseline(JSON.stringify({
      candidate: nextCandidate, tmdbId: nextTmdbId, kind: nextKind,
      category: nextCategory, season: "", offset: "", overrides: {},
    }));
  }, [group, runId]);
  const choose = (value: string) => {
    setCandidate(value); const [nextKind, id] = value.split(":");
    if (id) { setKind(nextKind); setTmdbId(id); setCategory(nextKind === "movie" ? "电影" : "剧集"); }
    setConflict(null);
  };
  const submit = (confirmToken?: string) => void action.run(async () => {
    const payload = { revision: group?.revision, tmdbId: Number(tmdbId), kind, category,
      targetSeason: numberOrUndefined(season), episodeOffset: numberOrUndefined(offset),
      overrides: Object.entries(overrides).map(([fileId, value]) => ({ fileId, ...value })), confirmToken };
    const result = await post<{ requiresConfirmation?: boolean; token?: string; conflict?: Conflict }>(
      `/api/v1/temp-import/runs/${runId}/groups/${groupId}/import`, payload);
    if (result.requiresConfirmation && result.token && result.conflict) setConflict({ token: result.token, detail: result.conflict });
    else {
      markSaved();
      setBaseline(draftKey);
      setConflict(null);
      await onChanged();
    }
    return result;
  }, conflict ? "已提交入库" : "已完成核对", { commitDraft: true });
  const retry = () => void action.run(async () => {
    const result = await post(`/api/v1/temp-import/runs/${runId}/groups/${groupId}/retry`);
    await onChanged(); return result;
  }, "已重新排队");
  if (detail.isLoading) return <Loading />;
  if (detail.error) return <ErrorState error={detail.error} />;
  if (!group) return null;
  const retryExisting = group.status === "failed" && !!group.jobId;
  const editable = !["unsupported", "imported", "queued"].includes(group.status) && !retryExisting;
  return <div className="temp-import-detail">
    <ActionNotice feedback={action.feedback} />
    {group.reason && <p className="op-failed">{group.reason}</p>}
    {group.jobId && <p><Link to={`/jobs/${encodeURIComponent(group.jobId)}`}>查看关联入库作业</Link></p>}
    {editable && <div className="temp-import-fields">
      <label>作品 <select value={candidate} onChange={event => choose(event.target.value)}>
        <option value="">手动填写 TMDB ID</option>
        {group.candidates.map(item => <option value={`${item.kind}:${item.id}`} key={`${item.kind}:${item.id}`}>
          {item.title} {item.year || ""} · {item.kind === "movie" ? "电影" : "剧集"}</option>)}
      </select></label>
      <label>TMDB ID <input inputMode="numeric" value={tmdbId} onChange={event => { setTmdbId(event.target.value); setConflict(null); }} /></label>
      <label>类型 <select value={kind} onChange={event => { setKind(event.target.value); setConflict(null); }}><option value="tv">剧集</option><option value="movie">电影</option></select></label>
      <label>分类 <select value={category} onChange={event => { setCategory(event.target.value); setConflict(null); }}>
        {(["电影", "剧集", "动漫", "综艺"] as const).map(item => <option key={item}>{item}</option>)}</select></label>
      {kind === "tv" && <><label>目标季（可选）<input inputMode="numeric" value={season} onChange={event => { setSeason(event.target.value); setConflict(null); }} /></label>
        <label>集号偏移（可选）<input inputMode="numeric" value={offset} onChange={event => { setOffset(event.target.value); setConflict(null); }} /></label></>}
    </div>}
    <div className="temp-import-files">{group.files.map(file => <div className="temp-import-file" key={file.fileId}>
      <strong>{file.source.name}</strong><p className="muted">{file.source.path}</p>
      {file.target && <p>目标：{file.target}</p>}
      {file.error && <p className="op-failed">{file.error}</p>}
      {file.result?.actualPath && <p>已入库：{file.result.actualPath}{file.result.strmDone ? " · STRM 已生成" : ""}</p>}
      {file.recycle?.length > 0 && <p className="op-failed">进入回收站：{file.recycle.join("、")}</p>}
      {editable && <div className="temp-import-file-controls">
        <label><input type="checkbox" checked={!!overrides[file.fileId]?.skip} onChange={event => {
          setOverrides({ ...overrides, [file.fileId]: { ...overrides[file.fileId], skip: event.target.checked } }); setConflict(null);
        }} /> 跳过</label>
        {kind === "tv" && <><label>季 <input inputMode="numeric" placeholder={String(file.season || "")} onChange={event => {
          setOverrides({ ...overrides, [file.fileId]: { ...overrides[file.fileId], season: numberOrUndefined(event.target.value) } }); setConflict(null);
        }} /></label><label>集 <input inputMode="numeric" placeholder={String(file.episode || "")} onChange={event => {
          setOverrides({ ...overrides, [file.fileId]: { ...overrides[file.fileId], episode: numberOrUndefined(event.target.value) } }); setConflict(null);
        }} /></label></>}
      </div>}
    </div>)}</div>
    {conflict && <div className="temp-import-conflict" role="alert">
      <strong>发现冲突，确认后才会入库</strong>
      {conflict.detail.mismatch && <p className="op-failed">所选作品名称或年份与目录不一致。</p>}
      {conflict.detail.files.map(file => <div key={file.fileId}>
        <p>保留或入库：{file.target || file.source.path}</p>
        {file.toRecycle.map(path => <p className="op-failed" key={path}>进入 115 回收站：{path}</p>)}
        {file.sameEpisode.map(row => <p key={row.path}>库中同集：{row.path} · {row.size} 字节</p>)}
      </div>)}
      <button className="primary" type="button" disabled={action.busy} onClick={() => submit(conflict.token)}>确认本组并入库</button>
    </div>}
    {!conflict && editable &&
      <button className="primary" type="button" disabled={action.busy} onClick={() => submit()}>本组入库</button>}
    {group.status === "failed" && <button type="button" disabled={action.busy} onClick={retry}>重试失败项</button>}
  </div>;
}
