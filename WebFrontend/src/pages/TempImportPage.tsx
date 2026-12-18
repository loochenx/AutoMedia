import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { fileSizeLabel, stateLabel } from "../uiLabels";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, OffsetPager, PageHeader, SegmentedFilter, useConfirm } from "../components/UI";
import { useUnsavedChanges } from "../contexts/NavigationContext";
import { decisionHref,useDecisionLinks } from "../features/jobs/decisionInbox";
import { ReviewNextLink } from "../components/ReviewNextLink";
import { useActionFeedback, useVisiblePollInterval } from "../hooks";
import type {
  TempImportConflict as Conflict,
  TempImportGroupDetail as Detail,
  TempImportGroupPage as Page,
  TempImportRunView as Summary,
} from "../types";

const statuses: Record<string, string> = {
  attention: "待处理", imported: "已入库", needs_identification: "待识别",
  recycle: "有冲突", unsupported: "暂不支持", failed: "失败", queued: "处理中",
  discovered: "待扫描", auto_ready: "待自动入库", all: "全部",
};
const filterOptions: Array<[string, string]> = [
  "attention", "imported", "needs_identification", "recycle", "unsupported", "failed", "all",
].map((key) => [key, statuses[key]]);

function hasLiveWork(summary?: Summary) {
  return ["queued", "running", "waiting_retry"].includes(summary?.state || "") || (summary?.counts?.queued ?? 0) > 0;
}

function groupAction(status: string) {
  if (status === "needs_identification") return "选择作品";
  if (status === "recycle") return "核对冲突";
  if (status === "failed") return "查看失败原因";
  return status === "queued" ? "查看进度" : "查看结果";
}

function optionalInteger(value: string, label: string, min: number, max: number) {
  if (!value.trim()) return undefined;
  const number = Number(value);
  if (!Number.isSafeInteger(number) || number < min || number > max) throw new Error(`${label}须填写 ${min} 到 ${max} 之间的整数`);
  return number;
}

type GroupConflict = { token?: string; detail: Conflict };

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
  try {
    return window.localStorage.getItem("mediaauto.manual-temp-preview")
      || window.localStorage.getItem("automedia.manual-temp-preview")
      || "";
  } catch {
    return "";
  }
}

export function TempImportPage() {
  const canonical=useDecisionLinks();
  const client = useQueryClient();
  const visiblePoll = useVisiblePollInterval(3000);
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => api<{ tempDir?: string }>("/api/v1/settings", { signal }),
  });
  const tempDir = settings.data?.tempDir?.trim() || "";
  const manualPath = tempDir ? `${tempDir.replace(/\/+$/, "")}/人工入库` : "";
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [params, setParams] = useSearchParams();
  const selectedRun = params.get("run");
  const requestedFilter = params.get("status") || "";
  const filter = filterOptions.some(([key]) => key === requestedFilter) ? requestedFilter : "attention";
  const requestedOffset = Number(params.get("offset"));
  const offset = Number.isSafeInteger(requestedOffset) && requestedOffset >= 0 ? requestedOffset : 0;
  const selectedGroup = params.get("group");
  const updateLocation = (changes: Record<string, string | null>) => setParams(previous => {
    const next = new URLSearchParams(previous);
    for (const [key, value] of Object.entries(changes)) {
      if (value) next.set(key, value); else next.delete(key);
    }
    return next;
  }, { replace: true });
  const [conflicts, setConflicts] = useState(new Map<string, GroupConflict>());
  const conflictChanged = (key: string, value: GroupConflict | null) => setConflicts(previous => {
    if (!value && !previous.has(key)) return previous;
    const next = new Map(previous);
    if (value) next.set(key, value); else next.delete(key);
    return next;
  });
  const [drafts, setDrafts] = useState(new Map<string, GroupDraft>());
  const hasUnsaved = drafts.size > 0 || conflicts.size > 0;
  const { markSaved } = useUnsavedChanges(hasUnsaved, { ignoreParams: ["run", "group", "status", "offset"] });
  const [previousId] = useState(previousPreviewId);
  // The old local bookmark can outlive the database after a migration or restore.
  const previous = useQuery({
    queryKey:["temp-import-previous",previousId], enabled:!!previousId, retry:false, staleTime:60000,
    queryFn:({signal})=>api<HistoricalPreview>(`/api/v1/temp-import/previews/${encodeURIComponent(previousId)}?offset=0&limit=1`,{signal}),
  });
  const summary = useQuery({
    queryKey: ["temp-import-latest"],
    queryFn: ({ signal }) => api<Summary>("/api/v1/temp-import/runs/latest", { signal }),
    refetchOnWindowFocus: !hasUnsaved && !selectedRun,
  });
  const runId = selectedRun ?? summary.data?.runId;
  const active = useQuery({
    queryKey: ["temp-import-run", runId],
    queryFn: ({ signal }) => api<Summary>(`/api/v1/temp-import/runs/${encodeURIComponent(runId ?? "")}`, { signal }),
    enabled: !!runId,
    initialData: () => summary.data?.runId === runId ? summary.data : undefined,
    initialDataUpdatedAt: summary.dataUpdatedAt,
    refetchInterval: query => (hasLiveWork(query.state.data) ? visiblePoll : false),
  });
  const current = active.data;
  const live = hasLiveWork(current);
  const groups = useQuery({
    queryKey: ["temp-import-groups", runId, filter, offset],
    queryFn: ({ signal }) => api<Page>(`/api/v1/temp-import/runs/${encodeURIComponent(runId ?? "")}/groups?status=${filter}&offset=${offset}&limit=30`, { signal }),
    enabled: !!runId,
    staleTime: 0,
    refetchInterval: live ? visiblePoll : false,
  });
  const needsAttention = (current?.counts?.needs_identification ?? 0) + (current?.counts?.recycle ?? 0);
  const openGroup = selectedGroup === "-" ? null : selectedGroup ||
    (!canonical && filter === "attention" ? groups.data?.items[0]?.groupId : null);
  const pollingRun = useRef<string | null>(null);
  useEffect(() => {
    if (runId && !live && pollingRun.current === runId) {
      void client.invalidateQueries({ queryKey: ["temp-import-groups", runId] });
      void client.invalidateQueries({ queryKey: ["temp-import-group", runId] });
    }
    pollingRun.current = live ? runId ?? null : null;
  }, [client, live, runId]);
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
      client.invalidateQueries({ queryKey: ["decision-inbox"] }),
      client.invalidateQueries({ queryKey: ["temp-import-groups", runId] }),
      client.invalidateQueries({ queryKey: ["temp-import-group", runId, groupId], exact: true }),
    ]);
  };
  const start = () => void action.run(async () => {
    const result = await post<{ jobId: string }>("/api/v1/temp-import/runs");
    client.setQueryData<Summary>(["temp-import-run", result.jobId], previous => previous ?? { runId: result.jobId, state: "queued" });
    markSaved();
    updateLocation({ run: result.jobId, group: null, status: null, offset: null });
    setDrafts(new Map());
    setConflicts(new Map());
    await Promise.all([
      client.invalidateQueries({ queryKey: ["temp-import-run", result.jobId], exact: true }),
      client.invalidateQueries({ queryKey: ["temp-import-latest"] }),
    ]);
    return result;
  }, "扫描已排队");
  const requestStart = () => confirmation.ask({
    title: "扫描并入库",
    message: `扫描 ${manualPath}。作品、季集明确且无冲突的文件会自动入库；其余请在待办确认。不会覆盖或回收文件。${hasUnsaved ? " 开始新扫描会放弃当前未保存的修改。" : ""}`,
    confirmLabel: hasUnsaved ? "放弃修改，扫描并入库" : "开始扫描并入库",
    onConfirm: start,
  });

  const groupEditor = (groupId: string) => <GroupEditor key={`${runId}:${groupId}`} runId={runId!} groupId={groupId}
    requireDecision={!!canonical && params.get("pending")!==`import:${runId}:${groupId}`}
    savedDraft={drafts.get(`${runId}:${groupId}`)}
    onDraftChange={(next, saved) => updateDraft(`${runId}:${groupId}`, next, saved)}
    conflict={conflicts.get(`${runId}:${groupId}`) ?? null}
    onConflictChange={value => conflictChanged(`${runId}:${groupId}`, value)}
    onChanged={() => refresh(groupId)} />;

  return <>
    <PageHeader
      title="人工入库"
      actions={[{
        key: "start",
        label: "扫描并入库",
        primary: true,
        disabled: action.busy || !manualPath || !!settings.error || live,
        onSelect: requestStart,
      }]}
    />
    <ReviewNextLink/>
    {confirmation.element}
    <ActionNotice feedback={action.feedback} />
    <div className="temp-import-bar">
      <span className="muted">扫描目录：</span>
      <span className="break-all">
        {settings.isPending ? "读取配置中…" : settings.error ? "无法读取目录配置" : manualPath || "尚未配置临时目录"}
      </span>
      {!manualPath && !settings.isPending && <Link to="/config?tab=paths&return=manual-import">设置目录</Link>}
    </div>
    {(active.error || summary.error) && <ErrorState error={active.error || summary.error} />}
    {current?.runId && <>
      <section className="panel">
        <strong>{current.state === "succeeded" ? "扫描完成" : current.state === "failed" ? "扫描失败" : current.state === "cancelled" ? "扫描已取消" : "扫描处理中"}</strong>
        {["queued", "running", "waiting_retry"].includes(current.state || "") && !!current.directories?.total && (
          <p className="muted">目录 {current.directories.done || 0}/{current.directories.total}</p>
        )}
        {current.error && <p className="op-failed">{current.error}</p>}
        <p role="status">已入库 {current.counts?.imported ?? 0} 组 · 待处理 {needsAttention} 组 · 失败 {current.counts?.failed ?? 0} 组
          {!!current.counts?.queued && ` · ${current.counts.queued} 组入库中`}</p>
        {(["discovered","auto_ready","recycle","unsupported"] as const).some(key => (current.counts?.[key] ?? 0) > 0) && <details>
          <summary>其他分组</summary>
          <div className="temp-import-counts">
            {(["discovered", "auto_ready", "recycle", "unsupported"] as const)
              .filter(key => (current.counts?.[key] ?? 0) > 0).map(key => <span key={key}>{statuses[key]} {current.counts?.[key]}</span>)}
          </div>
        </details>}
      </section>
      <div className="temp-import-filters">
        <SegmentedFilter
          label="分组状态筛选"
          value={filter}
          options={filterOptions}
          onChange={key => updateLocation({ status: key, offset: null, group: null })}
        />
      </div>
      {groups.isLoading ? <Loading /> : groups.error ? <ErrorState error={groups.error} /> :
        <section className="temp-import-list">
          {!groups.data?.items.length && <p className="muted">{["running", "queued", "waiting_retry"].includes(current.state || "") ? "扫描完成后显示待处理项目。" : "暂无项目。"}</p>}
          {groups.data?.items.map(group => <article className="temp-import-row" key={group.groupId}>
            <div className="temp-import-row-head">
              <div><strong>{group.folder}</strong><p className="muted">{statuses[group.status] || group.status} · {group.fileCount} 个视频{group.reason ? ` · ${group.reason}` : ""}</p></div>
              {canonical && ["needs_identification","recycle"].includes(group.status) && params.get("pending")!==`import:${runId}:${group.groupId}` ?
                <Link className="button-link" to={decisionHref(`import:${runId}:${group.groupId}`)}
                  state={{decisionReturn:"/library/import?"+params}}>处理待办</Link> :
              <button type="button" aria-expanded={openGroup === group.groupId} onClick={() => updateLocation({ run: runId!, group: openGroup === group.groupId ? "-" : group.groupId })}>
                {openGroup === group.groupId ? "收起" : groupAction(group.status)}
              </button>}
            </div>
            {openGroup === group.groupId && (!canonical || !["needs_identification","recycle"].includes(group.status) || params.get("pending")===`import:${runId}:${group.groupId}`) && groupEditor(group.groupId)}
          </article>)}
          {selectedGroup && selectedGroup !== "-" && groups.data && !groups.data.items.some(group => group.groupId === selectedGroup) &&
            <article className="temp-import-row"><div className="temp-import-row-head"><strong>已打开的分组</strong>
              <button type="button" onClick={() => updateLocation({group: "-"})}>收起</button></div>{groupEditor(selectedGroup)}</article>}
          <OffsetPager
            label="入库分组分页"
            limit={30}
            offset={offset}
            total={groups.data?.total}
            onChange={next => updateLocation({ offset: next ? String(next) : null, group: null })}
          />
        </section>}
    </>}
    {previousId && previous.data?.jobId === previousId && <p className="muted"><Link to={`/library/import/history/${encodeURIComponent(previousId)}`}>查看旧预演记录</Link></p>}
  </>;
}

type HistoricalPreview = { jobId: string; state: string; total: number;
  groups: { groupId: string; folder: string; title?: string }[];
  items: { fileId: string; source: { path: string }; status: string;
    plan?: { cloudPath?: string }; recycle?: string[]; result?: { status?: string; actualPath?: string } }[] };

export function TempImportHistoryPage() {
  const { previewId = "" } = useParams();
  return <TempImportHistoryPageContent key={previewId} previewId={previewId} />;
}

function TempImportHistoryPageContent({ previewId }: { previewId: string }) {
  const [offset, setOffset] = useState(0);
  const history = useQuery({
    queryKey: ["temp-import-history", previewId, offset],
    queryFn: ({ signal }) => api<HistoricalPreview>(`/api/v1/temp-import/previews/${encodeURIComponent(previewId)}?offset=${offset}&limit=50`, { signal }),
    enabled: !!previewId,
  });
  return <>
    <PageHeader title="旧预演记录" />
    {history.isLoading ? <Loading /> : history.error ? <ErrorState error={history.error} /> :
      <section className="temp-import-list">
        <p className="muted">{stateLabel(history.data?.state)} · 共 {history.data?.total || 0} 个视频</p>
        {history.data?.items.map(item => <article className="temp-import-row" key={item.fileId}>
          <strong>{item.source.path}</strong><p className="muted">{stateLabel(item.result?.status || item.status)}</p>
          {item.plan?.cloudPath && <p>目标：{item.plan.cloudPath}</p>}
          {item.recycle?.map(path => <p className="op-failed" key={path}>回收站：{path}</p>)}
        </article>)}
        <OffsetPager
          label="旧预演分页"
          limit={50}
          offset={offset}
          total={history.data?.total}
          onChange={setOffset}
        />
      </section>}
  </>;
}

function GroupEditor({ runId, groupId, requireDecision, savedDraft, onDraftChange, conflict, onConflictChange, onChanged }: {
  runId: string;
  groupId: string;
  requireDecision?: boolean;
  savedDraft?: GroupDraft;
  onDraftChange: (draft?: GroupDraft, saved?: GroupDraft) => void;
  conflict: GroupConflict | null;
  onConflictChange: (value: GroupConflict | null) => void;
  onChanged: () => Promise<void>;
}) {
  const action = useActionFeedback();
  const detail = useQuery({
    queryKey: ["temp-import-group", runId, groupId],
    queryFn: ({ signal }) => api<Detail>(`/api/v1/temp-import/runs/${encodeURIComponent(runId)}/groups/${encodeURIComponent(groupId)}`, { signal }),
  });
  if (detail.isLoading) return <Loading />;
  if (detail.error) return <ErrorState error={detail.error} />;
  const group = detail.data;
  if (!group) return null;
  if(requireDecision && ["needs_identification","recycle"].includes(group.status))
    return <Link className="button-link" to={decisionHref(`import:${runId}:${groupId}`,undefined,undefined,"/library/import?"+new URLSearchParams({run:runId,group:groupId}))}>处理待办</Link>;

  const initial = initialDraft(group);
  const draft = savedDraft ?? initial;
  const { candidate, tmdbId, kind, category, season, offset, overrides } = draft;
  const edit = (changes: Partial<GroupDraft>) => {
    const next = { ...draft, ...changes };
    onDraftChange(JSON.stringify(next) === JSON.stringify(initial) ? undefined : next);
    onConflictChange(null);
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
      `/api/v1/temp-import/runs/${encodeURIComponent(runId)}/groups/${encodeURIComponent(groupId)}/import`, payload);
    if (result.requiresConfirmation && result.conflict) {
      onConflictChange({ token: result.token, detail: result.conflict });
    } else {
      if (savedDraft) onDraftChange(undefined, savedDraft);
      onConflictChange(null);
      await onChanged();
    }
    return result;
  }, result => result.requiresConfirmation ? "核对后确认入库" : "已提交入库");
  const retry = () => void action.run(async () => {
    const result = await post(`/api/v1/temp-import/runs/${encodeURIComponent(runId)}/groups/${encodeURIComponent(groupId)}/retry`);
    await onChanged();
    return result;
  }, "已重新排队");
  const retryExisting = group.status === "failed" && !!group.jobId;
  const editable = !["unsupported", "imported", "queued"].includes(group.status) && !retryExisting;
  return <div className="temp-import-detail">
    {group.selection && <p>识别结果：{group.selection.title} · {group.selection.category}</p>}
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
      <SegmentedFilter label="类型" showLabel disabled={action.busy} value={kind} options={[["tv", "剧集"], ["movie", "电影"]]} onChange={kind => edit({ kind })} />
      <SegmentedFilter label="分类" showLabel disabled={action.busy} value={category} options={["电影", "剧集", "动漫", "综艺"].map(item => [item, item])} onChange={category => edit({ category })} />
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
      <strong>{conflict.detail.recycle ? "库中已有文件，不会覆盖或回收" : "核对作品后再入库"}</strong>
      <p>识别结果：{conflict.detail.selection.title} · {conflict.detail.selection.category}</p>
      {conflict.detail.mismatch && <p className="op-failed">所选作品名称或年份与目录不一致。</p>}
      {conflict.detail.files.map(file => <div key={file.fileId}>
        <p>原文件：{file.source.path}</p>
        {file.target && <p>目标：{file.target}</p>}
        {file.toRecycle.map(path => <p className="op-failed" key={path}>会影响：{path}</p>)}
        {file.sameEpisode.map(row => <p key={row.path}>库中同集：{row.path} · {fileSizeLabel(row.size)}</p>)}
      </div>)}
      {conflict.detail.recycle ? <p>跳过冲突项或修正季集后，再提交其余文件。</p> :
        conflict.token && <button className="primary" type="button" disabled={action.busy} onClick={() => submit(conflict.token)}>确认作品并入库</button>}
    </div>}
    {!conflict && editable &&
      <button className="primary" type="button" disabled={action.busy} onClick={() => submit()}>本组入库</button>}
    {group.status === "failed" && <button type="button" disabled={action.busy} onClick={retry}>重试失败项</button>}
  </div>;
}
