import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, post } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice, ErrorState, Loading, SegmentedFilter } from "../../../shared/ui";
import type { TempImportConflict as Conflict, TempImportGroupDetail as Detail } from "../../../types";
import { fileSizeLabel } from "../../../uiLabels";
import { decisionHref } from "../../jobs/decisionInbox";
import { type GroupConflict, type GroupDraft, initialDraft, optionalInteger } from "../model/tempImportModel";

export function GroupEditor({
  runId,
  groupId,
  requireDecision,
  savedDraft,
  onDraftChange,
  conflict,
  onConflictChange,
  onChanged,
}: {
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
    queryFn: ({ signal }) =>
      api<Detail>(`/api/v1/temp-import/runs/${encodeURIComponent(runId)}/groups/${encodeURIComponent(groupId)}`, { signal }),
  });

  if (detail.isLoading) return <Loading />;
  if (detail.error) return <ErrorState error={detail.error} />;
  const group = detail.data;
  if (!group) return null;

  if (requireDecision && ["needs_identification", "recycle"].includes(group.status)) {
    return (
      <Link
        className="button-link"
        to={decisionHref(
          `import:${runId}:${groupId}`,
          undefined,
          undefined,
          "/library/import?" + new URLSearchParams({ run: runId, group: groupId }),
        )}
      >
        处理待办
      </Link>
    );
  }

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

  const submit = (confirmToken?: string) =>
    void action.run(
      async () => {
        const id = Number(tmdbId);
        if (!Number.isSafeInteger(id) || id <= 0) throw new Error("请输入有效的 TMDB ID");
        const payload = {
          revision: group.revision,
          tmdbId: id,
          kind,
          category,
          confirmToken,
          targetSeason: kind === "tv" ? optionalInteger(season, "目标季", 0, 99) : undefined,
          episodeOffset: kind === "tv" ? optionalInteger(offset, "集号偏移", -9999, 9999) : undefined,
          overrides: Object.entries(overrides).map(([fileId, value]) => ({
            fileId,
            skip: value.skip,
            season: kind === "tv" ? optionalInteger(value.season || "", "季号", 0, 99) : undefined,
            episode: kind === "tv" ? optionalInteger(value.episode || "", "集号", 1, 9999) : undefined,
          })),
        };
        const result = await post<{ requiresConfirmation?: boolean; token?: string; conflict?: Conflict }>(
          `/api/v1/temp-import/runs/${encodeURIComponent(runId)}/groups/${encodeURIComponent(groupId)}/import`,
          payload,
        );
        if (result.requiresConfirmation && result.conflict) {
          onConflictChange({ token: result.token, detail: result.conflict });
        } else {
          if (savedDraft) onDraftChange(undefined, savedDraft);
          onConflictChange(null);
          await onChanged();
        }
        return result;
      },
      result => (result.requiresConfirmation ? "核对后确认入库" : "已提交入库"),
    );

  const retry = () =>
    void action.run(async () => {
      const result = await post(`/api/v1/temp-import/runs/${encodeURIComponent(runId)}/groups/${encodeURIComponent(groupId)}/retry`);
      await onChanged();
      return result;
    }, "已重新排队");

  const retryExisting = group.status === "failed" && !!group.jobId;
  const editable = !["unsupported", "imported", "queued"].includes(group.status) && !retryExisting;

  return (
    <div className="temp-import-detail">
      {group.selection && (
        <p>
          识别结果：{group.selection.title} · {group.selection.category}
        </p>
      )}
      <ActionNotice feedback={action.feedback} />
      {group.reason && <p className="op-failed">{group.reason}</p>}
      {group.jobId && (
        <p>
          <Link to={`/jobs/${encodeURIComponent(group.jobId)}`}>查看关联入库作业</Link>
        </p>
      )}
      {editable && (
        <div className="temp-import-fields">
          <label>
            作品{" "}
            <select disabled={action.busy} value={candidate} onChange={event => choose(event.target.value)}>
              <option value="">手动填写 TMDB ID</option>
              {group.candidates.map(item => (
                <option value={`${item.kind}:${item.id}`} key={`${item.kind}:${item.id}`}>
                  {item.title} {item.year || ""} · {item.kind === "movie" ? "电影" : "剧集"}
                </option>
              ))}
            </select>
          </label>
          <label>
            TMDB ID{" "}
            <input
              inputMode="numeric"
              disabled={action.busy}
              value={tmdbId}
              onChange={event => edit({ tmdbId: event.target.value })}
            />
          </label>
          <SegmentedFilter
            label="类型"
            showLabel
            disabled={action.busy}
            value={kind}
            options={[["tv", "剧集"], ["movie", "电影"]]}
            onChange={nextKind => edit({ kind: nextKind })}
          />
          <SegmentedFilter
            label="分类"
            showLabel
            disabled={action.busy}
            value={category}
            options={["电影", "剧集", "动漫", "综艺"].map(item => [item, item])}
            onChange={nextCategory => edit({ category: nextCategory })}
          />
          {kind === "tv" && (
            <>
              <label>
                目标季（可选）
                <input
                  inputMode="numeric"
                  disabled={action.busy}
                  value={season}
                  onChange={event => edit({ season: event.target.value })}
                />
              </label>
              <label>
                集号偏移（可选）
                <input
                  inputMode="numeric"
                  disabled={action.busy}
                  value={offset}
                  onChange={event => edit({ offset: event.target.value })}
                />
              </label>
            </>
          )}
        </div>
      )}
      <div className="temp-import-files">
        {group.files.map(file => (
          <div className="temp-import-file" key={file.fileId}>
            <strong>{file.source.name}</strong>
            <p className="muted">{file.source.path}</p>
            {file.target && <p>目标：{file.target}</p>}
            {file.error && <p className="op-failed">{file.error}</p>}
            {file.result?.actualPath && (
              <p>
                已入库：{file.result.actualPath}
                {file.result.strmDone ? " · STRM 已生成" : ""}
              </p>
            )}
            {file.recycle?.length > 0 && <p className="op-failed">进入回收站：{file.recycle.join("、")}</p>}
            {editable && (
              <div className="temp-import-file-controls">
                <label>
                  <input
                    type="checkbox"
                    disabled={action.busy}
                    checked={!!overrides[file.fileId]?.skip}
                    onChange={event => editFile(file.fileId, { skip: event.target.checked })}
                  />{" "}
                  跳过
                </label>
                {kind === "tv" && (
                  <>
                    <label>
                      季{" "}
                      <input
                        inputMode="numeric"
                        disabled={action.busy}
                        placeholder={String(file.season ?? "")}
                        value={overrides[file.fileId]?.season || ""}
                        onChange={event => editFile(file.fileId, { season: event.target.value })}
                      />
                    </label>
                    <label>
                      集{" "}
                      <input
                        inputMode="numeric"
                        disabled={action.busy}
                        placeholder={String(file.episode ?? "")}
                        value={overrides[file.fileId]?.episode || ""}
                        onChange={event => editFile(file.fileId, { episode: event.target.value })}
                      />
                    </label>
                  </>
                )}
              </div>
            )}
          </div>
        ))}
      </div>
      {conflict && (
        <div className="temp-import-conflict" role="alert">
          <strong>{conflict.detail.recycle ? "库中已有文件，不会覆盖或回收" : "核对作品后再入库"}</strong>
          <p>
            识别结果：{conflict.detail.selection.title} · {conflict.detail.selection.category}
          </p>
          {conflict.detail.mismatch && <p className="op-failed">所选作品名称或年份与目录不一致。</p>}
          {conflict.detail.files.map(file => (
            <div key={file.fileId}>
              <p>原文件：{file.source.path}</p>
              {file.target && <p>目标：{file.target}</p>}
              {file.toRecycle.map(path => (
                <p className="op-failed" key={path}>
                  会影响：{path}
                </p>
              ))}
              {file.sameEpisode.map(row => (
                <p key={row.path}>
                  库中同集：{row.path} · {fileSizeLabel(row.size)}
                </p>
              ))}
            </div>
          ))}
          {conflict.detail.recycle ? (
            <p>跳过冲突项或修正季集后，再提交其余文件。</p>
          ) : (
            conflict.token && (
              <button className="primary" type="button" disabled={action.busy} onClick={() => submit(conflict.token)}>
                确认作品并入库
              </button>
            )
          )}
        </div>
      )}
      {!conflict && editable && (
        <button className="primary" type="button" disabled={action.busy} onClick={() => submit()}>
          本组入库
        </button>
      )}
      {group.status === "failed" && (
        <button type="button" disabled={action.busy} onClick={retry}>
          重试失败项
        </button>
      )}
    </div>
  );
}
