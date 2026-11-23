import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader, useConfirm } from "../components/UI";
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
function hasLiveWork(summary?: Summary) {
  return ["queued", "running", "waiting_retry"].includes(summary?.state || "") || (summary?.counts?.queued ?? 0) > 0;
}

function optionalInteger(value: string, label: string, min: number, max: number) {
  if (!value.trim()) return undefined;
  const number = Number(value);
  if (!Number.isSafeInteger(number) || number < min || number > max) throw new Error(`${label}须填写 ${min} 到 ${max} 之间的整数`);
  return number;
}

type GroupDraft = {
  candidate: string;
  tmdbId: string;
  kind: string;
  category: string;
  season: string;
  offset: string;
  overrides: Record<string, { skip?: boolean; season?: string; episode?: string }>;
};

function initialDraft(group: Detail): GroupDraft {
  const selected = group.selection;
  const first = group.candidates[0];
  const kind = selected?.kind || first?.kind || "tv";
  return {
    candidate: !selected && first ? `${first.kind}:${first.id}` : "",
    tmdbId: selected ? String(selected.tmdbId) : first ? String(first.id) : "",
    kind,
    category: selected?.category || (kind === "movie" ? "电影" : "剧集"),
    season: "",
    offset: "",
    overrides: {},
  };
}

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
  const confirmation = useConfirm();
  const [startedRunId, setStartedRunId] = useState<string | null>(null);
  const [filter, setFilter] = useState("attention");
  const [offset, setOffset] = useState(0);
  const [openGroup, setOpenGroup] = useState<string | null>(null);
  const [drafts, setDrafts] = useState(new Map<string, GroupDraft>());
  useUnsavedChanges(drafts.size > 0);
  const [previousId] = useState(previousPreviewId);
  const summary = useQuery({
    queryKey: ["temp-import-latest"],
    queryFn: ({ signal }) => api<Summary>("/api/v1/temp-import/runs/latest", { signal }),
    refetchOnWindowFocus: !drafts.size && !startedRunId,
  });
  const runId = startedRunId ?? summary.data?.runId;
  const active = useQuery({
    queryKey: ["temp-import-run", runId],
    queryFn: ({ signal }) => api<Summary>(`/api/v1/temp-import/runs/${runId}`, { signal }),
    enabled: !!runId,
    initialData: () => summary.data?.runId === runId ? summary.data : undefined,
    initialDataUpdatedAt: summary.dataUpdatedAt,
    refetchInterval: query => hasLiveWork(query.state.data) ? 3000 : false,
  });
  const current = active.data;
  const live = hasLiveWork(current);
  // A fresh groups request on the live → settled transition includes the final writes.
  const groups = useQuery({
    queryKey: ["temp-import-groups", runId, filter, offset, live],
    queryFn: ({ signal }) => api<Page>(`/api/v1/temp-import/runs/${runId}/groups?status=${filter}&offset=${offset}&limit=30`, { signal }),
    enabled: !!runId,
    staleTime: 0,
    refetchInterval: live ? 3000 : false,
  });
  const updateDraft = (key: string, next: GroupDraft | undefined, saved?: GroupDraft) => setDrafts(current => {
    if (saved && current.get(key) !== saved) return current;
    const updated = new Map(current);
    if (next) updated.set(key, next);
    else updated.delete(key);
    return updated;
  });
  const refresh = async (groupId: string) => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["temp-import-run", runId], exact: true }),
      client.invalidateQueries({ queryKey: ["temp-import-groups", runId] }),
      client.invalidateQueries({ queryKey: ["temp-import-group", runId, groupId], exact: true }),
    ]);
  };
  const start = () => void action.run(async () => {
    const result = await post<{ jobId: string }>("/api/v1/temp-import/runs");
    client.setQueryData<Summary>(["temp-import-run", result.jobId], previous => previous ?? { runId: result.jobId, state: "queued" });
    setStartedRunId(result.jobId);
    setOpenGroup(null);
    setDrafts(new Map());
    setOffset(0);
    setFilter("attention");
    await client.invalidateQueries({ queryKey: ["temp-import-run", result.jobId], exact: true });
    return result;
  }, "已开始整理");
  const requestStart = () => {
    if (!drafts.size) return start();
    confirmation.ask({
      title: "开始新扫描",
      message: "开始新扫描后将丢弃当前分组的未保存修改。",
      confirmLabel: "放弃修改并扫描",
      onConfirm: start,
    });
  };

  return <>
    <PageHeader title="人工入库" />
    {confirmation.element}
    <ActionNotice feedback={action.feedback} />
    <section className="panel temp-import-hero">
      <div>
        <h2>整理入库</h2>
        <dl className="temp-import-scope">
          <div><dt>扫描目录</dt><dd>{settings.isPending ? "读取配置中…" : settings.error ? "无法读取目录配置" : manualPath || "尚未配置临时目录"}</dd></div>
          <div><dt>处理范围</dt><dd>匹配且无冲突的视频自动入库。字幕、海报和 NFO 保留原处</dd></div>
          <div><dt>需确认的项目</dt><dd>作品不匹配、同集冲突和回收站操作逐组确认；此次整理不创建订阅</dd></div>
        </dl>
      </div>
      {!manualPath && !settings.isPending && <Link to="/config?tab=paths">配置临时目录</Link>}
      <button className="primary" type="button" onClick={requestStart} disabled={action.busy || !manualPath || !!settings.error || live}>开始整理</button>
    </section>
    {(active.error || summary.error) && <ErrorState error={active.error || summary.error} />}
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
            {openGroup === group.groupId && <GroupEditor key={`${runId}:${group.groupId}`} runId={runId!} groupId={group.groupId}
              savedDraft={drafts.get(`${runId}:${group.groupId}`)}
              onDraftChange={(next, saved) => updateDraft(`${runId}:${group.groupId}`, next, saved)}
              onChanged={() => refresh(group.groupId)} />}
          </article>)}
          {!!groups.data?.total && <div className="temp-import-pages">
            <button type="button" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 30))}>上一页</button>
            <span>{offset + 1}–{Math.min(offset + 30, groups.data.total)} / {groups.data.total}</span>
            <button type="button" disabled={offset + 30 >= groups.data.total} onClick={() => setOffset(offset + 30)}>下一页</button>
          </div>}
        </section>}
    </>}
    {previousId && <p className="muted"><Link to={`/library/import/history/${encodeURIComponent(previousId)}`}>查看旧预演记录</Link></p>}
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
    <p className="muted">历史记录只供查看。</p>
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

function GroupEditor({ runId, groupId, savedDraft, onDraftChange, onChanged }: {
  runId: string;
  groupId: string;
  savedDraft?: GroupDraft;
  onDraftChange: (draft?: GroupDraft, saved?: GroupDraft) => void;
  onChanged: () => Promise<void>;
}) {
  const action = useActionFeedback();
  const [conflict, setConflict] = useState<{ token: string; detail: Conflict } | null>(null);
  useUnsavedChanges(conflict !== null);
  const detail = useQuery({
    queryKey: ["temp-import-group", runId, groupId],
    queryFn: ({ signal }) => api<Detail>(`/api/v1/temp-import/runs/${runId}/groups/${groupId}`, { signal }),
  });
  if (detail.isLoading) return <Loading />;
  if (detail.error) return <ErrorState error={detail.error} />;
  const group = detail.data;
  if (!group) return null;

  const initial = initialDraft(group);
  const draft = savedDraft ?? initial;
  const { candidate, tmdbId, kind, category, season, offset, overrides } = draft;
  const edit = (changes: Partial<GroupDraft>) => {
    const next = { ...draft, ...changes };
    onDraftChange(JSON.stringify(next) === JSON.stringify(initial) ? undefined : next);
    setConflict(null);
  };
  const choose = (value: string) => {
    const [nextKind, id] = value.split(":");
    edit(id ? { candidate: value, kind: nextKind, tmdbId: id, category: nextKind === "movie" ? "电影" : "剧集" } : { candidate: value });
  };
  const editFile = (fileId: string, changes: GroupDraft["overrides"][string]) => {
    const next = { ...overrides, [fileId]: { ...overrides[fileId], ...changes } };
    if (!next[fileId].skip && !next[fileId].season && !next[fileId].episode) delete next[fileId];
    edit({ overrides: next });
  };
  const submit = (confirmToken?: string) => void action.run(async () => {
    const id = Number(tmdbId);
    if (!Number.isSafeInteger(id) || id <= 0) throw new Error("请输入有效的 TMDB ID");
    const payload = {
      revision: group.revision, tmdbId: id, kind, category, confirmToken,
      targetSeason: kind === "tv" ? optionalInteger(season, "目标季", 0, 99) : undefined,
      episodeOffset: kind === "tv" ? optionalInteger(offset, "集号偏移", -9999, 9999) : undefined,
      overrides: Object.entries(overrides).map(([fileId, value]) => ({
        fileId, skip: value.skip,
        season: kind === "tv" ? optionalInteger(value.season || "", "季号", 0, 99) : undefined,
        episode: kind === "tv" ? optionalInteger(value.episode || "", "集号", 1, 9999) : undefined,
      })),
    };
    const result = await post<{ requiresConfirmation?: boolean; token?: string; conflict?: Conflict }>(
      `/api/v1/temp-import/runs/${runId}/groups/${groupId}/import`, payload);
    if (result.requiresConfirmation && result.token && result.conflict) {
      setConflict({ token: result.token, detail: result.conflict });
    } else {
      if (savedDraft) onDraftChange(undefined, savedDraft);
      setConflict(null);
      await onChanged();
    }
    return result;
  }, result => result.requiresConfirmation ? "核对后确认入库" : "已提交入库");
  const retry = () => void action.run(async () => {
    const result = await post(`/api/v1/temp-import/runs/${runId}/groups/${groupId}/retry`);
    await onChanged();
    return result;
  }, "已重新排队");
  const retryExisting = group.status === "failed" && !!group.jobId;
  const editable = !["unsupported", "imported", "queued"].includes(group.status) && !retryExisting;
  return <div className="temp-import-detail">
    <ActionNotice feedback={action.feedback} />
    {group.reason && <p className="op-failed">{group.reason}</p>}
    {group.jobId && <p><Link to={`/jobs/${encodeURIComponent(group.jobId)}`}>查看关联入库作业</Link></p>}
    {editable && <div className="temp-import-fields">
      <label>作品 <select disabled={action.busy} value={candidate} onChange={event => choose(event.target.value)}>
        <option value="">手动填写 TMDB ID</option>
        {group.candidates.map(item => <option value={`${item.kind}:${item.id}`} key={`${item.kind}:${item.id}`}>
          {item.title} {item.year || ""} · {item.kind === "movie" ? "电影" : "剧集"}</option>)}
      </select></label>
      <label>TMDB ID <input inputMode="numeric" disabled={action.busy} value={tmdbId} onChange={event => edit({ tmdbId: event.target.value })} /></label>
      <label>类型 <select disabled={action.busy} value={kind} onChange={event => edit({ kind: event.target.value })}><option value="tv">剧集</option><option value="movie">电影</option></select></label>
      <label>分类 <select disabled={action.busy} value={category} onChange={event => edit({ category: event.target.value })}>
        {(["电影", "剧集", "动漫", "综艺"] as const).map(item => <option key={item}>{item}</option>)}</select></label>
      {kind === "tv" && <><label>目标季（可选）<input inputMode="numeric" disabled={action.busy} value={season} onChange={event => edit({ season: event.target.value })} /></label>
        <label>集号偏移（可选）<input inputMode="numeric" disabled={action.busy} value={offset} onChange={event => edit({ offset: event.target.value })} /></label></>}
    </div>}
    <div className="temp-import-files">{group.files.map(file => <div className="temp-import-file" key={file.fileId}>
      <strong>{file.source.name}</strong><p className="muted">{file.source.path}</p>
      {file.target && <p>目标：{file.target}</p>}
      {file.error && <p className="op-failed">{file.error}</p>}
      {file.result?.actualPath && <p>已入库：{file.result.actualPath}{file.result.strmDone ? " · STRM 已生成" : ""}</p>}
      {file.recycle?.length > 0 && <p className="op-failed">进入回收站：{file.recycle.join("、")}</p>}
      {editable && <div className="temp-import-file-controls">
        <label><input type="checkbox" disabled={action.busy} checked={!!overrides[file.fileId]?.skip}
          onChange={event => editFile(file.fileId, { skip: event.target.checked })} /> 跳过</label>
        {kind === "tv" && <>
          <label>季 <input inputMode="numeric" disabled={action.busy} placeholder={String(file.season ?? "")}
            value={overrides[file.fileId]?.season || ""} onChange={event => editFile(file.fileId, { season: event.target.value })} /></label>
          <label>集 <input inputMode="numeric" disabled={action.busy} placeholder={String(file.episode ?? "")}
            value={overrides[file.fileId]?.episode || ""} onChange={event => editFile(file.fileId, { episode: event.target.value })} /></label>
        </>}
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
