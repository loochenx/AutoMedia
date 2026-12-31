import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, post } from "../../../api";
import { useUnsavedChanges } from "../../../app/navigation/NavigationContext";
import { useActionFeedback, useVisiblePollInterval } from "../../../hooks";
import { ActionNotice, Dialog, ErrorState, Loading, OffsetPager, PageHeader, SegmentedFilter } from "../../../shared/ui";
import type { TempImportGroupPage as Page, TempImportRunView as Summary } from "../../../types";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { decisionHref, useDecisionLinks } from "../../jobs/decisionInbox";
import { GroupEditor } from "../components/GroupEditor";
import {
  groupActionLabel,
  type GroupConflict,
  type GroupDraft,
  hasLiveWork,
  type HistoricalPreview,
  previousPreviewId,
  TEMP_IMPORT_FILTER_OPTIONS,
  TEMP_IMPORT_STATUSES,
} from "../model/tempImportModel";

export { TempImportHistoryPage } from "./TempImportHistoryPage";

export function TempImportPage() {
  const canonical = useDecisionLinks();
  const client = useQueryClient();
  const visiblePoll = useVisiblePollInterval(3000);
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => api<{ tempDir?: string }>("/api/v1/settings", { signal }),
  });
  const tempDir = settings.data?.tempDir?.trim() || "";
  const manualPath = tempDir ? `${tempDir.replace(/\/+$/, "")}/人工入库` : "";
  const action = useActionFeedback();
  const [preflight, setPreflight] = useState(false);
  const [previewAttempt, setPreviewAttempt] = useState(0);
  // Never list a provider on mount, re-focus, or polling. Only the explicit
  // read-only button in the scope dialog can request one directory listing.
  const sources = useQuery({
    queryKey: ["temp-import-source-scope", manualPath, previewAttempt], enabled: false, retry:false,
    queryFn: ({signal}) => api<{ root:string; sampleFolders:number; sampleFiles:number; total:number | null; partial:boolean; startFresh:boolean; resumeExisting:boolean; scopeToken?:string | null }>("/api/v1/temp-import/sources",{signal}),
  });
  const [params, setParams] = useSearchParams();
  const selectedRun = params.get("run");
  const requestedFilter = params.get("status") || "";
  const filter = TEMP_IMPORT_FILTER_OPTIONS.some(([key]) => key === requestedFilter) ? requestedFilter : "attention";
  const requestedOffset = Number(params.get("offset"));
  const offset = Number.isSafeInteger(requestedOffset) && requestedOffset >= 0 ? requestedOffset : 0;
  const selectedGroup = params.get("group");
  const pending = !!params.get("pending");
  const [collapsed, setCollapsed] = useState(false);

  const updateLocation = (changes: Record<string, string | null>) =>
    setParams(
      previous => {
        const next = new URLSearchParams(previous);
        for (const [key, value] of Object.entries(changes)) {
          if (value) next.set(key, value);
          else next.delete(key);
        }
        return next;
      },
      { replace: true },
    );

  const [conflicts, setConflicts] = useState(new Map<string, GroupConflict>());
  const conflictChanged = (key: string, value: GroupConflict | null) =>
    setConflicts(previous => {
      if (!value && !previous.has(key)) return previous;
      const next = new Map(previous);
      if (value) next.set(key, value);
      else next.delete(key);
      return next;
    });

  const [drafts, setDrafts] = useState(new Map<string, GroupDraft>());
  const hasUnsaved = drafts.size > 0 || conflicts.size > 0;
  const { markSaved } = useUnsavedChanges(hasUnsaved, { ignoreParams: pending ? [] : ["run", "group", "status", "offset"] });
  const [previousId] = useState(previousPreviewId);

  // The old local bookmark can outlive the database after a migration or restore.
  const previous = useQuery({
    queryKey: ["temp-import-previous", previousId],
    enabled: !!previousId,
    retry: false,
    staleTime: 60000,
    queryFn: ({ signal }) =>
      api<HistoricalPreview>(`/api/v1/temp-import/previews/${encodeURIComponent(previousId)}?offset=0&limit=1`, { signal }),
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
    initialData: () => (summary.data?.runId === runId ? summary.data : undefined),
    initialDataUpdatedAt: summary.dataUpdatedAt,
    refetchInterval: query => (hasLiveWork(query.state.data) ? visiblePoll : false),
  });

  const current = active.data;
  const live = hasLiveWork(current);
  const groups = useQuery({
    queryKey: ["temp-import-groups", runId, filter, offset],
    queryFn: ({ signal }) =>
      api<Page>(`/api/v1/temp-import/runs/${encodeURIComponent(runId ?? "")}/groups?status=${filter}&offset=${offset}&limit=30`, {
        signal,
      }),
    enabled: !!runId,
    staleTime: 0,
    refetchInterval: live ? visiblePoll : false,
  });

  const needsAttention = (current?.counts?.needs_identification ?? 0) + (current?.counts?.recycle ?? 0);
  const openGroup =
    selectedGroup === "-"
      ? null
      : selectedGroup || (!canonical && filter === "attention" ? groups.data?.items[0]?.groupId : null);

  const pollingRun = useRef<string | null>(null);
  useEffect(() => {
    if (runId && !live && pollingRun.current === runId) {
      void client.invalidateQueries({ queryKey: ["temp-import-groups", runId] });
      void client.invalidateQueries({ queryKey: ["temp-import-group", runId] });
    }
    pollingRun.current = live ? runId ?? null : null;
  }, [client, live, runId]);

  const updateDraft = (key: string, next: GroupDraft | undefined, saved?: GroupDraft) =>
    setDrafts(currentDrafts => {
      if (saved && currentDrafts.get(key) !== saved) return currentDrafts;
      const updated = new Map(currentDrafts);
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

  const start = (scopeToken: string, startFresh: boolean) =>
    void action.run(async () => {
      const result = await post<{ jobId: string }>("/api/v1/temp-import/runs",{scopeToken,startFresh});
      client.setQueryData<Summary>(["temp-import-run", result.jobId], previousRun => previousRun ?? { runId: result.jobId, state: "queued" });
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

  const groupEditor = (groupId: string) => (
    <GroupEditor
      key={`${runId}:${groupId}`}
      runId={runId!}
      groupId={groupId}
      requireDecision={!!canonical && params.get("pending") !== `import:${runId}:${groupId}`}
      savedDraft={drafts.get(`${runId}:${groupId}`)}
      onDraftChange={(next, saved) => updateDraft(`${runId}:${groupId}`, next, saved)}
      conflict={conflicts.get(`${runId}:${groupId}`) ?? null}
      onConflictChange={value => conflictChanged(`${runId}:${groupId}`, value)}
      onChanged={() => refresh(groupId)}
    />
  );

  if (pending && selectedGroup && runId) {
    const group = groups.data?.items.find(row => row.groupId === selectedGroup);
    return (
      <>
        <PageHeader title="人工入库" />
        <ReviewNextLink />
        <article className="temp-import-row">
          <div className="temp-import-row-head">
            <strong className="break-all">{group?.folder || "待处理分组"}</strong>
            <Button variant="outline" type="button" aria-expanded={!collapsed} onClick={() => setCollapsed(value => !value)}>
              {collapsed ? "展开" : "收起"}
            </Button>
          </div>
          <div hidden={collapsed}>{groupEditor(selectedGroup)}</div>
        </article>
      </>
    );
  }

  return (
    <>
      <PageHeader
        title="人工入库"
        actions={[{
          key: "start",
          label: "检查入库范围",
          primary: true,
          disabled: action.busy || !manualPath || !!settings.error || live,
          onSelect: () => { setPreviewAttempt(value => value + 1); setPreflight(true); },
        }]}
      />
      <ReviewNextLink />
      {preflight && <Dialog title="检查入库范围" presentation="sheet" onClose={() => setPreflight(false)}>
        <p className="break-all">扫描 {manualPath} 的直属文件。能唯一对应订阅已播缺集且无冲突的文件会自动入库，其他文件和子目录保留在原处。</p>
        <Button type="button" variant="ghost" disabled={sources.isFetching} onClick={() => void sources.refetch()}>
          {sources.isFetching ? "正在读取目录…" : "仅读取一级目录"}
        </Button>
        {sources.error ? <ErrorState error={sources.error} /> : sources.data?.root === manualPath && <p role="status">
          {sources.data.partial
            ? `首批：${sources.data.sampleFolders} 个文件夹、${sources.data.sampleFiles} 个直属文件；${sources.data.total === null ? "总数未知" : `共 ${sources.data.total} 项`}。尚未识别或入库。`
            : sources.data.total
              ? `包含 ${sources.data.sampleFolders} 个文件夹、${sources.data.sampleFiles} 个直属文件。尚未识别或入库。`
              : "此目录为空，没有待入库文件。"}
        </p>}
        {sources.data?.startFresh && sources.data.root === manualPath && <p role="status">原失败作业属于其他目录或账号，将保留原作业并开始新扫描。</p>}
        {sources.data?.resumeExisting && sources.data.root === manualPath && <p role="status">将从失败阶段恢复原作业。</p>}
        {hasUnsaved && <p>开始新扫描会放弃当前未保存的修改。</p>}
        <div className="button-row dialog-footer">
          <Button variant="outline" type="button" onClick={() => setPreflight(false)}>取消</Button>
          <Button type="button" disabled={action.busy || live || !manualPath || sources.isFetching ||
            !!sources.error || !sources.data?.scopeToken || sources.data.root !== manualPath}
            onClick={() => { if (!sources.data?.scopeToken || sources.data.root !== manualPath) return;
              setPreflight(false); start(sources.data.scopeToken,sources.data.startFresh); }}>
            {hasUnsaved ? "放弃修改，扫描并入库" : sources.data?.startFresh ? "开始新扫描并入库" : sources.data?.resumeExisting ? "恢复原入库作业" : "开始扫描并入库"}</Button>
        </div>
      </Dialog>}
      <ActionNotice feedback={action.feedback} />
      <div className="temp-import-bar">
        <span className="muted">扫描目录：</span>
        <span className="break-all">
          {settings.isPending ? "读取配置中…" : settings.error ? "无法读取目录配置" : manualPath || "尚未配置临时目录"}
        </span>
        {!manualPath && !settings.isPending && <Link to="/config?tab=paths&return=manual-import">设置目录</Link>}
      </div>
      {(active.error || summary.error) && <ErrorState error={active.error || summary.error} />}
      {current?.runId && (
        <>
          <CardSection>
            <strong>
              {current.state === "succeeded"
                ? "扫描完成"
                : current.state === "failed"
                  ? "扫描失败"
                  : current.state === "cancelled"
                    ? "扫描已取消"
                    : "扫描处理中"}
            </strong>
            {["queued", "running", "waiting_retry"].includes(current.state || "") && !!current.directories?.total && (
              <p className="muted">
                目录 {current.directories.done || 0}/{current.directories.total}
              </p>
            )}
            {current.error && <p className="op-failed">{current.error}</p>}
            <p role="status">
              已入库 {current.counts?.imported ?? 0} 组 · 待处理 {needsAttention} 组 · 失败 {current.counts?.failed ?? 0} 组{current.counts?.unsupported ? ` · 保留原处 ${current.counts.unsupported} 组` : ""}
              {!!current.counts?.queued && ` · ${current.counts.queued} 组入库中`}
            </p>
            {(["discovered", "auto_ready", "recycle", "unsupported"] as const).some(key => (current.counts?.[key] ?? 0) > 0) && (
              <details>
                <summary>其他分组</summary>
                <div className="temp-import-counts">
                  {(["discovered", "auto_ready", "recycle", "unsupported"] as const)
                    .filter(key => (current.counts?.[key] ?? 0) > 0)
                    .map(key => (
                      <span key={key}>
                        {TEMP_IMPORT_STATUSES[key]} {current.counts?.[key]}
                      </span>
                    ))}
                </div>
              </details>
            )}
          </CardSection>
          <div className="temp-import-filters">
            <SegmentedFilter
              label="分组状态筛选"
              value={filter}
              options={TEMP_IMPORT_FILTER_OPTIONS}
              onChange={key => updateLocation({ status: key, offset: null, group: null })}
            />
          </div>
          {groups.isLoading ? (
            <Loading />
          ) : groups.error ? (
            <ErrorState error={groups.error} />
          ) : (
            <section className="temp-import-list">
              {!groups.data?.items.length && (
                <p className="muted">
                  {["running", "queued", "waiting_retry"].includes(current.state || "") ? "扫描完成后显示待处理项目。" : "暂无项目。"}
                </p>
              )}
              {groups.data?.items.map(group => (
                <article className="temp-import-row" key={group.groupId}>
                  <div className="temp-import-row-head">
                    <div>
                      <strong>{group.folder}</strong>
                      <p className="muted">
                        {TEMP_IMPORT_STATUSES[group.status] || group.status} · {group.fileCount} 个视频
                        {group.reason ? ` · ${group.reason}` : ""}
                      </p>
                    </div>
                    {group.readOnly ? null : canonical &&
                    ["needs_identification", "recycle"].includes(group.status) &&
                    params.get("pending") !== `import:${runId}:${group.groupId}` ? (
                      <Button asChild variant="outline"><Link
                        to={decisionHref(`import:${runId}:${group.groupId}`)}
                        state={{ decisionReturn: "/library/import?" + params }}
                      >
                        处理待办
                      </Link></Button>
                    ) : (
                      <Button variant="outline"
                        type="button"
                        aria-expanded={openGroup === group.groupId}
                        onClick={() => updateLocation({ run: runId!, group: openGroup === group.groupId ? "-" : group.groupId })}
                      >
                        {openGroup === group.groupId ? "收起" : groupActionLabel(group.status)}
                      </Button>
                    )}
                  </div>
                  {!group.readOnly && openGroup === group.groupId &&
                    (!canonical ||
                      !["needs_identification", "recycle"].includes(group.status) ||
                      params.get("pending") === `import:${runId}:${group.groupId}`) &&
                    groupEditor(group.groupId)}
                </article>
              ))}
              {selectedGroup && selectedGroup !== "-" && groups.data && !groups.data.items.some(group => group.groupId === selectedGroup) && (
                <article className="temp-import-row">
                  <div className="temp-import-row-head">
                    <strong>已打开的分组</strong>
                    <Button variant="outline" type="button" onClick={() => updateLocation({ group: "-" })}>
                      收起
                    </Button>
                  </div>
                  {groupEditor(selectedGroup)}
                </article>
              )}
              <OffsetPager
                label="入库分组分页"
                limit={30}
                offset={offset}
                total={groups.data?.total}
                onChange={next => updateLocation({ offset: next ? String(next) : null, group: null })}
              />
            </section>
          )}
        </>
      )}
      {previousId && previous.data?.jobId === previousId && (
        <p className="muted">
          <Link to={`/library/import/history/${encodeURIComponent(previousId)}`}>查看旧预演记录</Link>
        </p>
      )}
    </>
  );
}
